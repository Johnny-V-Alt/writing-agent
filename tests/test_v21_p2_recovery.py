"""V2-REC-01/02：真实子进程崩溃窗口矩阵与修改/撤回和提交竞争。"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from app.config import AppContext
from app.story.memory import StoryMemory
from app.story.workflow import ChapterWorkflow
from app.style.service import StyleService
from app.util import json_loads

SAMPLE = (
    "第1章 雨夜\n\n雨从傍晚下到深夜，楼道的灯忽明忽暗。陈默站在门口，先敲门，又退开半步。\n\n"
    "“你找谁？”门里有人问，声音压得很低。\n\n“老周让我来。”陈默把手里的信封抬了抬，没有递过去。\n\n"
    "第2章 码头\n\n码头的风比城里硬。陈默沿着水线走到第三排仓库，看见门缝里有光。\n"
)
TERMINAL = {"DELIVERED", "NEEDS_CLARIFICATION", "PAUSED_RESOURCE", "NEEDS_RECOVERY", "CANCELLED"}
PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHILD = os.path.join(PROJECT, "tests", "_crash_child.py")


def wait_job(workflow: ChapterWorkflow, job_id: str, timeout: float = 60.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = workflow.get_job(job_id)
        if job["state"] in TERMINAL:
            return job
        time.sleep(0.1)
    raise AssertionError("作业超时")


class _Case(unittest.TestCase):
    root: str

    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="novel-agent-rec-")
        self.ctx = AppContext(self.root)
        self.db = self.ctx.db
        self.memory = StoryMemory(self.ctx)
        self.style = StyleService(self.ctx)
        book = self.memory.create_book("现代悬疑长篇，主角刑警陈默，沿海小城。", "雨夜码头")
        self.book_id = book["book"]["book_id"]
        imported = self.style.import_source(self.book_id, "sample.txt", SAMPLE.encode("utf-8"))
        self.revision_id = imported["revision"]["source_revision_id"]
        candidate = self.style.rebuild_candidate(self.book_id)
        trial = self.style.trial_write(self.book_id)
        self.style.confirm(self.book_id, trial["profile_version"], trial["trial_id"], "op-confirm",
                           candidate["profile"]["content_hash"])

    def tearDown(self) -> None:
        self.db.close()
        shutil.rmtree(self.root, ignore_errors=True)

    def _configure(self, mode: str = "normal") -> None:
        self.db.set_config("generation", {**self.ctx.config_generation, "adapter": "mock",
                                          "mock_mode": mode, "tested_context_tokens": 8192,
                                          "max_output_tokens": 2048})
        self.db.set_config("chapter", {**self.ctx.config_chapter, "target_chars": 1000,
                                       "soft_min_chars": 500, "soft_max_chars": 1400})

    def _run_child(self, at: str, request_id: str) -> subprocess.CompletedProcess:
        env = {**os.environ,
               "NOVEL_DATA_ROOT": self.root,
               "NOVEL_BOOK_ID": self.book_id,
               "NOVEL_REQUEST_ID": request_id,
               "CRASH_AT": at,
               "PYTHONPATH": PROJECT}
        env.pop("NOVEL_AGENT_FAULT_POINT", None)
        return subprocess.run([sys.executable, CHILD], cwd=PROJECT, env=env,
                              capture_output=True, text=True, timeout=180)

    def _reopen(self) -> ChapterWorkflow:
        self.db.close()
        self.ctx = AppContext(self.root)
        self.db = self.ctx.db
        self.memory = StoryMemory(self.ctx)
        self.style = StyleService(self.ctx)
        return ChapterWorkflow(self.ctx)

    def _outbox_body(self, job_id: str) -> str:
        row = self.db.q1("SELECT payload_json,status FROM delivery_outbox WHERE job_id=?", (job_id,))
        self.assertIsNotNone(row)
        payload = json_loads(row["payload_json"], {})
        self.assertEqual(row["status"], "delivered")
        return payload["body"]

    def _chapter_count(self) -> int:
        return int(self.db.q1("SELECT COUNT(*) AS n FROM chapters WHERE book_id=?",
                              (self.book_id,))["n"])


class RecoveryCrashWindowTest(_Case):
    def test_rec01_real_crash_windows_recover_from_artifacts(self) -> None:
        """V2-REC-01：DRAFTED/REVISING/FINAL_VALIDATED/MEMORY_PREPARED/提交后/DELIVERED 子进程中断可恢复。"""
        cases = [
            ("DRAFTED", "normal", "DRAFTED", 9),
            ("revising", "revise_once", "REVISING", 17),
            ("FINAL_VALIDATED", "normal", "FINAL_VALIDATED", 9),
            ("memory_prepared", "normal", "MEMORY_PREPARED", 17),
            ("after_commit", "normal", "COMMITTED", 17),
            ("DELIVERED", "normal", "DELIVERED", 9),
        ]
        for index, (at, mode, expect_state, expect_code) in enumerate(cases):
            if index:
                self.setUp()
            name = at
            try:
                self._configure(mode)
                request_id = f"req-rec-{index}"
                proc = self._run_child(at, request_id)
                self.assertEqual(proc.returncode, expect_code,
                                 f"{name}: 子进程未按预期中断 rc={proc.returncode} err={proc.stderr[-800:]}")
                row = self.db.q1("SELECT * FROM jobs WHERE book_id=? AND request_id=?",
                                 (self.book_id, request_id))
                self.assertIsNotNone(row, name)
                self.assertEqual(row["state"], expect_state, f"{name}: 中断时状态")
                crashed_calls = int(row["generation_calls_used"] or 0)
                crashed_rounds = int(row["revision_rounds_used"] or 0)
                if expect_state == "REVISING":
                    self.assertEqual(crashed_rounds, 1)

                workflow = self._reopen()
                job_id = row["job_id"]
                if at != "after_commit":
                    resumed = workflow.resume(job_id)
                    self.assertIn("job", resumed)
                job = wait_job(workflow, job_id)
                self.assertEqual(job["state"], "DELIVERED", f"{name}: 恢复后应交付")
                self.assertEqual(self._chapter_count(), 1, f"{name}: 不允许重复章节")
                body = self._outbox_body(job_id)
                chapter = self.db.q1("SELECT body,memory_version FROM chapters WHERE book_id=?",
                                     (self.book_id,))
                self.assertEqual(chapter["body"], body, f"{name}: 章节与 outbox 同一正文")
                self.assertEqual(chapter["memory_version"], 1, f"{name}: 版本 CAS 只前进一次")
                final_calls = int(workflow.get_job(job_id)["generation_calls"]["used"] or 0)
                self.assertGreaterEqual(final_calls, crashed_calls, f"{name}: 调用次数不得重置")
                final_rounds = int(workflow.get_job(job_id)["revision_rounds_used"] or 0)
                self.assertGreaterEqual(final_rounds, crashed_rounds, f"{name}: 修订轮数不得重置")
                if expect_state == "REVISING":
                    self.assertEqual(final_rounds, 1)
                    self.assertIn("修订标记", body)
                if name == "DELIVERED":
                    self.assertIn("已提交", workflow.resume(job_id).get("note", ""))
                    self.assertEqual(self._chapter_count(), 1)
            finally:
                self.db.close()
                shutil.rmtree(self.root, ignore_errors=True)


class CommitRaceTest(_Case):
    def _submit_with_blocked_extract(self, request_id: str):
        """让作业停在事实抽取处，父进程借此制造真实的时间竞争。"""
        started = threading.Event()
        release = threading.Event()
        original = ChapterWorkflow._extract

        def blocking(self, *args, **kwargs):
            started.set()
            self_ctx = args[0] if args else self
            del self_ctx
            release.wait(60)
            return original(self, *args, **kwargs)

        patcher = patch.object(ChapterWorkflow, "_extract", blocking)
        patcher.start()
        workflow = ChapterWorkflow(self.ctx)
        submitted = workflow.submit(self.book_id, request_id, "去码头找人，先别揭穿。")
        job_id = submitted["job"]["job_id"]
        self.assertTrue(started.wait(60), "作业未到达事实抽取窗口")
        return workflow, job_id, release, patcher

    def test_rec02_user_correction_during_writing_blocks_stale_commit(self) -> None:
        """V2-REC-02：写作期间用户修正抬高记忆版本，提交门禁拒绝过期提交，不写半章正史。"""
        self._configure("normal")
        workflow, job_id, release, patcher = self._submit_with_blocked_extract("req-race-1")
        # 写作进行中用户改设定：记忆版本立即抬高
        self.memory.correct_story(self.book_id, "陈默已经离开码头，回警局了。")
        self.assertEqual(int(self.db.q1("SELECT memory_version FROM books WHERE book_id=?",
                                        (self.book_id,))["memory_version"]), 1)
        release.set()
        patcher.stop()
        job = wait_job(workflow, job_id)
        self.assertEqual(job["state"], "NEEDS_RECOVERY")
        error = json_loads(self.db.q1("SELECT error_json FROM jobs WHERE job_id=?",
                                      (job_id,))["error_json"], {})
        self.assertEqual(error.get("code"), "VERSION_STALE")
        self.assertEqual(self._chapter_count(), 0, "过期提交不得写入正史章")
        self.assertEqual(self.db.q1("SELECT COUNT(*) AS n FROM delivery_outbox WHERE job_id=?",
                                    (job_id,))["n"], 0)

    def test_rec02_revoke_mid_write_blocks_delivery(self) -> None:
        """V2-REC-02：样文在写作中途被撤回，提交门禁使快照失效，正文不交付。"""
        self._configure("normal")
        workflow, job_id, release, patcher = self._submit_with_blocked_extract("req-race-2")
        self.style.revoke_source(self.book_id, self.revision_id, "op-revoke-mid")
        release.set()
        patcher.stop()
        job = wait_job(workflow, job_id)
        self.assertEqual(job["state"], "NEEDS_RECOVERY")
        error = json_loads(self.db.q1("SELECT error_json FROM jobs WHERE job_id=?",
                                      (job_id,))["error_json"], {})
        self.assertEqual(error.get("code"), "SNAPSHOT_INVALID")
        self.assertEqual(self._chapter_count(), 0)


if __name__ == "__main__":
    unittest.main()
