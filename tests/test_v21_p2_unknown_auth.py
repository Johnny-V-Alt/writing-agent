from __future__ import annotations

import json
import shutil
import tempfile
import unittest

from app.config import AppContext
from app.story.memory import StoryMemory
from app.story.workflow import ChapterWorkflow
from app.util import sha256_text


class UnknownResolutionContractTest(unittest.TestCase):
    """V2-FACT-08：unknown 必须逐 ID resolved，省略 ID 或被拒操作都不算解决。"""

    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="novel-agent-p2-unknown-")
        self.ctx = AppContext(self.root)
        self.db = self.ctx.db
        self.memory = StoryMemory(self.ctx)
        book = self.memory.create_book("现代悬疑长篇，主角陈默。", "未知重试")
        self.book_id = book["book"]["book_id"]
        self.db.execute(
            "INSERT INTO character_states(character_id,book_id,name,aliases_json,state_json,"
            "version,status,updated_at) VALUES(?,?,?,?,?,?,?,?)",
            ("ch-1", self.book_id, "陈默", "[]", "{}", 1, "active", "2026-01-01T12:00:00+08:00"))

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def _delta(self, body: str) -> dict:
        return {
            "book_id": self.book_id,
            "operations": [{
                "op": "update", "entity_type": "character_state", "target_id": "ch-1",
                "before_version": 1, "after": {"state": {"condition": "死亡"}},
                "epistemic": "objective",
                "effective_at": {"chapter_no": 1, "scene_order": 1, "sequence": 1},
                "evidence": [{"text": body, "start": 0, "end": len(body)}],
                "validation": "proposed",
            }],
        }

    @staticmethod
    def _verifier(status: str, quote: str):
        def verify(requests: list[dict]) -> dict:
            return {"claims": {r["claim_id"]: {
                "claim_id": r["claim_id"], "status": status,
                "evidence": [{"text": quote, "start": 0, "end": len(quote)}],
                "receipt_id": f"vr-{status}-{r['claim_id']}",
            } for r in requests}}
        return verify

    def test_omitting_unknown_id_keeps_blocking(self) -> None:
        body = "陈默已经死亡。"
        first = self.memory.validate_delta(body, self._delta(body),
                                           verifier=self._verifier("unknown", body))
        self.assertTrue(first["critical_unknowns"])
        entry = first["critical_unknowns"][0]
        self.assertIn("unknown_id", entry)
        retry = {"book_id": self.book_id, "operations": [
            {"op": "add", "entity_type": "recent_summary", "target_id": "sum-1",
             "after": {"summary": body}, "evidence": [{"text": body, "start": 0, "end": len(body)}]}]}
        merged = self.memory.validate_delta(body, retry,
                                            verifier=self._verifier("supported", body),
                                            required_unknowns=first["critical_unknowns"])
        self.assertTrue(merged["critical_unknowns"])
        self.assertIn("未返回该 unknown_id", merged["critical_unknowns"][-1]["reason"])

    def test_resolved_requires_verified_operation(self) -> None:
        body = "陈默已经死亡。"
        first = self.memory.validate_delta(body, self._delta(body),
                                           verifier=self._verifier("unknown", body))
        entry = first["critical_unknowns"][0]
        retry = self._delta(body)
        retry["critical_unknown_resolutions"] = [{
            "unknown_id": entry["unknown_id"], "status": "resolved",
            "evidence": [{"text": body, "start": 0, "end": len(body)}],
        }]
        rejected = self.memory.validate_delta(body, retry,
                                              verifier=self._verifier("contradicted", body),
                                              required_unknowns=first["critical_unknowns"])
        self.assertTrue(rejected["critical_unknowns"])
        self.assertIn("仍被拒绝或缺失", rejected["critical_unknowns"][-1]["reason"])

        accepted = self.memory.validate_delta(body, retry,
                                              verifier=self._verifier("supported", body),
                                              required_unknowns=first["critical_unknowns"])
        self.assertEqual(accepted["critical_unknowns"], [])
        self.assertEqual(accepted["operations"][0]["validation"], "verified")

    def test_resolution_without_locatable_evidence_blocks(self) -> None:
        body = "陈默已经死亡。"
        first = self.memory.validate_delta(body, self._delta(body),
                                           verifier=self._verifier("unknown", body))
        entry = first["critical_unknowns"][0]
        retry = self._delta(body)
        retry["critical_unknown_resolutions"] = [{
            "unknown_id": entry["unknown_id"], "status": "resolved",
            "evidence": [{"text": "正文里没有这句话", "start": 0, "end": 9}],
        }]
        out = self.memory.validate_delta(body, retry,
                                         verifier=self._verifier("supported", body),
                                         required_unknowns=first["critical_unknowns"])
        self.assertTrue(out["critical_unknowns"])
        self.assertIn("可定位", out["critical_unknowns"][-1]["reason"])


