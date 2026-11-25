"""T22：运行工具在隔离数据根 + Provider stub 下的流程、类型、权限与错误路径。

真实两章 EFFECT 需要 T17:EFFECT 先通过；本文件只用 mock 证明流程与停止重放，
stub 结果固定标 stub_flow_only，不冒充真实效果。
"""
from __future__ import annotations

import shutil
import tempfile
import time
import unittest

from app.config import AppContext
from app.errors import AppError
from app.story.memory import StoryMemory
from app.story.workflow import ChapterWorkflow
from app.style.service import StyleService
from app.util import sha256_text
from tools.v3_run_two_chapters import META_WORDS, RealRunReport, run_two_chapters

STUB_ROUTE = {
    "profile_id": "mock:t22",
    "adapter": "mock",
    "model": "mock-deterministic",
    "execution_location": "local",
    "run_kind": "stub",
    "qualified": False,
}

UNQUALIFIED_REAL = {
    "profile_id": "ollama:qwen2.5:7b",
    "adapter": "ollama",
    "model": "qwen2.5:7b",
    "endpoint": "http://127.0.0.1:11434",
    "execution_location": "local",
    "run_kind": "local_real",
    "qualified": False,
}


class ToolContractTest(unittest.TestCase):
    def test_rejects_formal_root(self) -> None:
        root = tempfile.mkdtemp(prefix="novel-agent-t22-formal-")
        try:
            with self.assertRaises(PermissionError):
                run_two_chapters([STUB_ROUTE], root)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_rejects_bad_route_type(self) -> None:
        root = tempfile.mkdtemp(prefix="novel-agent-_devtest-t22-")
        try:
            with self.assertRaises(TypeError):
                run_two_chapters("not-a-list", root)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_unqualified_route_is_effect_blocked_and_never_runs(self) -> None:
        root = tempfile.mkdtemp(prefix="novel-agent-_devtest-t22-")
        try:
            report = run_two_chapters([UNQUALIFIED_REAL], root)
            self.assertIsInstance(report, RealRunReport)
            payload = report.to_dict()
            self.assertEqual(payload["status"], "effect_blocked")
            self.assertFalse(payload["real_effect"])
            self.assertEqual(payload["chapters"], [])
            self.assertEqual(payload["checks"]["T22.C3"]["status"], "pass")
            self.assertIn("未通过资格门", payload["blocked_reason"])
            ctx = AppContext(root)
            self.assertEqual(int(ctx.db.q1("SELECT COUNT(*) AS n FROM jobs")["n"]), 0)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_stub_alone_never_counts_as_real(self) -> None:
        root = tempfile.mkdtemp(prefix="novel-agent-_devtest-t22-")
        try:
            report = run_two_chapters([STUB_ROUTE, UNQUALIFIED_REAL], root)
            self.assertEqual(report.status, "stub_flow_only")
            self.assertFalse(report.real_effect)
            self.assertEqual(report.run_kind, "stub")
            self.assertIn("不构成真实效果", report.blocked_reason)
            self.assertEqual(report.provider["run_kind"], "stub")
        finally:
            shutil.rmtree(root, ignore_errors=True)


class StubTwoChapterFlowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.root = tempfile.mkdtemp(prefix="novel-agent-_devtest-t22-")
        cls.report = run_two_chapters([STUB_ROUTE], cls.root)
        cls.payload = cls.report.to_dict()

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.root, ignore_errors=True)

    def test_two_chapters_pass_program_gates(self) -> None:
        self.assertEqual(self.payload["status"], "stub_flow_only")
        self.assertEqual(len(self.payload["chapters"]), 2)
        for chapter in self.payload["chapters"]:
            self.assertEqual(chapter["state"], "DELIVERED")
            self.assertTrue(chapter["passed"], chapter)
            self.assertGreaterEqual(chapter["chars"], 300)
            self.assertLessEqual(chapter["chars"], 2000)
            self.assertEqual(chapter["readability"]["meta_hits"], [])
        self.assertEqual([c["chapter_no"] for c in self.payload["chapters"]], [1, 2])
        self.assertEqual(self.payload["checks"]["T22.C1"]["status"], "NOT_RUN")
        self.assertFalse(self.payload["real_effect"])

    def test_replay_after_restart_adds_nothing(self) -> None:
        replay = self.payload["replay"]
        self.assertTrue(replay["passed"], replay)
        self.assertTrue(replay["idempotent"])
        self.assertTrue(replay["same_job"])
        self.assertEqual(replay["new_calls"], 0)
        self.assertEqual(replay["new_chapters"], 0)
        self.assertTrue(replay["first_body_unchanged"])
        self.assertEqual(replay["counts_before"], replay["counts_after"])
        self.assertEqual(self.payload["checks"]["T22.C2"]["status"], "pass")

    def test_stored_text_has_no_editing_meta_and_matches_hash(self) -> None:
        ctx = AppContext(self.root)
        rows = ctx.db.q("SELECT chapter_no,body,body_hash FROM chapters ORDER BY chapter_no")
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(sha256_text(row["body"]), row["body_hash"])
            for word in META_WORDS:
                self.assertNotIn(word, row["body"], word)
        book = ctx.db.q1("SELECT style_snapshot_id FROM books")
        self.assertIsNone(book["style_snapshot_id"], "development_test 确认不得写正式指针")
        self.assertEqual(self.payload["provider"]["snapshot_kind"], "development_test")
        self.assertFalse(self.payload["provider"]["real_effect"])


