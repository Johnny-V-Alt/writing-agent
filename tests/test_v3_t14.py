"""T14：角色路由、预算同一对象、thinking 扩展协商与资格拦截。"""
from __future__ import annotations

import json
import shutil
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from app.config import AppContext, role_routes_from_generation
from app.errors import AppError
from app.providers.base import EgressGate
from app.providers.openai_compat import OpenAICompatProvider
from app.providers.request_resolver import (
    assert_formal_submit,
    profile_fingerprint,
    resolve_role_stage,
)
from app.util import estimate_tokens, json_dumps

PROFILE_WRITER = {
    "adapter": "openai_compatible", "model": "w-model", "endpoint": "http://127.0.0.1:9",
    "execution_location": "local", "declared_context_tokens": 8192,
    "tested_context_tokens": 4096, "max_output_tokens": 900,
    "temperature": {"draft": 0.7}, "supports_thinking": False,
    "qualified": True, "qualified_roles": ["writer"],
}
PROFILE_VERIFIER = {
    "adapter": "openai_compatible", "model": "v-model", "endpoint": "http://127.0.0.1:9",
    "execution_location": "local", "declared_context_tokens": 8192,
    "tested_context_tokens": 4096, "max_output_tokens": 600,
    "temperature": {"check": 0.1}, "supports_thinking": False,
    "qualified": True, "qualified_roles": ["verifier"],
}
PROFILE_UNQUALIFIED = {**PROFILE_VERIFIER, "model": "unproven-model", "qualified": False}


class _ChatHandler(BaseHTTPRequestHandler):
    requests: list[dict] = []
    response_model = "captured-model"

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8") if length else "{}"
        type(self).requests.append({"path": self.path, "body": json.loads(raw)})
        payload = {
            "model": type(self).response_model,
            "choices": [{"message": {"content": "{\"ok\": true}"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 8,
                      "completion_tokens_details": {"reasoning_tokens": 3}},
        }
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args) -> None:
        return


class _RoleFixture:
    """各测试类共用的本地捕获环境；不继承 TestCase，避免测试被重复执行。"""

    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="novel-agent-t14-")
        self.ctx = AppContext(self.root)
        self.db = self.ctx.db
        self.servers: list[ThreadingHTTPServer] = []
        self.profiles = {"p-writer": PROFILE_WRITER, "p-verifier": PROFILE_VERIFIER}
        self.routes = {"writer": ["p-writer"], "verifier": ["p-verifier"]}

    def tearDown(self) -> None:
        for server in self.servers:
            server.shutdown()
        shutil.rmtree(self.root, ignore_errors=True)

    def _server(self) -> str:
        handler = type("Handler", (_ChatHandler,), {"requests": [], "response_model": "captured-model"})
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.servers.append(server)
        return f"http://127.0.0.1:{server.server_address[1]}"

    def _captured(self) -> dict:
        handler = getattr(self.servers[-1], "RequestHandlerClass")
        return handler.requests[-1]["body"]

    def _provider(self, endpoint: str, model: str) -> OpenAICompatProvider:
        return OpenAICompatProvider({
            "adapter": "openai_compatible", "endpoint": endpoint, "model": model,
            "execution_location": "local", "tested_context_tokens": 4096,
            "declared_context_tokens": 8192, "max_output_tokens": 2048,
        }, EgressGate(self.db))