class AuthorizationGrantEvidenceTest(unittest.TestCase):
    """V2-AUTH-03：授权必须回链用户原话，不能伪造 0 起点 span。"""

    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="novel-agent-p2-auth-")
        self.ctx = AppContext(self.root)
        self.db = self.ctx.db
        self.memory = StoryMemory(self.ctx)
        book = self.memory.create_book("现代悬疑长篇，主角陈默。", "授权证据")
        self.book_id = book["book"]["book_id"]
        self.workflow = ChapterWorkflow(self.ctx)

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def _normalize(self, user_text: str, grants: list[dict]) -> list[dict]:
        return self.workflow._normalize_authorizations(
            grants, user_text, "req-1", sha256_text(user_text), self.book_id)

    def test_forged_grant_is_dropped_not_zero_span(self) -> None:
        user_text = "这一章让老周牺牲，救出人质。"
        grants = [
            {"event_type": "death", "target_ids": ["老周"], "user_evidence": {"text": "让老周牺牲"}},
            {"event_type": "death", "target_ids": ["陈默"], "user_evidence": {"text": "陈默可以牺牲"}},
        ]
        out = self._normalize(user_text, grants)
        self.assertEqual([g["target_ids"] for g in out], [["老周"]])
        span = out[0]["user_evidence"]
        self.assertEqual((span["start"], span["end"]), (user_text.find("让老周牺牲"),
                                                        user_text.find("让老周牺牲") + len("让老周牺牲")))
        audit = self.db.q1("SELECT payload_json FROM audit_events WHERE"
                           " event_type='authorization_grants_rejected' LIMIT 1")
        self.assertIsNotNone(audit)

    def test_negated_or_conditional_evidence_is_not_a_grant(self) -> None:
        user_text = "不要让老周死。如果陈默牺牲，故事就结束。"
        grants = [
            {"event_type": "death", "target_ids": ["老周"], "user_evidence": {"text": "不要让老周死"}},
            {"event_type": "death", "target_ids": ["陈默"], "user_evidence": {"text": "如果陈默牺牲"}},
        ]
        self.assertEqual(self._normalize(user_text, grants), [])

    def test_explicit_permission_is_kept(self) -> None:
        user_text = "可以让老周在这一章牺牲，但别让陈默死。"
        out = self._normalize(user_text, [
            {"event_type": "death", "target_ids": ["老周"], "user_evidence": {"text": "可以让老周在这一章牺牲"}}])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["target_ids"], ["老周"])


class ChapterRevisionConsistencyTest(unittest.TestCase):
    """V2-FACT-09：修订删除事实后旧证据失效，章节/记忆/outbox 保持同一正文。"""

    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="novel-agent-p2-revise-")
        self.ctx = AppContext(self.root)
        self.db = self.ctx.db
        self.memory = StoryMemory(self.ctx)
        book = self.memory.create_book("现代悬疑长篇，主角陈默。", "修订一致性")
        self.book_id = book["book"]["book_id"]
        self.db.execute(
            "INSERT INTO character_states(character_id,book_id,name,aliases_json,state_json,"
            "version,status,updated_at) VALUES(?,?,?,?,?,?,?,?)",
            ("ch-1", self.book_id, "陈默", "[]", '{"possesses": "钥匙"}', 1, "active",
             "2026-01-01T12:00:00+08:00"))

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def test_removing_handoff_invalidates_old_evidence_and_keeps_outbox_in_sync(self) -> None:
        first = "陈默把钥匙交给老周，老周收进抽屉。"
        evidence = {"text": "陈默把钥匙交给老周", "start": 0, "end": len("陈默把钥匙交给老周"),
                    "artifact_type": "chapter", "artifact_id": "draft-old",
                    "artifact_hash": sha256_text(first), "offset_unit": "unicode_codepoint"}
        version = int(self.memory.get_book(self.book_id)["memory_version"])
        payload = self.memory.commit_chapter(
            self.book_id, version, "第1章 交接", first, {}, {"operations": [{
                "op": "add", "entity_type": "canon_fact", "target_id": "fact-key",
                "after": {"subject_id": "ch-1", "predicate": "possesses", "value": "钥匙"},
                "evidence": [evidence], "validation": "verified"}]},
            "", "", {}, "req-rev-1", "job-rev-1")
        self.assertEqual(payload["body_hash"], sha256_text(first))

        second = "陈默站在门口，手里空着，什么也没接。"
        chapter = self.memory.get_chapter(self.book_id, 1)
        out = self.memory.revise_chapter(chapter["chapter_id"], "删掉钥匙交接", new_body=second)
        self.assertEqual(out["body_hash"], sha256_text(second))
        self.assertEqual(out["revision"], 2)

        fact = self.db.q1("SELECT status FROM canon_facts WHERE book_id=? AND fact_id='fact-key'",
                          (self.book_id,))
        self.assertEqual(fact["status"], "invalidated")
        state = self.db.q1("SELECT state_json FROM character_states WHERE book_id=? AND character_id='ch-1'",
                           (self.book_id,))
        self.assertNotIn("possesses", json.loads(state["state_json"]))

        row = self.db.q1("SELECT body,body_hash FROM chapters WHERE chapter_id=?", (chapter["chapter_id"],))
        outbox = self.memory.get_delivery(payload["delivery_id"])
        self.assertEqual(row["body_hash"], outbox["body_hash"])
        self.assertEqual(row["body"], outbox["body"])
        self.assertEqual(outbox["revision"], 2)

        stale = self.memory.validate_delta(second, {"book_id": self.book_id, "operations": [{
            "op": "add", "entity_type": "canon_fact", "target_id": "fact-key-2",
            "after": {"subject_id": "ch-1", "predicate": "possesses", "value": "钥匙"},
            "evidence": [{"text": "陈默把钥匙交给老周", "start": 0, "end": 9}]}]})
        self.assertEqual(stale["operations"], [])
        self.assertTrue(stale["rejected"])


if __name__ == "__main__":
    unittest.main()
