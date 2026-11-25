"""Resuming an acceptance run must not replenish its consent budget."""
from __future__ import annotations

import copy
import json
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from app.acceptance import AcceptanceService, _RUNNING
from app.config import AppContext
from app.errors import AppError
from app.prompts import build_messages
from app.providers.base import EgressGate
from app.util import json_dumps


class _DormantThread:
    starts = 0

    def __init__(self, **kwargs):
        self.target = kwargs.get("target")

    def start(self):
        type(self).starts += 1  # Deliberately never invoke the API worker.

    def is_alive(self):
        return False


class ExistingScopeResumeTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="novel-v31-resume-")
        self.ctx = AppContext(self.root)
        self.db = self.ctx.db
        self.service = AcceptanceService(self.ctx)
        self.db.set_config("v31_code_ready", True)
        self.db.set_config("privacy", {"mode": "consented_cloud"})
        self.db.set_config("generation", {
            "adapter": "openai_compatible", "endpoint": "https://example.invalid",
            "execution_location": "remote", "model": "resume-model"})
        self.preview = {"preview_hash": "unchanged-preview", "book_id": "book-a",
                        "sources": [{"source_revision_id": "source-a"}]}
        self.body = {"author_samples": True, "two_chapters": True,
                     "preview_hash": self.preview["preview_hash"], "reuse_existing_scopes": True}
        author = self.service._grant("author_samples", True, ["book-a"], ["source-a"],
            ["corpus_analyze", "style_profile", "rule_review", "trial", "style_review", "quality_review"],
            60, 500000)
        chapters = self.service._grant("two_chapters", True, ["book-a"], ["source-a"],
            ["brief", "plan", "draft", "revise", "check", "extract", "memory_verify", "plot_verify",
             "impact_verify", "quality_review", "readability_review", "style_review"], 100, 1500000)
        self.grants = [author, chapters]
        for grant, calls, chars in ((author, 3, 12345), (chapters, 7, 43210)):
            self.db.execute("INSERT INTO egress_usage_v31 VALUES(?,?,?,?)", (grant, calls, chars, "unchanged"))
        self.db.set_config("acceptance_v31_state", {"scopes": self.grants, "calls": 124, "status": "blocked"})
        _DormantThread.starts = 0

    def tearDown(self):
        _RUNNING.pop(self.ctx.data_root, None)
        shutil.rmtree(self.root, ignore_errors=True)

    def start(self, body=None):
        with patch("app.acceptance.resolve_secret", return_value="synthetic-no-key-read"), \
             patch("app.acceptance.threading.Thread", _DormantThread), \
             patch.object(self.service, "preview", return_value=self.preview), \
             patch.object(self.service, "status", side_effect=lambda: self.db.get_config("acceptance_v31_state", {})):
            return self.service.start(self.body if body is None else body)

    def snapshot(self):
        return {"consents": [dict(r) for r in self.db.q("SELECT * FROM consents ORDER BY consent_id")],
                "usage": [dict(r) for r in self.db.q("SELECT * FROM egress_usage_v31 ORDER BY consent_id")]}

    def denied(self):
        before = self.snapshot()
        with self.assertRaises(AppError) as caught:
            self.start()
        self.assertEqual(caught.exception.code, "CONSENT_REQUIRED")
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(_DormantThread.starts, 0)

    def test_resume_keeps_grant_ids_usage_expiry_and_resets_display_calls(self):
        before = self.snapshot()
        result = self.start()
        self.assertEqual(result["scopes"], self.grants)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(result["calls"], 0)
        self.assertEqual(_DormantThread.starts, 1)

    def test_resume_keeps_exhausted_budgets_instead_of_replenishing(self):
        for grant, limit in zip(self.grants, (60, 100)):
            self.db.execute("UPDATE egress_usage_v31 SET call_count=? WHERE consent_id=?", (limit, grant))
        before = self.snapshot()
        self.start()
        self.assertEqual(self.snapshot(), before)
        payload = {"body": "synthetic acceptance material"}
        with self.assertRaises(AppError) as caught:
            EgressGate(self.db).check(provider_id="openai_compatible", model_id="resume-model",
                endpoint="https://example.invalid", execution_location="remote", stage="trial",
                data_categories=[], allow_raw_excerpt=False, payload_text=json_dumps(payload),
                scope={"book_id": "book-a"}, payload=payload, messages=build_messages("trial", payload))
        self.assertEqual(caught.exception.code, "CONSENT_REQUIRED")
        self.assertIn("调用次数或文本量已用尽", str(caught.exception))
        self.assertEqual(self.snapshot(), before)

    def test_missing_previous_scope_rejects_without_minting_replacement(self):
        self.db.set_config("acceptance_v31_state", {"scopes": self.grants[:1]})
        self.denied()

    def test_source_or_book_scope_change_rejects(self):
        for field in ("book_id", "sources"):
            with self.subTest(field=field):
                original = copy.deepcopy(self.preview)
                self.preview[field] = "book-b" if field == "book_id" else [{"source_revision_id": "source-b"}]
                self.denied()
                self.preview = original

    def test_model_or_endpoint_change_rejects(self):
        original = self.db.get_config("generation")
        for field, value in (("model", "other-model"), ("endpoint", "https://other.invalid")):
            with self.subTest(field=field):
                self.db.set_config("generation", {**original, field: value})
                self.denied()
        self.db.set_config("generation", original)

    def test_stage_or_category_scope_change_rejects(self):
        grant = self.grants[0]
        row = dict(self.db.q1("SELECT * FROM consents WHERE consent_id=?", (grant,)))
        for column, value in (("stages_json", ["trial"]), ("data_categories_json", ["style_rules"])):
            with self.subTest(column=column):
                self.db.execute(f"UPDATE consents SET {column}=? WHERE consent_id=?", (json_dumps(value), grant))
                self.denied()
                self.db.execute(f"UPDATE consents SET {column}=? WHERE consent_id=?", (row[column], grant))

    def test_stage_routing_model_change_rejects(self):
        original = self.db.get_config("generation")
        changed = {**original, "profiles": {"other-writer": {**original, "model": "different-writer"},
                                            "existing-verifier": original, "existing-style": original},
                   "roles": {"writer": ["other-writer"], "verifier": ["existing-verifier"],
                             "style_analyzer": ["existing-style"]}}
        self.db.set_config("generation", changed)
        self.denied()

    def test_raw_excerpt_permission_change_rejects(self):
        self.db.execute("UPDATE consents SET allow_raw_excerpt=0 WHERE consent_id=?", (self.grants[0],))
        self.denied()

    def test_revoked_grant_rejects(self):
        self.db.execute("UPDATE consents SET revoked_at=? WHERE consent_id=?", ("revoked", self.grants[0]))
        self.denied()

    def test_expired_grant_rejects(self):
        expiry = (datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat()
        self.db.execute("UPDATE consents SET expiry=? WHERE consent_id=?", (expiry, self.grants[0]))
        self.denied()

    def test_stale_preview_rejects_resume_as_consent_required(self):
        self.preview["preview_hash"] = "changed-preview"
        self.denied()

    def test_new_explicit_authorization_still_replaces_grants_and_keeps_old_usage(self):
        previous = self.snapshot()
        body = {k:v for k,v in self.body.items() if k != "reuse_existing_scopes"}
        result = self.start(body)
        self.assertTrue(set(result["scopes"]).isdisjoint(self.grants))
        self.assertEqual(self.snapshot()["usage"], previous["usage"])
        for grant in self.grants:
            self.assertTrue(self.db.q1("SELECT revoked_at FROM consents WHERE consent_id=?", (grant,))["revoked_at"])
        self.assertEqual(_DormantThread.starts, 1)


if __name__ == "__main__":
    unittest.main()
