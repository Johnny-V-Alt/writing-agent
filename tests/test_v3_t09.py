"""v3.0 T09：章内规划与可持久 SceneLedger。

覆盖：2–4 场与目标字数；未完成 beat/状态承接；无离开记录再次初次到访检测 reset；
停止点前不得提前揭真相；重启后不重排已完成场景。
"""
from __future__ import annotations

import json
import shutil
import tempfile
import time
import unittest

from app.config import AppContext
from app.errors import AppError
from app.story.scene_ledger import (LEDGER_VERSION, apply_scene_result, plan_to_ledger,
                                    restore_ledger, serialize_ledger)

SAMPLE = ("我把门锁上，沿着巷子往里走。雨落在伞面上，声音很碎。\n\n"
          "“他昨天来过。”摊主说，“他问我有没有见过你。”\n\n"
          "我停下来，回头看了一眼。摊子的灯灭了。\n")

BRIEF = {"must_happen": [{"description": "去码头找人"}, {"description": "核对老板当天的行踪"},
                         {"description": "把线索交给线人"}],
         "must_not_happen": [{"description": "不要在核对老板之前揭穿他的身份"}],
         "pending_user_beats": []}
BOOK_STATE = {"characters": [{"name": "陈默", "state": {"位置": "码头外", "伤势": "轻微"}}],
              "boundaries": ["不提前揭晓老板的底细"],
              "core_facts": []}


def _plan(count: int = 3) -> dict:
    return {"scenes": [
        {"scene_id": f"sc-{i + 1:02d}", "functions": ["dialogue", "action"],
         "pov": "first", "tone": ["克制"], "target": f"目标{i + 1}",
         "obstacle": "对方不肯直接交底", "change": "获得部分信息",
         "info_boundary": "只知道本章所见所闻", "scene_summary": f"场景{i + 1}"}
        for i in range(count)
    ]}


class PlanLedgerTest(unittest.TestCase):
    def test_default_three_scenes_keep_targets_and_carryover(self) -> None:
        ledger = plan_to_ledger(_plan(3), BOOK_STATE, BRIEF)
        self.assertEqual([s.index for s in ledger], [1, 2, 3])
        self.assertEqual([s.target_chars for s in ledger], [800, 900, 800])
        self.assertEqual([s.status for s in ledger], ["pending"] * 3)
        self.assertEqual(ledger[0].required_beats, ["去码头找人"])
        self.assertEqual(ledger[1].required_beats, ["核对老板当天的行踪"])
        self.assertEqual(ledger[2].required_beats, ["把线索交给线人"])
        self.assertEqual(ledger[0].pov, "first")
        self.assertTrue(any("核查" in b or "不提前" in b or "揭穿" in b
                            for b in ledger[0].boundaries))
        self.assertTrue(ledger[1].carries)  # 上一场的 beat 与人物状态显式承接

    def test_two_to_four_scenes_allowed_and_five_rejected(self) -> None:
        ledger2 = plan_to_ledger(_plan(2), BOOK_STATE, BRIEF)
        self.assertEqual([s.target_chars for s in ledger2], [1250, 1250])
        ledger4 = plan_to_ledger(_plan(4), BOOK_STATE, BRIEF)
        self.assertEqual(len(ledger4), 4)
        with self.assertRaises(AppError) as ctx:
            plan_to_ledger(_plan(5), BOOK_STATE, BRIEF)
        self.assertEqual(ctx.exception.code, "MODEL_SCHEMA_INVALID")
        self.assertEqual(ctx.exception.stage, "plan_ledger")


class PlanBoundaryTest(unittest.TestCase):
    """T09.C2：停在核对老板之前，计划不能提前揭真相/永久关系变化。"""

    def test_plan_revealing_truth_before_stop_is_rejected(self) -> None:
        plan = _plan(3)
        plan["scenes"][1]["change"] = "陈默当场揭穿老板的真实身份"
        plan["scenes"][1]["scene_summary"] = "真相提前公开"
        with self.assertRaises(AppError) as ctx:
            plan_to_ledger(plan, BOOK_STATE, BRIEF)
        self.assertEqual(ctx.exception.code, "MODEL_SCHEMA_INVALID")
        self.assertEqual(ctx.exception.stage, "plan_ledger")
        self.assertIn("揭穿", str(ctx.exception.detail))

    def test_negated_mention_is_not_a_violation(self) -> None:
        plan = _plan(3)
        plan["scenes"][1]["change"] = "没有揭穿老板身份，只核对了行踪"
        ledger = plan_to_ledger(plan, BOOK_STATE, BRIEF)
        self.assertEqual(len(ledger), 3)

    def test_relational_change_before_stop_is_rejected(self) -> None:
        plan = _plan(3)
        plan["scenes"][0]["change"] = "陈默与老板永久绝交"
        with self.assertRaises(AppError):
            plan_to_ledger(plan, BOOK_STATE, BRIEF)


