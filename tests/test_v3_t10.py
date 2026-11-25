"""v3.0 T10：逐场生成替代短稿盲续写。

覆盖：
- C1 模拟三次模型都返回新开场，不能拼成合格章；
- C2 同场 length 续补不重复已完成顾客到访；正常短稿不走 transport continuation；
- C3 多场合并字数统计正确，调用与修订预算在中断后仍持久。
"""
from __future__ import annotations

import json
import shutil
import tempfile
import time
import unittest

from app.config import AppContext
from app.errors import AppError
from app.providers.base import GenerateResult
from app.story.workflow import (_dedupe_exact_paragraphs, ChapterWorkflow,
                                assemble_chapter)
from app.util import count_unicode_nonspace, json_dumps, sha256_text

SAMPLE = ("我把门锁上，沿着巷子往里走。雨落在伞面上，声音很碎。\n\n"
          "“他昨天来过。”摊主说，“他问我有没有见过你。”\n\n"
          "我停下来，回头看了一眼。摊子的灯灭了。\n")

PLAN = {"scenes": [
    {"scene_id": "sc-01", "functions": ["dialogue"], "pov": "first", "tone": ["克制"],
     "target": "顾客上门问旧钟", "obstacle": "顾客不肯多等", "change": "留下线索",
     "info_boundary": "只知道店内所见", "scene_summary": "顾客第一次进店"},
    {"scene_id": "sc-02", "functions": ["action"], "pov": "first", "tone": ["沉静"],
     "target": "核对柜台记录", "obstacle": "记录缺页", "change": "发现缺口",
     "info_boundary": "只知道店内所见", "scene_summary": "核对柜台记录"},
    {"scene_id": "sc-03", "functions": ["action"], "pov": "first", "tone": ["克制"],
     "target": "把线索交给线人", "obstacle": "线人不露面", "change": "线索送出",
     "info_boundary": "只知道店内所见", "scene_summary": "把线索交出去"},
]}

CHARACTERS = [{"character_id": "c-chen", "name": "陈默", "state": {"位置": "店里"}}]


def _obs(scene_id: str, extra: dict | None = None) -> dict:
    data = {"scene_id": scene_id, "index": 1, "location": "店里",
            "characters": CHARACTERS, "events": [], "completed_beats": [],
            "knowledge_changes": [], "open_threads": []}
    data.update(extra or {})
    return data


def _scene(scene_id: str, body: str, *, base: str = "", observed: dict | None = None,
           title_hint: str = "") -> dict:
    return {"scene_id": scene_id, "body": body, "base_state_hash": base,
            "observed_end_state": observed or _obs(scene_id),
            "beat_results": [], "style_map_hash": "", "body_hash": sha256_text(body),
            "title_hint": title_hint}


class AssembleReopenTest(unittest.TestCase):
    """T10.C1：三次模型都返回新开场不能拼成合格章。"""

    def test_each_scene_repeating_chapter_heading_is_rejected(self) -> None:
        drafts = [
            _scene("sc-01", "第1章 雨夜\n\n店门被推开，陈默抬头。"),
            _scene("sc-02", "第1章 雨夜\n\n雨还在下，柜台上的铃铛响了。"),
            _scene("sc-03", "第1章 雨夜\n\n陈默把灯关掉，街口没有人。"),
        ]
        # 状态链一致，仅靠“重新开场”触发拒绝
        for index in range(1, len(drafts)):
            drafts[index]["base_state_hash"] = sha256_text(
                json_dumps(drafts[index - 1]["observed_end_state"]))
        with self.assertRaises(AppError) as ctx:
            assemble_chapter(drafts)
        self.assertEqual(ctx.exception.code, "MODEL_SCHEMA_INVALID")
        self.assertEqual(ctx.exception.stage, "draft_assembly")
        self.assertIn("重新写了章标题", ctx.exception.user_message)
        self.assertEqual(ctx.exception.detail["scene_id"], "sc-02")

    def test_single_heading_merges_into_valid_chapter(self) -> None:
        first = _scene("sc-01", "第1章 雨夜\n\n店门被推开，陈默抬头。")
        second = _scene(
            "sc-02", "雨还在下，柜台上的铃铛响了。陈默把记录本翻到缺页那一张。",
            base=sha256_text(json_dumps(first["observed_end_state"])))
        merged = assemble_chapter([first, second])
        self.assertEqual(merged["title"], "第1章 雨夜")
        self.assertNotIn("第1章", merged["body"])
        self.assertEqual(merged["counts"]["body_char_count"],
                         count_unicode_nonspace(merged["body"]))