class RoleRoutingTest(_RoleFixture, unittest.TestCase):
    def test_roles_route_to_different_models_with_same_output_budget(self) -> None:
        writer = resolve_role_stage("draft", self.profiles, self.routes,
                                    payload={"chapter_no": 1})
        verifier = resolve_role_stage("quality_review", self.profiles, self.routes,
                                      payload={"chapter_no": 1})
        self.assertEqual(writer.role, "writer")
        self.assertEqual(writer.model_id, "w-model")
        self.assertEqual(verifier.role, "verifier")
        self.assertEqual(verifier.model_id, "v-model")
        for resolved, limit in ((writer, 900), (verifier, 600)):
            record = resolved.budget_record()
            self.assertEqual(record["output_reserve"], limit)
            self.assertEqual(record["max_output_tokens"], limit)
            self.assertEqual(resolved.actual_output_limit, limit)
            self.assertEqual(resolved.to_generate_request().max_output_tokens, limit)
            self.assertEqual(resolved.tested_context_tokens, 4096)
            self.assertEqual(record["declared_context_tokens"], 8192)
            self.assertEqual(record["method"], "estimated")

        endpoint = self._server()
        for resolved in (writer, verifier):
            provider = self._provider(endpoint, resolved.model_id)
            provider.generate(resolved.to_generate_request())
            captured = self._captured()
            self.assertEqual(captured["model"], resolved.model_id)
            self.assertEqual(captured["max_tokens"], resolved.max_output_tokens)

    def test_template_and_schema_count_as_input(self) -> None:
        payload = {"chapter_no": 2, "plan": {"scenes": [{"goal": "码头对峙"}]},
                   "json_schema": {"type": "object", "properties": {"body": {"type": "string"}}}}
        resolved = resolve_role_stage("draft", self.profiles, self.routes, payload=payload)
        payload_tokens = estimate_tokens(json_dumps(payload))
        self.assertGreater(resolved.input_tokens, payload_tokens)
        self.assertEqual(resolved.json_schema, payload["json_schema"])
        endpoint = self._server()
        provider = self._provider(endpoint, resolved.model_id)
        provider.generate(resolved.to_generate_request())
        captured = self._captured()
        self.assertEqual(captured["response_format"]["type"], "json_schema")
        self.assertEqual(captured["response_format"]["json_schema"]["schema"],
                         payload["json_schema"])

    def test_profile_fingerprint_is_stable_per_profile(self) -> None:
        first = resolve_role_stage("plan", self.profiles, self.routes, payload={})
        second = resolve_role_stage("plan", self.profiles, self.routes, payload={},
                                    temperature=0.9)
        self.assertEqual(first.profile_fingerprint, second.profile_fingerprint)
        self.assertEqual(first.profile_fingerprint, profile_fingerprint(PROFILE_WRITER))
        self.assertNotEqual(first.profile_fingerprint,
                            profile_fingerprint(PROFILE_VERIFIER))
        self.assertTrue(first.profile_fingerprint.startswith("profile:sha256:"))

    def test_default_local_routes_for_three_roles(self) -> None:
        built = role_routes_from_generation(self.ctx.config_generation)
        self.assertEqual(sorted(built["routes"]), ["style_analyzer", "verifier", "writer"])
        for role, ids in built["routes"].items():
            self.assertEqual(ids, [f"local:{role}"])
            self.assertEqual(built["profiles"][ids[0]]["execution_location"], "local")
            self.assertIn("profile_fingerprint", built["profiles"][ids[0]])
        again = role_routes_from_generation(self.ctx.config_generation)
        self.assertEqual(again["profiles"]["local:writer"]["profile_fingerprint"],
                         built["profiles"]["local:writer"]["profile_fingerprint"])

    def test_missing_role_raises_instead_of_falling_back(self) -> None:
        routes = {"writer": [], "verifier": ["p-verifier"]}
        with self.assertRaises(AppError) as ctx:
            resolve_role_stage("draft", self.profiles, routes, payload={})
        self.assertEqual(ctx.exception.code, "MODEL_ROLE_UNAVAILABLE")
        routes = {"writer": ["missing-profile"], "verifier": ["p-verifier"]}
        with self.assertRaises(AppError) as ctx:
            resolve_role_stage("draft", self.profiles, routes, payload={})
        self.assertEqual(ctx.exception.code, "MODEL_ROLE_UNAVAILABLE")
        self.assertIn("不会回退", ctx.exception.user_message)


class ThinkingExtensionTest(_RoleFixture, unittest.TestCase):
    def test_generic_provider_never_receives_thinking_field(self) -> None:
        resolved = resolve_role_stage("draft", self.profiles, self.routes,
                                      payload={"chapter_no": 1})
        endpoint = self._server()
        provider = self._provider(endpoint, resolved.model_id)
        result = provider.generate(resolved.to_generate_request())
        captured = self._captured()
        self.assertNotIn("thinking", captured)
        self.assertEqual(result.usage["thinking_tokens"], 3)
        self.assertEqual(result.usage["content_tokens"], 5)
        self.assertEqual(result.usage["usage_source"], "provider_reported")
        self.assertEqual(result.usage["declared_context_tokens"], 8192)
        self.assertEqual(result.usage["tested_context_tokens"], 4096)

    def test_deepseek_extension_sends_thinking_field(self) -> None:
        endpoint = self._server()
        provider = OpenAICompatProvider({
            "adapter": "openai_compatible", "endpoint": endpoint, "model": "deepseek-model",
            "execution_location": "local", "supports_thinking": True,
            "thinking_protocol": "deepseek", "tested_context_tokens": 4096,
        }, EgressGate(self.db))
        resolved = resolve_role_stage("draft", self.profiles, self.routes, payload={})
        provider.generate(resolved.to_generate_request())
        captured = self._captured()
        self.assertEqual(captured["thinking"], {"type": "enabled"})
        self.assertEqual(provider.capabilities()["thinking_output_behavior"],
                         "separate reasoning_tokens")


class QualificationTest(_RoleFixture, unittest.TestCase):
    def test_unqualified_verifier_cannot_formally_submit(self) -> None:
        profiles = {**self.profiles, "p-unproven": PROFILE_UNQUALIFIED}
        routes = {"writer": ["p-writer"], "verifier": ["p-unproven"]}
        with self.assertRaises(AppError) as ctx:
            resolve_role_stage("quality_review", profiles, routes, payload={})
        self.assertEqual(ctx.exception.code, "MODEL_QUALIFICATION_REQUIRED")
        self.assertIn("profile_fingerprint", ctx.exception.detail)
        # 受控测试可显式运行，但请求被标记为非正式
        controlled = resolve_role_stage("quality_review", profiles, routes, payload={},
                                        allow_unqualified=True)
        self.assertFalse(controlled.formal_submit)
        self.assertEqual(controlled.qualification, "unqualified_controlled")
        with self.assertRaises(AppError) as ctx:
            assert_formal_submit(controlled)
        self.assertEqual(ctx.exception.code, "MODEL_QUALIFICATION_REQUIRED")
        self.assertFalse(controlled.budget_record()["formal_submit"])

    def test_writer_profile_cannot_cover_verifier_role(self) -> None:
        routes = {"writer": ["p-writer"], "verifier": ["p-writer"]}
        with self.assertRaises(AppError) as ctx:
            resolve_role_stage("quality_review", self.profiles, routes, payload={})
        self.assertEqual(ctx.exception.code, "MODEL_QUALIFICATION_REQUIRED")
        self.assertIn("verifier", ctx.exception.user_message)


if __name__ == "__main__":
    unittest.main()
