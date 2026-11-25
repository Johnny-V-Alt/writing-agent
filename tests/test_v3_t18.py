from __future__ import annotations

import shutil
import tempfile
import time
import unittest
from unittest.mock import patch

from app.config import AppContext
from app.story.policy import (EffectivePOV, VersionedPreference, detect_pov, resolve_feedback_scope,
                              resolve_pov)
from app.story.workflow import ChapterWorkflow
from app.style.service import StyleService
from app.util import json_loads

SAMPLE = (
    "第1章 雨夜\n\n雨从傍晚下到深夜，楼道的灯忽明忽暗。陈默站在门口，先敲门，又退开半步。\n\n"
    "“你找谁？”门里有人问，声音压得很低。\n\n“老周让我来。”陈默把手里的信封抬了抬，没有递过去。\n\n"
    "门开了一条缝。对方只看了一眼信封，就把门重新关上。陈默没有走，靠在墙边数着雨声。\n\n"
    "第2章 码头\n\n码头的风比城里硬。陈默沿着水线走到第三排仓库，看见门缝里有光。\n\n"
    "他没有直接推门，而是绕到侧面，先听了半分钟。里面有人在搬箱子，脚步杂乱。\n"
)


def wait_job(workflow: ChapterWorkflow, job_id: str, timeout: float = 90.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = workflow.get_job(job_id)
        if job["state"] not in ("RECEIVED", "BRIEFED", "CONTEXT_READY", "PLANNED", "DRAFTED",
                                "CHECKED", "REVISING", "FINAL_VALIDATED", "MEMORY_PREPARED", "COMMITTED"):
            return job
        time.sleep(0.2)
    raise AssertionError(f"作业超时：{workflow.get_job(job_id)['state']}")


class PolicyScopeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="novel-agent-t18-")
        self.ctx = AppContext(self.root)
        self.db = self.ctx.db
        self.db.set_config("generation", {**self.ctx.config_generation, "adapter": "mock",
                                          "mock_mode": "normal", "tested_context_tokens": 8192,
                                          "max_output_tokens": 2048})
        self.db.set_config("chapter", {**self.ctx.config_chapter, "target_chars": 1000,
                                       "soft_min_chars": 500, "soft_max_chars": 1400})
        from app.story.memory import StoryMemory
        self.memory = StoryMemory(self.ctx)
        self.style = StyleService(self.ctx)
        self.workflow = ChapterWorkflow(self.ctx)
        book = self.memory.create_book("现代悬疑长篇，主角刑警陈默，沿海小城。", "雨夜码头")
        self.book_id = book["book"]["book_id"]
        imported = self.style.import_source(self.book_id, "sample.txt", SAMPLE.encode("utf-8"))
        self.revision_id = imported["revision"]["source_revision_id"]
        candidate = self.style.rebuild_candidate(self.book_id)
        trial = self.style.trial_write(self.book_id)
        self.candidate_hash = candidate["profile"]["content_hash"]
        self.profile_version = trial["profile_version"]
        self.trial_id = trial["trial_id"]
        self.snapshot_id = self.style.confirm(self.book_id, self.profile_version, self.trial_id,
                                              "op-confirm", self.candidate_hash)["snapshot"]["snapshot_id"]

    def tearDown(self) -> None:
        self.ctx.db.close()
        shutil.rmtree(self.root, ignore_errors=True)

    def _book(self) -> dict:
        return self.memory.get_book(self.book_id)

    def _pack(self, chapter_no: int) -> dict:
        return self.style.retrieve_style({"book_id": self.book_id,
                                          "style_snapshot_id": self.snapshot_id,
                                          "scene_targets": [], "chapter_no": chapter_no})

    # ---------- T18.C1 ----------
    def test_pov_precedence_order(self) -> None:
        chapter_first = {"pov": "first", "scope": "chapter", "chapter_no": 3}
        resolved = resolve_pov(chapter_first, "third_limited", "third_omniscient")
        self.assertEqual((resolved.pov, resolved.source, resolved.scope),
                         ("first", "user_chapter", "chapter"))
        book_limited = resolve_pov(None, "third_limited", "first")
        self.assertEqual((book_limited.pov, book_limited.source), ("third_limited", "book"))
        style_default = resolve_pov(None, "unknown", "first")
        self.assertEqual((style_default.pov, style_default.source), ("first", "style_default"))
        fallback = resolve_pov(None, "unknown", "unknown")
        self.assertEqual((fallback.pov, fallback.source), ("third_limited", "fallback"))
        self.assertEqual(detect_pov("本章改用第一人称"), "first")
        self.assertEqual(detect_pov("陈默在码头等老周。"), "unknown")

    def test_chapter_pov_is_job_scoped_then_long_term_updates_book(self) -> None:
        self.assertEqual(self._book()["pov_policy"], "third_limited")
        first_job = self.workflow.submit(self.book_id, "req-t18-ch1", "本章改用第一人称，陈默到码头等老周。")
        job1 = wait_job(self.workflow, first_job["job"]["job_id"])
        cp1 = json_loads(self.db.q1("SELECT checkpoint_json FROM jobs WHERE job_id=?",
                                    (job1["job_id"],))["checkpoint_json"], {})
        self.assertEqual(cp1["pov_request"]["pov"], "first")
        self.assertEqual(cp1["effective_pov"]["source"], "user_chapter")
        self.assertEqual({s["pov"] for s in cp1["plan"]["scenes"]}, {"first"})
        # 下一章不重复提问，自然回落到书籍第三限知；本书视角没有被上一章改写。
        self.assertEqual(self._book()["pov_policy"], "third_limited")
        second_job = self.workflow.submit(self.book_id, "req-t18-ch2", "陈默把信封交给老周，转身离开。")
        job2 = wait_job(self.workflow, second_job["job"]["job_id"])
        cp2 = json_loads(self.db.q1("SELECT checkpoint_json FROM jobs WHERE job_id=?",
                                    (job2["job_id"],))["checkpoint_json"], {})
        self.assertNotIn("pov_request", cp2)
        self.assertEqual(cp2["effective_pov"]["source"], "book")
        self.assertEqual({s["pov"] for s in cp2["plan"]["scenes"]}, {"third_limited"})
        # 明确长期版本：一次确认后真正落到书籍视角，后续章节按 first 生效。
        pending = self.style.record_feedback(self.book_id, "以后都用第一人称", "long_term", 4)
        self.assertEqual(pending["status"], "pending_confirmation")
        self.assertEqual(self._book()["pov_policy"], "third_limited")
        self.style.confirm(self.book_id, self.profile_version, self.trial_id,
                           "op-confirm-pov", self.candidate_hash)
        book = self._book()
        self.assertEqual(book["pov_policy"], "first")
        future = resolve_pov(None, book["pov_policy"], "unknown")
        self.assertEqual((future.pov, future.source, future.scope), ("first", "book", "book"))

    def test_model_plan_cannot_override_effective_pov(self) -> None:
        book = self.db.q1("SELECT * FROM books WHERE book_id=?", (self.book_id,))
        plan_response = {"scenes": [{"functions": ["action"], "pov": "third_omniscient",
                                     "tone": ["克制"]}], "style_queries": []}
        cp = {"brief": {"must_happen": [], "must_not_happen": []}, "bundle": {},
              "pov_request": {"pov": "first", "scope": "chapter", "chapter_no": 1}}
        job = {"job_id": "job-t18", "request_id": "req-t18", "chapter_no": 1}
        with patch.object(self.workflow, "_call_json", lambda *a, **k: plan_response):
            plan = self.workflow._make_plan(book, cp, job)
        self.assertEqual(plan["scenes"][0]["pov"], "first")
        self.assertEqual(cp["effective_pov"]["source"], "user_chapter")
        cp_plain = {"brief": {"must_happen": [], "must_not_happen": []}, "bundle": {}}
        with patch.object(self.workflow, "_call_json", lambda *a, **k: plan_response):
            plan2 = self.workflow._make_plan(book, cp_plain, job)
        self.assertEqual(plan2["scenes"][0]["pov"], "third_limited")

    # ---------- T18.C2 ----------
    def test_three_chapter_feedback_reaches_chapter_four_request(self) -> None:
        for chapter_no in (1, 2, 3):
            result = self.style.record_feedback(self.book_id, "少用比喻", "current", chapter_no)
        last = self.style.record_feedback(self.book_id, "少用比喻", "current", 3)
        self.assertTrue(last["duplicate"])
        self.assertEqual(result["status"], "applied_stable")
        pref = result["preference"]
        self.assertEqual(pref["scope"], "book")
        row = self.db.q1("SELECT chapter_no,scope,status FROM style_preferences WHERE preference_id=?",
                         (pref["preference_id"],))
        self.assertEqual((row["scope"], row["status"], row["chapter_no"]), ("book", "active", 4))
        pack3 = self._pack(3)
        self.assertFalse(any("少用比喻" in r.get("instruction", "") for r in pack3["core_rules"]))
        pack4 = self._pack(4)
        rule = next((r for r in pack4["core_rules"] if "少用比喻" in r.get("instruction", "")), None)
        self.assertIsNotNone(rule)
        self.assertEqual(rule["applies_when"], "全章")
        self.assertEqual(rule["origin"], "explicit_user_feedback")
        # 真正进入下一章请求的 style_rules 字段，而不只是检索结果里出现。
        request_rules = self.workflow._rules_for_prompt(pack4["core_rules"])
        self.assertTrue(any("少用比喻" in r.get("instruction", "") for r in request_rules))

    # ---------- T18.C3 ----------
    def test_same_chapter_repeats_do_not_accumulate_or_drift(self) -> None:
        first = self.style.record_feedback(self.book_id, "少用比喻", "current", 2)
        again = self.style.record_feedback(self.book_id, "少用比喻", "current", 2, "fb-t18-repeat")
        self.assertTrue(again["duplicate"])
        self.assertEqual(first["feedback_id"], again["feedback_id"])
        rows = self.db.q("SELECT feedback_id FROM style_feedback WHERE book_id=? AND chapter_no=2"
                         " AND dimension='rhetoric'", (self.book_id,))
        self.assertEqual(len(rows), 1)
        # 不同措辞不算同向证据：只有 1、2 两章时仍是本章级。
        other = self.style.record_feedback(self.book_id, "别用比喻了", "current", 2)
        self.assertEqual(other["scope"], "chapter")
        self.assertIsNone(other["preference"])
        decision = resolve_feedback_scope({"dimension": "rhetoric", "chapter_no": 4,
                                           "evidence_chapters": [2, 2, 2]})
        self.assertEqual((decision.scope, decision.status), ("chapter", "recorded"))
        # 稳定偏好生效后，旧章重放不含新规则；同一章重复检索规则一致，不漂移。
        for chapter_no in (1, 2, 3):
            self.style.record_feedback(self.book_id, "少用比喻", "current", chapter_no)
        pack3_a = self._pack(3)
        pack3_b = self._pack(3)
        self.assertFalse(any("少用比喻" in r.get("instruction", "") for r in pack3_a["core_rules"]))
        self.assertEqual([r.get("rule_id") for r in pack3_a["core_rules"]],
                         [r.get("rule_id") for r in pack3_b["core_rules"]])
        pack4_a = self._pack(4)
        pack4_b = self._pack(4)
        rules_a = [(r.get("rule_id"), r.get("instruction")) for r in pack4_a["core_rules"]]
        self.assertEqual(rules_a, [(r.get("rule_id"), r.get("instruction")) for r in pack4_b["core_rules"]])
        prefs = self.db.q("SELECT preference_id FROM style_preferences WHERE book_id=?"
                          " AND dimension='rhetoric' AND revoked_at IS NULL", (self.book_id,))
        self.assertEqual(len(prefs), 1)


if __name__ == "__main__":
    unittest.main()