class FirstChapterFailureTest(unittest.TestCase):
    def test_failed_first_chapter_never_writes_second(self) -> None:
        root = tempfile.mkdtemp(prefix="novel-agent-_devtest-t22-")
        try:
            route = {**STUB_ROUTE, "mock_mode": "timeout"}
            report = run_two_chapters([route], root)
            self.assertEqual(report.status, "flow_failed")
            self.assertEqual(len(report.chapters), 1)
            self.assertFalse(report.chapters[0]["passed"])
            ctx = AppContext(root)
            self.assertEqual(int(ctx.db.q1("SELECT COUNT(*) AS n FROM jobs")["n"]), 1)
            self.assertEqual(int(ctx.db.q1("SELECT COUNT(*) AS n FROM chapters")["n"]), 0)
            self.assertEqual(report.checks["T22.C2"]["status"], "NOT_RUN")
        finally:
            shutil.rmtree(root, ignore_errors=True)


class SnapshotWiringTest(unittest.TestCase):
    """显式 development_test 快照只允许开发根，且不写正式指针。"""

    def test_explicit_snapshot_rejected_in_formal_root(self) -> None:
        root = tempfile.mkdtemp(prefix="novel-agent-t22-formal-")
        try:
            ctx = AppContext(root)
            book_id = StoryMemory(ctx).create_book("写一个修理铺的傍晚。", "修理铺")["book"]["book_id"]
            with self.assertRaises(AppError) as caught:
                ChapterWorkflow(ctx).submit(book_id, "t22-formal-1", "写下一章的开头。",
                                            style_snapshot_id="ss-any")
            self.assertEqual(caught.exception.code, "VALIDATION_ERROR")
            self.assertIn("development_test 数据根", caught.exception.user_message)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_unknown_snapshot_rejected_in_dev_root(self) -> None:
        root = tempfile.mkdtemp(prefix="novel-agent-_devtest-t22-")
        try:
            ctx = AppContext(root)
            book_id = StoryMemory(ctx).create_book("写一个修理铺的傍晚。", "修理铺")["book"]["book_id"]
            with self.assertRaises(AppError) as caught:
                ChapterWorkflow(ctx).submit(book_id, "t22-dev-1", "写下一章的开头。",
                                            style_snapshot_id="ss-missing")
            self.assertEqual(caught.exception.code, "SNAPSHOT_INVALID")
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_dev_confirm_alone_stays_locked_without_explicit_snapshot(self) -> None:
        root = tempfile.mkdtemp(prefix="novel-agent-_devtest-t22-")
        try:
            ctx = AppContext(root)
            style = StyleService(ctx)
            book_id = StoryMemory(ctx).create_book("修表匠在傍晚接待拿旧收音机的年轻人。",
                                                  "修理铺")["book"]["book_id"]
            style.import_source(book_id, "s.txt",
                                "雨从傍晚下到深夜。陈默站在门口，先敲门，又退开半步。".encode("utf-8"))
            profile = style.rebuild_candidate(book_id)["profile"]
            snap = style.confirm_candidate(profile["content_hash"], "t22-wire-1",
                                           "development_test", book_id=book_id,
                                           profile_version=int(profile["version"]))["snapshot"]
            self.assertEqual(snap["status"], "development_test")
            with self.assertRaises(AppError) as caught:
                ChapterWorkflow(ctx).submit(book_id, "t22-locked-1", "写下一章的开头。")
            self.assertEqual(caught.exception.code, "STYLE_NOT_CONFIRMED")
            accepted = ChapterWorkflow(ctx).submit(book_id, "t22-open-1", "写下一章的开头。",
                                                   style_snapshot_id=snap["snapshot_id"])
            self.assertFalse(accepted["idempotent"])
            job = ctx.db.q1("SELECT style_snapshot_id FROM jobs WHERE job_id=?",
                            (accepted["job"]["job_id"],))
            self.assertEqual(job["style_snapshot_id"], snap["snapshot_id"])
            deadline = time.time() + 60
            while time.time() < deadline:
                row = ctx.db.q1("SELECT state FROM jobs WHERE job_id=?",
                                (accepted["job"]["job_id"],))
                if row["state"] in ("DELIVERED", "FAILED", "BLOCKED", "CANCELLED",
                                    "NEEDS_RECOVERY"):
                    break
                time.sleep(0.2)
        finally:
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
