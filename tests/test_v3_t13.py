"""v3.0 T13：定向修订、回退与原子提交/重放。

覆盖：
- C1 修订后同数量不同 hard 不能接受；回退保持轮数，恢复不重置；
- C2 修订删去钥匙交接后，持有状态不进入记忆；
- C3 提交后展示失败只重放原正文，不重新生成或续章。
"""
from __future__ import annotations

import shutil
import tempfile
import unittest

from app.config import AppContext
from app.errors import AppError
from app.story.memory import StoryMemory
from app.story.workflow import ChapterWorkflow, finalize_chapter, revise_affected_scenes
from app.util import json_loads


def _scene(scene_id: str, body: str) -> dict:
    return {"scene_id": scene_id, "body": body, "body_hash": "h-" + scene_id,
            "title_hint": "第2章"}


def _report(findings: list[dict], *, dimensions: dict | None = None, body_hash: str = "bh") -> dict:
    return {"findings": findings,
            "dimensions": dimensions or {"direction": "pass", "continuity": "pass",
                                         "authorization": "pass"},
            "hard": sum(1 for f in findings if f["severity"] == "hard" and f["status"] == "open"),
            "major": sum(1 for f in findings if f["severity"] == "major" and f["status"] == "open"),
            "counts": {"body_char_count": 100}, "body_hash": body_hash}


def _hard(ids: list[str], text: str, category: str = "direction") -> dict:
    return {"finding_id": "f-" + ids[0], "category": category, "severity": "hard",
            "status": "open", "evidence": [{"text": text}],
            "constraint_or_memory_ids": ids, "explanation": text,
            "suggested_minimal_fix": "改写该处"}


class TargetedRevisionTest(unittest.TestCase):
    """C1：只改受影响场；新 hard（哪怕数量相同）与已满足维度丢失都回最佳稿。"""

    def setUp(self) -> None:
        self.scenes = [_scene("sc-01", "陈默推开门，把伞靠在墙边。"),
                       _scene("sc-02", "他在柜台后坐下，翻开账本。")]

    def test_same_count_different_hard_is_reverted(self) -> None:
        before = _report([_hard(["c-1"], "陈默推开门", "direction")])
        after = _report([_hard(["c-2"], "他在柜台后坐下", "direction")])
        calls: list[dict] = []

        def revise_scene(scene: dict, findings: list[dict]) -> str:
            calls.append({"scene_id": scene["scene_id"], "findings": findings})
            return scene["body"] + "他抬头看了一眼门口。"

        result = revise_affected_scenes(
            before["findings"],
            {"title": "第2章", "body": "陈默推开门，把伞靠在墙边。\n\n他在柜台后坐下，翻开账本。",
             "scene_drafts": self.scenes, "rounds_used": 1, "report": before},
            revise_scene=revise_scene, recheck=lambda _scenes: after)

        self.assertTrue(result["reverted"])
        self.assertEqual(result["rounds_used"], 2)  # 回退不重置轮数
        self.assertEqual(result["body"],
                         "陈默推开门，把伞靠在墙边。\n\n他在柜台后坐下，翻开账本。")
        self.assertEqual([c["scene_id"] for c in calls], ["sc-01"])

    def test_budget_exhausted_keeps_rounds(self) -> None:
        before = _report([_hard(["c-1"], "陈默推开门", "direction")])
        result = revise_affected_scenes(
            before["findings"],
            {"title": "第2章", "body": "陈默推开门，把伞靠在墙边。",
             "scene_drafts": self.scenes, "rounds_used": 2, "report": before},
            revise_scene=lambda scene, findings: scene["body"],
            recheck=lambda _scenes: before)
        self.assertEqual(result["status"], "budget_exhausted")
        self.assertEqual(result["rounds_used"], 2)
        self.assertTrue(result["reverted"])

    def test_unlocatable_finding_consumes_a_round(self) -> None:
        before = _report([{**_hard(["c-1"], "未落地的约束", "direction"), "evidence": []}])
        result = revise_affected_scenes(
            before["findings"],
            {"title": "第2章", "body": "陈默推开门，把伞靠在墙边。",
             "scene_drafts": self.scenes, "rounds_used": 0, "report": before},
            revise_scene=lambda scene, findings: scene["body"],
            recheck=lambda _scenes: before)
        self.assertEqual(result["status"], "unlocated")
        self.assertEqual(result["rounds_used"], 1)  # 无法定位也必须消耗预算，不能无限重试
        self.assertTrue(result["reverted"])

    def test_only_affected_scene_changes(self) -> None:
        before = _report([_hard(["c-1"], "陈默推开门", "direction")])
        after = _report([])
        revised_text: dict[str, str] = {}

        def revise_scene(scene: dict, findings: list[dict]) -> str:
            revised_text[scene["scene_id"]] = scene["body"] + "他把伞收进桶里。"
            return revised_text[scene["scene_id"]]

        result = revise_affected_scenes(
            before["findings"],
            {"title": "第2章", "body": "陈默推开门，把伞靠在墙边。\n\n他在柜台后坐下，翻开账本。",
             "scene_drafts": self.scenes, "rounds_used": 0, "report": before},
            revise_scene=revise_scene, recheck=lambda _scenes: after)

        self.assertFalse(result["reverted"])
        self.assertEqual(result["rounds_used"], 1)
        self.assertNotIn("sc-02", revised_text)
        self.assertEqual(result["scene_drafts"][1]["body"], "他在柜台后坐下，翻开账本。")
        self.assertIn("他把伞收进桶里。", result["body"])


