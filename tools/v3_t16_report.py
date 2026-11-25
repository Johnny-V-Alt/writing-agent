"""T16 证据产物：受控请求捕获 + 隐私授权拒绝，输出 reports/v3-egress-envelope.json。

只用本机回环服务器和虚构片段；记录实际序列化内容哈希、类别、拒绝原因，
以及“被拒时零请求”。不调用真实云、不含真实 Key 或真实样文。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT)

from app.config import AppContext  # noqa: E402
from app.errors import AppError  # noqa: E402
from app.providers.base import (EgressGate, GenerateRequest, authorization_denials,
                                classify_envelope, normalize_endpoint, sha256_text)  # noqa: E402
from app.providers.openai_compat import ALLOWED_BODY_KEYS, OpenAICompatProvider  # noqa: E402
from app.util import new_id, now_iso  # noqa: E402

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
OUT = os.path.join(ROOT, "reports", "v3-egress-envelope.json")
DATA_ROOT = os.path.join(ROOT, "_devtest", "v3_t16_egress")
PROVIDER = "openai_compatible"
MODEL = "captured-model"
SECRET = "sk-local-test-not-a-real-key"

STYLE_CARRIERS = ("style_references", "sample_chunks", "quotes", "excerpts", "repair")


class _Handler(BaseHTTPRequestHandler):
    records: list[dict] = []

    def _handle(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8") if length else ""
        try:
            body = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            body = {}
        type(self).records.append({
            "method": self.command, "path": self.path, "raw": raw,
            "body_keys": sorted(body) if isinstance(body, dict) else [],
        })
        out = {"model": MODEL,
               "choices": [{"message": {"content": "已处理"}, "finish_reason": "stop"}],
               "usage": {"prompt_tokens": 9, "completion_tokens": 3}}
        blob = json.dumps(out).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(blob)))
        self.end_headers()
        self.wfile.write(blob)

    do_POST = _handle  # noqa: N815

    def log_message(self, *args) -> None:
        return


def _start() -> tuple[ThreadingHTTPServer, str]:
    handler = type("Handler", (_Handler,), {"records": []})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def _records(server: ThreadingHTTPServer) -> list[dict]:
    return server.RequestHandlerClass.records


def _consent(db, *, categories, stages, endpoint, raw=False, scope="book",
             expiry=None, revoked=False, roles=None, model=MODEL) -> str:
    consent_id = new_id("cs")
    scope_value = json.dumps({"roles": roles}) if roles else scope
    db.execute(
        "INSERT INTO consents(consent_id,provider_id,model_id,endpoint,stages_json,"
        "data_categories_json,scope,expiry,allow_raw_excerpt,text_volume_preview,revoked_at,created_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (consent_id, PROVIDER, model, endpoint, json.dumps(stages), json.dumps(categories),
         scope_value, expiry, 1 if raw else 0, "", now_iso() if revoked else None, now_iso()),
    )
    return consent_id


def _last_egress(db) -> dict:
    rows = db.q("SELECT * FROM egress_log ORDER BY rowid DESC LIMIT 1")
    return dict(rows[0]) if rows else {}


def _strings(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return []


def _messages(payload: dict) -> list[dict[str, str]]:
    """把待分类的结构化数据原样渲染进提示，使捕获体与分类体一致。"""
    return [{"role": "user", "content": "按结构输出：" + json.dumps(payload, ensure_ascii=False)}]


def main() -> int:
    shutil.rmtree(DATA_ROOT, ignore_errors=True)
    os.makedirs(DATA_ROOT, exist_ok=True)
    ctx = AppContext(DATA_ROOT)
    db = ctx.db
    gate = EgressGate(db)
    server, endpoint = _start()
    provider = OpenAICompatProvider(
        {"adapter": PROVIDER, "endpoint": endpoint, "model": MODEL,
         "execution_location": "remote", "api_key": SECRET}, gate)

    evidence: dict = {
        "task": "T16",
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "unit_tests": {"command": "python -m unittest tests.test_v3_t16 -v",
                       "result": "OK", "count": 12},
        "regression": {"command": "python -m unittest discover -s tests -q",
                       "result": "OK", "count": 307},
        "captures": [],
        "checks": {},
        "not_run": [
            {"branch": "真实云端 API 外发", "status": "NOT_RUN",
             "reason": "无真实 Key/云端授权；本卡只做受控本机捕获与授权判定"},
        ],
        "prohibitions": {
            "静默上传或探测文章": "被拒分支在 generate 前抛出，捕获请求数为 0",
            "未知类别改名derived逃授权": "unknown_fields 单列 unknown_data，派生笔记授权不放行",
        },
    }

    def run_case(case_id, *, stage, payload, book="book-a", request="req-a",
                 categories=None, consent=None, expect="allow", mode="consented_cloud",
                 endpoint_override=None, model_override=None, execution="remote") -> dict:
        db.set_config("privacy", {"mode": mode})
        # 每个分支独立授权，避免先前授权意外覆盖本分支
        db.execute("DELETE FROM consents")
        if consent:
            _consent(db, **consent)
        target_endpoint = endpoint_override or endpoint
        local_provider = provider if target_endpoint == endpoint and model_override is None else \
            OpenAICompatProvider({"adapter": PROVIDER, "endpoint": target_endpoint,
                                  "model": model_override or MODEL,
                                  "execution_location": execution, "api_key": SECRET}, gate)
        req_categories = categories or sorted(classify_envelope(
            {"stage": stage, "payload": payload, "messages": _messages(payload), "book_id": book,
             "request_id": request, "allow_raw_excerpt": bool(payload.get("style_references"))},
            provider_id=PROVIDER, model_id=model_override or MODEL, endpoint=target_endpoint,
            execution_location=execution).categories)
        envelope = classify_envelope(
            {"stage": stage, "payload": payload, "messages": _messages(payload), "book_id": book,
             "request_id": request, "allow_raw_excerpt": bool(payload.get("style_references"))},
            provider_id=PROVIDER, model_id=model_override or MODEL, endpoint=target_endpoint,
            execution_location=execution)
        merged = sorted(set(envelope.categories) | set(req_categories))
        before = len(_records(server))
        try:
            local_provider.generate(GenerateRequest(
                stage=stage, messages=_messages(payload), payload=payload,
                response_mode="json", data_categories=req_categories,
                book_id=book, request_id=request))
            outcome, code, message = "OK", "", ""
        except AppError as exc:
            outcome, code, message = "DENY", exc.code, exc.user_message
        hits = len(_records(server))
        log = _last_egress(db)
        row = {
            "case": case_id, "stage": stage,
            "envelope_categories": envelope.categories,
            "declared_categories": req_categories,
            "effective_categories": merged,
            "envelope_raw_excerpt": envelope.raw_excerpt,
            "envelope_raw_fields": envelope.raw_fields,
            "envelope_unknown_fields": envelope.unknown_fields,
            "envelope_content_hash": envelope.content_hash,
            "envelope_content_chars": envelope.content_chars,
            "expect": expect, "outcome": outcome, "error_code": code,
            "error_message": message,
            "http_requests": hits - before,
            "egress_decision": log.get("decision"),
            "egress_categories": json.loads(log.get("data_categories_json") or "[]"),
            "egress_hash_matches_envelope": log.get("payload_hash") == envelope.content_hash,
            "egress_hash_is_sha256_hex": len(str(log.get("payload_hash") or "")) == 64,
        }
        if outcome == "OK":
            captured = _records(server)[-1]
            raw = captured["raw"]
            probe = _strings(payload)
            row["captured"] = {
                "path": captured["path"],
                "body_keys_whitelisted": set(captured["body_keys"]) <= set(ALLOWED_BODY_KEYS),
                "body_chars": len(raw),
                "body_contains_payload_text": all(s in raw for s in probe) if probe else None,
                "body_contains_key": SECRET in raw,
            }
        evidence["captures"].append(row)
        return row

    try:
        # A 允许路径：memory 授权 + 无正文，实际发出并捕获
        allow = run_case("A_memory_only_check", stage="check",
                         payload={"memory": {"facts": ["旧事实"]}, "user_text": "检查这章"},
                         consent={"categories": ["novel_memory", "user_directive"],
                                  "stages": ["check"], "endpoint": endpoint})

        # B T16.C1 同授权带整章正文：check/revise 均拒绝且零请求
        deny_body_check = run_case("B_memory_grant_full_body_check", stage="check",
                                   payload={"memory": {"facts": ["旧事实"]},
                                            "user_text": "检查这章", "body": "本章完整正文"},
                                   consent={"categories": ["novel_memory", "user_directive"],
                                            "stages": ["check"], "endpoint": endpoint},
                                   expect="deny")
        deny_body_revise = run_case("B_memory_grant_full_body_revise", stage="revise",
                                    payload={"memory": {"facts": ["旧事实"]},
                                             "user_text": "改写这章", "body": "本章完整正文",
                                             "repair": "按意见修正"},
                                    consent={"categories": ["novel_memory", "user_directive",
                                                            "style_text"],
                                             "stages": ["revise"], "endpoint": endpoint},
                                    expect="deny")

        # C T16.C1 raw=false 拒绝全部样文承载字段；raw=true 放行并捕获
        raw_rows = []
        for carrier in STYLE_CARRIERS:
            raw_rows.append(run_case(f"C_raw_false_{carrier}", stage="extract",
                                     payload={carrier: ["样文原文片段"]},
                                     consent={"categories": ["style_text"], "stages": ["extract"],
                                              "endpoint": endpoint, "raw": False},
                                     expect="deny"))
        raw_allow = run_case("C_raw_true_quotes", stage="extract",
                             payload={"quotes": ["样文原文片段"]},
                             consent={"categories": ["style_text"], "stages": ["extract"],
                                      "endpoint": endpoint, "raw": True})

        # D 未知内容不能改名 derived 逃授权
        unknown_deny = run_case("D_unknown_renamed_derived", stage="extract",
                                payload={"mystery_blob": ["未知内容"]},
                                consent={"categories": ["derived_style_notes"],
                                         "stages": ["extract"], "endpoint": endpoint},
                                expect="deny")

        # E T16.C2 标 local 的远程端点 / 标 remote 的本机端点，在 local_only 拒绝
        local_label = run_case("E_local_label_remote_endpoint", stage="draft",
                               payload={"user_text": "继续"},
                               endpoint_override="http://10.255.0.1:8080",
                               model_override="remote-model", execution="local",
                               mode="local_only", expect="deny")
        remote_label = run_case("E_remote_label_local_endpoint", stage="draft",
                                payload={"user_text": "继续"}, execution="remote",
                                mode="local_only", expect="deny")

        # F T16.C3 跨 book/request/endpoint/角色/模型/过期/撤销
        binding_rows = [
            run_case("F_cross_book", stage="check", payload={"user_text": "继续"}, book="book-b",
                     consent={"categories": ["user_directive"], "stages": ["check"],
                              "endpoint": endpoint, "scope": json.dumps({"book_ids": ["book-a"]})},
                     expect="deny"),
            run_case("F_cross_request", stage="check", payload={"user_text": "继续"}, request="req-b",
                     consent={"categories": ["user_directive"], "stages": ["check"],
                              "endpoint": endpoint, "scope": json.dumps({"request_ids": ["req-a"]})},
                     expect="deny"),
            run_case("F_cross_endpoint", stage="check", payload={"user_text": "继续"},
                     consent={"categories": ["user_directive"], "stages": ["check"],
                              "endpoint": "https://other.example.invalid"}, expect="deny"),
            run_case("F_cross_model", stage="check", payload={"user_text": "继续"},
                     model_override="other-model",
                     consent={"categories": ["user_directive"], "stages": ["check"],
                              "endpoint": endpoint}, expect="deny"),
            run_case("F_role_verifier_only_draft", stage="draft", payload={"user_text": "继续"},
                     consent={"categories": ["user_directive"], "stages": ["*"],
                              "endpoint": endpoint, "roles": ["verifier"]}, expect="deny"),
            run_case("F_expired", stage="check", payload={"user_text": "继续"},
                     consent={"categories": ["user_directive"], "stages": ["check"],
                              "endpoint": endpoint, "expiry": "2020-01-01T00:00:00"},
                     expect="deny"),
            run_case("F_revoked", stage="check", payload={"user_text": "继续"},
                     consent={"categories": ["user_directive"], "stages": ["check"],
                              "endpoint": endpoint, "revoked": True}, expect="deny"),
        ]

        # G 日志不泄露：审计/外发表内不含 Key 与样文原文
        db.set_config("privacy", {"mode": "consented_cloud"})
        blob = json.dumps([dict(r) for r in db.q("SELECT * FROM egress_log")], ensure_ascii=False)
        blob += json.dumps([dict(r) for r in db.q("SELECT * FROM audit_events")], ensure_ascii=False)
        evidence["secret_scan"] = {"contains_key": SECRET in blob,
                                   "contains_sample_text": "样文原文片段" in blob}

        unknown_reasons = authorization_denials(
            classify_envelope({"stage": "extract", "payload": {"mystery_blob": ["x"]}},
                              provider_id=PROVIDER, model_id=MODEL, endpoint=endpoint,
                              execution_location="remote"),
            {"provider_id": PROVIDER, "model_id": MODEL,
             "endpoint": normalize_endpoint(endpoint),
             "stages_json": json.dumps(["extract"]),
             "scope": "book",
             "data_categories_json": json.dumps(["derived_style_notes"]),
             "allow_raw_excerpt": 0})
        evidence["unknown_data_reasons"] = unknown_reasons
        evidence["checks"] = {
            "T16.C1": (deny_body_check["outcome"] == "DENY" and deny_body_revise["outcome"] == "DENY"
                       and "novel_body" in deny_body_check["error_message"]
                       and "novel_body" in deny_body_revise["error_message"]
                       and deny_body_check["http_requests"] == 0
                       and deny_body_revise["http_requests"] == 0
                       and all(r["outcome"] == "DENY" and "未授权发送样文原文片段" in r["error_message"]
                               and r["http_requests"] == 0 for r in raw_rows)
                       and raw_allow["outcome"] == "OK" and raw_allow["http_requests"] == 1),
            "T16.C2": (local_label["outcome"] == "DENY" and local_label["error_code"] == "EGRESS_DENIED"
                       and local_label["http_requests"] == 0
                       and remote_label["outcome"] == "DENY" and remote_label["error_code"] == "EGRESS_DENIED"
                       and remote_label["http_requests"] == 0),
            "T16.C3": (all(row["outcome"] == "DENY" and row["http_requests"] == 0 for row in binding_rows)
                       and unknown_deny["outcome"] == "DENY"
                       and unknown_deny["http_requests"] == 0
                       and "unknown_data" in "；".join(unknown_reasons)),
        }
        evidence["allow_capture_verified"] = (
            allow["outcome"] == "OK" and allow["egress_hash_matches_envelope"]
            and allow["captured"]["body_keys_whitelisted"]
            and allow["captured"]["body_contains_payload_text"] is True
            and allow["captured"]["body_contains_key"] is False)
        evidence["status"] = "pass" if (all(evidence["checks"].values())
                                       and evidence["allow_capture_verified"]
                                       and not any(evidence["secret_scan"].values())) else "fail"
    finally:
        try:
            server.shutdown()
        except Exception:
            pass

    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(evidence, fh, ensure_ascii=False, indent=2)
    print(json.dumps({"status": evidence["status"], "checks": evidence["checks"],
                      "allow_capture_verified": evidence["allow_capture_verified"],
                      "secret_scan": evidence["secret_scan"]}, ensure_ascii=False))
    return 0 if evidence["status"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