class SceneContinuationTest(unittest.TestCase):
    """T10.C2：同场 length 续补不重复已完成到访；普通短稿不走续写。"""

    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="novel-agent-t10-")
        self.ctx = AppContext(self.root)
        self.ctx.db.set_config("generation", {**self.ctx.config_generation, "adapter": "mock",
                                              "mock_mode": "normal", "tested_context_tokens": 8192,
                                              "max_output_tokens": 2048})
        self.workflow = ChapterWorkflow(self.ctx)
        self.cp = {"plan": PLAN, "bundle": {"characters": CHARACTERS},
                   "brief": {"must_happen": [{"description": "顾客上门问旧钟"}],
                             "must_not_happen": [], "pending_user_beats": []},
                   "user_text": "顾客第一次进店，问有没有旧钟。", "style_pack": {}}
        self.job = {"job_id": "job-t10", "request_id": "req-t10", "chapter_no": 3}
        self.scene = {"scene_id": "sc-01", "index": 1, "goal": "顾客上门问旧钟",
                      "required_beats": [], "target_chars": 200}

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def _fake_call(self, stages: list[str], draft_text: str, finish_reason: str,
                   continuation_text: str = "", revised: str = ""):
        calls: list[dict] = []

        def fake(stage, payload, job, *, response_mode="json", temperature="plan"):
            stages.append(stage)
            calls.append({"stage": stage, "payload": dict(payload),
                          "mode": response_mode})
            if stage == "draft":
                if payload.get("same_scene_continuation"):
                    return GenerateResult(text=continuation_text, finish_reason="stop")
                return GenerateResult(text=draft_text, finish_reason=finish_reason)
            if stage == "revise":
                return {"body": revised or payload.get("body", ""),
                        "changed_issue_ids": [], "changes": []}
            raise AssertionError(f"unexpected stage {stage}")

        return fake, calls

    def test_length_continuation_does_not_repeat_first_visit(self) -> None:
        opening = "第3章 顾客\n\n顾客第一次进店，问有没有旧钟。\n\n陈默把抽屉拉开。"
        duplicate = opening + "\n\n顾客又问了一遍，是真的没有旧钟吗。"
        stages: list[str] = []
        fake, calls = self._fake_call(stages, opening, "length", duplicate)
        self.workflow._call = fake
        start_state = {"characters": CHARACTERS, "location": "店里", "open_threads": []}
        draft = self.workflow.generate_scene(self.scene, start_state, {},
                                             book=None, cp=self.cp, job=self.job)
        self.assertEqual(stages[:2], ["draft", "draft"])
        self.assertEqual(stages.count("draft"), 2)  # 截断只续补一次
        cont = [c for c in calls if c["payload"].get("same_scene_continuation")]
        self.assertEqual(len(cont), 1)
        self.assertEqual(cont[0]["payload"]["completed_beats"], [])
        self.assertIn("tail", cont[0]["payload"])
        self.assertEqual(draft["body"].count("顾客第一次进店"), 1)
        self.assertEqual(draft["body"].count("第3章"), 0)
        self.assertIn("顾客又问了一遍", draft["body"])
        events = draft["observed_end_state"]["events"]
        first_visits = [e for e in events if e["event_type"] == "first_visit"]
        self.assertEqual(len(first_visits), 1)
        self.assertEqual(first_visits[0]["subject_id"], "顾客")
        # 未生成下一场、未重写标题
        self.assertEqual(draft["scene_id"], "sc-01")
        self.assertEqual(draft["title_hint"], "第3章 顾客")

    def test_short_stop_uses_bounded_revise_not_continuation(self) -> None:
        short = "第3章 顾客\n\n顾客第一次进店，问有没有旧钟。"
        stages: list[str] = []
        fake, calls = self._fake_call(
            stages, short, "stop",
            revised=short + "\n\n陈默把抽屉拉开，又推回去。")
        self.workflow._call = fake
        start_state = {"characters": CHARACTERS, "location": "店里", "open_threads": []}
        draft = self.workflow.generate_scene(self.scene, start_state, {},
                                             book=None, cp=self.cp, job=self.job)
        self.assertEqual(stages, ["draft", "revise"])
        self.assertNotIn("same_scene_continuation", calls[0]["payload"])
        self.assertNotIn("continuation", calls[0]["payload"])
        revise = calls[1]
        self.assertEqual(revise["mode"], "json")
        self.assertTrue(revise["payload"]["issues"])
        self.assertIn("constraint_texts", revise["payload"])
        self.assertEqual(draft["body"].count("顾客第一次进店"), 1)


