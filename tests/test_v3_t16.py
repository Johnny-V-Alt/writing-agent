"""T16：按实际序列化数据分类外发清单，并逐项核对授权。

T16.C1 memory 授权不能覆盖整章正文；raw=false 拒绝所有样文承载字段。
T16.C2 配置标 local 但端点是远程，在 local_only 下拒绝。
T16.C3 跨 book/request/endpoint/角色与过期授权均不匹配。
"""
from __future__ import annotations

import json
import shutil
import tempfile
import unittest

from app.api import Api
from app.config import AppContext
from app.errors import AppError
from app.providers.base import (EgressGate, authorize, classify_envelope,
                                authorization_denials)
from app.util import new_id, now_iso

STAGE = "check"
PROVIDER = "openai_compatible"
MODEL = "remote-model"
ENDPOINT = "https://api.example.invalid/v1/"


class _ConsentFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="novel-agent-t16-")
        self.ctx = AppContext(self.root)
        self.db = self.ctx.db
        self.gate = EgressGate(self.db)

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def consent(self, *, categories: list[str], stages: list[str] | None = None,
                endpoint: str = ENDPOINT, model: str = MODEL, raw: bool = False,
                scope: str = "book", expiry: str | None = None,
                revoked: bool = False, roles: list[str] | None = None,
                stage: str | None = None) -> dict:
        scope_value = json.dumps({"roles": roles}) if roles else scope
        consent_id = new_id("cs")
        self.db.execute(
            "INSERT INTO consents(consent_id,provider_id,model_id,endpoint,stages_json,"
            "data_categories_json,scope,expiry,allow_raw_excerpt,text_volume_preview,revoked_at,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (consent_id, PROVIDER, model, endpoint,
             json.dumps(stages or [stage or STAGE]) if (stages or stage) else json.dumps([STAGE]),
             json.dumps(categories), scope_value, expiry, 1 if raw else 0, "", now_iso() if revoked else None,
             now_iso()),
        )
        return dict(self.db.q1("SELECT * FROM consents WHERE consent_id=?", (consent_id,)))

    def envelope(self, payload: dict, *, stage: str = STAGE, book: str = "book-a",
                 request: str = "req-a", endpoint: str = ENDPOINT, raw: bool = False,
                 model: str = MODEL) -> object:
        return classify_envelope(
            {"stage": stage, "payload": payload, "messages": [], "book_id": book,
             "request_id": request, "allow_raw_excerpt": raw},
            provider_id=PROVIDER, model_id=model, endpoint=endpoint,
            execution_location="remote")

    def cloud_mode(self) -> None:
        self.db.set_config("privacy", {"mode": "consented_cloud"})


class EnvelopeClassifyTest(_ConsentFixture):
    def test_body_and_memory_are_independent_categories(self) -> None:
        envelope = self.envelope({"memory": {"facts": ["有人来过"]}, "body": "整章正文",
                                  "user_text": "继续"})
        self.assertEqual(envelope.categories,
                         ["user_directive", "novel_memory", "novel_body"])
        self.assertEqual(envelope.role, "verifier")
        self.assertFalse(envelope.raw_excerpt)

    def test_style_carriers_are_all_raw_text(self) -> None:
        carriers = ("style_references", "sample_chunks", "quotes", "excerpts", "repair")
        for carrier in carriers:
            envelope = self.envelope({carrier: ["原文片段"]})
            self.assertIn("style_text", envelope.categories, carrier)
            self.assertTrue(envelope.raw_excerpt, carrier)
            self.assertEqual(envelope.raw_fields, [carrier])

    def test_unknown_content_cannot_be_renamed_derived(self) -> None:
        envelope = self.envelope({"mystery_blob": ["未知内容"]})
        self.assertIn("unknown_data", envelope.categories)
        self.assertEqual(envelope.unknown_fields, ["mystery_blob"])
        self.assertNotIn("derived_style_notes", envelope.categories)
        grant = self.consent(categories=["derived_style_notes", "unknown_data"])
        self.assertEqual(authorize(envelope, grant), "allow")
        # 未知类别不会因为存在“派生笔记”授权而放行
        grant = self.consent(categories=["derived_style_notes"])
        self.assertEqual(authorize(envelope, grant), "deny")


class MemoryBodyTest(_ConsentFixture):
    def test_memory_grant_does_not_cover_full_chapter(self) -> None:
        self.cloud_mode()
        grant = self.consent(categories=["novel_memory", "user_directive", "style_rules"])
        for stage in ("check", "revise"):
            envelope = self.envelope({"memory": {"facts": ["旧事实"]},
                                      "user_text": "检查这章", "body": "本章完整正文"},
                                     stage=stage)
            self.assertEqual(authorize(envelope, grant), "deny")
            self.assertIn("novel_body", "；".join(authorization_denials(envelope, grant)))
            with self.assertRaises(AppError) as caught:
                self.gate.check(
                    provider_id=PROVIDER, model_id=MODEL, endpoint=ENDPOINT,
                    execution_location="remote", stage=stage,
                    data_categories=["novel_memory"], allow_raw_excerpt=False,
                    payload_text="{}", payload=envelope_payload(stage),
                    scope={"book_id": "book-a", "request_id": "req-a"})
            self.assertEqual(caught.exception.code, "CONSENT_REQUIRED")
            self.assertIn("novel_body", caught.exception.user_message)

    def test_body_only_grant_allows_only_body(self) -> None:
        self.cloud_mode()
        grant = self.consent(categories=["novel_body"])
        body = self.envelope({"body": "本章完整正文"})
        self.assertEqual(authorize(body, grant), "allow")
        with_memory = self.envelope({"body": "本章完整正文", "memory": {"facts": []}})
        self.assertEqual(authorize(with_memory, grant), "deny")


