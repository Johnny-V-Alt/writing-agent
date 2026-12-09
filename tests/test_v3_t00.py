"""T00 基线：原件哈希、数据根隔离与一致备份。"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from tools import v3_baseline  # noqa: E402


@unittest.skipUnless(os.path.isfile(os.path.join(PROJECT_ROOT,"reports","v3-baseline.json"))
                     and os.path.isdir(os.path.join(PROJECT_ROOT,"我的文章")),
                     "历史私有语料审计：公开仓库不包含私人文章和旧报告")
class BaselineCorpusTest(unittest.TestCase):
    """T00.C1 三篇原件哈希与 corpus-manifest 一致。"""

    def test_original_documents_match_manifest(self) -> None:
        corpus = v3_baseline.corpus_check(PROJECT_ROOT)
        self.assertEqual(len(corpus["documents"]), 3)
        for doc in corpus["documents"]:
            self.assertTrue(doc["exists"], doc["filename"])
            self.assertTrue(doc["sha256_match"], doc["filename"])
        self.assertTrue(corpus["all_match"])

    def test_baseline_report_matches_contract(self) -> None:
        path = os.path.join(PROJECT_ROOT, "reports", "v3-baseline.json")
        self.assertTrue(os.path.isfile(path), "需先运行 tools/v3_baseline.py 生成报告")
        with open(path, encoding="utf-8") as handle:
            report = json.load(handle)
        for key in ("version", "source_identity", "corpus", "data_roots", "backups", "status"):
            self.assertIn(key, report)
        self.assertTrue(report["corpus"]["all_match"])
        self.assertFalse(report["data_roots"]["overlap"])


class BaselineIsolationTest(unittest.TestCase):
    """T00.C2 测试根与正式根不重合，备份可打开且 quick_check 通过。"""

    def _make_fake_project(self, base: str) -> tuple[str, str, str]:
        project = os.path.join(base, "project")
        data = os.path.join(base, "production")
        dev = os.path.join(base, "development_test")
        os.makedirs(os.path.join(project, "app"), exist_ok=True)
        os.makedirs(os.path.join(project, "tools"), exist_ok=True)
        os.makedirs(os.path.join(project, "tests"), exist_ok=True)
        os.makedirs(data, exist_ok=True)
        with open(os.path.join(project, "app", "sample.py"), "w", encoding="utf-8") as handle:
            handle.write("VALUE = 1\n")
        db_path = os.path.join(data, "novel-agent.db")
        conn = sqlite3.connect(db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE t(id INTEGER PRIMARY KEY, name TEXT)")
        conn.executemany("INSERT INTO t(name) VALUES (?)", [("甲",), ("乙",)])
        conn.commit()
        conn.close()
        return project, data, dev

    def test_snapshot_keeps_roots_separate_and_backup_readable(self) -> None:
        with tempfile.TemporaryDirectory() as base:
            project, data, dev = self._make_fake_project(base)
            manifest = v3_baseline.snapshot(project, data, dev_root=dev)
            self.assertFalse(manifest["data_roots"]["overlap"])
            self.assertTrue(os.path.isdir(dev))
            self.assertNotEqual(os.path.abspath(data), os.path.abspath(dev))
            backups = manifest["backups"]["data"]
            self.assertTrue(backups)
            for item in backups:
                self.assertEqual(item["quick_check"], "ok")
                conn = sqlite3.connect(item["backup_path"])
                try:
                    rows = conn.execute("SELECT COUNT(*) FROM t").fetchone()[0]
                finally:
                    conn.close()
                self.assertEqual(rows, 2)
            self.assertEqual(sorted(os.listdir(data)), ["novel-agent.db"])

    def test_snapshot_rejects_nested_dev_root(self) -> None:
        with tempfile.TemporaryDirectory() as base:
            project, data, _dev = self._make_fake_project(base)
            nested = os.path.join(data, "devtest")
            manifest = v3_baseline.snapshot(project, data, dev_root=nested)
            self.assertTrue(manifest["data_roots"]["overlap"])
            self.assertEqual(manifest["status"]["real_data"], "fail")


if __name__ == "__main__":
    unittest.main()