class MergeCountsTest(unittest.TestCase):
    """T10.C3：多场合并字数统计正确。"""

    def test_counts_equal_sum_of_scene_bodies(self) -> None:
        bodies = [
            "陈默把店门推开，先把伞放在门边，水顺着伞尖滴到地板上。",
            "顾客站在柜台前，手指敲了两下玻璃，又把旧钟的照片推过来，照片边角起了毛。",
            "陈默翻到缺页那一张，记下时间和名字，把纸折好塞进内袋，关灯出门。",
        ]
        drafts = [_scene("sc-01", bodies[0], title_hint="第2章 旧钟")]
        for index in range(1, 3):
            drafts.append(_scene(
                f"sc-{index + 1:02d}", bodies[index],
                base=sha256_text(json_dumps(drafts[index - 1]["observed_end_state"]))))
        merged = assemble_chapter(drafts)
        self.assertEqual(merged["title"], "第2章 旧钟")
        expected = sum(count_unicode_nonspace(b) for b in bodies)
        self.assertEqual(merged["counts"]["body_char_count"], expected)
        self.assertEqual(merged["counts"]["body_char_count"],
                         count_unicode_nonspace(merged["body"]))


class BudgetPersistenceTest(unittest.TestCase):
    """T10.C3：第二场中断后预算持久，恢复不重写第一场。"""

    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="novel-agent-t10-budget-")
        self.ctx = AppContext(self.root)
        self.db = self.ctx.db
        self.db.set_config("generation", {**self.ctx.config_generation, "adapter": "mock",
                                          "mock_mode": "normal", "tested_context_tokens": 8192,
                                          "max_output_tokens": 2048})
        self.db.set_config("chapter", {**self.ctx.config_chapter, "target_chars": 1000,
                                       "soft_min_chars": 500, "soft_max_chars": 1400})

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def _setup_book(self) -> str:
        from app.story.memory import StoryMemory
        from app.style.service import StyleService
        memory = StoryMemory(self.ctx)
        style = StyleService(self.ctx)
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

    def test_second_scene_failure_keeps_first_scene_and_budget(self) -> None:
        book_id = self._setup_book()
        self.workflow = ChapterWorkflow(self.ctx)
        original = self.workflow.generate_scene
        failed = {"done": False}
        seen: list[str] = []

        def flaky(scene, start_state, style_map, **kwargs):
            seen.append(str(scene.get("scene_id")))
            if str(scene.get("scene_id")) == "sc-02" and not failed["done"]:
                failed["done"] = True
                raise AppError("MODEL_UNAVAILABLE", stage="draft")
            return original(scene, start_state, style_map, **kwargs)

        self.workflow.generate_scene = flaky
        submitted = self.workflow.submit(book_id, "req-t10-budget", "去码头找人，先别揭穿。")
        job_id = submitted["job"]["job_id"]
        self.assertEqual(self._wait(job_id, {"PAUSED_RESOURCE", "NEEDS_RECOVERY"}),
                         "PAUSED_RESOURCE")
        row = self.db.q1("SELECT checkpoint_json,generation_calls_used FROM jobs WHERE job_id=?",
                         (job_id,))
        cp = json.loads(row["checkpoint_json"])
        self.assertGreater(int(row["generation_calls_used"]), 0)
        self.assertEqual([d["scene_id"] for d in cp.get("scene_drafts") or []], ["sc-01"])

        seen.clear()
        self.workflow.resume(job_id)
        self.assertEqual(self._wait(job_id, {"DELIVERED", "NEEDS_RECOVERY", "CANCELLED"}),
                         "DELIVERED")
        self.assertNotIn("sc-01", seen)  # 恢复后不重写第一场
        self.assertIn("sc-02", seen)
        row2 = self.db.q1("SELECT checkpoint_json,generation_calls_used FROM jobs WHERE job_id=?",
                          (job_id,))
        self.assertGreater(int(row2["generation_calls_used"]),
                           int(row["generation_calls_used"]))
        cp2 = json.loads(row2["checkpoint_json"])
        merge = cp2.get("scene_merge") or {}
        self.assertEqual(merge.get("scene_ids"),
                         [d["scene_id"] for d in cp2.get("scene_drafts") or []])
        assembled = _dedupe_exact_paragraphs(
            "\n\n".join(d["body"] for d in cp2.get("scene_drafts") or []))
        self.assertEqual(merge["counts"]["body_char_count"],
                         count_unicode_nonspace(assembled))


if __name__ == "__main__":
    unittest.main()
