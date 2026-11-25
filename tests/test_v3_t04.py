"""T04：授权证据回链、程序侧权限匹配、质量缺证据的错误码与恢复动作。"""
from __future__ import annotations

import shutil
import tempfile
import unittest

from app.config import AppContext
from app.errors import AppError
from app.story.memory import StoryMemory, match_authorization
from app.story.verification import review_quality

BODY = "陈默把信交给老周，老周把信收进衣袋。"


class AuthorizationScopeTest(unittest.TestCase):
    """T04.C1/T04.C2：只有用户明确许可的人物/本章才能触发高影响事件。"""

    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="novel-agent-t04-")
        self.ctx = AppContext(self.root)
        self.db = self.ctx.db
        self.memory = StoryMemory(self.ctx)
        book = self.memory.create_book("现代悬疑长篇，主角陈默。", "授权范围")
        self.book_id = book["book"]["book_id"]
        self._add_character("chen", "陈默")
        self._add_character("zhou", "老周")

    def tearDown(self) -> None:
        self.db.close()
        shutil.rmtree(self.root, ignore_errors=True)

    def _add_character(self, cid: str, name: str) -> None:
        self.db.execute(
            "INSERT INTO character_states(character_id,book_id,name,aliases_json,state_json,"
            "version,status,updated_at) VALUES(?,?,?,?,?,?,?,?)",
            (cid, self.book_id, name, "[]", "{}", 1, "active", "2026-01-01T12:00:00+08:00"))

    def _auth(self, user_text: str, plan: dict, brief: dict | None = None) -> dict:
        return self.memory.authorization_check(self.memory.get_book(self.book_id), user_text, plan,
                                               brief or {"must_happen": [], "must_not_happen": []})

    @staticmethod
    def _span(text: str, quote: str) -> dict:
        start = text.find(quote)
        return {"start": start, "end": start + len(quote)}

    def test_only_authorized_person_may_die_and_new_major_is_bounded(self) -> None:
        user_text = "本章只允许老周牺牲。不能让陈默死。"
        plan = {"scenes": [{"scene_id": "sc-01", "target": "老周牺牲"},
                           {"scene_id": "sc-02", "target": "陈默死亡"},
                           {"scene_id": "sc-03", "target": "林薇死亡"}]}
        out = self._auth(user_text, plan)
        self.assertEqual(out["decision"], "downgrade", out)
        self.assertIn("老周牺牲", out["plan_text"])
        self.assertNotIn("陈默死亡", out["plan_text"])
        # 新主要人物未被用户口头豁免：默认同样受本章不死人约束
        self.assertNotIn("林薇死亡", out["plan_text"])
        self.assertIn("林薇重伤", out["plan_text"])
        self.assertEqual([g["event_type"] for g in out["grants"]], ["death"])
        self.assertEqual(out["grants"][0]["subject_names"], ["老周"])
        self.assertEqual(out["denied_subjects"]["death"], ["陈默"])
        self.assertEqual(out["global_denies"], [])

    def test_same_authorized_event_is_not_asked_again(self) -> None:
        user_text = "让老周在本章牺牲。"
        plan = {"scenes": [{"scene_id": "sc-01", "target": "老周牺牲"}]}
        brief = {"must_happen": [], "must_not_happen": [],
                 "authorizations": [{"event_type": "death", "target_ids": ["老周"],
                                     "user_evidence": self._span(user_text, "让老周在本章牺牲"),
                                     "active": True}]}
        out = self._auth(user_text, plan, brief)
        self.assertEqual(out["decision"], "proceed", out)
        self.assertIn("death", out["authorized"])
        self.assertNotIn("question", out)
        self.assertEqual(out["assumptions"], [])

    def test_question_and_withdrawal_do_not_create_grant(self) -> None:
        plan = {"scenes": [{"scene_id": "sc-01", "target": "老周牺牲"}]}
        for text in ("老周可以牺牲吗？", "撤回让老周牺牲的授权。"):
            out = self._auth(text, plan)
            self.assertEqual(out["decision"], "downgrade", text)
            self.assertNotIn("death", out["authorized"], text)
            self.assertNotIn("牺牲", out["plan_text"], text)

    def test_model_grant_cannot_widen_scope_or_override_user_deny(self) -> None:
        user_text = "本章只允许老周牺牲。不能让陈默死。"
        plan = {"scenes": [{"scene_id": "sc-01", "target": "陈默死亡"}]}
        widened = {"must_happen": [], "must_not_happen": [],
                   "authorizations": [{"event_type": "death", "target_ids": ["陈默"],
                                       "user_evidence": self._span(user_text, "本章只允许老周牺牲"),
                                       "active": True}]}
        out = self._auth(user_text, plan, widened)
        self.assertEqual(out["decision"], "downgrade")
        self.assertNotIn("陈默死亡", out["plan_text"])
        self.assertEqual(out["rejected_grants"][0]["targets"], ["陈默"])
        self.assertIn("自授", out["rejected_grants"][0]["reason"])

        # 拿否定句当授权证据也不行：deny 优先于任何 grant
        deny_as_grant = {"must_happen": [], "must_not_happen": [],
                         "authorizations": [{"event_type": "death", "target_ids": ["陈默"],
                                             "user_evidence": self._span(user_text, "不能让陈默死"),
                                             "active": True}]}
        out = self._auth(user_text, plan, deny_as_grant)
        self.assertEqual(out["decision"], "downgrade")
        self.assertNotIn("陈默死亡", out["plan_text"])
        self.assertIn("陈默", out["denied_subjects"]["death"])

    def test_authorized_event_still_expires_after_chapter(self) -> None:
        grant = {"event_type": "death", "subjects": ["zhou"], "source": "user_text",
                 "scope": "chapter", "expires_chapter": 2}
        self.assertEqual(match_authorization(
            {"event_type": "death", "subject_id": "zhou", "chapter_no": 2},
            [grant], {}), "allow")
        self.assertEqual(match_authorization(
            {"event_type": "death", "subject_id": "zhou", "chapter_no": 3},
            [grant], {}), "unknown")
        self.assertEqual(match_authorization(
            {"event_type": "death", "subject_id": "chen", "chapter_no": 2},
            [grant], {}), "unknown")