class AtomicCommitTest(unittest.TestCase):
    """C2/C3 与提交原子性：撤回/授权/版本在写正史前挡住；证据丢失的操作不写入。"""

    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="novel-agent-t13-")
        self.ctx = AppContext(self.root)
        self.db = self.ctx.db
        self.memory = StoryMemory(self.ctx)
        book = self.memory.create_book("现代悬疑短篇，主角陈默。", "旧钟")
        self.book_id = book["book"]["book_id"]
        self.body = "陈默把伞放在门边，说今天不修表。"
        self.pin = {"job_id": "job-t13", "request_id": "req-t13", "book_id": self.book_id,
                    "expected_memory_version": 0, "revocation_epoch": 0,
                    "authorization_ids": [], "style_snapshot_id": "", "dependencies": {}}

    def tearDown(self) -> None:
        self.db.close()
        shutil.rmtree(self.root, ignore_errors=True)

    def _delta(self) -> dict:
        return {"operations": [
            {"op": "add", "entity_type": "story_event", "target_id": "ev-t13-1",
             "after": {"description": "陈默把伞放在门边"},
             "evidence": [{"text": "陈默把伞放在门边"}]},
            {"op": "update", "entity_type": "character_state", "target_id": "ch-t13",
             "after": {"state": {"holds_key": True}},
             "evidence": [{"text": "他把钥匙交到我手里"}]},
        ]}

    def _chapters(self) -> int:
        return int(self.db.q1("SELECT COUNT(*) AS n FROM chapters WHERE book_id=?",
                              (self.book_id,))["n"])

    def test_key_handover_removed_from_body_never_enters_memory(self) -> None:
        out = finalize_chapter({"title": "第1章", "body": self.body}, [], self.pin,
                               memory=self.memory, delta=self._delta())
        self.assertEqual(self._chapters(), 1)
        self.assertEqual(len(out["dropped_operations"]), 1)
        self.assertEqual(out["dropped_operations"][0]["operation"]["target_id"], "ch-t13")
        self.assertIsNone(self.db.q1(
            "SELECT 1 AS n FROM character_states WHERE character_id='ch-t13' AND book_id=?",
            (self.book_id,)))
        self.assertEqual(int(self.db.q1(
            "SELECT COUNT(*) AS n FROM memory_events WHERE book_id=?", (self.book_id,))["n"]), 1)

    def test_revocation_epoch_change_blocks_new_writes(self) -> None:
        self.db.execute("INSERT INTO revocations(book_id,source_revision_id,epoch,revoked_at)"
                        " VALUES(?,?,?,?)", (self.book_id, "src-1", 1, "2026-01-01T12:00:00+08:00"))
        with self.assertRaises(AppError) as ctx:
            finalize_chapter({"title": "第1章", "body": self.body}, [], self.pin,
                             memory=self.memory, delta=self._delta())
        self.assertEqual(ctx.exception.code, "SNAPSHOT_INVALID")
        self.assertEqual(self._chapters(), 0)
        self.assertEqual(int(self.db.q1("SELECT memory_version FROM books WHERE book_id=?",
                                        (self.book_id,))["memory_version"]), 0)

    def test_authorization_set_change_blocks_new_writes(self) -> None:
        self.db.execute(
            "INSERT INTO jobs(job_id,request_id,book_id,chapter_no,input_hash,state,base_memory_version,"
            "style_snapshot_id,revocation_epoch,prompt_versions_json,provider_fingerprints_json,"
            "authorization_ids_json,generation_calls_used,generation_calls_limit,revision_rounds_used,"
            "artifact_refs_json,resume_token,checkpoint_json,error_json,question_json,cancel_requested,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("job-t13", "req-t13", self.book_id, 1, "ih", "MEMORY_PREPARED", 0, "", 0, "{}", "[]",
             '["auth-1"]', 0, 18, 0, "[]", "rt", "{}", None, None, 0, "2026-01-01T12:00:00+08:00",
             "2026-01-01T12:00:00+08:00"))
        with self.assertRaises(AppError) as ctx:
            finalize_chapter({"title": "第1章", "body": self.body}, [], self.pin,
                             memory=self.memory, delta=self._delta())
        self.assertEqual(ctx.exception.code, "CONSENT_REQUIRED")
        self.assertEqual(self._chapters(), 0)

    def test_stale_version_blocks_before_chapter_write(self) -> None:
        self.pin["expected_memory_version"] = 5
        with self.assertRaises(AppError) as ctx:
            finalize_chapter({"title": "第1章", "body": self.body}, [], self.pin,
                             memory=self.memory, delta=self._delta())
        self.assertEqual(ctx.exception.code, "VERSION_STALE")
        self.assertEqual(self._chapters(), 0)

    def test_display_failure_replays_same_body_without_new_chapter(self) -> None:
        def failing_display(_payload: dict) -> None:
            raise RuntimeError("展示失败")

        with self.assertRaises(RuntimeError):
            finalize_chapter({"title": "第1章", "body": self.body}, [], self.pin,
                             memory=self.memory, delta=self._delta(),
                             delivery_hook=failing_display)
        self.assertEqual(self._chapters(), 1)
        pending = self.db.q1("SELECT status,payload_json FROM delivery_outbox WHERE job_id='job-t13'")
        self.assertEqual(pending["status"], "pending")

        # 重启只重放 outbox 里的原正文，不重新生成、不多写一章
        ChapterWorkflow(self.ctx)  # 构造时自动 replay_outbox
        delivered = self.db.q1("SELECT status,payload_json FROM delivery_outbox WHERE job_id='job-t13'")
        self.assertEqual(delivered["status"], "delivered")
        self.assertEqual(json_loads(delivered["payload_json"])["body"], self.body)
        self.assertEqual(self._chapters(), 1)

        with self.assertRaises(AppError) as conflict:
            finalize_chapter({"title": "第1章", "body": self.body + "补一句。"}, [], self.pin,
                             memory=self.memory, delta=self._delta())
        self.assertEqual(conflict.exception.code, "IDEMPOTENCY_CONFLICT")
        self.assertEqual(self._chapters(), 1)


if __name__ == "__main__":
    unittest.main()
