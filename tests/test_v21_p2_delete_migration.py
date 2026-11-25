"""V2-DELETE-01/02 与 V2-MIG-01：删除意图续做、旧库恢复不复活、旧 schema 迁移。"""
from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from app.config import AppContext, apply_deletion_ledger, append_deletion_ledger
from app.db import DDL, Database
from app.story.memory import StoryMemory
from app.style.service import StyleService
from app.util import sha256_bytes

SAMPLE = (
    "第1章 雨夜\n\n雨从傍晚下到深夜，楼道的灯忽明忽暗。陈默站在门口，先敲门，又退开半步。\n\n"
    "“你找谁？”门里有人问，声音压得很低。\n\n“老周让我来。”陈默把手里的信封抬了抬，没有递过去。\n\n"
    "第2章 码头\n\n码头的风比城里硬。陈默沿着水线走到第三排仓库，看见门缝里有光。\n"
)

V1_DDL = """
CREATE TABLE canon_facts(
  fact_id TEXT NOT NULL, book_id TEXT NOT NULL, subject_id TEXT NOT NULL, predicate TEXT NOT NULL,
  value_json TEXT NOT NULL, epistemic TEXT NOT NULL DEFAULT 'objective', knowledge_holder TEXT,
  status TEXT NOT NULL DEFAULT 'active', source_json TEXT NOT NULL, confidence REAL NOT NULL DEFAULT 0.8,
  created_at TEXT NOT NULL, superseded_by TEXT, version INTEGER NOT NULL DEFAULT 1,
  PRIMARY KEY(fact_id)
);
CREATE TABLE character_states(
  character_id TEXT NOT NULL, book_id TEXT NOT NULL, name TEXT NOT NULL, aliases_json TEXT NOT NULL DEFAULT '[]',
  state_json TEXT NOT NULL DEFAULT '{}', version INTEGER NOT NULL DEFAULT 1,
  status TEXT NOT NULL DEFAULT 'active', updated_at TEXT NOT NULL, PRIMARY KEY(character_id)
);
CREATE TABLE story_events(
  event_id TEXT NOT NULL, book_id TEXT NOT NULL, chapter_no INTEGER, chapter_id TEXT,
  description TEXT NOT NULL, actors_json TEXT NOT NULL DEFAULT '[]', narrative_order INTEGER NOT NULL DEFAULT 0,
  epistemic TEXT NOT NULL DEFAULT 'objective', evidence_json TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL, PRIMARY KEY(event_id)
);
CREATE TABLE foreshadows(
  foreshadow_id TEXT NOT NULL, book_id TEXT NOT NULL, label TEXT NOT NULL, planted_chapter INTEGER,
  truth TEXT NOT NULL DEFAULT '', known_by_json TEXT NOT NULL DEFAULT '[]', status TEXT NOT NULL DEFAULT 'open',
  resolved_chapter INTEGER, evidence_json TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL, PRIMARY KEY(foreshadow_id)
);
CREATE TABLE plan_intents(
  intent_id TEXT NOT NULL, book_id TEXT NOT NULL, chapter_no INTEGER NOT NULL, text TEXT NOT NULL,
  non_canon INTEGER NOT NULL DEFAULT 1, expires_after_delivery INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL, PRIMARY KEY(intent_id)
);
CREATE TABLE style_feedback(
  feedback_id TEXT PRIMARY KEY, book_id TEXT NOT NULL, text TEXT NOT NULL, scope TEXT NOT NULL,
  chapter_no INTEGER, dimension TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
);
CREATE TABLE style_preferences(
  preference_id TEXT PRIMARY KEY, book_id TEXT NOT NULL, dimension TEXT NOT NULL, instruction TEXT NOT NULL,
  scope TEXT NOT NULL DEFAULT 'book', status TEXT NOT NULL DEFAULT 'active',
  source_feedback_ids_json TEXT NOT NULL DEFAULT '[]', reason TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, revoked_at TEXT,
  revoked_reason TEXT NOT NULL DEFAULT ''
);
"""

STAMP = "2026-01-01T12:00:00+08:00"


