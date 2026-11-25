"""v3.0 T19：历史成果回归与安全迁移。

覆盖：
- C1 旧 schema 库隔离迁移后章节正文/哈希与事实行不被改写，源库不动，备份可回读；
- C2 删除导入副本不删除用户原始 DOCX，恢复旧库也不复活已删来源；
- C3 未匹配原状态/收据的旧成功记录不能当新版本 PASS；
- 同维度 A 确认、B 候选后 A 的实际存储向量与检索代不漂移。
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from app.config import AppContext
from app.db import Database, MigrationReport, SCHEMA_VERSION, migrate_and_verify
from app.story.memory import StoryMemory
from app.style.service import StyleService
from app.util import sha256_bytes, sha256_text
from tools.v3_regression import build_old_schema_db, evaluate_legacy_record, make_docx

SAMPLE_A = (
    "第1章 雨夜\n\n雨从傍晚下到深夜，楼道的灯忽明忽暗。陈默站在门口，先敲门，又退开半步。\n\n"
    "“你找谁？”门里有人问，声音压得很低。\n\n“老周让我来。”陈默把手里的信封抬了抬，没有递过去。\n"
)
SAMPLE_B = (
    "第2章 码头\n\n码头的风比城里硬。陈默沿着水线走到第三排仓库，看见门缝里有光。\n\n"
    "他没有直接推门，而是绕到侧面，先听了半分钟。里面有人在搬箱子，脚步杂乱。\n"
)


def _copy_db(src: str, dst: str) -> None:
    source = sqlite3.connect(src, timeout=30)
    target = sqlite3.connect(dst)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()


def _read_bytes(path: str) -> bytes:
    with open(path, "rb") as fh:
        return fh.read()


class _FakeEmbedding:
    provider_id = "fake-t19"
    model = "fake-t19-v1"

    def __init__(self) -> None:
        self.document_calls: list[list[str]] = []
        self.query_calls: list[dict] = []

    def probe(self) -> dict:
        return {"available": True, "provider_id": self.provider_id, "model_id": self.model,
                "model_digest": "digest:fake-t19-v1", "dimensions": 4, "normalized": True}

    def embed(self, texts: list[str], purpose: str, expected_dimensions: int = 0):
        if purpose == "query":
            self.query_calls.append({"texts": list(texts), "expected_dimensions": expected_dimensions})
        else:
            self.document_calls.append(list(texts))

        class _Result:
            vectors = [[float((len(text) + i) % 5 + 1), 1.0, 0.5, 0.0] for i, text in enumerate(texts)]

        return _Result()


class MigrationIsolationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="novel-agent-t19-mig-")
        self.old_db = build_old_schema_db(os.path.join(self.root, "old-v1.db"))
        with sqlite3.connect(self.old_db) as conn:
            self.old_body, self.old_hash = conn.execute(
                "SELECT body,body_hash FROM chapters WHERE chapter_id='ch-old'").fetchone()
            self.old_fact = conn.execute(
                "SELECT value_json FROM canon_facts WHERE fact_id='f-old'").fetchone()[0]
            self.old_digest = sha256_bytes(_read_bytes(self.old_db))

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def test_c1_isolated_migration_keeps_chapter_hash_and_facts(self) -> None:
        report = migrate_and_verify({"db_path": self.old_db,
                                     "work_root": os.path.join(self.root, "work")})
        self.assertIsInstance(report, MigrationReport)
        self.assertEqual((report.schema_before, report.schema_after), (1, SCHEMA_VERSION))
        self.assertFalse(report.errors)
        self.assertTrue(report.chapters_unchanged, report.changed_chapter_ids)
        self.assertEqual(report.changed_chapter_ids, [])
        self.assertTrue(report.facts_unchanged, report.changed_fact_ids)
        self.assertTrue(report.source_unchanged)
        self.assertEqual(report.source_sha256_before, report.source_sha256_after)
        self.assertTrue(report.backup["exists"])
        self.assertTrue(report.backup["valid"])
        self.assertEqual(report.backup["schema_version"], 1)
        self.assertTrue(report.backup["chapters_match"])
        self.assertTrue(report.backup["facts_match"])
        self.assertTrue(report.checks["backup_readback"])

        # 迁移后的库：正文/哈希原样；源库仍是 schema 1
        with sqlite3.connect(report.isolated_db) as conn:
            body, body_hash = conn.execute(
                "SELECT body,body_hash FROM chapters WHERE chapter_id='ch-old'").fetchone()
            version = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]
        self.assertEqual((body, body_hash), (self.old_body, self.old_hash))
        self.assertEqual(body_hash, sha256_text(body))
        self.assertEqual(version, str(SCHEMA_VERSION))
        with sqlite3.connect(self.old_db) as conn:
            self.assertEqual(conn.execute("SELECT value FROM meta WHERE key='schema_version'"
                                          ).fetchone()[0], "1")
        self.assertEqual(sha256_bytes(_read_bytes(self.old_db)), self.old_digest)

    def test_fact_isolation_allows_same_fact_id_in_another_book(self) -> None:
        report = migrate_and_verify({"db_path": self.old_db,
                                     "work_root": os.path.join(self.root, "work")})
        with sqlite3.connect(report.isolated_db) as conn:
            conn.execute(
                "INSERT INTO canon_facts(fact_id,book_id,subject_id,predicate,value_json,source_json,"
                "created_at) VALUES('f-old','bk-other','chen','location','\"仓库\"','{}','2026-01-01T00:00:00+08:00')")
            rows = conn.execute("SELECT book_id,value_json FROM canon_facts WHERE fact_id='f-old'"
                                " ORDER BY book_id").fetchall()
        self.assertEqual(rows, [("bk-old", self.old_fact), ("bk-other", '"仓库"')])

    def test_partial_migration_rolls_back_and_retry_succeeds(self) -> None:
        report = migrate_and_verify({"db_path": self.old_db,
                                     "work_root": os.path.join(self.root, "work")})
        partial = report.partial_failure
        self.assertTrue(partial["rolled_back"], partial)
        self.assertEqual(partial["schema_after_failure"], 1)
        self.assertTrue(partial["state_unchanged_after_failure"])
        self.assertTrue(partial["retry_succeeded"])
        self.assertTrue(partial["retry_state_unchanged"])
        self.assertTrue(report.checks["partial_failure_recovered"])

    def test_missing_snapshot_path_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            migrate_and_verify({})


class DeletionSafetyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="novel-agent-t19-del-")
        self.ctx = AppContext(os.path.join(self.root, "data"))
        self.db = self.ctx.db
        self.memory = StoryMemory(self.ctx)
        self.style = StyleService(self.ctx)
        self.book_id = self.memory.create_book("现代悬疑长篇。", "雨夜")["book"]["book_id"]
        self.user_dir = os.path.join(self.root, "user_originals")
        os.makedirs(self.user_dir, exist_ok=True)
        self.user_file = os.path.join(self.user_dir, "作者原文.docx")
        self.data = make_docx("雨从傍晚下到深夜。陈默站在门口，先敲门，又退开半步。")
        with open(self.user_file, "wb") as fh:
            fh.write(self.data)
        self.user_hash = sha256_bytes(self.data)
        imported = self.style.import_source(self.book_id, "作者原文.docx", self.data)
        self.revision_id = imported["revision"]["source_revision_id"]
        row = self.db.q1("SELECT raw_path,clean_revision_id FROM source_revisions WHERE source_revision_id=?",
                         (self.revision_id,))
        self.raw_path = row["raw_path"]
        self.clean_id = row["clean_revision_id"]

    def tearDown(self) -> None:
        self.db.close()
        shutil.rmtree(self.root, ignore_errors=True)

    def test_c2_delete_imported_copy_keeps_user_original_docx(self) -> None:
        candidate = self.style.rebuild_candidate(self.book_id)
        trial = self.style.trial_write(self.book_id)
        self.style.confirm(self.book_id, trial["profile_version"], trial["trial_id"], "op-confirm",
                           candidate["profile"]["content_hash"])
        snapshot_id = self.db.q1("SELECT style_snapshot_id FROM books WHERE book_id=?",
                                 (self.book_id,))["style_snapshot_id"]
        self.assertIsNotNone(snapshot_id)
        backup = os.path.join(self.root, "pre-delete.db")
        _copy_db(self.db.path, backup)

        chunks_before = self.db.q1("SELECT COUNT(*) AS n FROM chunks WHERE source_revision_id=?",
                                   (self.revision_id,))["n"]
        self.assertGreater(chunks_before, 0)
        result = self.style.delete_source(self.book_id, self.revision_id, "op-delete")
        self.assertEqual(result["pending"], [])
        self.assertEqual(int(self.db.q1("SELECT COUNT(*) AS n FROM chunks WHERE source_revision_id=?",
                                        (self.revision_id,))["n"]), 0)
        self.assertFalse(os.path.exists(self.raw_path))
        self.assertFalse(os.path.exists(os.path.join(self.ctx.dirs["style_derived"], f"{self.clean_id}.txt")))
        self.assertTrue(os.path.exists(self.user_file))
        with open(self.user_file, "rb") as fh:
            self.assertEqual(sha256_bytes(fh.read()), self.user_hash)

        # 恢复删除前旧库：账本重应用后来源/向量/快照不得复活，用户原件仍不变
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            path = self.db.path + suffix
            if suffix == "":
                shutil.copy2(backup, path)
            elif os.path.exists(path):
                os.remove(path)
        self.ctx = AppContext(os.path.join(self.root, "data"))
        self.db = self.ctx.db
        self.assertEqual(int(self.db.q1("SELECT COUNT(*) AS n FROM chunks WHERE source_revision_id=?",
                                        (self.revision_id,))["n"]), 0)
        self.assertEqual(self.db.q1("SELECT status FROM source_revisions WHERE source_revision_id=?",
                                    (self.revision_id,))["status"], "deleted")
        self.assertIsNone(self.db.q1("SELECT style_snapshot_id FROM books WHERE book_id=?",
                                     (self.book_id,))["style_snapshot_id"])
        self.assertEqual(self.db.q1("SELECT COUNT(*) AS n FROM style_snapshots WHERE book_id=?"
                                    " AND status='confirmed'", (self.book_id,))["n"], 0)
        with open(self.user_file, "rb") as fh:
            self.assertEqual(sha256_bytes(fh.read()), self.user_hash)


class IndexGenerationIsolationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="novel-agent-t19-idx-")
        self.ctx = AppContext(self.root)
        self.db = self.ctx.db
        self.db.set_config("generation", {**self.ctx.config_generation, "adapter": "mock",
                                          "mock_mode": "normal", "tested_context_tokens": 8192,
                                          "max_output_tokens": 2048})
        self.memory = StoryMemory(self.ctx)
        self.style = StyleService(self.ctx)
        self.fake = _FakeEmbedding()
        self.patcher = patch("app.style.service.get_embedding", return_value=self.fake)
        self.patcher.start()

    def tearDown(self) -> None:
        self.patcher.stop()
        self.db.close()
        shutil.rmtree(self.root, ignore_errors=True)

    def test_same_dimension_candidate_does_not_move_confirmed_vectors_and_query(self) -> None:
        book_id = self.memory.create_book("现代悬疑长篇。", "雨夜")["book"]["book_id"]
        self.style.import_source(book_id, "sample-a.txt", SAMPLE_A.encode("utf-8"))
        candidate_a = self.style.rebuild_candidate(book_id)
        gen_a = candidate_a["index"]["generation_id"]
        trial = self.style.trial_write(book_id)
        self.style.confirm(book_id, trial["profile_version"], trial["trial_id"], "op-a",
                           candidate_a["profile"]["content_hash"])
        snapshot_id = self.db.q1("SELECT style_snapshot_id FROM books WHERE book_id=?",
                                 (book_id,))["style_snapshot_id"]
        rows_a = self.db.q("SELECT chunk_id,vector_json FROM chunk_vectors WHERE generation_id=?",
                           (gen_a,))
        self.assertTrue(rows_a)
        query = {"book_id": book_id, "style_snapshot_id": snapshot_id,
                 "scene_targets": [{"scene_id": "sc-1", "functions": ["action"], "pov": "third_limited"}],
                 "chapter_no": 1}
        pack_before = self.style.retrieve_style(dict(query))
        calls_before = len(self.fake.query_calls)
        self.assertEqual(pack_before["index_generation"], gen_a)

        # 同维度 B 候选：新来源重建新代，但不确认
        self.style.import_source(book_id, "sample-b.txt", SAMPLE_B.encode("utf-8"))
        candidate_b = self.style.rebuild_candidate(book_id)
        gen_b = candidate_b["index"]["generation_id"]
        self.assertNotEqual(gen_b, gen_a)
        self.assertEqual(self.db.q1("SELECT dimensions FROM index_generations WHERE generation_id=?",
                                    (gen_b,))["dimensions"], 4)
        self.assertEqual(self.db.q1("SELECT index_generation_id FROM style_snapshots WHERE snapshot_id=?",
                                    (snapshot_id,))["index_generation_id"], gen_a)
        self.assertEqual(self.db.q("SELECT chunk_id,vector_json FROM chunk_vectors WHERE generation_id=?",
                                   (gen_a,)), rows_a)
        self.assertEqual(self.db.q1("SELECT style_snapshot_id FROM books WHERE book_id=?",
                                    (book_id,))["style_snapshot_id"], snapshot_id)

        pack_after = self.style.retrieve_style(dict(query))
        self.assertEqual(pack_after["index_generation"], gen_a)
        self.assertEqual(pack_after["profile_version"], pack_before["profile_version"])
        self.assertEqual([s.get("chunk_id") for s in pack_after["references"]],
                         [s.get("chunk_id") for s in pack_before["references"]])
        self.assertEqual(len(self.fake.query_calls), calls_before + 1)
        self.assertEqual(self.fake.query_calls[-1]["expected_dimensions"], 4)
        self.assertEqual(self.fake.query_calls[-1]["texts"], self.fake.query_calls[-2]["texts"])


class LegacyRecordTest(unittest.TestCase):
    def test_unmatched_old_pass_is_not_new_version_pass(self) -> None:
        record = {"case_id": "V2-RUN-03", "previous_status": "PASS",
                  "previous_evidence": [{"kind": "real_run", "body_sha256": "deadbeef"}],
                  "note": "旧运行记录"}
        result = evaluate_legacy_record(record, current_hashes=["current-hash"],
                                        current_receipts=["rcpt-1"])
        self.assertFalse(result["new_version_pass"])
        self.assertEqual(result["matches"], [])
        self.assertIn("未匹配", result["reason"])

    def test_matching_state_hash_can_keep_old_conclusion(self) -> None:
        record = {"previous_status": "PASS",
                  "previous_evidence": [{"kind": "real_run", "body_sha256": "hash-a"}]}
        result = evaluate_legacy_record(record, current_hashes=["hash-a"])
        self.assertTrue(result["new_version_pass"])
        self.assertEqual(len(result["matches"]), 1)

    def test_old_partial_stays_not_pass_even_if_hash_matches(self) -> None:
        record = {"previous_status": "PARTIAL",
                  "previous_evidence": [{"kind": "unit_test_partial", "body_hash": "hash-a"}]}
        result = evaluate_legacy_record(record, current_hashes=["hash-a"])
        self.assertFalse(result["new_version_pass"])


if __name__ == "__main__":
    unittest.main()
