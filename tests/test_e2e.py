"""端到端冒烟：初始化 → 样文 → 候选 → 试写 → 确认 → 一章 → 下一章连续性 → 重启。"""
from __future__ import annotations

import os
import shutil
import tempfile
import time
import unittest

from app.config import AppContext
from app.story.memory import StoryMemory
from app.story.workflow import ChapterWorkflow
from app.style.service import StyleService
from app.util import json_dumps

SAMPLE = (
    "第1章 雨夜\n\n"
    "雨从傍晚下到深夜，楼道的灯忽明忽暗。陈默站在门口，先敲门，又退开半步。\n\n"
    "“你找谁？”门里有人问，声音压得很低。\n\n"
    "“老周让我来。”陈默把手里的信封抬了抬，没有递过去。\n\n"
    "门开了一条缝。对方只看了一眼信封，就把门重新关上。陈默没有走，靠在墙边数着雨声。\n\n"
    "第2章 码头\n\n"
    "码头的风比城里硬。陈默沿着水线走到第三排仓库，看见门缝里有光。\n\n"
    "他没有直接推门，而是绕到侧面，先听了半分钟。里面有人在搬箱子，脚步杂乱。\n\n"
    "“货到了没有？”一个沙哑的声音问。\n\n"
    "“到了。”另一个人答，“就是少了半箱。”\n\n"
    "陈默记下这句话，退回到阴影里。他知道现在不能进去，进去就再也说不清了。\n"
)


def wait_job(workflow: ChapterWorkflow, job_id: str, timeout: float = 120.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = workflow.get_job(job_id)
        if job["state"] not in ("RECEIVED", "BRIEFED", "CONTEXT_READY", "PLANNED", "DRAFTED",
                                "CHECKED", "REVISING", "FINAL_VALIDATED", "MEMORY_PREPARED", "COMMITTED"):
            return job
        time.sleep(0.2)
    raise AssertionError("作业未在超时内结束：" + json_dumps(workflow.get_job(job_id)))


class EndToEndTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="novel-agent-test-")
        self.ctx = AppContext(self.root)
        self.db = self.ctx.db
        self.db.set_config("generation", {**self.ctx.config_generation, "adapter": "mock",
                                          "mock_mode": "normal",
                                          "tested_context_tokens": 8192,
                                          "max_output_tokens": 2048})
        self.db.set_config("chapter", {**self.ctx.config_chapter, "target_chars": 1200,
                                       "soft_min_chars": 600, "soft_max_chars": 1600})
        self.memory = StoryMemory(self.ctx)
        self.style = StyleService(self.ctx)
        self.workflow = ChapterWorkflow(self.ctx)
        book = self.memory.create_book(
            "现代悬疑长篇，主角刑警陈默，故事在沿海小城，不要写超自然。", "雨夜码头")
        self.book_id = book["book"]["book_id"]

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def test_full_flow(self) -> None:
        sample_path = os.path.join(self.root, "sample.txt")
        with open(sample_path, "w", encoding="utf-8") as fh:
            fh.write(SAMPLE)
        with open(sample_path, "rb") as fh:
            imported = self.style.import_source(self.book_id, "sample.txt", fh.read())
        self.assertGreater(imported["chunks"], 1)

        candidate = self.style.rebuild_candidate(self.book_id)
        self.assertTrue(candidate["profile"]["core_rules"])
        trial = self.style.trial_write(self.book_id)
        self.assertTrue(trial["text"])
        snap = self.style.confirm(self.book_id, trial["profile_version"], trial["trial_id"],
                                 "op-1", candidate["profile"]["content_hash"])
        self.assertTrue(snap["snapshot"]["snapshot_id"])

        first = self.workflow.submit(self.book_id, "req-1", "去码头找人，先别揭穿。")
        job = wait_job(self.workflow, first["job"]["job_id"])
        self.assertEqual(job["state"], "DELIVERED", job)
        delivery = job["delivery"]
        self.assertEqual(delivery["chapter_no"], 1)
        self.assertGreater(len(delivery["body"]), 300)
        self.assertTrue(delivery["body"].startswith("第1章") is False)

        # 交付后不自动续写
        jobs_after = self.workflow.list_jobs(self.book_id)
        self.assertEqual(len(jobs_after), 1)

        book = self.memory.get_book(self.book_id)
        second = self.workflow.submit(self.book_id, "req-2", "第二天去警局复命，路上接到一个陌生电话。",
                                      book["memory_version"])
        job2 = wait_job(self.workflow, second["job"]["job_id"])
        self.assertEqual(job2["state"], "DELIVERED", job2)
        self.assertEqual(job2["delivery"]["chapter_no"], 2)
        chapters = self.memory.list_chapters(self.book_id)
        self.assertEqual([c["chapter_no"] for c in chapters], [1, 2])
        self.assertTrue(chapters[1]["continuity_note"])

        exported = self.memory.export_chapter(chapters[0]["chapter_id"], "txt")
        self.assertTrue(os.path.isfile(exported["path"]))

    def test_mock_is_labelled(self) -> None:
        from app.providers import probe_all
        probe = probe_all(self.db)
        self.assertTrue(probe["generation"].get("mock"))

    def test_source_revoke_blocks_writing(self) -> None:
        sample_path = os.path.join(self.root, "sample.txt")
        with open(sample_path, "wb") as fh:
            fh.write(SAMPLE.encode("utf-8"))
        imported = self.style.import_source(self.book_id, "sample.txt", SAMPLE.encode("utf-8"))
        candidate = self.style.rebuild_candidate(self.book_id)
        trial = self.style.trial_write(self.book_id)
        self.style.confirm(self.book_id, trial["profile_version"], trial["trial_id"], "op-1",
                           candidate["profile"]["content_hash"])
        self.style.revoke_source(self.book_id, imported["revision"]["source_revision_id"], "op-2")
        status = self.style.status(self.book_id)
        self.assertGreaterEqual(status["revocation_epoch"], 1)
        with self.assertRaises(Exception) as ctx:
            self.workflow.submit(self.book_id, "req-3", "继续查码头。")
        self.assertIn(getattr(ctx.exception, "code", ""), ("SNAPSHOT_INVALID", "STYLE_NOT_CONFIRMED"))


if __name__ == "__main__":
    unittest.main()
