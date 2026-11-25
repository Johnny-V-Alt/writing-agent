"""A/B 关键行为与故障注入测试（模拟 Provider）。"""
from __future__ import annotations

import os
import shutil
import tempfile
import time
import unittest

from app.config import AppContext
from app.errors import AppError
from app.providers import get_generation
from app.providers.base import GenerateRequest
from app.prompts import build_messages
from app.story.memory import StoryMemory
from app.story.workflow import ChapterWorkflow
from app.style.service import StyleService
from app.util import json_dumps

SAMPLE = (
    "第1章 雨夜\n\n雨从傍晚下到深夜，楼道的灯忽明忽暗。陈默站在门口，先敲门，又退开半步。\n\n"
    "“你找谁？”门里有人问，声音压得很低。\n\n“老周让我来。”陈默把手里的信封抬了抬，没有递过去。\n\n"
    "门开了一条缝。对方只看了一眼信封，就把门重新关上。陈默没有走，靠在墙边数着雨声。\n\n"
    "第2章 码头\n\n码头的风比城里硬。陈默沿着水线走到第三排仓库，看见门缝里有光。\n\n"
    "他没有直接推门，而是绕到侧面，先听了半分钟。里面有人在搬箱子，脚步杂乱。\n"
)


def wait_job(workflow: ChapterWorkflow, job_id: str, timeout: float = 60.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = workflow.get_job(job_id)
        if job["state"] not in ("RECEIVED", "BRIEFED", "CONTEXT_READY", "PLANNED", "DRAFTED",
                                "CHECKED", "REVISING", "FINAL_VALIDATED", "MEMORY_PREPARED", "COMMITTED"):
            return job
        time.sleep(0.2)
    raise AssertionError("作业超时：" + json_dumps(workflow.get_job(job_id)))


class BehaviourTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="novel-agent-flow-")
        self.ctx = AppContext(self.root)
        self.db = self.ctx.db
        self.db.set_config("generation", {**self.ctx.config_generation, "adapter": "mock",
                                          "mock_mode": "normal", "tested_context_tokens": 8192,
                                          "max_output_tokens": 2048})
        self.db.set_config("chapter", {**self.ctx.config_chapter, "target_chars": 1000,
                                       "soft_min_chars": 500, "soft_max_chars": 1400})
        self.memory = StoryMemory(self.ctx)
        self.style = StyleService(self.ctx)
        self.workflow = ChapterWorkflow(self.ctx)
        book = self.memory.create_book("现代悬疑长篇，主角刑警陈默，沿海小城，不要写超自然。", "雨夜码头")
        self.book_id = book["book"]["book_id"]
        self._confirm_style()

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def _confirm_style(self) -> None:
        imported = self.style.import_source(self.book_id, "sample.txt", SAMPLE.encode("utf-8"))
        self.revision_id = imported["revision"]["source_revision_id"]
        candidate = self.style.rebuild_candidate(self.book_id)
        trial = self.style.trial_write(self.book_id)
        self.snapshot = self.style.confirm(self.book_id, trial["profile_version"], trial["trial_id"],
                                          "op-confirm", candidate["profile"]["content_hash"])

    # ---------- A ----------
    def test_style_reuse_is_detected(self) -> None:
        chunk = self.db.q1("SELECT text FROM chunks WHERE book_id=? AND retrieval_eligible=1", (self.book_id,))
        reuse = self.style.check_style_reuse(self.book_id, "他停在门口。" + chunk["text"][-40:])
        self.assertTrue(reuse["findings"])
        self.assertIn(reuse["findings"][0]["severity"], ("major", "minor"))

    def test_revoked_source_not_retrieved(self) -> None:
        self.style.revoke_source(self.book_id, self.revision_id, "op-revoke")
        status = self.style.status(self.book_id)
        self.assertTrue(all(s["revoked"] or s["chunk_count"] == 0 for s in status["sources"]))
        self.assertGreaterEqual(status["revocation_epoch"], 1)

    def test_duplicate_import_not_double_counted(self) -> None:
        again = self.style.import_source(self.book_id, "sample.txt", SAMPLE.encode("utf-8"))
        self.assertTrue(again["deduplicated"])
        count = self.db.q1("SELECT COUNT(*) AS n FROM source_revisions WHERE book_id=? AND status!='revoked'",
                           (self.book_id,))["n"]
        self.assertEqual(count, 1)

    # ---------- B ----------
    def test_brief_separates_must_and_must_not(self) -> None:
        provider = get_generation(self.db)
        payload = {"user_text": "去码头找人，先别揭穿。", "settings": self.memory.get_book(self.book_id),
                   "boundaries": [], "job_id": "test"}
        result = provider.generate(GenerateRequest(stage="brief", messages=build_messages("brief", payload),
                                                   payload=payload, response_mode="json"))
        self.assertTrue(result.parsed["must_happen"])
        self.assertTrue(result.parsed["must_not_happen"])
        self.assertIn("别揭穿", result.parsed["must_not_happen"][0]["description"])

    def test_unauthorized_high_impact_downgraded(self) -> None:
        book = self.db.q1("SELECT * FROM books WHERE book_id=?", (self.book_id,))
        auth = self.memory.authorization_check(book, "这章推进剧情，保持节奏。",
                                               {"scenes": [{"scene_summary": "主角死亡"}]}, {})
        self.assertEqual(auth["decision"], "downgrade")
        self.assertNotIn("死亡", auth["plan_text"])
        self.assertIn("重伤", auth["plan_text"])

    def test_dead_character_reentry_needs_clarification(self) -> None:
        self.db.execute(
            "INSERT INTO canon_facts(fact_id,book_id,subject_id,predicate,value_json,epistemic,"
            "knowledge_holder,status,source_json,confidence,created_at,superseded_by,version)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("cf-dead", self.book_id, "ch-1", "condition", json_dumps({"status": "死亡"}),
             "objective", None, "active", json_dumps({"type": "test"}), 1.0, "2026-01-01T00:00:00+08:00", None, 1))
        self.db.execute("INSERT INTO character_states(character_id,book_id,name,aliases_json,state_json,version,"
                        "status,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                        ("ch-1", self.book_id, "陈默", "[]", "{}", 1, "active", "2026-01-01T00:00:00+08:00"))
        book = self.db.q1("SELECT * FROM books WHERE book_id=?", (self.book_id,))
        auth = self.memory.authorization_check(book, "让陈默回来继续查案。", {"scenes": []}, {})
        self.assertEqual(auth["decision"], "clarify")
        self.assertTrue(auth["question"]["question_id"])

    def test_invalid_evidence_rejected(self) -> None:
        delta = {"operations": [{"op": "add", "entity_type": "story_event", "target_id": "ev-x",
                                 "after": {"description": "不存在的事件"},
                                 "evidence": [{"text": "正文里没有这句话", "start": 0, "end": 8}]}]}
        out = self.memory.validate_delta("陈默走进码头。", delta)
        self.assertEqual(out["operations"], [])
        self.assertTrue(out["rejected"])

    def test_commit_version_conflict(self) -> None:
        from app.errors import AppError

        with self.assertRaises(AppError) as ctx:
            self.memory.commit_chapter(self.book_id, 99, "第1章", "正文", {}, {"operations": []},
                                       self.snapshot["snapshot"]["snapshot_id"], "", {}, "req-x", "job-x")
        self.assertEqual(ctx.exception.code, "VERSION_STALE")

    def test_idempotency_conflict(self) -> None:
        self.workflow.submit(self.book_id, "req-same", "去码头找人。")
        with self.assertRaises(AppError) as ctx:
            self.workflow.submit(self.book_id, "req-same", "换个完全不同的指引。")
        self.assertEqual(ctx.exception.code, "IDEMPOTENCY_CONFLICT")

    def test_truncation_does_not_deliver(self) -> None:
        self.db.set_config("generation", {**self.ctx.config_generation, "adapter": "mock",
                                          "mock_mode": "truncate", "tested_context_tokens": 8192,
                                          "max_output_tokens": 2048})
        submitted = self.workflow.submit(self.book_id, "req-trunc", "去码头找人，先别揭穿。")
        job = wait_job(self.workflow, submitted["job"]["job_id"])
        self.assertNotEqual(job["state"], "DELIVERED")
        self.assertIsNone(job["delivery"])
        self.assertEqual(self.db.q1("SELECT COUNT(*) AS n FROM chapters WHERE book_id=?",
                                    (self.book_id,))["n"], 0)

    def test_invalid_json_does_not_deliver(self) -> None:
        self.db.set_config("generation", {**self.ctx.config_generation, "adapter": "mock",
                                          "mock_mode": "invalid_json", "tested_context_tokens": 8192,
                                          "max_output_tokens": 2048})
        submitted = self.workflow.submit(self.book_id, "req-badjson", "去码头找人。")
        job = wait_job(self.workflow, submitted["job"]["job_id"])
        self.assertNotEqual(job["state"], "DELIVERED")
        self.assertIsNone(job["delivery"])

    def test_timeout_pauses_for_resource(self) -> None:
        self.db.set_config("generation", {**self.ctx.config_generation, "adapter": "mock",
                                          "mock_mode": "timeout", "tested_context_tokens": 8192,
                                          "max_output_tokens": 2048})
        submitted = self.workflow.submit(self.book_id, "req-timeout", "去码头找人。")
        job = wait_job(self.workflow, submitted["job"]["job_id"])
        self.assertEqual(job["state"], "PAUSED_RESOURCE", job)
        self.assertTrue(job["error"]["retryable"])

    def test_local_only_blocks_unknown_execution(self) -> None:
        self.db.set_config("privacy", {"mode": "local_only"})
        self.db.set_config("generation", {"adapter": "ollama", "endpoint": "http://127.0.0.1:11434",
                                          "model": "qwen2.5:7b", "execution_location": "unknown",
                                          "tested_context_tokens": 8192, "max_output_tokens": 2048})
        provider = get_generation(self.db)
        payload = {"user_text": "测试", "job_id": "x"}
        with self.assertRaises(AppError) as ctx:
            provider.generate(GenerateRequest(stage="brief", messages=build_messages("brief", payload),
                                              payload=payload, response_mode="json"))
        self.assertEqual(ctx.exception.code, "EGRESS_DENIED")
        log = self.db.q1("SELECT decision FROM egress_log WHERE provider_id='ollama' ORDER BY created_at DESC")
        self.assertEqual(log["decision"], "deny")

    def test_restart_keeps_history(self) -> None:
        submitted = self.workflow.submit(self.book_id, "req-persist", "去码头找人，先别揭穿。")
        job = wait_job(self.workflow, submitted["job"]["job_id"])
        self.assertEqual(job["state"], "DELIVERED")
        ctx2 = AppContext(self.root)
        memory2 = StoryMemory(ctx2)
        chapters = memory2.list_chapters(self.book_id)
        self.assertEqual(len(chapters), 1)
        self.assertEqual(chapters[0]["title"], job["delivery"]["title"])
        self.assertEqual(memory2.get_book(self.book_id)["memory_version"], 1)

    def test_outbox_replayed_after_crash(self) -> None:
        submitted = self.workflow.submit(self.book_id, "req-crash", "去码头找人。")
        job = wait_job(self.workflow, submitted["job"]["job_id"])
        self.assertEqual(job["state"], "DELIVERED")
        delivery_id = job["delivery"]["delivery_id"]
        with self.db.transaction() as conn:
            conn.execute("UPDATE delivery_outbox SET status='pending' WHERE delivery_id=?", (delivery_id,))
            conn.execute("UPDATE jobs SET state='COMMITTED' WHERE job_id=?", (job["job_id"],))
        ctx2 = AppContext(self.root)
        ChapterWorkflow(ctx2)  # 启动即重放
        job2 = ChapterWorkflow(ctx2).get_job(job["job_id"])
        self.assertEqual(job2["state"], "DELIVERED")
        row = ctx2.db.q1("SELECT status FROM delivery_outbox WHERE delivery_id=?", (delivery_id,))
        self.assertEqual(row["status"], "delivered")
        self.assertEqual(len(StoryMemory(ctx2).list_chapters(self.book_id)), 1)

    def test_no_calls_after_delivery(self) -> None:
        submitted = self.workflow.submit(self.book_id, "req-idle", "去码头找人。")
        job = wait_job(self.workflow, submitted["job"]["job_id"])
        self.assertEqual(job["state"], "DELIVERED")
        calls = self.db.q1("SELECT COUNT(*) AS n FROM egress_log")["n"]
        time.sleep(1.0)
        again = self.workflow.get_job(job["job_id"])
        self.assertEqual(again["state"], "DELIVERED")
        self.assertEqual(self.db.q1("SELECT COUNT(*) AS n FROM egress_log")["n"], calls)
        self.assertEqual(self.db.q1("SELECT COUNT(*) AS n FROM chapters WHERE book_id=?",
                                    (self.book_id,))["n"], 1)

    def test_active_job_blocks_second_submit(self) -> None:
        submitted = self.workflow.submit(self.book_id, "req-busy-a", "去码头找人。")
        job = wait_job(self.workflow, submitted["job"]["job_id"])
        with self.db.transaction() as conn:
            conn.execute("UPDATE jobs SET state='PLANNED' WHERE job_id=?", (job["job_id"],))
        with self.assertRaises(AppError) as ctx:
            self.workflow.submit(self.book_id, "req-busy-b", "第二章的指引。")
        self.assertEqual(ctx.exception.code, "JOB_BUSY")

    def test_cloud_requires_matching_consent(self) -> None:
        self.db.set_config("privacy", {"mode": "consented_cloud"})
        gen = {**self.ctx.config_generation, "adapter": "openai_compatible",
               "endpoint": "https://example.invalid", "model": "remote-model",
               "execution_location": "remote", "api_key": "test-key",
               "tested_context_tokens": 8192, "max_output_tokens": 2048}
        self.db.set_config("generation", gen)
        provider = get_generation(self.db)
        payload = {"user_text": "测试外发", "job_id": "x"}
        with self.assertRaises(AppError) as ctx:
            provider.generate(GenerateRequest(stage="brief", messages=build_messages("brief", payload),
                                              payload=payload, response_mode="json"))
        self.assertEqual(ctx.exception.code, "CONSENT_REQUIRED")
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO consents(consent_id,provider_id,model_id,endpoint,stages_json,data_categories_json,"
                "scope,expiry,allow_raw_excerpt,text_volume_preview,revoked_at,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                ("cs-1", provider.provider_id, "remote-model", "https://example.invalid",
                 json_dumps(["brief"]), json_dumps(["user_directive"]), "book", None, 0, "少量指引", None,
                 "2026-01-01T00:00:00+08:00"),
            )
        with self.assertRaises(AppError) as ctx:
            provider.generate(GenerateRequest(stage="brief", messages=build_messages("brief", payload),
                                              payload=payload, response_mode="json",
                                              data_categories=["novel_memory", "user_directive"]))
        self.assertEqual(ctx.exception.code, "CONSENT_REQUIRED")
        log = self.db.q1("SELECT decision FROM egress_log WHERE provider_id=? ORDER BY created_at DESC",
                         (provider.provider_id,))
        self.assertEqual(log["decision"], "deny")

    def test_unauthorized_embedding_blocked(self) -> None:
        from app.providers import get_embedding

        self.db.set_config("embedding", {"adapter": "ollama", "endpoint": "http://127.0.0.1:11434",
                                         "model": "bge-m3", "execution_location": "remote"})
        provider = get_embedding(self.db)
        with self.assertRaises(AppError) as ctx:
            provider.embed(["样文片段"], purpose="document")
        self.assertEqual(ctx.exception.code, "EGRESS_DENIED")



if __name__ == "__main__":
    unittest.main()
