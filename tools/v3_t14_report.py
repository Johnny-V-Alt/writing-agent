"""T14 产物：角色/预算/能力协商证据（真实本机 HTTP 捕获，不调用云模型）。

只读运行：用 OpenAICompatProvider 把 resolve_role_stage 产出的请求真实发到本机捕获服务，
记录发送参数、预算对象与资格拦截结果，写入 reports/v3-role-routing.json。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config import AppContext, role_routes_from_generation  # noqa: E402
from app.errors import AppError  # noqa: E402
from app.providers.base import EgressGate  # noqa: E402
from app.providers.openai_compat import OpenAICompatProvider  # noqa: E402
from app.providers.request_resolver import (  # noqa: E402
    assert_formal_submit,
    profile_fingerprint,
    resolve_role_stage,
)

OUT = ROOT / "reports" / "v3-role-routing.json"

PROFILES = {
    "writer-local": {"adapter": "openai_compatible", "model": "writer-model",
                     "execution_location": "local", "declared_context_tokens": 8192,
                     "tested_context_tokens": 4096, "max_output_tokens": 900,
                     "supports_thinking": False, "qualified": True,
                     "qualified_roles": ["writer"]},
    "verifier-local": {"adapter": "openai_compatible", "model": "verifier-model",
                       "execution_location": "local", "declared_context_tokens": 8192,
                       "tested_context_tokens": 4096, "max_output_tokens": 600,
                       "supports_thinking": False, "qualified": True,
                       "qualified_roles": ["verifier"]},
    "analyzer-local": {"adapter": "openai_compatible", "model": "analyzer-model",
                       "execution_location": "local", "declared_context_tokens": 8192,
                       "tested_context_tokens": 4096, "max_output_tokens": 700,
                       "supports_thinking": False, "qualified": True,
                       "qualified_roles": ["style_analyzer"]},
}
ROUTES = {"writer": ["writer-local"], "verifier": ["verifier-local"],
          "style_analyzer": ["analyzer-local"]}


class Capture(BaseHTTPRequestHandler):
    requests: list[dict] = []
    model = "captured"

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8") if length else "{}"
        type(self).requests.append({"path": self.path, "body": json.loads(raw)})
        data = json.dumps({
            "model": type(self).model,
            "choices": [{"message": {"content": "{\"ok\": true}"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 8,
                      "completion_tokens_details": {"reasoning_tokens": 3}},
        }).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args) -> None:
        return


def main() -> int:
    root = tempfile.mkdtemp(prefix="novel-agent-t14-report-")
    servers: list[ThreadingHTTPServer] = []
    try:
        ctx = AppContext(root)
        db = ctx.db
        handler = type("H", (Capture,), {"requests": [], "model": "captured"})
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        endpoint = f"http://127.0.0.1:{server.server_address[1]}"

        profiles = {}
        for profile_id, profile in PROFILES.items():
            entry = {**profile, "endpoint": endpoint}
            entry["profile_fingerprint"] = profile_fingerprint(entry)
            profiles[profile_id] = entry

        packets = []
        for stage in ("draft", "quality_review", "corpus_analyze"):
            resolved = resolve_role_stage(stage, profiles, ROUTES,
                                          payload={"chapter_no": 1})
            provider = OpenAICompatProvider({
                "adapter": "openai_compatible", "endpoint": endpoint,
                "model": resolved.model_id, "execution_location": "local",
                "tested_context_tokens": 4096, "declared_context_tokens": 8192,
            }, EgressGate(db))
            provider.generate(resolved.to_generate_request())
            captured = handler.requests[-1]["body"]
            packets.append({
                "stage": stage,
                "role": resolved.role,
                "profile_id": resolved.profile_id,
                "profile_fingerprint": resolved.profile_fingerprint,
                "budget": resolved.budget_record(),
                "request_model": captured.get("model"),
                "request_max_tokens": captured.get("max_tokens"),
                "response_format": (captured.get("response_format") or {}).get("type"),
                "thinking_field_sent": "thinking" in captured,
                "reserve_equals_actual": (resolved.budget_record()["output_reserve"]
                                          == captured.get("max_tokens")
                                          == resolved.max_output_tokens),
            })

        unqualified = {**profiles, "unproven-verifier": {
            **profiles["verifier-local"], "model": "unproven-model", "qualified": False}}
        unqualified["unproven-verifier"]["profile_fingerprint"] = profile_fingerprint(
            unqualified["unproven-verifier"])
        blocked = None
        try:
            resolve_role_stage("quality_review", unqualified,
                               {"writer": ["writer-local"], "verifier": ["unproven-verifier"]},
                               payload={})
        except AppError as exc:
            blocked = {"code": exc.code, "message": exc.user_message, "detail": exc.detail}
        controlled = resolve_role_stage(
            "quality_review", unqualified,
            {"writer": ["writer-local"], "verifier": ["unproven-verifier"]},
            payload={}, allow_unqualified=True)
        formal_blocked = None
        try:
            assert_formal_submit(controlled)
        except AppError as exc:
            formal_blocked = exc.code
        missing_role = None
        try:
            resolve_role_stage("draft", profiles, {"writer": [], "verifier": ["verifier-local"]},
                               payload={})
        except AppError as exc:
            missing_role = {"code": exc.code, "message": exc.user_message}

        defaults = role_routes_from_generation(ctx.config_generation)
        report = {
            "generated_by": "tools/v3_t14_report.py",
            "run_kind": "local_real",
            "capture": {"endpoint": "127.0.0.1 本机捕获服务", "cloud_calls": 0,
                        "note": "真实 HTTP 请求打到本机捕获服务，不连接外部模型"},
            "role_stages": {"writer": ["brief", "plan", "draft", "revise", "trial", "effect_fragment"],
                            "verifier": ["plot_verify", "impact_verify", "quality_review",
                                         "memory_verify", "check"],
                            "style_analyzer": ["extract", "style_profile", "corpus_analyze"]},
            "config": {
                "generation_keys": ["roles", "profiles"],
                "roles": "角色→profile_id 列表；缺角色直接 MODEL_ROLE_UNAVAILABLE，不回退",
                "profile_fields": ["adapter", "model", "endpoint", "execution_location",
                                   "declared_context_tokens", "tested_context_tokens",
                                   "max_output_tokens", "temperature", "supports_thinking",
                                   "thinking_protocol", "qualified", "qualified_roles"],
                "declared_vs_tested": "declared_context_tokens 只作声明，预算使用 tested_context_tokens",
                "default_local": defaults,
            },
            "packets": packets,
            "checks": {
                "T14.C1": {"status": "pass" if all(p["reserve_equals_actual"] for p in packets) else "fail",
                           "evidence": "三阶段三模型真实发包；output_reserve == request.max_tokens == max_output_tokens"},
                "T14.C2": {"status": "pass" if not any(p["thinking_field_sent"] for p in packets) else "fail",
                           "evidence": "通用 OpenAI 兼容端请求体不含 thinking；仅声明 thinking_protocol=deepseek 时才发送（结构与用量拆分见 tests/test_v3_t14.py）"},
                "T14.C3": {"status": "pass" if blocked and blocked["code"] == "MODEL_QUALIFICATION_REQUIRED"
                           and controlled.formal_submit is False and formal_blocked else "fail",
                           "evidence": {"blocked": blocked, "controlled_formal_submit": controlled.formal_submit,
                                        "controlled_qualification": controlled.qualification,
                                        "formal_submit_error": formal_blocked}},
                "unavailable_role": {"status": "pass" if missing_role else "fail",
                                     "evidence": missing_role},
            },
            "limitations": [
                "本报告不评测真实模型质量，只验证路由/预算/能力协商参数与资格拦截；真实资格评测在 T15/T16 完成。",
                "thinking 用量拆分用 Provider 回报的 completion_tokens_details.reasoning_tokens 演示，未调用真实 DeepSeek 服务。",
            ],
        }
        OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({"written": str(OUT), "sha256":
                          hashlib.sha256(OUT.read_bytes()).hexdigest(),
                          "checks": {k: v["status"] for k, v in report["checks"].items()}},
                         ensure_ascii=False))
        return 0 if all(v["status"] == "pass" for v in report["checks"].values()) else 1
    finally:
        for server in servers:
            server.shutdown()
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    os.chdir(ROOT)
    raise SystemExit(main())
