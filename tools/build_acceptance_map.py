"""为修复包 96 条验收生成可执行映射：case → 测试节点/命令 → 真实结果。

不把"历史 31 项全绿"当成 96 条全过；没有测试节点的 case 明确标 NOT_IMPLEMENTED，
需要真实模型/真实向量/UI 手测的 case 明确标 NOT_RUN 并写原因。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PACK = (r"C:\Users\ASUS\Documents\Trae-CN\default\_inspect_repair_v1")
CASES = os.path.join(PACK, "acceptance-cases.json")
REG_REPORT = os.path.join(PACK, "reports", "repair-regressions.json")
REAL_REPORT = os.path.join(PROJECT, "reports", "real-ollama.json")
OUT = os.path.join(PROJECT, "reports", "acceptance-mapping.json")

A = "tests.test_acceptance_cases.AcceptanceCaseTest."
R = "tests.test_repair_behaviours.RepairBehaviourTest."
F = "tests.test_flows.BehaviourTest."
E = "tests.test_e2e."
C = "tests.test_contracts."

# ("project", 节点) / ("repair", 节点) / ("notrun", 原因) / ("missing", 原因)
MAPPING: dict[str, list[tuple[str, str]]] = {
    "AUTH-01": [("repair", "test_audit_regressions.AuditRegression.test_authorization_negation_does_not_allow_death")],
    "AUTH-02": [("repair", "test_audit_regressions.AuditRegression.test_authorization_grant_cannot_expand_to_another_character")],
    "AUTH-03": [("project", A + "test_auth03_explicit_grant_permits_scoped_death")],
    "AUTH-04": [("project", A + "test_auth04_question_and_dream_do_not_authorize_real_death")],
    "AUTH-05": [("project", A + "test_auth05_withdrawal_and_conditional_authorization_expire")],
    "AUTH-06": [("project", R + "test_relationship_major_requires_authorization"),
                ("project", R + "test_ordinary_argument_does_not_trigger_relationship_impact")],

    "FACT-01": [("project", R + "test_negated_death_does_not_support_death_fact"),
                ("project", R + "test_dream_death_does_not_support_real_death_fact"),
                ("project", R + "test_negated_presence_does_not_support_location_fact"),
                ("project", R + "test_attempt_and_plan_do_not_support_real_fact")],
    "FACT-02": [("repair", "test_audit_regressions.AuditRegression.test_fact_wrong_before_version_is_rejected")],
    "FACT-03": [("repair", "test_audit_regressions.AuditRegression.test_fact_valid_ordinary_location_is_accepted"),
                ("project", R + "test_positive_death_and_location_evidence_still_accepted")],
    "FACT-04": [("repair", "test_audit_regressions.AuditRegression.test_fact_unlocatable_evidence_is_rejected")],
    "FACT-05": [("project", A + "test_fact05_unknown_entity_update_is_rejected_not_added"),
                ("project", A + "test_fact05_cross_book_update_does_not_touch_other_book")],
    "FACT-06": [("project", A + "test_fact06_hearsay_updates_epistemic_fact_but_not_real_state"),
                ("project", R + "test_subjective_dream_fact_allowed_but_real_state_rejected")],
    "FACT-07": [("project", R + "test_critical_unknowns_block_delivery")],

    "QA-01": [("repair", "test_audit_regressions.AuditRegression.test_review_invalid_json_does_not_deliver")],
    "QA-02": [("project", R + "test_model_report_schema_and_evidence_validation")],
    "QA-03": [("repair", "test_audit_regressions.AuditRegression.test_review_critical_unknown_is_blocking"),
              ("project", R + "test_model_constraint_without_evidence_cannot_clear_unknown")],
    "QA-04": [("repair", "test_audit_regressions.AuditRegression.test_review_valid_complete_report_can_pass")],
    "QA-05": [("project", R + "test_revision_with_new_hard_error_is_regressed")],
    "QA-06": [("project", R + "test_model_report_schema_and_evidence_validation")],

    "NET-01": [("repair", "test_audit_regressions.AuditRegression.test_local_mode_blocks_remote_endpoint_with_local_label")],
    "NET-02": [("repair", "test_audit_regressions.AuditRegression.test_local_mode_allows_registered_loopback")],
    "NET-03": [("repair", "test_audit_regressions.AuditRegression.test_local_mode_blocks_unknown_execution")],
    "NET-04": [("project", A + "test_net04_redirect_and_proxy_do_not_expand_egress")],
    "NET-05": [("project", A + "test_net05_loopback_parsing_rejects_lookalikes")],
    "NET-06": [("project", A + "test_net06_consent_scope_is_exact")],
    "NET-07": [("project", A + "test_net07_egress_log_hash_matches_payload")],

    "IDEM-01": [("repair", "test_audit_regressions.AuditRegression.test_idempotency_active_request_replays")],
    "IDEM-02": [("repair", "test_audit_regressions.AuditRegression.test_idempotency_delivered_retry_omitted_version")],
    "IDEM-03": [("repair", "test_audit_regressions.AuditRegression.test_idempotency_delivered_retry_original_version")],
    "IDEM-04": [("repair", "test_audit_regressions.AuditRegression.test_idempotency_changed_input_still_conflicts")],
    "IDEM-05": [("project", A + "test_idem05_concurrent_claims_create_at_most_one_job")],

    "REC-01": [("repair", "test_audit_regressions.AuditRegression.test_restart_can_resume_inflight_job")],
    "REC-02": [("project", A + "test_rec02_resume_drafted_uses_saved_body")],
    "REC-03": [("project", A + "test_rec03_revision_rounds_are_not_reset_on_resume")],
    "REC-04": [("project", F + "test_outbox_replayed_after_crash")],
    "REC-05": [("repair", "test_audit_regressions.AuditRegression.test_outbox_replay_can_return_original_body")],
    "REC-06": [("project", A + "test_rec06_cancel_before_commit_blocks_and_after_commit_is_honest")],
    "REC-07": [("project", A + "test_rec07_changed_memory_version_stops_commit")],

    "STYLE-LIFE-01": [("repair", "test_audit_regressions.AuditRegression.test_style_rollback_to_confirmed_history")],
    "STYLE-LIFE-02": [("repair", "test_audit_regressions.AuditRegression.test_style_candidate_is_not_automatically_activated")],
    "STYLE-LIFE-03": [("repair", "test_audit_regressions.AuditRegression.test_style_replacement_failure_keeps_old_snapshot")],
    "STYLE-LIFE-04": [("project", A + "test_style_life04_partial_embedding_failure_does_not_activate_generation")],
    "STYLE-LIFE-05": [("project", A + "test_style_life05_old_snapshot_keeps_index_generation")],
    "STYLE-LIFE-06": [("project", A + "test_style_life06_confirm_binds_exact_candidate_hash")],

    "DELETE-01": [("repair", "test_audit_regressions.AuditRegression.test_style_explicit_delete_purges_active_raw_and_derived")],
    "DELETE-02": [("project", "tests.test_v21_p2_delete_migration.DeleteRecoveryTest.test_delete02_restore_old_db_does_not_revive_source")],
    "DELETE-03": [("repair", "test_audit_regressions.AuditRegression.test_restore_cannot_undo_latest_revocation")],
    "DELETE-04": [("project", A + "test_delete04_rollback_to_revoked_source_is_refused")],
    "DELETE-05": [("project", A + "test_delete05_revoke_before_final_blocks_delivery")],
    "DELETE-06": [("project", A + "test_delete06_reimport_after_revoke_makes_new_revision")],

    "PROV-01": [("repair", "test_audit_regressions.AuditRegression.test_provider_path_and_auth_header")],
    "PROV-02": [("project", A + "test_prov07_http_errors_are_typed_and_thinking_is_stripped"),
                ("project", F + "test_invalid_json_does_not_deliver")],
    "PROV-03": [("project", A + "test_prov03_ollama_request_honours_context_and_output_budget")],
    "PROV-04": [("project", A + "test_prov04_embedding_requests_disable_truncation")],
    "PROV-05": [("project", A + "test_prov05_vector_validation_rejects_corrupt_shapes")],
    "PROV-06": [("project", F + "test_truncation_does_not_deliver")],
    "PROV-07": [("project", A + "test_prov07_http_errors_are_typed_and_thinking_is_stripped")],

    "PLOT-01": [("repair", "test_audit_regressions.AuditRegression.test_plot_semantic_completion_is_not_exact_phrase_hard_error")],
    "PLOT-02": [("project", A + "test_plot02_planned_mentioned_or_negated_trip_is_unmet")],
    "PLOT-03": [("project", A + "test_plot03_compound_requirements_are_checked_separately"),
                ("project", R + "test_constraint_unknown_states_missing_clue")],
    "PLOT-04": [("project", R + "test_forbidden_action_negated_is_not_violation")],
    "PLOT-05": [("project", A + "test_plot05_fallback_keeps_full_long_directive_and_negation")],
    "PLOT-06": [("project", R + "test_revision_with_new_hard_error_is_regressed")],

    "TEXT-01": [("repair", "test_audit_regressions.AuditRegression.test_clean_preserves_authorial_repetition")],
    "TEXT-02": [("project", A + "test_text02_page_number_cleanup_keeps_original_mapping")],
    "TEXT-03": [("project", A + "test_text03_encoding_detection_handles_bom_and_gb18030")],
    "TEXT-04": [("repair", "test_audit_regressions.AuditRegression.test_chunks_have_exact_codepoint_offsets")],
    "TEXT-05": [("project", A + "test_text05_long_paragraph_is_not_cut_mid_sentence")],
    "TEXT-06": [("project", A + "test_text06_reuse_span_maps_back_to_original_body")],

    "POV-01": [("repair", "test_audit_regressions.AuditRegression.test_explicit_first_person_is_preserved")],
    "POV-02": [("project", A + "test_pov02_default_limited_and_explicit_omniscient_preserved")],
    "POV-03": [("project", "tests.test_style_scene_map.SceneStyleMapTest.test_book_pov_overrides_plan_and_filters_substyle")],
    "POV-04": [("missing", "视角修改作用域（仅本章/长期）的用例未实现；场景级规则测试不覆盖作用域持久化")],

    "STYLE-01": [("project", A + "test_style01_sampling_does_not_let_long_source_monopolise")],
    "STYLE-02": [("project", "tests.test_style_scene_map.SceneStyleMapTest.test_scene_scope_changes_rules")],
    "STYLE-03": [("project", "tests.test_style_scene_map.SceneStyleMapTest.test_zero_match_does_not_default_to_primary"),
                 ("project", "tests.test_v21_p2_semantics_style.StyleScopeTest.test_incompatible_pov_yields_technique_only")],
    "STYLE-04": [("project", A + "test_style04_author_period_is_unknown_without_user_labels")],
    "STYLE-05": [("project", R + "test_feedback_scope_current_vs_character")],
    "STYLE-06": [("project", R + "test_core_long_term_preference_requires_confirmation"),
                 ("project", R + "test_non_core_long_term_preference_applied_next_chapter")],
    "STYLE-07": [("project", "tests.test_style_scene_map.SceneStyleMapTest.test_rule_text_reaches_messages_and_gate_rejects_ids_only"),
                 ("project", "tests.test_v21_p2_semantics_style.StyleScopeTest.test_scene_rules_are_consumed_by_real_stages")],

    "MEM-01": [("project", R + "test_relevant_fact_survives_many_newer_facts")],
    "MEM-02": [("project", R + "test_early_foreshadow_recalled_at_late_chapter")],
    "MEM-03": [("project", A + "test_mem03_late_related_foreshadow_is_recalled")],
    "MEM-04": [("project", R + "test_character_knowledge_gap")],
    "MEM-05": [("project", R + "test_correction_supersedes_old_fact")],
    "MEM-06": [("project", R + "test_same_event_id_isolated_between_books")],
    "MEM-07": [("project", R + "test_pending_beat_persists_then_fulfilled"),
               ("project", R + "test_pending_beat_overridden_by_user")],
    "MEM-08": [("project", R + "test_revise_chapter_reprojects_facts")],

    "RUN-01": [("project", "discover")],
    "RUN-02": [("manual", {
        "status": "FAIL",
        "method": "v2.1 真实本地模型单章（qwen2.5:7b），正常界面/API 流程",
        "observed": "v21-ch1/ch1b/ch1c/ch1d 共 4 次均为 NEEDS_RECOVERY；最后草稿 2829 字，"
                    "因质量复核重要问题缺少可定位证据而 COMMIT_FAILED。",
        "conclusion": "当前版本未产出可交付单章；失败归因模型证据契约能力，非剧情/记忆门禁。",
    })],
    "RUN-03": [("manual", {
        "status": "FAIL",
        "method": "v2.1 真实本地模型两章（qwen2.5:7b，正常界面/API 流程），4 次第1章尝试 + 0 次第2章",
        "observed": "第1章 v21-ch1/ch1b/ch1c/ch1d 全部 NEEDS_RECOVERY，均失败在质量复核字段契约"
                    "（fmt/known_open/known/无定位证据）；最后草稿 2829 字但 COMMIT_FAILED，未交付，"
                    "第2章无法开始。",
        "conclusion": "7B 无法稳定产出带可定位证据的质量复核结果；按失败签名归因，正文承接未验证。",
    })],
    "RUN-04": [("notrun", "本机无嵌入模型且未下载；真实向量索引/查询不可测，检索降级为关键词")],
    "RUN-05": [("manual", {
        "method": "浏览器界面手工复测（Chrome，项目内 UI）",
        "steps": "打开书籍→在反馈框输入“这一章雨声描写不错，下一章继续保持”→提交",
        "observed": "toast“反馈已记录，仅作用于当前文本…”；列表新增 general · recorded；"
                    "GET /feedback 复核 scope=chapter, chapter_no=1, status=recorded",
        "at": "2026-10-31",
    })],
    "RUN-06": [("project", R + "test_check_model_report_cached_between_calls"),
               ("project", R + "test_fit_stage_budget_keeps_hard_constraints")],
    "RUN-07": [("project", A + "test_run07_default_is_mock_and_ui_has_no_external_cdn")],
    "RUN-08": [("notrun", "长篇效果评估需要多章真实生成与人工评估，未执行")],
}


def main() -> int:
    with open(CASES, encoding="utf-8") as fh:
        cases = json.load(fh)["cases"]
    with open(REG_REPORT, encoding="utf-8") as fh:
        passed_reg = set(json.load(fh).get("passed_test_ids") or [])
    real = {}
    if os.path.exists(REAL_REPORT):
        with open(REAL_REPORT, encoding="utf-8") as fh:
            real = json.load(fh)

    cache: dict[str, str] = {}
    rows = []
    for case in cases:
        cid = case["case_id"]
        entries = MAPPING.get(cid)
        if not entries:
            entries = [("missing", "未建立执行映射")]
        results = []
        statuses = []
        for kind, value in entries:
            if kind == "missing":
                statuses.append("NOT_IMPLEMENTED")
                results.append({"kind": "missing", "reason": value})
                continue
            if kind == "notrun":
                statuses.append("NOT_RUN")
                results.append({"kind": "notrun", "reason": value})
                continue
            if kind == "manual":
                item = dict(value)
                verdict = item.pop("status", "PASS")
                statuses.append(verdict)
                results.append({"kind": "manual_check", **item})
                continue
            if kind == "real":
                steps = real.get("steps") or {}
                if value == "chapter1":
                    step = steps.get("chapter1") or {}
                    ok = step.get("state") == "DELIVERED"
                    detail = {"state": step.get("state"), "chars": step.get("chars"),
                              "title": step.get("title"), "error": step.get("error")}
                elif value == "chapter2":
                    step = steps.get("chapter2") or {}
                    ok = step.get("state") == "DELIVERED"
                    detail = {"state": step.get("state"), "chars": step.get("chars"),
                              "title": step.get("title"), "error": step.get("error")}
                else:
                    step = steps.get("embedding_probe") or {}
                    ok = False
                    detail = {"available": step.get("available"),
                              "reason": step.get("error") or step.get("reason") or "未配置嵌入适配器"}
                statuses.append("PASS" if ok else ("NOT_RUN" if not step else "FAIL"))
                results.append({"kind": "real_run", "report": REAL_REPORT,
                                "command": "python _verify\\real_ollama.py", **detail})
                continue
            if kind == "repair":
                ok = value in passed_reg
                statuses.append("PASS" if ok else "FAIL")
                results.append({"kind": "repair_regression", "node": value,
                                "command": 'python -B regression/run_regressions.py --project "D:/novel-agent"',
                                "result": "passed" if ok else "not_in_passed_list"})
                continue
            if value == "discover":
                key = "discover"
                if key not in cache:
                    proc = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-q"],
                                          cwd=PROJECT, capture_output=True, text=True)
                    cache[key] = "PASS" if proc.returncode == 0 else "FAIL"
                statuses.append(cache[key])
                results.append({"kind": "command", "node": "unittest discover -s tests",
                                "command": "python -m unittest discover -s tests -q",
                                "result": cache[key].lower()})
                continue
            key = value
            if key not in cache:
                proc = subprocess.run([sys.executable, "-m", "unittest", key], cwd=PROJECT,
                                      capture_output=True, text=True)
                cache[key] = "PASS" if proc.returncode == 0 else "FAIL"
            statuses.append(cache[key])
            results.append({"kind": "unit_test", "node": key,
                            "command": f"python -m unittest {key}",
                            "result": cache[key].lower()})
        if any(s == "FAIL" for s in statuses):
            status = "FAIL"
        elif all(s == "NOT_RUN" for s in statuses):
            status = "NOT_RUN"
        elif any(s == "NOT_IMPLEMENTED" for s in statuses):
            status = "NOT_IMPLEMENTED"
        elif all(s == "NOT_RUN" or s == "NOT_IMPLEMENTED" for s in statuses):
            status = "NOT_RUN"
        elif any(s == "NOT_RUN" for s in statuses):
            status = "PASS_WITH_NOT_RUN"
        else:
            status = "PASS"
        rows.append({
            "case_id": cid, "fix_id": case["fix_id"], "scenario": case["scenario"],
            "test_level": case["test_level"], "must_pass": case["must_pass"],
            "status": status, "evidence": results,
        })

    counts: dict[str, int] = {}
    for row in rows:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    report = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "project": PROJECT,
        "acceptance_source": CASES,
        "total_cases": len(rows),
        "counts": counts,
        "note": "只记录真实执行结果；NOT_IMPLEMENTED/NOT_RUN 不等于通过，历史 31 项回归不代表 96 条全过。",
        "cases": rows,
    }
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=1)
    print(json.dumps({"total": len(rows), "counts": counts}, ensure_ascii=False))
    for row in rows:
        if row["status"] != "PASS":
            print(f"{row['status']:16s} {row['case_id']:14s} {row['scenario']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