class RawExcerptTest(_ConsentFixture):
    def test_raw_false_rejects_all_style_fields(self) -> None:
        self.cloud_mode()
        grant = self.consent(categories=["style_text"], raw=False)
        for carrier in ("style_references", "sample_chunks", "quotes", "excerpts", "repair"):
            envelope = self.envelope({carrier: ["样文原文"]})
            self.assertEqual(authorize(envelope, grant), "deny", carrier)
            self.assertIn("未授权发送样文原文片段",
                          "；".join(authorization_denials(envelope, grant)))
        allowed = self.consent(categories=["style_text"], raw=True)
        self.assertEqual(authorize(self.envelope({"quotes": ["样文原文"]}), allowed), "allow")


class LocalOnlyEndpointTest(_ConsentFixture):
    def test_local_label_with_remote_endpoint_is_denied(self) -> None:
        with self.assertRaises(AppError) as caught:
            self.gate.check(
                provider_id=PROVIDER, model_id=MODEL, endpoint="http://10.255.0.1:8080",
                execution_location="local", stage="draft", data_categories=["user_directive"],
                allow_raw_excerpt=False, payload_text="{}")
        self.assertEqual(caught.exception.code, "EGRESS_DENIED")
        self.assertIn("回环", caught.exception.user_message)
        with self.assertRaises(AppError) as caught:
            self.gate.check(
                provider_id=PROVIDER, model_id=MODEL, endpoint="http://127.0.0.1:8080",
                execution_location="remote", stage="draft", data_categories=["user_directive"],
                allow_raw_excerpt=False, payload_text="{}")
        self.assertEqual(caught.exception.code, "EGRESS_DENIED")


class GrantBindingTest(_ConsentFixture):
    def test_cross_scope_endpoint_role_and_expiry_are_denied(self) -> None:
        self.cloud_mode()
        payload = {"user_text": "继续"}
        base = self.consent(categories=["user_directive"], scope=json.dumps({"book_ids": ["book-a"]}))
        self.assertEqual(authorize(self.envelope(payload), base), "allow")

        self.assertEqual(authorize(self.envelope(payload, book="book-b"), base), "deny")
        scoped = self.consent(categories=["user_directive"],
                              scope=json.dumps({"request_ids": ["req-a"]}))
        self.assertEqual(authorize(self.envelope(payload, request="req-b"), scoped), "deny")

        other_endpoint = self.consent(categories=["user_directive"],
                                      endpoint="https://other.example.invalid")
        self.assertEqual(authorize(self.envelope(payload), other_endpoint), "deny")

        verifier_only = self.consent(categories=["user_directive"], roles=["verifier"])
        self.assertEqual(authorize(self.envelope(payload), verifier_only), "allow")
        self.assertEqual(authorize(self.envelope(payload, stage="draft"), verifier_only), "deny")

        expired = self.consent(categories=["user_directive"], expiry="2020-01-01T00:00:00")
        self.assertEqual(authorize(self.envelope(payload), expired), "deny")
        self.assertIn("已过期", "；".join(authorization_denials(self.envelope(payload), expired)))

        revoked = self.consent(categories=["user_directive"], revoked=True)
        self.assertEqual(authorize(self.envelope(payload), revoked), "deny")

    def test_missing_category_is_denied_with_reason(self) -> None:
        self.cloud_mode()
        grant = self.consent(categories=["user_directive"], stage="draft")
        envelope = self.envelope({"user_text": "继续", "style_rules": ["短句"]}, stage="draft")
        self.assertEqual(authorize(envelope, grant), "deny")
        self.assertIn("style_rules", "；".join(authorization_denials(envelope, grant)))

    def test_cross_model_is_denied(self) -> None:
        self.cloud_mode()
        grant = self.consent(categories=["user_directive"])
        self.assertEqual(authorize(self.envelope({"user_text": "继续"}, model="other-model"),
                                   grant), "deny")


class ConsentApiTest(_ConsentFixture):
    def test_unknown_category_or_role_is_rejected(self) -> None:
        api = Api(self.ctx)
        for body in (
            {"provider_id": PROVIDER, "model_id": MODEL, "endpoint": ENDPOINT,
             "stages": ["draft"], "data_categories": ["unknown_data"]},
            {"provider_id": PROVIDER, "model_id": MODEL, "endpoint": ENDPOINT,
             "stages": ["draft"], "data_categories": ["user_directive"], "roles": ["narrator"]},
        ):
            status, payload = api.handle("POST", "/api/consents", {}, body, [])
            self.assertEqual(status, 400)
            self.assertEqual(payload["error"]["code"], "VALIDATION_ERROR")

    def test_role_bound_consent_roundtrip(self) -> None:
        api = Api(self.ctx)
        status, payload = api.handle("POST", "/api/consents", {}, {
            "provider_id": PROVIDER, "model_id": MODEL, "endpoint": ENDPOINT,
            "stages": ["draft"], "data_categories": ["user_directive"],
            "roles": ["writer"], "allow_raw_excerpt": False}, [])
        self.assertEqual(status, 201)
        row = dict(self.db.q1("SELECT * FROM consents WHERE consent_id=?",
                              (payload["consent"]["consent_id"],)))
        envelope = self.envelope({"user_text": "继续"}, stage="draft")
        self.assertEqual(authorize(envelope, row), "allow")


def envelope_payload(stage: str) -> dict:
    return {"memory": {"facts": ["旧事实"]}, "user_text": "检查这章", "body": "本章完整正文"}


if __name__ == "__main__":
    unittest.main()