def _copy_db(src: str, dst: str) -> None:
    source = sqlite3.connect(src, timeout=30)
    target = sqlite3.connect(dst)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="novel-agent-del-")
        self.ctx = AppContext(self.root)
        self.db = self.ctx.db
        self.db.set_config("generation", {**self.ctx.config_generation, "adapter": "mock",
                                          "mock_mode": "normal", "tested_context_tokens": 8192,
                                          "max_output_tokens": 2048})
        self.memory = StoryMemory(self.ctx)
        self.style = StyleService(self.ctx)
        self.user_dir = tempfile.mkdtemp(prefix="novel-agent-user-")
        book = self.memory.create_book("现代悬疑长篇，主角刑警陈默。", "雨夜码头")
        self.book_id = book["book"]["book_id"]
        imported = self.style.import_source(self.book_id, "sample.txt", SAMPLE.encode("utf-8"))
        self.revision_id = imported["revision"]["source_revision_id"]
        row = self.db.q1("SELECT raw_path,clean_revision_id FROM source_revisions WHERE source_revision_id=?",
                         (self.revision_id,))
        self.raw_path = row["raw_path"]
        self.clean_id = row["clean_revision_id"]
        self.initial_chunks = int(self.db.q1(
            "SELECT COUNT(*) AS n FROM chunks WHERE source_revision_id=?", (self.revision_id,))["n"])
        self.assertGreater(self.initial_chunks, 0)

    def tearDown(self) -> None:
        self.db.close()
        shutil.rmtree(self.root, ignore_errors=True)
        shutil.rmtree(self.user_dir, ignore_errors=True)

    def _ledger_records(self) -> list[dict]:
        import json
        path = os.path.join(self.root, "deletion-ledger.jsonl")
        if not os.path.exists(path):
            return []
        with open(path, "r", encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def _chunk_count(self) -> int:
        return int(self.db.q1("SELECT COUNT(*) AS n FROM chunks WHERE source_revision_id=?",
                              (self.revision_id,))["n"])


class DeleteRecoveryTest(_Base):
    def test_delete01_pending_intent_resumes_after_crash(self) -> None:
        """V2-DELETE-01：意图先落盘，崩溃后重启幂等续做，不吞错报完成。"""
        # 模拟子进程在清理中途崩溃：只有持久意图，数据库与文件都还没动
        append_deletion_ledger(self.root, {"book_id": self.book_id, "source_revision_id": self.revision_id,
                                           "op": "delete", "state": "pending"})
        self.assertEqual(self._chunk_count(), self.initial_chunks)
        self.assertTrue(os.path.exists(self.raw_path))

        ctx = AppContext(self.root)
        ctx.db.close()
        self.assertEqual(ctx.deletion_pending, [])
        revision = self.db.q1("SELECT status FROM source_revisions WHERE source_revision_id=?",
                              (self.revision_id,))
        self.assertEqual(revision["status"], "deleted")
        self.assertEqual(self._chunk_count(), 0)
        self.assertFalse(os.path.exists(self.raw_path))
        self.assertEqual(self.db.q1("SELECT COUNT(*) AS n FROM revocations WHERE book_id=?",
                                    (self.book_id,))["n"], 1)
        latest = self._ledger_records()[-1]
        self.assertEqual(latest["state"], "applied")

        # 再启动一次：幂等，不重复冒代、不报错
        again = apply_deletion_ledger(self.db, self.root)
        self.assertEqual(again["applied"], 1)
        self.assertEqual(again["pending"], [])
        self.assertEqual(self.db.q1("SELECT COUNT(*) AS n FROM revocations WHERE book_id=?",
                                    (self.book_id,))["n"], 1)

    def test_delete01_cleanup_failure_reported_pending_not_complete(self) -> None:
        """V2-DELETE-01：清理失败必须显式 pending，下次启动继续。"""
        append_deletion_ledger(self.root, {"book_id": self.book_id, "source_revision_id": self.revision_id,
                                           "op": "delete", "state": "pending"})
        with patch("app.config.os.remove", side_effect=OSError("file locked")):
            ctx = AppContext(self.root)
            ctx.db.close()
        self.assertEqual(len(ctx.deletion_pending), 1)
        self.assertIn("file locked", ctx.deletion_pending[0]["failures"][0]["error"])
        self.assertEqual(self._ledger_records()[-1]["state"], "pending")
        self.assertTrue(os.path.exists(self.raw_path))
        self.assertEqual(self.db.q1("SELECT COUNT(*) AS n FROM audit_events WHERE event_type='cleanup_pending'"
                                    " AND payload_json LIKE ?", ('%"file locked"%',))["n"], 1)

        ctx = AppContext(self.root)
        ctx.db.close()
        self.assertEqual(ctx.deletion_pending, [])
        self.assertFalse(os.path.exists(self.raw_path))

    def test_delete02_restore_old_db_does_not_revive_source(self) -> None:
        """V2-DELETE-02：删原件/副本/向量后恢复旧库，撤回账本重应用，不复活。"""
        candidate = self.style.rebuild_candidate(self.book_id)
        trial = self.style.trial_write(self.book_id)
        self.style.confirm(self.book_id, trial["profile_version"], trial["trial_id"], "op-confirm",
                           candidate["profile"]["content_hash"])
        self.assertIsNotNone(self.db.q1("SELECT style_snapshot_id FROM books WHERE book_id=?",
                                        (self.book_id,))["style_snapshot_id"])
        backup = os.path.join(self.root, "pre-delete.db")
        _copy_db(self.db.path, backup)
        self.assertEqual(self._chunk_count(), self.initial_chunks)

        user_file = os.path.join(self.user_dir, "original.docx")
        with open(user_file, "wb") as fh:
            fh.write(SAMPLE.encode("utf-8"))
        with open(user_file, "rb") as fh:
            user_hash = sha256_bytes(fh.read())

        out = self.style.delete_source(self.book_id, self.revision_id, "op-del")
        self.assertEqual(out["pending"], [])
        self.assertEqual(self._chunk_count(), 0)
        self.assertFalse(os.path.exists(self.raw_path))
        derived = os.path.join(self.root, "style", "derived", f"{self.clean_id}.txt")
        self.assertFalse(os.path.exists(derived))
        self.assertIsNone(self.db.q1("SELECT style_snapshot_id FROM books WHERE book_id=?",
                                     (self.book_id,))["style_snapshot_id"])

        # 恢复删除前的旧库（含旧 chunks / 有效快照 / 旧风格指针）
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            path = self.db.path + suffix
            if suffix == "":
                shutil.copy2(backup, path)
            elif os.path.exists(path):
                os.remove(path)
        self.ctx = AppContext(self.root)
        self.db = self.ctx.db
        self.assertEqual(self._chunk_count(), 0, "恢复旧库后片段不得复活")
        conn = sqlite3.connect(backup)
        try:
            backup_chunks = conn.execute("SELECT COUNT(*) FROM chunks WHERE source_revision_id=?",
                                         (self.revision_id,)).fetchone()[0]
        finally:
            conn.close()
        self.assertGreater(backup_chunks, 0, "旧库副本本身确实含旧片段，复活风险真实存在")
        revision = self.db.q1("SELECT status FROM source_revisions WHERE source_revision_id=?",
                              (self.revision_id,))
        self.assertEqual(revision["status"], "deleted")
        fts = self.db.q1("SELECT COUNT(*) AS n FROM chunks_fts")
        self.assertEqual(int(fts["n"]), 0, "恢复后全文索引也不得保留旧片段")
        book = self.db.q1("SELECT style_snapshot_id FROM books WHERE book_id=?", (self.book_id,))
        self.assertIsNone(book["style_snapshot_id"])
        self.assertEqual(self.db.q1("SELECT COUNT(*) AS n FROM style_snapshots WHERE book_id=?"
                                    " AND status='confirmed'", (self.book_id,))["n"], 0)
        self.assertFalse(os.path.exists(self.raw_path))
        # 用户原始 DOCX 不被程序改动
        with open(user_file, "rb") as fh:
            self.assertEqual(sha256_bytes(fh.read()), user_hash)


class MigrationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="novel-agent-mig-")
        self.path = os.path.join(self.root, "novel-agent.db")
        self._build_v1(self.path)

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    @staticmethod
    def _build_v1(path: str) -> None:
        conn = sqlite3.connect(path)
        try:
            conn.executescript(V1_DDL)
            conn.executescript(DDL)
            conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('schema_version','1')")
            conn.execute("INSERT INTO books(book_id,title_working,created_at,updated_at)"
                         " VALUES('bk-1','旧稿','%s','%s')" % (STAMP, STAMP))
            conn.execute("INSERT INTO chapters(chapter_id,book_id,chapter_no,revision,title,body,body_hash,"
                         "memory_version,continuity_json,counts_json,created_at)"
                         " VALUES('ch-1','bk-1',1,1,'旧章','正文不该被迁移改写。','%s',1,'{}','{}','%s')"
                         % (sha256_bytes("正文不该被迁移改写。".encode("utf-8")), STAMP))
            conn.execute("INSERT INTO canon_facts(fact_id,book_id,subject_id,predicate,value_json,"
                         "source_json,created_at) VALUES('f-1','bk-1','ch','location','\"码头\"','{}','%s')"
                         % STAMP)
            conn.execute("INSERT INTO style_preferences(preference_id,book_id,dimension,instruction,"
                         "source_feedback_ids_json,created_at,updated_at)"
                         " VALUES('p-1','bk-1','dialogue','对白短','[]','%s','%s')" % (STAMP, STAMP))
            conn.execute("INSERT INTO plan_intents(intent_id,book_id,chapter_no,text,created_at)"
                         " VALUES('i-1','bk-1',1,'旧待办','%s')" % STAMP)
            conn.commit()
        finally:
            conn.close()

    def test_mig01_migrates_old_db_without_rewriting_chapters(self) -> None:
        """V2-MIG-01：旧库升级保留章节原文，联合主键与偏好版本补齐，备份可恢复。"""
        db = Database(self.path)
        version = db.q1("SELECT value FROM meta WHERE key='schema_version'")
        self.assertEqual(version["value"], "2")
        chapter = db.q1("SELECT body,revision FROM chapters WHERE chapter_id='ch-1'")
        self.assertEqual(chapter["body"], "正文不该被迁移改写。")
        self.assertEqual(chapter["revision"], 1)

        cols = {r["name"]: r["pk"] for r in db.q("PRAGMA table_info(canon_facts)")}
        self.assertEqual(cols["fact_id"], 1)
        self.assertEqual(cols["book_id"], 2)
        db.execute("INSERT INTO canon_facts(fact_id,book_id,subject_id,predicate,value_json,source_json,"
                   "created_at) VALUES('f-1','bk-2','ch','location','\"仓库\"','{}','%s')" % STAMP)
        rows = db.q("SELECT book_id FROM canon_facts WHERE fact_id='f-1'")
        self.assertEqual({r["book_id"] for r in rows}, {"bk-1", "bk-2"})

        fb_cols = {r["name"] for r in db.q("PRAGMA table_info(style_feedback)")}
        self.assertTrue({"request_id", "status", "applied_profile_version"} <= fb_cols)
        pref = db.q1("SELECT applied_profile_version,chapter_no FROM style_preferences"
                     " WHERE preference_id='p-1'")
        self.assertIsNone(pref["applied_profile_version"])
        intent = db.q1("SELECT status,origin FROM plan_intents WHERE intent_id='i-1'")
        self.assertEqual(intent["status"], "pending")
        self.assertEqual(intent["origin"], "plan")

        backup = self.path + ".pre-migration-schema1.bak"
        self.assertTrue(os.path.exists(backup))
        conn = sqlite3.connect(backup)
        try:
            old_version = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]
            old_body = conn.execute("SELECT body FROM chapters WHERE chapter_id='ch-1'").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(old_version, "1")
        self.assertEqual(old_body, "正文不该被迁移改写。")
        db.close()

    def test_mig01_fault_injection_rolls_back_and_retry_succeeds(self) -> None:
        """V2-MIG-01：迁移中途故障不半迁移；旧库仍可读，重试成功。"""
        original = Database._rebuild_composite
        calls = {"n": 0}

        def boom(self, conn, table, key):
            calls["n"] += 1
            if calls["n"] >= 2:
                raise RuntimeError("injected migration fault")
            return original(self, conn, table, key)

        with patch.object(Database, "_rebuild_composite", boom):
            with self.assertRaises(RuntimeError):
                Database(self.path)

        conn = sqlite3.connect(self.path)
        try:
            self.assertEqual(conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0], "1")
            self.assertEqual(conn.execute("SELECT body FROM chapters WHERE chapter_id='ch-1'").fetchone()[0],
                             "正文不该被迁移改写。")
        finally:
            conn.close()
        self.assertTrue(os.path.exists(self.path + ".pre-migration-schema1.bak"))

        db = Database(self.path)
        self.assertEqual(db.q1("SELECT value FROM meta WHERE key='schema_version'")["value"], "2")
        self.assertEqual(db.q1("SELECT body FROM chapters WHERE chapter_id='ch-1'")["body"],
                         "正文不该被迁移改写。")
        self.assertEqual(db.q1("SELECT COUNT(*) AS n FROM canon_facts")["n"], 1)
        db.close()


if __name__ == "__main__":
    unittest.main()
