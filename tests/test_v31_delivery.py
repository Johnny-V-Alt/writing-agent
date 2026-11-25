"""Delivery state oracles from v3.1 acceptance-cases.json, using synthetic files.

The fixtures exercise reporting, not real model effects. No credentials, cloud
calls or application databases are used.
"""
from __future__ import annotations
import copy
import hashlib
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tools.v31_delivery import build_delivery_report, derive_acceptance

NOW = datetime(2026, 11, 11, 12, 0, tzinfo=timezone.utc)
H = "a" * 64


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="novel-v31-delivery-")
        self.root = Path(self.tmp.name)
        self.summary = self._complete()

    def tearDown(self): self.tmp.cleanup()

    def _record(self, name, kind="cloud_real"):
        path = self.root / (name + ".json")
        path.write_text(json.dumps({"synthetic_fixture": True, "component": name}), encoding="utf-8")
        return {"status": "pass", "required_checks": [name + ".CHECK"], "evidence": [{
            "check_id": name + ".CHECK", "artifact": path.name,
            "artifact_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "status": "pass", "run_kind": kind, "command": "synthetic reporting test; no model invocation",
            "expected": "fixture invariant", "actual": "fixture invariant"}]}

    def _complete(self):
        current = {"qualification_fingerprint": H, "candidate_hash": "b"*64,
                   "index_generation_id": "idx-current", "trial_hash": "c"*64}
        checks = {name: self._record(name, "program" if name == "engineering" else "cloud_real")
                  for name in ("engineering", "qualification", "style_data", "style_effect", "two_chapters")}
        groups = {}
        for name, total, positive in (("core44", 44, 17), ("fields6", 6, 5), ("transfer12", 12, 6)):
            groups[name] = {"gate": {"passed": True}, "metrics": {
                "cases_total": total, "cases_run": total, "allowed_match": total,
                "false_supported_count": 0, "positive_total": positive, "positive_correct": positive}}
        checks["qualification"].update(fingerprint=H, run_kind="cloud_real",
            expires_at=(NOW+timedelta(hours=1)).isoformat(), runs=[
                {"run_id": "r1", "passed": True, "groups": copy.deepcopy(groups)},
                {"run_id": "r2", "passed": True, "groups": copy.deepcopy(groups)}])
        for name in ("style_data", "style_effect"):
            checks[name].update({k: current[k] for k in ("candidate_hash", "index_generation_id", "trial_hash")})
        checks["style_data"]["specificity"] = {"passed": True, "grounded_rules": 3, "author_patterns": 2, "source_count": 3}
        checks["style_effect"].update(run_kind="cloud_real", pairs=[{
            "task_id": f"task-{i}", "conditions_matched": True, "evaluation_valid": True,
            "author_basic_pass": True, "author_mean": 3.4, "author_min": 3,
            "applicable_dimensions": 5, "mean_gain": .5} for i in range(3)])
        checks["two_chapters"].update(run_kind="cloud_real", real_effect=True, chapters=[{
            "state": "DELIVERED", "quality_pass": True, "style_pass": True,
            "continuity_checked": True, "outbox_consistent": True, "stopped": True,
            "body_hash": str(i+1)*64, "chars": 2450+i*60} for i in range(2)], replay={
            key: True for key in ("real_process_restart", "same_jobs", "same_bodies",
                                  "zero_added_calls", "zero_added_chapters", "zero_added_memory")})
        return {"version": "3.1", "current": current, "checks": checks,
                "api": {"required": True, "secret_ready": True,
                        "required_scopes": ["author_calibration", "two_chapters"],
                        "consented_scopes": ["author_calibration", "two_chapters"]},
                "author_confirmation": {}, "changed_files": ["app/providers/runtime.py"],
                "tests": {"command": "synthetic tests", "result": "not an actual app verdict"},
                "external_data": {"destination": "DeepSeek", "categories": ["synthetic_case"], "call_summary": "test fixture only"},
                "user_entry": {"startup_command": "python run.py", "url": "http://127.0.0.1:8899/"}}

    def derive(self, summary=None): return derive_acceptance(summary or self.summary, self.root, NOW)

    def test_case01_terminal_tasks_do_not_override_failed_effect(self):
        self.summary["all_tasks_terminal"] = True
        self.summary["checks"]["qualification"]["status"] = "fail"
        self.summary["checks"]["two_chapters"]["status"] = "blocked"
        self.assertEqual(self.derive()["status"], "model_or_effect_blocked")

    def test_case02_report_pass_does_not_override_engineering_fail(self):
        self.summary["report_task"] = "pass"
        self.summary["checks"]["engineering"]["status"] = "fail"
        self.assertEqual(self.derive()["status"], "engineering_incomplete")

    def test_case03_missing_local_key(self):
        self.summary["api"]["secret_ready"] = False
        self.assertEqual(self.derive()["status"], "awaiting_api_setup")

    def test_case04_specific_data_consent_is_required(self):
        self.summary["api"]["consented_scopes"] = []
        self.assertEqual(self.derive()["status"], "awaiting_api_setup")
        self.assertIn("consent:author_calibration", self.derive()["missing_setup"])

    def test_case05_stale_qualification(self):
        self.summary["checks"]["qualification"]["fingerprint"] = "d"*64
        self.assertEqual(self.derive()["status"], "model_or_effect_blocked")

    def test_case06_ready_is_not_accepted(self):
        self.assertEqual(self.derive()["status"], "ready_for_author_review")
        self.assertFalse(self.derive()["author_confirmed_current"])

    def test_case07_only_current_author_confirmation_accepts(self):
        self.summary["author_confirmation"] = {**self.summary["current"], "kind": "author",
            "source": "local_user_action", "confirmed_at": (NOW-timedelta(minutes=1)).isoformat()}
        self.assertEqual(self.derive()["status"], "accepted_for_trial_use")
        self.summary["author_confirmation"]["trial_hash"] = "old"
        self.assertEqual(self.derive()["status"], "ready_for_author_review")

    def test_case08_development_confirmation_is_not_author(self):
        self.summary["author_confirmation"] = {**self.summary["current"], "kind": "development_test",
            "source": "local_user_action", "confirmed_at": (NOW-timedelta(minutes=1)).isoformat()}
        self.assertFalse(self.derive()["author_confirmed_current"])

    def test_case09_format_pass_and_null_scores_do_not_prove_style(self):
        self.summary["checks"]["style_effect"]["pairs"][0]["author_mean"] = None
        result = self.derive()
        self.assertFalse(result["style_effect_provisional"])
        self.assertEqual(result["status"], "model_or_effect_blocked")

    def test_case10_modified_artifact_is_stale(self):
        (self.root/"two_chapters.json").write_text("changed", encoding="utf-8")
        result = self.derive()
        self.assertEqual(result["components"]["two_chapters"], "stale")
        self.assertIn("artifact_hash_mismatch", result["reasons"]["two_chapters"])

    def test_case11_new_current_evidence_can_clear_old_block(self):
        self.summary["old_attempts"] = [{"qualification": "fail", "two_chapters": "blocked"}]
        self.assertEqual(self.derive()["status"], "ready_for_author_review")

    def test_missing_artifact_cannot_be_a_pass(self):
        (self.root/"engineering.json").unlink()
        self.assertEqual(self.derive()["status"], "engineering_incomplete")

    def test_artifact_cannot_escape_report_root(self):
        self.summary["checks"]["engineering"]["evidence"][0]["artifact"] = "../outside.json"
        self.assertIn("artifact_outside_root", self.derive()["reasons"]["engineering"])

    def test_dangerous_false_support_prevents_qualification(self):
        self.summary["checks"]["qualification"]["runs"][0]["groups"]["core44"]["metrics"]["false_supported_count"] = 1
        self.assertFalse(self.derive()["model_qualified_current"])

    def test_empty_positive_denominator_and_expired_qualification_fail(self):
        q = self.summary["checks"]["qualification"]
        q["runs"][1]["groups"]["core44"]["metrics"]["positive_total"] = 0
        q["expires_at"] = (NOW-timedelta(seconds=1)).isoformat()
        self.assertFalse(self.derive()["model_qualified_current"])

    def test_stub_and_object_recreation_are_not_real_two_chapter_effect(self):
        self.summary["checks"]["two_chapters"]["run_kind"] = "stub"
        self.summary["checks"]["two_chapters"]["replay"]["real_process_restart"] = False
        self.assertFalse(self.derive()["two_chapter_verified"])

    def test_fresh_component_fingerprint_is_required_when_supplied(self):
        self.summary["current"]["component_fingerprints"] = {"engineering": "new"}
        self.summary["checks"]["engineering"]["dependency_fingerprint"] = "old"
        self.assertEqual(self.derive()["status"], "engineering_incomplete")

    def test_public_report_rejects_credentials_raw_text_and_reasoning(self):
        for key, value in (("api_key", "not-even-an-sk-key"), ("body", "private novel"),
                           ("reasoning_content", "private thoughts"), ("excerpt", "author words")):
            unsafe = copy.deepcopy(self.summary); unsafe[key] = value
            with self.assertRaises(ValueError): build_delivery_report(unsafe, self.root, NOW)
        unsafe = copy.deepcopy(self.summary); unsafe["tests"]["command"] = "Authorization: Bearer secret"
        with self.assertRaises(ValueError): build_delivery_report(unsafe, self.root, NOW)

    def test_report_contains_only_safe_summary_and_real_current_state(self):
        report = build_delivery_report(self.summary, self.root, NOW)
        self.assertIn("ready_for_author_review", report)
        self.assertIn("未确认当前版本", report)
        self.assertIn("engineering.json", report)
        self.assertNotIn("accepted_for_trial_use", report)
        self.assertNotIn("第三方审计通过", report)


if __name__ == "__main__": unittest.main()
