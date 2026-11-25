"""Synthetic reporting tests: no app data, credentials or cloud calls."""
from __future__ import annotations
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from tools.v31_build_current_report import (build_summary, normalize_chapters, normalize_engineering,
    normalize_pairs, normalize_qualification, normalize_replay, normalize_style, select_style_evidence)
from tools.v31_delivery import assert_public_summary, derive_acceptance


class CurrentReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="novel-current-report-")
        self.root = Path(self.tmp.name)
        self.report = self.root / "reports"
        self.report.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_missing_evidence_is_not_run_and_no_database_is_created(self):
        data = self.root / "data"
        summary = build_summary(self.root, data, self.report)
        assert_public_summary(summary)
        self.assertFalse(data.exists())
        self.assertTrue(all(row["status"] == "not_run" for row in summary["checks"].values()))
        self.assertEqual(derive_acceptance(summary, self.report)["status"], "engineering_incomplete")

    def test_qualification_whitelists_metrics_and_excludes_private_cases(self):
        private = "PRIVATE-FICTION-SENTENCE"
        source = {"status": "failed", "runs": [{"passed": False, "groups": {"core44": {
            "gate": {"passed": False}, "metrics": {"cases_total": 44}, "per_case": [{"body": private}]}}}],
            "calls": [{"messages": [{"content": private}]}]}
        row = normalize_qualification(source, {}, None, self.report, "openai_compatible", True)
        self.assertEqual(row["runs"][0]["groups"]["core44"]["metrics"], {"cases_total": 44})
        self.assertNotIn(private, json.dumps(row))

    def test_pair_means_come_from_saved_real_dimensions_not_top_level_claims(self):
        raw = {"pairs": [{"task_id": "test", "mean_gain": 99, "review": {
            "author": {"mean": 99, "dimensions": [{"dimension": "rhythm", "applicable": True, "score": 3}]},
            "neutral": {"mean": -99, "dimensions": [{"dimension": "rhythm", "applicable": True, "score": 2}]}}}]}
        pair = normalize_pairs(raw)[0]
        self.assertEqual(pair["author_mean"], 3)
        self.assertEqual(pair["mean_gain"], 1)
        self.assertEqual(pair["applicable_dimensions"], 1)

    def test_null_scores_and_incomplete_style_do_not_pass(self):
        raw = {"passed": True, "complete": False, "pairs": [{"review": {"author": {
            "dimensions": [{"dimension": "rhythm", "applicable": True, "score": None}]}}}]}
        _, effect = normalize_style(raw, {}, None, self.report, "openai_compatible", True)
        self.assertEqual(effect["status"], "incomplete")
        self.assertIsNone(effect["pairs"][0]["author_mean"])

    def test_unproven_chapter_memory_outbox_continuity_stay_unknown(self):
        row = normalize_chapters({"passed": True, "chapters": [{"chapter_no": 1, "state": "DELIVERED"}]}, {})["chapters"][0]
        for field in ("outbox_consistent", "continuity_checked", "memory_version_consistent", "quality_pass", "style_pass", "stopped"):
            self.assertIsNone(row[field], field)

    def test_replay_pass_label_alone_cannot_prove_restart(self):
        replay = normalize_replay({"passed": True, "process_restart": True})
        self.assertFalse(replay["real_process_restart"])
        self.assertIsNone(replay["zero_added_memory"])
        self.assertIsNone(replay["zero_added_calls"])

    def test_missing_memory_commit_proof_downgrades_two_chapter_pass_label(self):
        result = normalize_chapters({"passed": True, "chapters": [{"chapter_no": 1}, {"chapter_no": 2}]}, {})
        self.assertEqual(result["status"], "incomplete")
        observed = {"1": {"memory_version_consistent": True}, "2": {"memory_version_consistent": False}}
        self.assertEqual(normalize_chapters({"passed": True, "chapters": [{"chapter_no": 1}, {"chapter_no": 2}]}, observed)["status"], "incomplete")

    def test_engineering_pass_requires_current_source_hashes(self):
        source = self.root / "module.py"
        source.write_text("old", encoding="utf-8")
        raw = {"tests_run": 7, "exit_code": 0, "failures": 0, "errors": 0,
               "code_manifest": {"module.py": hashlib.sha256(source.read_bytes()).hexdigest()}}
        self.assertEqual(normalize_engineering(raw, None, self.report, self.root)["status"], "pass")
        source.write_text("new", encoding="utf-8")
        self.assertEqual(normalize_engineering(raw, None, self.report, self.root)["status"], "stale")
        raw.pop("code_manifest")
        self.assertEqual(normalize_engineering(raw, None, self.report, self.root)["status"], "stale")

    def test_checkpoint_cannot_escape_expected_local_data_root(self):
        outside = self.root / "outside.json"
        outside.write_text('{"body":"private"}', encoding="utf-8")
        selected = select_style_evidence(self.report, self.root / "data", {"style_checkpoint_path": str(outside)})
        self.assertIsNone(selected)
        self.assertFalse((self.report / "private").exists())

    def test_valid_private_checkpoint_is_hash_linked_without_public_body(self):
        folder = self.root / "data/checkpoints"
        folder.mkdir(parents=True)
        source = folder / "style.json"
        source.write_text('{"status":"failed","body":"private"}', encoding="utf-8")
        path = select_style_evidence(self.report, self.root / "data", {"style_checkpoint_path": str(source)})
        self.assertTrue(path.is_relative_to(self.report / "private"))
        self.assertEqual(path.read_bytes(), source.read_bytes())


if __name__ == "__main__":
    unittest.main()
