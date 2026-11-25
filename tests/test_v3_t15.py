"""T15：DeepSeek 方言适配与协议测试（本机 HTTP 捕获，不调用真实云）。

T15.C1 端点规范化与认证覆盖生成/探测/嵌入；T15.C2 空白/截断/资源/过滤/中止/工具调用
各有准确协议结果，且 JSON 可解析不等于业务 Schema 通过；T15.C3 thinking 模式不发送
temperature、不宣称确定性，Key 不出现在日志。
"""
from __future__ import annotations

import json
import shutil
import tempfile
import threading
import unittest
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from app.api import Api
from app.config import AppContext, role_routes_from_generation
from app.errors import AppError
from app.providers.base import EgressGate, GenerateRequest
from app.providers.embedding import OpenAICompatEmbedding
from app.providers.openai_compat import (ALLOWED_BODY_KEYS, OpenAICompatProvider,
                                         normalize_base)
from app.util import json_dumps

KEY = "sk-test-secret-value"


def _stop_payload(content: str, reasoning: str = "") -> dict:
    message: dict = {"content": content}
    if reasoning:
        message["reasoning_content"] = reasoning
    return {"model": "captured-model",
            "choices": [{"message": message, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 8,
                      "completion_tokens_details": {"reasoning_tokens": 3}}}


class _Handler(BaseHTTPRequestHandler):
    records: list[dict] = []
    payload: dict = {}
    embedded: list[dict] = [{"embedding": [0.6, 0.8]}]
    models: list[dict] = [{"id": "captured-model"}]

    def _handle(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8") if length else ""
        try:
            body = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            body = {"_raw": raw}
        type(self).records.append({
            "method": self.command, "path": self.path,
            "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body,
        })
        if self.path.endswith("/models"):
            out = {"data": type(self).models}
        elif self.path.endswith("/embeddings"):
            out = {"model": "emb-model", "data": type(self).embedded}
        else:
            out = type(self).payload
        data = json.dumps(out).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = _handle  # noqa: N815
    do_POST = _handle  # noqa: N815

    def log_message(self, *args) -> None:
        return


class _LocalFixture(unittest.TestCase):
    """真实本机 HTTP 捕获；每个用例独立数据根与服务器。"""

    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="novel-agent-t15-")
        self.ctx = AppContext(self.root)
        self.db = self.ctx.db
        self.servers: list[ThreadingHTTPServer] = []

    def tearDown(self) -> None:
        for server in self.servers:
            server.shutdown()
        shutil.rmtree(self.root, ignore_errors=True)

    def server(self, payload: dict | None = None) -> str:
        handler = type("Handler", (_Handler,), {
            "records": [], "payload": payload if payload is not None else _stop_payload("{}")})
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.servers.append(server)
        return f"http://127.0.0.1:{server.server_address[1]}"

    def records(self) -> list[dict]:
        return self.servers[-1].RequestHandlerClass.records

    def last(self) -> dict:
        return self.records()[-1]

    def provider(self, endpoint: str, **config) -> OpenAICompatProvider:
        base = {"adapter": "openai_compatible", "endpoint": endpoint, "model": "captured-model",
                "execution_location": "local", "tested_context_tokens": 4096,
                "declared_context_tokens": 8192, "max_output_tokens": 2048}
        base.update(config)
        return OpenAICompatProvider(base, EgressGate(self.db))

    def request(self, **kwargs) -> GenerateRequest:
        defaults = {"stage": "plan", "messages": [{"role": "user", "content": "按结构输出"}],
                    "payload": {"chapter_no": 1}, "response_mode": "json"}
        defaults.update(kwargs)
        return GenerateRequest(**defaults)

    def assert_error(self, code: str, provider: OpenAICompatProvider, **kwargs) -> AppError:
        with self.assertRaises(AppError) as caught:
            provider.generate(self.request(**kwargs))
        self.assertEqual(caught.exception.code, code)
        return caught.exception


class EndpointAuthTest(_LocalFixture):
    def test_root_v1_and_v1_slash_hit_same_path(self) -> None:
        endpoint = self.server()
        provider = self.provider(endpoint, api_key=KEY)
        for variant in (endpoint, endpoint + "/v1", endpoint + "/v1/"):
            self.assertEqual(normalize_base(variant), endpoint)
            provider.generate(self.request())
            record = self.last()
            self.assertEqual(record["path"], "/v1/chat/completions", variant)
            self.assertEqual(record["headers"].get("authorization"), f"Bearer {KEY}", variant)
            self.assertLessEqual(set(record["body"]), set(ALLOWED_BODY_KEYS))
            self.assertNotIn(KEY, json_dumps(record["body"]))

    def test_probe_and_embedding_use_same_auth_and_path(self) -> None:
        endpoint = self.server()
        provider = self.provider(endpoint, api_key=KEY)
        caps = provider.probe()
        self.assertEqual(caps["health"], "ready")
        self.assertEqual(self.last()["path"], "/v1/models")
        self.assertEqual(self.last()["headers"].get("authorization"), f"Bearer {KEY}")

        for variant in (endpoint, endpoint + "/v1/"):
            emb = OpenAICompatEmbedding({"adapter": "openai_compatible", "endpoint": variant,
                                         "model": "emb-model", "execution_location": "local",
                                         "api_key": KEY}, EgressGate(self.db))
            result = emb.embed(["场景文字"], purpose="document")
            self.assertEqual(result.dimensions, 2)
            self.assertEqual(self.last()["path"], "/v1/embeddings")
            self.assertEqual(self.last()["headers"].get("authorization"), f"Bearer {KEY}")

    def test_no_key_means_no_authorization_header(self) -> None:
        endpoint = self.server()
        provider = self.provider(endpoint)
        provider.generate(self.request())
        self.assertNotIn("authorization", self.last()["headers"])


class FinishStatusTest(_LocalFixture):
    def test_whitespace_stop_is_not_success(self) -> None:
        endpoint = self.server(_stop_payload("   \n\t", reasoning="只在推理里"))
        provider = self.provider(endpoint)
        exc = self.assert_error("MODEL_EMPTY_CONTENT", provider)
        self.assertTrue(exc.detail["content_blank"])
        self.assertTrue(exc.detail["thinking_only"])

    def test_length_resource_filter_aborted_are_distinct(self) -> None:
        cases = {
            "length": ("MODEL_OUTPUT_TRUNCATED", "{\"claims\":["),
            "insufficient_system_resource": ("MODEL_RESOURCE_INTERRUPTED", None),
            "content_filter": ("MODEL_CONTENT_FILTERED", "被拦截"),
            "aborted": ("MODEL_CANCELLED", "中断"),
        }
        for finish, (code, content) in cases.items():
            endpoint = self.server({
                "choices": [{"finish_reason": finish, "message": {"content": content}}]})
            provider = self.provider(endpoint)
            exc = self.assert_error(code, provider)
            self.assertEqual(exc.detail["finish_reason"], finish)

    def test_unexpected_tool_calls_are_rejected_not_executed(self) -> None:
        payload = {
            "choices": [{
                "finish_reason": "tool_calls",
                "message": {"content": None,
                            "tool_calls": [{"id": "call-1", "type": "function",
                                            "function": {"name": "delete_book", "arguments": "{}"}}]},
            }],
        }
        endpoint = self.server(payload)
        provider = self.provider(endpoint)
        exc = self.assert_error("MODEL_TOOL_CALLS_UNEXPECTED", provider)
        self.assertEqual(exc.detail["tool_calls"], ["delete_book"])
        self.assertFalse(exc.detail["executed"])
        # 只有一次请求；没有任何后续工具执行请求
        self.assertEqual(len(self.records()), 1)

    def test_unknown_finish_reason_is_not_success(self) -> None:
        endpoint = self.server({"choices": [{"finish_reason": "surprise",
                                             "message": {"content": "{}"}}]})
        provider = self.provider(endpoint)
        exc = self.assert_error("MODEL_PROTOCOL_INVALID", provider)
        self.assertEqual(exc.detail["finish_reason"], "surprise")


class SchemaStatusTest(_LocalFixture):
    def test_parseable_json_is_not_a_business_pass(self) -> None:
        endpoint = self.server(_stop_payload("{\"claims\": []}", reasoning="内部推理内容"))
        provider = self.provider(endpoint)
        result = provider.generate(self.request())
        self.assertTrue(result.json_parsed)
        self.assertEqual(result.parsed, {"claims": []})
        self.assertEqual(result.business_schema, "not_provided")
        self.assertFalse(result.business_schema_passed)
        self.assertEqual(result.thinking_text, "")
        self.assertNotIn("内部推理内容", result.text)
        self.assertEqual(result.protocol_status["business_schema"], "not_provided")

    def test_business_schema_decides_not_parsing(self) -> None:
        schema = {"type": "object", "additionalProperties": False,
                  "required": ["claims"],
                  "properties": {"claims": {"type": "array", "items": {
                      "type": "object", "required": ["id"],
                      "properties": {"id": {"type": "string"}}}}}}
        endpoint = self.server(_stop_payload("{\"claims\": []}"))
        provider = self.provider(endpoint)
        result = provider.generate(self.request(json_schema=schema))
        self.assertTrue(result.json_parsed)
        self.assertEqual(result.business_schema, "valid")
        self.assertTrue(result.business_schema_passed)
        self.assertTrue(result.schema_valid)

        endpoint = self.server(_stop_payload("{\"claims\": [{\"id\": 1}]}"))
        provider = self.provider(endpoint)
        result = provider.generate(self.request(json_schema=schema))
        self.assertEqual(result.business_schema, "invalid")
        self.assertFalse(result.schema_valid)
        self.assertIn("业务结构不合法", result.error or "")

        endpoint = self.server(_stop_payload("{\"claims\": [], \"extra\": 1}"))
        provider = self.provider(endpoint)
        result = provider.generate(self.request(json_schema=schema))
        self.assertEqual(result.business_schema, "invalid")

    def test_invalid_json_has_no_business_pass(self) -> None:
        endpoint = self.server(_stop_payload("不是 JSON"))
        provider = self.provider(endpoint)
        result = provider.generate(self.request())
        self.assertFalse(result.json_parsed)
        self.assertIsNone(result.parsed)
        self.assertFalse(result.schema_valid)
        self.assertEqual(result.business_schema, "not_provided")


class ThinkingModeTest(_LocalFixture):
    def test_thinking_mode_omits_temperature_and_sends_effort(self) -> None:
        endpoint = self.server(_stop_payload("{\"ok\": true}", reasoning="推理过程"))
        provider = self.provider(endpoint, api_key=KEY, supports_thinking=True,
                                 thinking_protocol="deepseek", thinking="enabled",
                                 reasoning_effort="high")
        result = provider.generate(self.request(temperature=0.1))
        body = self.last()["body"]
        self.assertEqual(body["thinking"], {"type": "enabled"})
        self.assertEqual(body["reasoning_effort"], "high")
        self.assertNotIn("temperature", body)
        self.assertFalse(result.protocol_status["temperature_applied"])
        self.assertEqual(result.thinking_text, "")
        self.assertEqual(result.usage["thinking_tokens"], 3)
        self.assertEqual(result.usage["content_tokens"], 5)

    def test_disabled_thinking_keeps_temperature_and_no_effort(self) -> None:
        endpoint = self.server(_stop_payload("{\"ok\": true}"))
        provider = self.provider(endpoint, supports_thinking=True,
                                 thinking_protocol="deepseek", thinking="disabled",
                                 reasoning_effort="high")
        result = provider.generate(self.request(temperature=0.4))
        body = self.last()["body"]
        self.assertEqual(body["thinking"], {"type": "disabled"})
        self.assertNotIn("reasoning_effort", body)
        self.assertEqual(body["temperature"], 0.4)
        self.assertTrue(result.protocol_status["temperature_applied"])

    def test_generic_provider_never_receives_dialect_fields(self) -> None:
        endpoint = self.server(_stop_payload("{\"ok\": true}"))
        provider = self.provider(endpoint)
        provider.generate(self.request(temperature=0.3))
        body = self.last()["body"]
        self.assertNotIn("thinking", body)
        self.assertNotIn("reasoning_effort", body)
        self.assertEqual(body["temperature"], 0.3)

    def test_key_absent_from_logs_and_capabilities(self) -> None:
        endpoint = self.server(_stop_payload("{\"ok\": true}"))
        provider = self.provider(endpoint, api_key=KEY)
        provider.generate(self.request())
        provider.probe()
        audit = json_dumps([dict(row) for row in self.db.q("SELECT * FROM audit_events")])
        egress = json_dumps([dict(row) for row in self.db.q("SELECT * FROM egress_log")])
        caps = json_dumps(provider.capabilities())
        self.db.set_config("generation", {**self.db.get_config("generation", {}),
                                          "api_key": KEY})
        settings = json_dumps(Api(self.ctx)._settings_view())
        for blob in (audit, egress, caps, settings):
            self.assertNotIn(KEY, blob)
        self.assertEqual(Api(self.ctx)._settings_view()["config"]["generation"]["api_key"], "已设置")

    def test_invalid_dialect_config_is_rejected(self) -> None:
        with self.assertRaises(AppError) as caught:
            OpenAICompatProvider({"adapter": "openai_compatible", "supports_thinking": True,
                                  "thinking_protocol": "deepseek", "reasoning_effort": "huge",
                                  "execution_location": "local"}, EgressGate(self.db))
        self.assertEqual(caught.exception.code, "VALIDATION_ERROR")
        with self.assertRaises(AppError):
            OpenAICompatProvider({"adapter": "openai_compatible", "supports_thinking": True,
                                  "thinking_protocol": "deepseek", "thinking": "on",
                                  "execution_location": "local"}, EgressGate(self.db))


class SettingsRoleThinkingTest(_LocalFixture):
    def test_saving_settings_does_not_egress(self) -> None:
        endpoint = self.server()
        before = len(self.db.q("SELECT event_id FROM egress_log"))
        api = Api(self.ctx)
        reference = "credential:fixture-only-not-a-real-credential"
        with patch("app.providers.secrets.save_secret", return_value=reference) as store:
            status, payload = api.handle("PUT", "/api/settings", {}, {
                "generation": {
                    "adapter": "openai_compatible", "endpoint": endpoint, "model": "captured-model",
                    "execution_location": "local", "thinking_protocol": "deepseek",
                    "supports_thinking": True, "api_key": KEY,
                    "role_thinking": {"verifier": {"thinking": "enabled", "reasoning_effort": "high"},
                                      "writer": {"thinking": "disabled"}},
                }
            }, [])
        store.assert_called_once()
        self.assertEqual(store.call_args.args[0], KEY)
        self.assertTrue(store.call_args.args[1].startswith("NovelAgent/generation-"))
        self.assertEqual(status, 200)
        persisted = self.db.get_config("generation")
        self.assertEqual(persisted["secret_ref"], reference)
        self.assertNotIn("api_key", persisted)
        after = len(self.db.q("SELECT event_id FROM egress_log"))
        self.assertEqual(before, after)
        self.assertEqual(self.records(), [])
        gen = payload["config"]["config"]["generation"]
        self.assertEqual(gen["api_key"], "已设置")
        self.assertEqual(gen["role_thinking"]["verifier"],
                         {"thinking": "enabled", "reasoning_effort": "high"})
        built = role_routes_from_generation(self.ctx.config_generation)
        self.assertTrue(built["profiles"]["local:verifier"]["supports_thinking"])
        self.assertFalse(built["profiles"]["local:writer"]["supports_thinking"])

    def test_invalid_role_or_effort_is_rejected(self) -> None:
        api = Api(self.ctx)
        for generation in (
            {"thinking_protocol": "openai", "adapter": "mock"},
            {"adapter": "mock", "reasoning_effort": "ultra"},
            {"adapter": "mock", "role_thinking": {"narrator": {"thinking": "enabled"}}},
        ):
            status, payload = api.handle("PUT", "/api/settings", {}, {"generation": generation}, [])
            self.assertEqual(status, 400, generation)
            self.assertEqual(payload["error"]["code"], "VALIDATION_ERROR")


if __name__ == "__main__":
    unittest.main()