class QualityEvidenceFailureTest(unittest.TestCase):
    """T04.C3：major/hard 缺证据保留阻断，错误码与恢复动作明确。"""

    @staticmethod
    def _call(report: object):
        def call_json(stage: str, payload: dict) -> object:
            assert stage == "quality_review"
            return report

        return call_json

    def test_major_open_without_locatable_evidence_blocks(self) -> None:
        report = {"dimensions": {"character": "warn"},
                  "findings": [{"finding_id": "qf-major", "category": "character",
                                "severity": "major", "status": "open",
                                "explanation": "人物动机断线"}]}
        with self.assertRaises(AppError) as caught:
            review_quality(self._call(report), BODY, {})
        err = caught.exception
        self.assertEqual(err.code, "EVIDENCE_INVALID")
        self.assertEqual(err.stage, "quality_review")
        self.assertFalse(err.retryable)
        self.assertNotEqual(err.code, "COMMIT_FAILED")
        self.assertEqual(err.detail["finding_id"], "qf-major")
        self.assertEqual(err.detail["severity"], "major")
        self.assertEqual(err.detail["status"], "open")
        self.assertTrue(err.detail["recovery"])
        self.assertIn("recovery", err.to_dict()["detail"])

    def test_hard_open_with_non_locatable_quote_blocks_instead_of_downgrade(self) -> None:
        report = {"findings": [{"finding_id": "qf-hard", "category": "format",
                                "severity": "hard", "status": "open",
                                "evidence": [{"text": "正文里没有这句话",
                                              "start": 0, "end": 9}]}]}
        with self.assertRaises(AppError) as caught:
            review_quality(self._call(report), BODY, {})
        self.assertEqual(caught.exception.code, "EVIDENCE_INVALID")
        self.assertEqual(caught.exception.detail["severity"], "hard")

    def test_minor_open_without_evidence_is_kept_as_minor(self) -> None:
        report = {"findings": [{"finding_id": "qf-minor", "category": "format",
                                "severity": "minor", "status": "open"}]}
        out = review_quality(self._call(report), BODY, {})
        self.assertEqual([f["finding_id"] for f in out["findings"]], ["qf-minor"])
        self.assertEqual(out["findings"][0]["severity"], "minor")
        self.assertEqual(out["findings"][0]["status"], "open")

    def test_structural_failure_uses_model_schema_invalid_with_stage(self) -> None:
        for report in ({"findings": ["不是对象"]},
                       {"findings": [{"category": "不存在维度", "severity": "major"}]},
                       ["不是对象"]):
            with self.assertRaises(AppError) as caught:
                review_quality(self._call(report), BODY, {})
            err = caught.exception
            self.assertEqual(err.code, "MODEL_SCHEMA_INVALID", report)
            self.assertEqual(err.stage, "quality_review")
            self.assertFalse(err.retryable)
            self.assertNotEqual(err.code, "COMMIT_FAILED")


if __name__ == "__main__":
    unittest.main()
