"""v2 修复包 59 条验收映射：case → 真实 fixture / 测试节点 / 真实运行 / 未测原因。

只记录实际执行结果；PARTIAL/NOT_IMPLEMENTED/NOT_RUN/AWAITING_USER 都不等于通过。
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PACK = r"C:\Users\ASUS\Documents\Trae-CN\default\_inspect_repair_v2"
CASES = os.path.join(PACK, "acceptance-cases.json")
FIXTURES = os.path.join(PROJECT, "tests", "fixtures", "semantic-fixtures.json")
CALIBRATION = os.path.join(PROJECT, "_devtest", "calibration-run.json")
CHAPTER_RUN = os.path.join(PROJECT, "_devtest", "chapter-run.json")
OUT = os.path.join(PROJECT, "reports", "v2-acceptance-mapping.json")

A = "tests.test_acceptance_cases.AcceptanceCaseTest."
R = "tests.test_repair_behaviours.RepairBehaviourTest."
F = "tests.test_flows.BehaviourTest."
Q = "tests.test_v21_p2_delete_migration."
Y = "tests.test_v21_p2_recovery."
S = "tests.test_v21_p2_semantics_style."
U = "tests.test_v21_p2_unknown_auth."
NAMES = ["陈默", "老周", "林舟", "赵青", "两人"]

# ("fixtures", [ids]) / ("node", node) / ("real", key) / ("partial", node, reason)
# ("missing", reason) / ("notrun", reason) / ("await", reason)
MAPPING: dict[str, list[tuple]] = {
    "V2-FACT-01": [("fixtures", ["F01", "F02"])],
    "V2-FACT-02": [("fixtures", ["F03"])],
    "V2-FACT-03": [("fixtures", ["F04", "F05", "F19", "F20"])],
    "V2-FACT-04": [("fixtures", ["F06", "F07", "F14", "F15"])],
    "V2-FACT-05": [("fixtures", ["F08", "F09", "F12", "F13"])],
    "V2-FACT-06": [("fixtures", ["F10", "F11", "F18"])],
    "V2-FACT-07": [("fixtures", ["F16", "F17"]),
                   ("node", R + "test_event_summary_foreshadow_unverified_not_written"),
                   ("node", R + "test_partial_event_description_falls_back_to_body_sentence")],
    "V2-FACT-08": [("node", U + "UnknownResolutionContractTest.test_omitting_unknown_id_keeps_blocking"),
                   ("node", U + "UnknownResolutionContractTest.test_resolved_requires_verified_operation"),
                   ("node", U + "UnknownResolutionContractTest.test_resolution_without_locatable_evidence_blocks")],
    "V2-FACT-09": [("node", U + "ChapterRevisionConsistencyTest.test_removing_handoff_invalidates_old_evidence_and_keeps_outbox_in_sync")],

    "V2-PLOT-01": [("fixtures", ["P01", "P02", "P03"])],
    "V2-PLOT-02": [("fixtures", ["P06", "P07"])],
    "V2-PLOT-03": [("fixtures", ["P04", "P05", "P11", "P12"])],
    "V2-PLOT-04": [("fixtures", ["P08", "P09", "P10"])],
    "V2-PLOT-05": [("node", R + "test_model_program_conflict_uses_evidence_backed_verdict")],
    "V2-PLOT-06": [("node", A + "test_plot03_compound_requirements_are_checked_separately"),
                   ("node", A + "test_plot05_fallback_keeps_full_long_directive_and_negation")],

    "V2-AUTH-01": [("fixtures", ["A01", "A02"])],
    "V2-AUTH-02": [("fixtures", ["A03", "A04", "A05", "A06"])],
    "V2-AUTH-03": [("node", U + "AuthorizationGrantEvidenceTest.test_forged_grant_is_dropped_not_zero_span"),
                   ("node", U + "AuthorizationGrantEvidenceTest.test_negated_or_conditional_evidence_is_not_a_grant"),
                   ("node", U + "AuthorizationGrantEvidenceTest.test_explicit_permission_is_kept")],

    "V2-QA-01": [("node", R + "test_model_report_schema_and_evidence_validation"),
                 ("node", R + "test_model_report_single_evidence_object_and_quote_glyphs_are_normalized"),
                 ("node", R + "test_evidence_offsets_snap_only_unique_quote")],
    "V2-QA-02": [("node", S + "QuoteDisambiguationTest.test_duplicate_sentence_and_short_fragment_are_unknown"),
                  ("node", S + "QuoteDisambiguationTest.test_unique_long_quote_is_accepted_and_receipt_matches_body")],
    "V2-QA-03": [("node", R + "test_model_report_schema_and_evidence_validation"),
                 ("node", R + "test_sanitize_drops_unlocatable_evidence_to_unknown"),
                 ("node", F + "test_invalid_json_does_not_deliver"),
                 ("node", R + "test_critical_unknowns_block_delivery")],
    "V2-QA-04": [("node", R + "test_revision_with_new_hard_error_is_regressed"),
                 ("node", A + "test_rec03_revision_rounds_are_not_reset_on_resume")],
    "V2-QA-05": [("node", S + "SemanticDivisionTest.test_stage_input_contains_claims_and_candidates"),
                 ("node", S + "SemanticDivisionTest.test_candidate_without_model_evidence_is_unknown"),
                 ("node", S + "SemanticDivisionTest.test_gate_consumes_receipt_and_fails_closed")],

    "V2-CORPUS-01": [("real", "calibration")],
    "V2-CORPUS-02": [("missing", "标题/落款/错字/有意重复不作为风格统计的结构处理无测试")],
    "V2-CORPUS-03": [("node", S + "CorpusSemanticsTest.test_commentary_is_exposition_not_action")],
    "V2-CORPUS-04": [("node", A + "test_style01_sampling_does_not_let_long_source_monopolise"),
                     ("node", S + "CorpusSemanticsTest.test_trial_draft_never_becomes_author_evidence")],
    "V2-CORPUS-05": [("node", S + "CorpusSemanticsTest.test_pov_comes_from_semantic_analysis_not_pronoun_counts")],
    "V2-CORPUS-06": [("node", A + "test_style04_author_period_is_unknown_without_user_labels")],

    "V2-STYLE-01": [("node", S + "StyleScopeTest.test_incompatible_pov_yields_technique_only")],
    "V2-STYLE-02": [("node", "tests.test_style_scene_map.SceneStyleMapTest.test_zero_match_does_not_default_to_primary")],
    "V2-STYLE-03": [("node", S + "StyleScopeTest.test_scene_rules_are_consumed_by_real_stages"),
                    ("node", "tests.test_style_scene_map.SceneStyleMapTest.test_rule_text_reaches_messages_and_gate_rejects_ids_only")],
    "V2-STYLE-04": [("real", "calibration_trial")],

    "V2-INDEX-01": [("node", S + "IndexGenerationTest.test_candidate_rebuild_does_not_touch_confirmed_snapshot"),
                    ("node", A + "test_style_life05_old_snapshot_keeps_index_generation")],
    "V2-INDEX-02": [("node", R + "test_confirm_binds_candidate_own_index_generation")],
    "V2-INDEX-03": [("node", A + "test_style_life04_partial_embedding_failure_does_not_activate_generation"),
                    ("node", A + "test_delete04_rollback_to_revoked_source_is_refused")],
    "V2-INDEX-04": [("node", A + "test_prov04_embedding_requests_disable_truncation"),
                    ("node", A + "test_prov05_vector_validation_rejects_corrupt_shapes")],

    "V2-FEEDBACK-01": [("node", R + "test_feedback_scope_current_vs_character")],
    "V2-FEEDBACK-02": [("node", R + "test_non_core_long_term_preference_applied_next_chapter")],
    "V2-FEEDBACK-03": [("node", R + "test_feedback_scope_current_vs_character"),
                       ("node", R + "test_feedback_request_id_is_idempotent")],
    "V2-FEEDBACK-04": [("node", R + "test_core_long_term_preference_requires_confirmation"),
                       ("node", R + "test_revoke_preference_removes_from_rules")],

    "V2-DELETE-01": [("node", Q + "DeleteRecoveryTest.test_delete01_pending_intent_resumes_after_crash"),
                     ("node", Q + "DeleteRecoveryTest.test_delete01_cleanup_failure_reported_pending_not_complete")],
    "V2-DELETE-02": [("node", Q + "DeleteRecoveryTest.test_delete02_restore_old_db_does_not_revive_source")],

    "V2-NET-01": [("node", S + "EgressCategoryTest.test_raw_sample_denied_without_raw_permission"),
                   ("node", S + "EgressCategoryTest.test_embedding_raw_denied_without_permission")],
    "V2-NET-02": [("node", S + "EgressCategoryTest.test_body_needs_novel_body_category")],
    "V2-NET-03": [("node", A + "test_net06_consent_scope_is_exact"),
                  ("node", A + "test_net07_egress_log_hash_matches_payload")],
    "V2-NET-04": [("node", A + "test_net04_redirect_and_proxy_do_not_expand_egress"),
                  ("node", A + "test_net05_loopback_parsing_rejects_lookalikes"),
                  ("node", F + "test_local_only_blocks_unknown_execution")],
    "V2-PROV-01": [("node", S + "ProviderProtocolTest.test_embedding_and_generation_paths_and_auth")],
    "V2-PROV-02": [("node", A + "test_prov03_ollama_request_honours_context_and_output_budget"),
                   ("node", R + "test_fit_stage_budget_keeps_hard_constraints")],
    "V2-PROV-03": [("node", A + "test_prov07_http_errors_are_typed_and_thinking_is_stripped"),
                   ("node", F + "test_truncation_does_not_deliver"),
                   ("node", F + "test_timeout_pauses_for_resource")],

    "V2-RUN-01": [("real", "calibration")],
    "V2-RUN-02": [("real", "chapter1")],
    "V2-RUN-03": [("real", "chapter2"), ("real", "idempotency")],
    "V2-RUN-04": [("real", "embedding")],
    "V2-RUN-05": [("real", "ui")],

    "V2-REC-01": [("node", Y + "RecoveryCrashWindowTest.test_rec01_real_crash_windows_recover_from_artifacts")],
    "V2-REC-02": [("node", Y + "CommitRaceTest.test_rec02_user_correction_during_writing_blocks_stale_commit"),
                  ("node", Y + "CommitRaceTest.test_rec02_revoke_mid_write_blocks_delivery")],
    "V2-MIG-01": [("node", Q + "MigrationTest.test_mig01_migrates_old_db_without_rewriting_chapters"),
                  ("node", Q + "MigrationTest.test_mig01_fault_injection_rolls_back_and_retry_succeeds")],
    "V2-LONG-01": [("await", "作者未做整体确认，也没有 20 章长篇数据；长期效果不能由开发者代答")],
}


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def fixture_results() -> dict[str, dict]:
    from app.story.checks import program_checks
    from app.story.plot_semantics import evaluate_forbidden_plot, evaluate_plot
    from app.story.semantics import claim_verdict
    with open(FIXTURES, encoding="utf-8") as fh:
        fixtures = json.load(fh)["fixtures"]
    out = {}
    for fx in fixtures:
        kind = fx["kind"]
        if kind == "fact":
            names = NAMES + [str(fx["claim"].get("subject") or "")]
            verdict = claim_verdict(fx["body"], fx["claim"], names)
            actual = verdict["status"]
        elif kind == "plot":
            forbidden = fx["constraint"].get("polarity") == "must_not_happen"
            verdict = ((evaluate_forbidden_plot if forbidden else evaluate_plot)
                       (fx["body"], fx["constraint"]["description"]))
            actual = verdict["status"]
        else:
            report = program_checks(
                body=fx["final_body"], title="试写", brief={}, user_text=fx["user_text"],
                authorized_types=set(),
                chapter_policy={"target_chars": 2500, "soft_min_chars": 2000, "soft_max_chars": 3000})
            actual = "allow" if report["dimensions"]["authorization"] == "pass" else "deny"
        out[fx["fixture_id"]] = {
            "expected": fx["expected_status"], "actual": actual,
            "passed": actual == fx["expected_status"],
            "body_sha256": sha256(fx.get("body") or fx.get("final_body") or ""),
        }
    return out


class Runner:
    def __init__(self) -> None:
        self.cache: dict[str, bool] = {}

    def node(self, node: str) -> bool:
        if node not in self.cache:
            proc = subprocess.run([sys.executable, "-m", "unittest", node], cwd=PROJECT,
                                  capture_output=True, text=True)
            self.cache[node] = proc.returncode == 0
        return self.cache[node]


def load_json(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def main() -> int:
    with open(CASES, encoding="utf-8") as fh:
        cases = json.load(fh)["cases"]
    fixtures = fixture_results()
    runner = Runner()
    cal = load_json(CALIBRATION)
    chapter = load_json(CHAPTER_RUN)
    ui_path = os.path.join(PROJECT, "reports", "v2-ui-run.json")
    ui = load_json(ui_path)

    def real_entry(key: str) -> tuple[str, dict]:
        if key == "calibration":
            imported = (cal.get("imported") or {}).get("imported")
            imported_count = len(imported) if isinstance(imported, list) else int(imported or 0)
            ok = bool(cal) and cal.get("originals_unchanged") is True and imported_count >= 3
            detail = {"report": CALIBRATION, "imported": cal.get("imported"),
                      "originals_unchanged": cal.get("originals_unchanged"),
                      "profile_bound_index": cal.get("profile_bound_index"),
                      "trial_mock": cal.get("trial_mock")}
            return ("PASS" if ok else ("NOT_RUN" if not cal else "FAIL"), detail)
        if key == "calibration_trial":
            text = cal.get("trial_text") or ""
            ok = bool(cal) and cal.get("trial_mock") is False and 500 <= int(cal.get("trial_length") or 0) <= 800
            detail = {"report": CALIBRATION, "trial_length": cal.get("trial_length"),
                      "trial_mock": cal.get("trial_mock"), "trial_sha256": sha256(text),
                      "note": "新场景试写；是否搬用真实经历仍需作者确认"}
            return ("PARTIAL" if ok else ("NOT_RUN" if not cal else "FAIL"), detail)
        if key in ("chapter1", "chapter2"):
            index = 0 if key == "chapter1" else 1
            chapters = (chapter.get("chapters") or [])
            item = chapters[index] if len(chapters) > index else {}
            state = (item.get("job") or {}).get("state")
            chars = int(item.get("char_count") or 0)
            ok = state == "DELIVERED" and 2000 <= chars <= 3000
            detail = {"report": CHAPTER_RUN, "state": state, "char_count": chars,
                      "within_target_2000_3000": state == "DELIVERED" and 2000 <= chars <= 3000,
                      "title": item.get("title"), "request_id": item.get("request_id"),
                      "body_sha256": sha256(item.get("body") or ""),
                      "error": (item.get("job") or {}).get("error")}
            return ("PASS" if ok else ("NOT_RUN" if not item else "PARTIAL"), detail)
        if key == "idempotency":
            path = os.path.join(PROJECT, "_devtest", "restart-idempotency.json")
            data = load_json(path)
            ok = bool(data) and data.get("no_new_chapter") is True and data.get("no_new_job") is True \
                and data.get("no_new_calls") is True and data.get("reused_job") is True
            return ("PASS" if ok else ("NOT_RUN" if not data else "FAIL"),
                    {"report": path if data else None, "result": data or None})
        if key == "embedding":
            probe = (cal.get("probe") or {}).get("embedding") or {}
            detail = {"probe": probe, "note": "无本地嵌入模型；索引降级为关键词，不能称向量实测"}
            return ("NOT_RUN", detail)
        if key == "ui":
            detail = {"report": ui_path if ui else None, "result": ui or None}
            return (str(ui.get("status") or "NOT_RUN"), detail)
        return ("NOT_RUN", {"reason": "未知真实运行项"})

    rows = []
    for case in cases:
        entries = MAPPING.get(case["case_id"]) or [("missing", "未建立执行映射")]
        statuses: list[str] = []
        evidence = []
        for entry in entries:
            kind = entry[0]
            if kind == "fixtures":
                ids = entry[1]
                results = [{"fixture_id": fid, **fixtures[fid]} for fid in ids if fid in fixtures]
                ok = all(item["passed"] for item in results) and len(results) == len(ids)
                statuses.append("PASS" if ok else "FAIL")
                evidence.append({"kind": "semantic_fixture", "node": "tests.test_v2_fixtures",
                                 "fixtures": results})
            elif kind == "node":
                ok = runner.node(entry[1])
                statuses.append("PASS" if ok else "FAIL")
                evidence.append({"kind": "unit_test", "node": entry[1],
                                 "command": f"python -m unittest {entry[1]}",
                                 "result": "passed" if ok else "failed"})
            elif kind == "partial":
                ok = runner.node(entry[1])
                statuses.append("PARTIAL" if ok else "FAIL")
                evidence.append({"kind": "unit_test_partial", "node": entry[1],
                                 "command": f"python -m unittest {entry[1]}",
                                 "result": "passed" if ok else "failed",
                                 "limit": entry[2]})
            elif kind == "real":
                status, detail = real_entry(entry[1])
                statuses.append(status)
                evidence.append({"kind": "real_run", "key": entry[1], **detail})
            elif kind == "missing":
                statuses.append("NOT_IMPLEMENTED")
                evidence.append({"kind": "missing", "reason": entry[1]})
            elif kind == "notrun":
                statuses.append("NOT_RUN")
                evidence.append({"kind": "not_run", "reason": entry[1]})
            elif kind == "await":
                statuses.append("AWAITING_USER")
                evidence.append({"kind": "awaiting_user", "reason": entry[1]})
            else:
                statuses.append("NOT_RUN")
                evidence.append({"kind": "unknown", "reason": str(entry)})
        if any(s == "FAIL" for s in statuses):
            status = "FAIL"
        elif any(s == "AWAITING_USER" for s in statuses):
            status = "AWAITING_USER"
        elif any(s == "NOT_IMPLEMENTED" for s in statuses):
            status = "NOT_IMPLEMENTED"
        elif any(s == "NOT_RUN" for s in statuses):
            status = "NOT_RUN"
        elif any(s == "PARTIAL" for s in statuses):
            status = "PARTIAL"
        else:
            status = "PASS"
        rows.append({"case_id": case["case_id"], "module": case["module"],
                     "scenario": case["scenario"], "test_level": case["test_level"],
                     "required": case.get("required"), "status": status, "evidence": evidence})

    counts: dict[str, int] = {}
    for row in rows:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    report = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "project": PROJECT,
        "acceptance_source": CASES,
        "total_cases": len(rows),
        "counts": counts,
        "note": ("只记录真实执行结果；PARTIAL/NOT_IMPLEMENTED/NOT_RUN/AWAITING_USER 均不等于通过。"
                 "历史测试全绿不代表本包 59 条全过。"),
        "fixture_run": {"total": len(fixtures),
                        "passed": sum(1 for v in fixtures.values() if v["passed"])},
        "cases": rows,
    }
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=1)
    print(json.dumps({"total": len(rows), "counts": counts,
                      "fixtures": report["fixture_run"]}, ensure_ascii=False))
    for row in rows:
        if row["status"] != "PASS":
            print(f"{row['status']:16s} {row['case_id']:14s} {row['scenario']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
