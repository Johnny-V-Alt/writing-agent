"""A real writer may not turn Mock verifier answers into factual receipts."""
from __future__ import annotations

import shutil
import tempfile
import unittest
from unittest.mock import patch

from app.config import AppContext
from app.errors import AppError
from app.story.memory import StoryMemory
from app.story.workflow import ChapterWorkflow
from app.style.service import StyleService
from app.util import json_dumps


SAMPLE = ("雨从傍晚下到深夜，楼道的灯忽明忽暗。陈默站在门口，先敲门，又退开半步。\n\n"
          "“你找谁？”门里有人问，声音压得很低。\n\n“老周让我来。”陈默抬起信封，没有递过去。\n\n"
          "门开了一条缝。对方看过信封，又把门关上。陈默没有走，靠在墙边数着雨声。\n\n"
          "码头的风比城里硬。陈默沿水线走到第三排仓库，看见门缝有光。他绕到侧面，先听半分钟。")


class MixedRouteTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="novel-v31-mixed-")
        self.ctx = AppContext(self.root)
        self.db = self.ctx.db
        self.base = {**self.ctx.config_generation, "adapter": "mock", "tested_context_tokens": 8192,
                     "max_output_tokens": 2048, "mock_mode": "normal"}
        self.db.set_config("generation", self.base)
        self.db.set_config("chapter", {**self.ctx.config_chapter, "target_chars": 1000,
                                     "soft_min_chars": 500, "soft_max_chars": 1400})
        self.book = StoryMemory(self.ctx).create_book("现代悬疑，主角陈默，沿海小城，第三人称限知。", "混搭门测试")["book"]["book_id"]
        style = StyleService(self.ctx)
        style.import_source(self.book, "synthetic.txt", SAMPLE.encode("utf-8"))
        candidate = style.rebuild_candidate(self.book)
        trial = style.trial_write(self.book)
        style.confirm(self.book, trial["profile_version"], trial["trial_id"], "fixture-confirm",
                      candidate["profile"]["content_hash"])
        self.workflow = ChapterWorkflow(self.ctx)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def configure_routes(self, verifier="mock"):
        writer = {**self.base, "adapter": "openai_compatible", "endpoint": "https://example.invalid",
                  "execution_location": "remote", "model": "real-writer"}
        check = {**self.base, "adapter": verifier, "model": "verifier"}
        self.db.set_config("generation", {**writer, "profiles": {"writer": writer, "verifier": check,
            "style": self.base}, "roles": {"writer": ["writer"], "verifier": ["verifier"],
                                            "style_analyzer": ["style"]}})

    def pending(self):
        with patch.object(self.workflow, "_start"):
            result = self.workflow.submit(self.book, "request-1", "去码头找人，先不要揭穿。")
        return self.db.q1("SELECT * FROM jobs WHERE job_id=?", (result["job"]["job_id"],))

    def test_submit_rejects_real_writer_mock_verifier_before_any_job_or_call(self):
        self.configure_routes()
        with patch("app.story.workflow.get_generation") as factory:
            with self.assertRaises(AppError) as caught:
                self.workflow.submit(self.book, "request-1", "去码头找人，先不要揭穿。")
        self.assertEqual(caught.exception.code, "MODEL_ROLE_UNAVAILABLE")
        factory.assert_not_called()
        self.assertFalse(self.db.q("SELECT job_id FROM jobs"))

    def test_actual_mock_verifier_call_is_rejected_before_spending_job_budget(self):
        job = self.pending()
        self.configure_routes()
        with patch("app.providers.mock.MockProvider.generate") as generate:
            with self.assertRaises(AppError) as caught:
                self.workflow._call("memory_verify", {"body": "陈默杀死了老周。", "claims": []}, job)
        self.assertEqual(caught.exception.code, "MODEL_ROLE_UNAVAILABLE")
        generate.assert_not_called()
        self.assertEqual(self.db.q1("SELECT generation_calls_used FROM jobs WHERE job_id=?",
                                   (job["job_id"],))["generation_calls_used"], 0)

    def test_resume_rejects_before_starting_or_changing_checkpoint(self):
        job = self.pending()
        self.db.execute("UPDATE jobs SET state='NEEDS_RECOVERY',checkpoint_json=? WHERE job_id=?",
                        (json_dumps({"resume_state": "DRAFTED"}), job["job_id"]))
        before = dict(self.db.q1("SELECT * FROM jobs WHERE job_id=?", (job["job_id"],)))
        self.configure_routes()
        with patch.object(self.workflow, "_start") as start:
            with self.assertRaises(AppError) as caught:self.workflow.resume(job["job_id"])
        self.assertEqual(caught.exception.code, "MODEL_ROLE_UNAVAILABLE")
        start.assert_not_called()
        self.assertEqual(dict(self.db.q1("SELECT * FROM jobs WHERE job_id=?", (job["job_id"],))), before)

    def test_direct_execute_of_interrupted_job_is_also_rejected(self):
        job = self.pending()
        self.configure_routes()
        with patch("app.story.workflow.get_generation") as factory:
            with self.assertRaises(AppError) as caught:self.workflow.execute(job["job_id"])
        self.assertEqual(caught.exception.code, "MODEL_ROLE_UNAVAILABLE")
        factory.assert_not_called()
        self.assertEqual(self.workflow._load(job["job_id"])["state"], "RECEIVED")

    def test_all_mock_engineering_flow_and_delivered_replay_remain_available(self):
        job = self.pending()
        self.workflow.execute(job["job_id"])
        delivered = self.workflow.get_job(job["job_id"])
        self.assertEqual(delivered["state"], "DELIVERED")
        before = {"jobs": len(self.db.q("SELECT job_id FROM jobs")),
                  "chapters": len(self.db.q("SELECT chapter_id FROM chapters")),
                  "calls": self.workflow._load(job["job_id"])["generation_calls_used"]}
        self.configure_routes()
        with patch("app.story.workflow.get_generation") as factory:
            replay = self.workflow.submit(self.book, "request-1", "去码头找人，先不要揭穿。")
            resumed = self.workflow.resume(job["job_id"])
        factory.assert_not_called()
        self.assertTrue(replay["idempotent"])
        self.assertEqual(resumed["job"]["state"], "DELIVERED")
        self.assertEqual(before, {"jobs": len(self.db.q("SELECT job_id FROM jobs")),
            "chapters": len(self.db.q("SELECT chapter_id FROM chapters")),
            "calls": self.workflow._load(job["job_id"])["generation_calls_used"]})

    def test_all_real_routes_can_enter_when_qualification_gate_passes(self):
        self.configure_routes(verifier="openai_compatible")
        with patch("app.providers.registry.require_qualification", return_value={"qualified": True}) as gate, \
             patch.object(self.workflow, "_start") as start:
            result = self.workflow.submit(self.book, "request-1", "去码头找人，先不要揭穿。")
        gate.assert_called_once_with(self.db, "memory_verify")
        start.assert_called_once()
        self.assertEqual(result["job"]["state"], "RECEIVED")


if __name__ == "__main__":
    unittest.main()