class SceneResetTest(unittest.TestCase):
    """T09.C1：同一顾客无离开记录再次作为初次到访→reset；离开后返回可接受。"""

    def _ledger(self) -> list:
        return plan_to_ledger(_plan(3), BOOK_STATE, BRIEF)

    def test_second_first_visit_without_leave_is_flagged(self) -> None:
        ledger = self._ledger()
        first = apply_scene_result(ledger, {
            "scene_id": "sc-01", "done": True,
            "events": [{"event_type": "first_visit", "subject_id": "顾客甲", "value": "初次进店"}]})
        self.assertFalse(first["reset_detected"])
        self.assertEqual(first["next_scene_id"], "sc-02")
        second = apply_scene_result(restore_ledger(first["ledger"]), {
            "scene_id": "sc-02", "done": True,
            "events": [{"event_type": "初次到访", "subject_id": "顾客甲", "value": "又当新客"}]})
        self.assertTrue(second["reset_detected"])
        self.assertEqual(second["resets"][0]["subject_id"], "顾客甲")
        self.assertIn("无离开记录", second["resets"][0]["reason"])
        self.assertIn("recovery", second["resets"][0])

    def test_return_after_leave_is_acceptable(self) -> None:
        ledger = self._ledger()
        first = apply_scene_result(ledger, {
            "scene_id": "sc-01", "done": True,
            "events": [{"event_type": "visit", "subject_id": "顾客甲"},
                       {"event_type": "leave", "subject_id": "顾客甲"}]})
        second = apply_scene_result(restore_ledger(first["ledger"]), {
            "scene_id": "sc-02", "done": False,
            "events": [{"event_type": "first_visit", "subject_id": "顾客甲", "value": "返回"}]})
        self.assertFalse(second["reset_detected"])
        self.assertFalse(second["chapter_done"])
        self.assertEqual(second["scene_status"], "active")


class RestartTest(unittest.TestCase):
    """T09.C3：重启后不重排已完成场景或忘记位置。"""

    def test_serialized_ledger_keeps_order_and_position(self) -> None:
        ledger = plan_to_ledger(_plan(3), BOOK_STATE, BRIEF)
        state = apply_scene_result(ledger, {"scene_id": "sc-01", "done": True,
                                           "events": [{"event_type": "visit", "subject_id": "顾客甲"}]})
        data = state["ledger"]
        self.assertEqual(data["version"], LEDGER_VERSION)
        self.assertEqual(data["current_scene_id"], "sc-02")
        restored = restore_ledger(data)
        self.assertEqual([s.scene_id for s in restored], ["sc-01", "sc-02", "sc-03"])
        self.assertEqual([s.index for s in restored], [1, 2, 3])
        self.assertEqual(restored[0].status, "done")
        self.assertEqual(restored[1].status, "pending")

    def test_restoring_wrong_version_is_refused(self) -> None:
        bad = serialize_ledger(plan_to_ledger(_plan(3), BOOK_STATE, BRIEF))
        bad["version"] = "scene-ledger-v2"
        with self.assertRaises(AppError) as ctx:
            restore_ledger(bad)
        self.assertEqual(ctx.exception.code, "MODEL_SCHEMA_INVALID")
        self.assertEqual(ctx.exception.stage, "ledger_restore")


class WorkflowLedgerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="novel-agent-t09-")
        self.ctx = AppContext(self.root)
        self.db = self.ctx.db
        self.db.set_config("generation", {**self.ctx.config_generation, "adapter": "mock",
                                          "mock_mode": "normal", "tested_context_tokens": 8192,
                                          "max_output_tokens": 2048})
        self.db.set_config("chapter", {**self.ctx.config_chapter, "target_chars": 1000,
                                       "soft_min_chars": 500, "soft_max_chars": 1400})

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def _setup_book(self):
        from app.story.memory import StoryMemory
        from app.story.workflow import ChapterWorkflow
        from app.style.service import StyleService
        memory = StoryMemory(self.ctx)
        style = StyleService(self.ctx)
        self.workflow = ChapterWorkflow(self.ctx)
        book = memory.create_book("现代悬疑长篇，主角刑警陈默，沿海小城。", "夜班")
        book_id = book["book"]["book_id"]
        style.import_source(book_id, "sample.txt", SAMPLE.encode("utf-8"))
        candidate = style.rebuild_candidate(book_id)
        trial = style.trial_write(book_id)
        style.confirm(book_id, trial["profile_version"], trial["trial_id"],
                      "op-confirm", candidate["profile"]["content_hash"])
        return book_id

    def _wait(self, job_id: str, states: set[str], timeout: float = 60.0) -> str:
        deadline = time.time() + timeout
        job = self.workflow.get_job(job_id)
        while job["state"] not in states and time.time() < deadline:
            time.sleep(0.2)
            job = self.workflow.get_job(job_id)
        return job["state"]

    def test_ledger_is_persisted_and_survives_restart_without_replanning(self) -> None:
        book_id = self._setup_book()

        def unavailable(*args, **kwargs):
            raise AppError("MODEL_UNAVAILABLE", stage="draft")

        # 第一次运行在写稿阶段失败，此时 ledger 已随 checkpoint 落盘、章节未提交
        self.workflow._make_draft = unavailable
        submitted = self.workflow.submit(book_id, "req-ledger", "去码头找人，先别揭穿。")
        job_id = submitted["job"]["job_id"]
        self.assertEqual(self._wait(job_id, {"PAUSED_RESOURCE", "NEEDS_RECOVERY"}),
                         "PAUSED_RESOURCE")
        row = self.db.q1("SELECT checkpoint_json FROM jobs WHERE job_id=?", (job_id,))
        cp = json.loads(row["checkpoint_json"])
        ledger = cp.get("scene_ledger")
        self.assertEqual(ledger["version"], LEDGER_VERSION)
        self.assertTrue(ledger["scenes"])
        before = json.dumps(ledger, ensure_ascii=False, sort_keys=True)
        scenes_before = [s["scene_id"] for s in ledger["scenes"]]

        del self.workflow._make_draft
        calls = {"n": 0}
        original = self.workflow._make_plan

        def counting(*args, **kwargs):
            calls["n"] += 1
            return original(*args, **kwargs)

        self.workflow._make_plan = counting
        self.workflow.resume(job_id)
        self.assertEqual(self._wait(job_id, {"DELIVERED", "NEEDS_RECOVERY", "CANCELLED"}),
                         "DELIVERED")
        self.assertEqual(calls["n"], 0)  # 重启不重新规划
        cp2 = json.loads(self.db.q1("SELECT checkpoint_json FROM jobs WHERE job_id=?",
                                    (job_id,))["checkpoint_json"])
        self.assertEqual(json.dumps(cp2["scene_ledger"], ensure_ascii=False, sort_keys=True),
                         before)
        self.assertEqual([s["scene_id"] for s in cp2["scene_ledger"]["scenes"]], scenes_before)

    def test_draft_payload_and_prompt_carry_the_ledger(self) -> None:
        from app.prompts import build_messages
        book_id = self._setup_book()
        submitted = self.workflow.submit(book_id, "req-ledger", "去码头找人，先别揭穿。")
        job_id = submitted["job"]["job_id"]
        self.assertEqual(self._wait(job_id, {"DELIVERED", "NEEDS_RECOVERY", "CANCELLED"}),
                         "DELIVERED")
        row = self.db.q1("SELECT checkpoint_json,chapter_no,request_id FROM jobs WHERE job_id=?",
                         (job_id,))
        cp = json.loads(row["checkpoint_json"])
        book = self.db.q1("SELECT * FROM books WHERE book_id=?", (book_id,))
        job = {"job_id": job_id, "request_id": row["request_id"],
               "chapter_no": row["chapter_no"]}
        payload = self.workflow._draft_payload(book, cp, job)
        self.assertEqual(len(payload["scene_ledger"]["scenes"]),
                         len(cp["plan"]["scenes"]))
        messages = build_messages("draft", payload)
        joined = "\n".join(m["content"] for m in messages)
        self.assertIn("<SCENE_LEDGER>", joined)
        self.assertIn(cp["plan"]["scenes"][0]["scene_id"], joined)


if __name__ == "__main__":
    unittest.main()
