"""Independent production-boundary tests, using only synthetic text/local HTTP.

These establish routing, field preservation and privacy/atomic quota behavior.
The receiver deliberately does not judge literary or semantic model quality.
"""
from __future__ import annotations

import copy
import json
import re
import shutil
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from app.config import AppContext
from app.errors import AppError
from app.prompts import build_messages
from app.providers.base import EgressGate, GenerateRequest
from app.providers.openai_compat import OpenAICompatProvider
from app.providers.request_resolver import resolve_stage_request
from app.story.memory import StoryMemory
from app.story.verification import verify_claims
from app.story.workflow import ChapterWorkflow
from app.style.service import StyleService
from app.util import json_dumps, new_id, now_iso


SYNTHETIC_SAMPLE = (
    "第1章 雨夜\n\n雨从傍晚下到深夜，楼道的灯忽明忽暗。陈默站在门口，先敲门，又退开半步。\n\n"
    "“你找谁？”门里有人问，声音压得很低。\n\n“老周让我来。”陈默把信封抬了抬，没有递过去。\n\n"
    "门开了一条缝。对方看了一眼信封，又把门关上。陈默没有走，靠在墙边数着雨声。\n\n"
    "第2章 码头\n\n码头的风比城里硬。陈默沿水线走到第三排仓库，看见门缝里有光。\n\n"
    "他没有推门，绕到侧面听了半分钟。里面有人搬箱子，脚步杂乱。\n"
)


class BoundaryIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="novel-v31-boundary-")
        self.ctx = AppContext(self.root)
        self.db = self.ctx.db
        self.records: list[dict] = []
        self._records_lock = threading.Lock()
        records, lock = self.records, self._records_lock

        class Receiver(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                request = json.loads(self.rfile.read(length).decode("utf-8"))
                with lock:
                    records.append({"path": self.path, "body": request})
                response = {
                    "model": request.get("model"),
                    "choices": [{"message": {"content": '{"ok":true}'}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 4},
                }
                raw = json.dumps(response).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.endpoint = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.db.close()
        shutil.rmtree(self.root, ignore_errors=True)

    def _grant(self, *, model="boundary-model", stages=None, max_calls=50, book="synthetic-book") -> str:
        grant_id = new_id("boundary-consent")
        scope = {"book_ids": [book], "max_calls": max_calls, "total_chars_cap": 1000000,
                 "per_request_chars_cap": 50000}
        self.db.execute(
            "INSERT INTO consents(consent_id,provider_id,model_id,endpoint,stages_json,data_categories_json,"
            "scope,expiry,allow_raw_excerpt,text_volume_preview,revoked_at,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (grant_id, "openai_compatible", model, self.endpoint, json_dumps(stages or ["check"]),
             json_dumps(["novel_body", "novel_memory", "user_directive", "style_rules"]),
             json_dumps(scope), (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
             0, "synthetic integration test", None, now_iso()),
        )
        return grant_id

    def _provider(self, *, location="local") -> OpenAICompatProvider:
        # No api_key/secret_ref and no cloud endpoint. These tests never inspect
        # the user's configured credentials.
        return OpenAICompatProvider({
            "adapter": "openai_compatible", "endpoint": self.endpoint,
            "model": "boundary-model", "execution_location": location,
            "tested_context_tokens": 16384, "max_output_tokens": 1024,
        }, EgressGate(self.db))

    def _ready_job(self):
        self.db.set_config("generation", {**self.ctx.config_generation, "adapter": "mock"})
        memory, style = StoryMemory(self.ctx), StyleService(self.ctx)
        book_id = memory.create_book("现代悬疑，主角陈默，第三人称限知。", "边界测试")["book"]["book_id"]
        style.import_source(book_id, "synthetic.txt", SYNTHETIC_SAMPLE.encode("utf-8"))
        candidate = style.rebuild_candidate(book_id)
        trial = style.trial_write(book_id)
        style.confirm(book_id, trial["profile_version"], trial["trial_id"], new_id("confirm"),
                      candidate["profile"]["content_hash"])
        workflow = ChapterWorkflow(self.ctx)
        with patch.object(workflow, "_start", return_value=None):
            job_id = workflow.submit(book_id, new_id("req"), "先到码头核对登记，不揭真相。")["job"]["job_id"]
        return workflow, self.db.q1("SELECT * FROM jobs WHERE job_id=?", (job_id,))

    def test_actual_workflow_calls_writer_and_verifier_profiles(self):
        workflow, job = self._ready_job()
        common = {"adapter": "openai_compatible", "endpoint": self.endpoint,
                  "execution_location": "local", "tested_context_tokens": 8192,
                  "declared_context_tokens": 8192, "max_output_tokens": 1024}
        self.db.set_config("generation", {
            **self.ctx.config_generation, "model": "global-must-not-be-used",
            "profiles": {"w": {**common, "model": "writer-wire", "max_output_tokens": 1000},
                         "v": {**common, "model": "verifier-wire", "max_output_tokens": 800}},
            "roles": {"writer": ["w"], "verifier": ["v"], "style_analyzer": ["w"]},
        })
        workflow._call("plan", {"brief": {}, "memory": {}}, job)
        workflow._call("quality_review", {"body": "测试正文。", "memory": {}}, job)
        self.assertEqual([r["body"]["model"] for r in self.records], ["writer-wire", "verifier-wire"])
        self.assertEqual([r["body"]["max_tokens"] for r in self.records], [1000, 800])
        audits = [json.loads(r["payload_json"]) for r in self.db.q(
            "SELECT payload_json FROM audit_events WHERE event_type='stage_budget' ORDER BY rowid")]
        self.assertEqual([(r["role"], r["profile_id"]) for r in audits], [("writer", "w"), ("verifier", "v")])
        for audit, sent in zip(audits, self.records):
            self.assertEqual(audit["output_reserve"], sent["body"]["max_tokens"])
            self.assertEqual(audit["max_output_tokens"], sent["body"]["max_tokens"])

    def test_final_http_claims_preserve_all_field_controls(self):
        fixture = Path(__file__).resolve().parents[1] / "app/eval_data/claim-roundtrip.json"
        controls = json.loads(fixture.read_text(encoding="utf-8"))["tests"]
        provider = self._provider()

        def call(stage, payload):
            resolved = resolve_stage_request(stage, payload, provider.config)
            return provider.generate(GenerateRequest(
                stage=stage, messages=resolved.messages, payload=payload,
                max_output_tokens=resolved.max_output_tokens,
            )).parsed

        decoded = []
        for control in controls:
            verify_claims(call, control["body"], [control["claim"]])
            self.assertTrue(self.records, "The verification callback did not reach the local HTTP receiver")
            message = self.records[-1]["body"]["messages"][1]["content"]
            matches = re.findall(r"<CLAIMS>\s*(.*?)\s*</CLAIMS>", message, flags=re.S)
            self.assertEqual(len(matches), 1)
            claims = json.loads(matches[0])
            self.assertEqual(claims, [control["claim"]])
            decoded.append(claims[0])
        self.assertEqual(len(self.records), len(controls))
        first, second = copy.deepcopy(decoded[0]), copy.deepcopy(decoded[1])
        self.assertEqual(first["effective_time"]["scope"], "chapter_end")
        self.assertEqual(second["effective_time"]["scope"], "scene_event")
        for claim in (first, second):
            for key in ("claim_id", "operation_id", "effective_time"):
                claim.pop(key)
        self.assertEqual(first, second, "time controls should not differ in their other semantic fields")
        self.assertIs(decoded[2]["typed_value"]["value"], False)
        self.assertIs(type(decoded[3]["typed_value"]["value"]), int)
        self.assertEqual(decoded[3]["typed_value"]["value"], 0)

    def test_cloud_gate_accepts_exact_renderer_output_with_nested_key_order(self):
        self.db.set_config("privacy", {"mode": "consented_cloud"})
        self._grant(stages=["memory_verify"])
        provider = self._provider(location="remote")
        control = json.loads((Path(__file__).resolve().parents[1] / "app/eval_data/claim-roundtrip.json")
                             .read_text(encoding="utf-8"))["tests"][0]
        payload = {"body": control["body"], "claims": [control["claim"]], "entities": []}
        messages = build_messages("memory_verify", payload)
        result = provider.generate(GenerateRequest(
            stage="memory_verify", payload=payload, messages=messages,
            data_categories=["novel_body", "novel_memory"], book_id="synthetic-book",
            request_id="renderer-order-test", max_output_tokens=1024))
        self.assertTrue(result.schema_valid)
        self.assertEqual(len(self.records), 1)
        self.assertEqual(self.records[0]["body"]["messages"], messages)
        self.assertEqual(self.db.q1("SELECT decision FROM egress_log ORDER BY rowid DESC LIMIT 1")["decision"], "allow")

    def test_unmapped_message_is_still_denied_and_never_reaches_receiver(self):
        self.db.set_config("privacy", {"mode": "consented_cloud"})
        self._grant()
        payload = {"body": "合成正文。"}
        messages = build_messages("check", payload)
        messages.append({"role": "system", "content": "unmapped private material"})
        with self.assertRaises(AppError) as caught:
            self._provider(location="remote").generate(GenerateRequest(
                stage="check", payload=payload, messages=messages,
                book_id="synthetic-book", data_categories=["novel_body"]))
        self.assertEqual(caught.exception.code, "CONSENT_REQUIRED")
        self.assertEqual(self.records, [])

    def _gate_call(self):
        payload = {"body": "合成正文。"}
        EgressGate(self.db).check(
            provider_id="openai_compatible", model_id="boundary-model", endpoint=self.endpoint,
            execution_location="remote", stage="check", data_categories=["novel_body"],
            allow_raw_excerpt=False, payload_text=json_dumps(payload), payload=payload,
            messages=build_messages("check", payload), scope={"book_id": "synthetic-book"},
            content_text="synthetic transport bytes")

    def test_quota_is_atomic_under_concurrent_attempts(self):
        self.db.set_config("privacy", {"mode": "consented_cloud"})
        grant_id = self._grant(max_calls=1)
        barrier = threading.Barrier(4)

        def attempt():
            try:
                barrier.wait(timeout=5)
                self._gate_call()
                return "allow"
            except AppError as exc:
                return exc.code
            finally:
                self.db.close()

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: attempt(), range(4)))
        self.assertEqual(results.count("allow"), 1)
        self.assertEqual(results.count("CONSENT_REQUIRED"), 3)
        usage = self.db.q1("SELECT call_count,chars_total FROM egress_usage_v31 WHERE consent_id=?", (grant_id,))
        self.assertEqual(usage["call_count"], 1)
        self.assertEqual(usage["chars_total"], len("synthetic transport bytes"))

    def test_revoking_grant_blocks_next_call_without_consuming_more_quota(self):
        self.db.set_config("privacy", {"mode": "consented_cloud"})
        grant_id = self._grant(max_calls=3)
        self._gate_call()
        self.db.execute("UPDATE consents SET revoked_at=? WHERE consent_id=?", (now_iso(), grant_id))
        with self.assertRaises(AppError) as caught:
            self._gate_call()
        self.assertEqual(caught.exception.code, "CONSENT_REQUIRED")
        self.assertEqual(self.db.q1("SELECT call_count FROM egress_usage_v31 WHERE consent_id=?", (grant_id,))["call_count"], 1)

    def test_revocation_between_match_and_quota_transaction_is_rechecked(self):
        self.db.set_config("privacy", {"mode": "consented_cloud"})
        grant_id = self._grant(max_calls=3)
        original_transaction = self.db.transaction

        @contextmanager
        def revoke_before_transaction():
            # Deterministically model the user revoking the grant after the
            # preliminary matching query but before an authorization is issued.
            self.db.execute("UPDATE consents SET revoked_at=? WHERE consent_id=?", (now_iso(), grant_id))
            with original_transaction() as conn:
                yield conn

        with patch.object(self.db, "transaction", revoke_before_transaction):
            with self.assertRaises(AppError) as caught:
                self._gate_call()
        self.assertEqual(caught.exception.code, "CONSENT_REQUIRED")
        usage = self.db.q1("SELECT call_count FROM egress_usage_v31 WHERE consent_id=?", (grant_id,))
        self.assertTrue(usage is None or usage["call_count"] == 0)


if __name__ == "__main__":
    unittest.main()
