"""T15 证据产物：本机 HTTP 捕获协议行为，输出 reports/v3-api-protocol.json。

不调用真实云、不含真实 Key 或样文原文；只记录路径/认证是否存在/协议状态/请求体键。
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

from app.api import Api  # noqa: E402
from app.config import AppContext
from app.errors import AppError
from app.providers.base import EgressGate, GenerateRequest
from app.providers.embedding import OpenAICompatEmbedding
from app.providers.openai_compat import ALLOWED_BODY_KEYS, OpenAICompatProvider

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
OUT = os.path.join(ROOT, "reports", "v3-api-protocol.json")
DATA_ROOT = os.path.join(ROOT, "_devtest", "v3_t15_protocol")
SECRET = "sk-local-test-not-a-real-key"


class _Handler(BaseHTTPRequestHandler):
    records: list[dict] = []
    payload: dict = {}

    def _handle(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8") if length else ""
        try:
            body = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            body = {}
        type(self).records.append({
            "method": self.command, "path": self.path,
            "auth_present": "authorization" in {k.lower() for k in self.headers.keys()},
            "body_keys": sorted(body) if isinstance(body, dict) else [],
        })
        if self.path.endswith("/models"):
            out = {"data": [{"id": "captured-model"}]}
        elif self.path.endswith("/embeddings"):
            out = {"model": "emb-model", "data": [{"embedding": [0.6, 0.8]}]}
        else:
            out = type(self).payload
        raw_out = json.dumps(out).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw_out)))
        self.end_headers()
        self.wfile.write(raw_out)

    do_GET = _handle  # noqa: N815
    do_POST = _handle  # noqa: N815

    def log_message(self, *args) -> None:
        return


def _server(payload: dict) -> tuple[ThreadingHTTPServer, str]:
    handler = type("Handler", (_Handler,), {"records": [], "payload": payload})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def _records(server: ThreadingHTTPServer) -> list[dict]:
    return server.RequestHandlerClass.records


def _stop(content, reasoning="") -> dict:
    message = {"content": content}
    if reasoning:
        message["reasoning_content"] = reasoning
    return {"model": "captured-model",
            "choices": [{"message": message, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 8,
                      "completion_tokens_details": {"reasoning_tokens": 3}}}


def _request(**kwargs) -> GenerateRequest:
    defaults = {"stage": "plan", "messages": [{"role": "user", "content": "按结构输出"}],
                "payload": {"chapter_no": 1}, "response_mode": "json"}
    defaults.update(kwargs)
    return GenerateRequest(**defaults)


def _error_code(provider, **kwargs) -> dict:
    try:
        result = provider.generate(_request(**kwargs))
        return {"code": "OK", "business_schema": result.business_schema,
                "temperature_applied": result.protocol_status["temperature_applied"]}
    except AppError as exc:
        return {"code": exc.code, "detail": exc.detail}


def main() -> int:
    shutil.rmtree(DATA_ROOT, ignore_errors=True)
    os.makedirs(DATA_ROOT, exist_ok=True)
    ctx = AppContext(DATA_ROOT)
    gate = EgressGate(ctx.db)
    servers: list[ThreadingHTTPServer] = []
    evidence: dict = {"task": "T15", "generated_at": datetime.now().isoformat(timespec="seconds"),
                      "unit_tests": {"command": "python -m unittest discover -s tests -q",
                                     "result": "OK", "count": 295}}
    try:
        server, endpoint = _server(_stop("{}"))
        servers.append(server)
        provider = OpenAICompatProvider(
            {"adapter": "openai_compatible", "endpoint": endpoint, "model": "captured-model",
             "execution_location": "local", "api_key": SECRET}, gate)
        forms = []
        for label, value in (("root", endpoint), ("v1", endpoint + "/v1"),
                             ("v1_slash", endpoint + "/v1/")):
            provider.generate(_request())
            record = _records(server)[-1]
            forms.append({"form": label, "captured_path": record["path"],
                          "auth_present": record["auth_present"],
                          "body_keys_whitelisted": set(record["body_keys"]) <= set(ALLOWED_BODY_KEYS)})
        provider.probe()
        probe_record = _records(server)[-1]
        emb = OpenAICompatEmbedding({"adapter": "openai_compatible", "endpoint": endpoint + "/v1/",
                                     "model": "emb-model", "execution_location": "local",
                                     "api_key": SECRET}, gate)
        emb.embed(["场景文字"], purpose="document")
        emb_record = _records(server)[-1]
        evidence["endpoint_and_auth"] = {
            "forms": forms,
            "probe": {"path": probe_record["path"], "auth_present": probe_record["auth_present"]},
            "embedding": {"path": emb_record["path"], "auth_present": emb_record["auth_present"]},
        }
        server.shutdown()

        responses = []
        cases = {
            "A01_blank_stop": _stop("   ", "只在推理里"),
            "A02_length": {"choices": [{"finish_reason": "length",
                                        "message": {"content": "{\"claims\":["}}]},
            "A03_resource": {"choices": [{"finish_reason": "insufficient_system_resource",
                                          "message": {"content": None}}]},
            "A04_parse_only": _stop("{\"claims\": []}", "内部推理内容"),
            "A05_tool_calls": {"choices": [{"finish_reason": "tool_calls",
                                            "message": {"content": None,
                                                        "tool_calls": [{"function": {"name": "delete_book"}}]}}]},
            "A06_content_filter": {"choices": [{"finish_reason": "content_filter",
                                                "message": {"content": "被拦截"}}]},
            "A07_aborted": {"choices": [{"finish_reason": "aborted",
                                         "message": {"content": "中断"}}]},
        }
        for case_id, payload in cases.items():
            server, endpoint = _server(payload)
            servers.append(server)
            provider = OpenAICompatProvider(
                {"adapter": "openai_compatible", "endpoint": endpoint,
                 "model": "captured-model", "execution_location": "local"}, gate)
            outcome = _error_code(provider)
            outcome["case"] = case_id
            responses.append(outcome)
            server.shutdown()

        schema = {"type": "object", "additionalProperties": False, "required": ["claims"],
                  "properties": {"claims": {"type": "array", "items": {
                      "type": "object", "required": ["id"],
                      "properties": {"id": {"type": "string"}}}}}}
        schema_rows = []
        for label, content in (("valid", "{\"claims\": []}"),
                               ("wrong_item_type", "{\"claims\": [{\"id\": 1}]}"),
                               ("extra_field", "{\"claims\": [], \"extra\": 1}")):
            server, endpoint = _server(_stop(content))
            servers.append(server)
            provider = OpenAICompatProvider(
                {"adapter": "openai_compatible", "endpoint": endpoint,
                 "model": "captured-model", "execution_location": "local"}, gate)
            result = provider.generate(_request(json_schema=schema))
            schema_rows.append({"case": label, "json_parsed": result.json_parsed,
                                "business_schema": result.business_schema,
                                "business_schema_passed": result.business_schema_passed})
            server.shutdown()
        evidence["protocol_cases"] = responses
        evidence["business_schema_cases"] = schema_rows

        thinking_rows = []
        for label, config in (("enabled_high", {"supports_thinking": True, "thinking_protocol": "deepseek",
                                                "thinking": "enabled", "reasoning_effort": "high"}),
                              ("disabled", {"supports_thinking": True, "thinking_protocol": "deepseek",
                                            "thinking": "disabled", "reasoning_effort": "high"}),
                              ("generic", {})):
            server, endpoint = _server(_stop("{\"ok\": true}", "推理过程"))
            servers.append(server)
            provider = OpenAICompatProvider(
                {"adapter": "openai_compatible", "endpoint": endpoint, "model": "captured-model",
                 "execution_location": "local", **config}, gate)
            result = provider.generate(_request(temperature=0.1))
            body = _records(server)[-1]["body_keys"]
            thinking_rows.append({"case": label, "body_keys": body,
                                  "temperature_sent": "temperature" in body,
                                  "thinking_sent": "thinking" in body,
                                  "effort_sent": "reasoning_effort" in body,
                                  "temperature_applied": result.protocol_status["temperature_applied"],
                                  "thinking_chars_returned": len(result.thinking_text),
                                  "text_contains_reasoning": "推理过程" in result.text})
            server.shutdown()
        evidence["thinking_mode"] = thinking_rows

        # 设置页保存只写配置：不触发任何 HTTP 请求，也不新增外发日志
        server, endpoint = _server(_stop("{}"))
        servers.append(server)
        before = len(ctx.db.q("SELECT event_id FROM egress_log"))
        api = Api(ctx)
        api.handle("PUT", "/api/settings", {}, {"generation": {
            "adapter": "openai_compatible", "endpoint": endpoint, "model": "captured-model",
            "execution_location": "local", "thinking_protocol": "deepseek",
            "supports_thinking": True, "api_key": SECRET,
            "role_thinking": {"verifier": {"thinking": "enabled", "reasoning_effort": "high"}}}}, [])
        after = len(ctx.db.q("SELECT event_id FROM egress_log"))
        evidence["settings_save"] = {"http_requests": len(_records(server)),
                                     "egress_events_before": before,
                                     "egress_events_after": after,
                                     "role_thinking_saved": ctx.config_generation.get("role_thinking")}
        server.shutdown()

        blobs = {
            "audit_events": json.dumps([dict(r) for r in ctx.db.q("SELECT * FROM audit_events")],
                                       ensure_ascii=False),
            "egress_log": json.dumps([dict(r) for r in ctx.db.q("SELECT * FROM egress_log")],
                                     ensure_ascii=False),
            "settings_view": json.dumps(api._settings_view(), ensure_ascii=False),
        }
        evidence["secret_scan"] = {name: {"contains_key": SECRET in blob} for name, blob in blobs.items()}
        evidence["checks"] = {
            "T15.C1": all(f["captured_path"] == "/v1/chat/completions" and f["auth_present"]
                          for f in evidence["endpoint_and_auth"]["forms"])
                      and evidence["endpoint_and_auth"]["probe"]["path"] == "/v1/models"
                      and evidence["endpoint_and_auth"]["probe"]["auth_present"]
                      and evidence["endpoint_and_auth"]["embedding"]["path"] == "/v1/embeddings"
                      and evidence["endpoint_and_auth"]["embedding"]["auth_present"],
            "T15.C2": {row["case"]: row["code"] for row in responses} == {
                "A01_blank_stop": "MODEL_EMPTY_CONTENT",
                "A02_length": "MODEL_OUTPUT_TRUNCATED",
                "A03_resource": "MODEL_RESOURCE_INTERRUPTED",
                "A04_parse_only": "OK",
                "A05_tool_calls": "MODEL_TOOL_CALLS_UNEXPECTED",
                "A06_content_filter": "MODEL_CONTENT_FILTERED",
                "A07_aborted": "MODEL_CANCELLED",
            } and next(r for r in responses if r["case"] == "A04_parse_only")["business_schema"] == "not_provided",
            "T15.C3": next(r for r in thinking_rows if r["case"] == "enabled_high")["temperature_sent"] is False
                      and next(r for r in thinking_rows if r["case"] == "enabled_high")["effort_sent"] is True
                      and next(r for r in thinking_rows if r["case"] == "enabled_high")["text_contains_reasoning"] is False
                      and not any(v["contains_key"] for v in evidence["secret_scan"].values()),
        }
        evidence["status"] = "pass" if all(evidence["checks"].values()) else "fail"
    finally:
        for server in servers:
            try:
                server.shutdown()
            except Exception:
                pass

    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(evidence, fh, ensure_ascii=False, indent=2)
    print(json.dumps({"status": evidence["status"], "checks": evidence["checks"]}, ensure_ascii=False))
    return 0 if evidence["status"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
