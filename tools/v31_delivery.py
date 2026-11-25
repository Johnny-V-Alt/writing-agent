"""Derive acceptance from a public-safe, explicit evidence summary.

This tool checks consistency and artifacts; it cannot prove a developer did not
fabricate evidence. It does not call models, inspect credentials or execute any
command stored in the input. Full private model outputs belong in local artifacts,
not in this summary.

Input keys: current, api, checks, author_confirmation, changed_files, tests,
user_entry. checks contains engineering, qualification, style_data, style_effect,
two_chapters. Each component has status and evidence refs; pass evidence requires
check_id/artifact/artifact_sha256/status/run_kind/command/expected/actual.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

COMPONENTS = ("engineering", "qualification", "style_data", "style_effect", "two_chapters")
REAL = {"local_real", "cloud_real"}
FORBIDDEN = {"api_key", "authorization", "access_token", "private_key", "reasoning_content",
             "thinking_text", "raw_text", "source_text", "sample_text", "excerpt", "body",
             "messages", "payload", "text", "quote", "drafts", "sample_chunks", "style_references",
             "parsed_text", "raw_response", "secret", "key"}
SECRET = re.compile(r"(?:\bsk-[A-Za-z0-9_-]{8,}|\bBearer\s+\S+|-----BEGIN [A-Z ]*PRIVATE KEY-----)", re.I)
HEX = re.compile(r"^[0-9a-f]{64}$")


def assert_public_summary(value: Any, path: str = "summary") -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).lower() in FORBIDDEN and item not in (None, "", [], {}):
                raise ValueError("Public summary contains a forbidden field: " + path + "." + str(key))
            assert_public_summary(item, path + "." + str(key))
    elif isinstance(value, list):
        for item in value:
            assert_public_summary(item, path + "[]")
    elif isinstance(value, str) and SECRET.search(value):
        raise ValueError("Public summary contains credential-like content")


def _artifact_errors(record: dict, root: Path) -> list[str]:
    refs = record.get("evidence")
    if not isinstance(refs, list) or not refs:
        return ["missing_evidence"]
    errors, seen = [], set()
    for ref in refs:
        if not isinstance(ref, dict):
            errors.append("invalid_evidence"); continue
        cid = ref.get("check_id")
        if not cid or cid in seen:
            errors.append("missing_or_duplicate_check_id")
        seen.add(cid)
        if ref.get("status") != "pass" or not all(ref.get(k) for k in ("command", "expected", "actual")):
            errors.append("incomplete_pass_evidence")
        raw = str(ref.get("artifact") or "")
        relative = Path(raw)
        target = (root / relative).resolve()
        if not raw or relative.is_absolute() or ".." in relative.parts or not target.is_relative_to(root.resolve()):
            errors.append("artifact_outside_root"); continue
        expected = str(ref.get("artifact_sha256") or "")
        if not HEX.fullmatch(expected) or not target.is_file():
            errors.append("artifact_missing_or_hash_invalid"); continue
        try:
            if hashlib.sha256(target.read_bytes()).hexdigest() != expected:
                errors.append("artifact_hash_mismatch")
        except OSError:
            errors.append("artifact_unreadable")
    required = set(record.get("required_checks") or [])
    if required - seen:
        errors.append("required_check_not_covered")
    return errors


def _qualification_errors(record: dict, current: dict, now: datetime) -> list[str]:
    errors = []
    fingerprint = current.get("qualification_fingerprint")
    if not fingerprint or record.get("fingerprint") != fingerprint:
        errors.append("qualification_fingerprint_stale")
    try:
        expiry = datetime.fromisoformat(str(record.get("expires_at") or "").replace("Z", "+00:00"))
        if expiry.tzinfo is None or expiry <= now:
            errors.append("qualification_expired")
    except ValueError:
        errors.append("qualification_expiry_invalid")
    if record.get("run_kind") not in REAL:
        errors.append("qualification_not_real")
    runs = record.get("runs") or []
    if len(runs) != 2:
        return errors + ["qualification_requires_two_runs"]
    for run in runs:
        if not isinstance(run, dict) or run.get("passed") is not True:
            errors.append("qualification_run_failed"); continue
        groups = run.get("groups") or {}
        for name, total in (("core44", 44), ("fields6", 6), ("transfer12", 12)):
            group = groups.get(name) or {}
            metrics = group.get("metrics") or {}
            if group.get("gate", {}).get("passed") is not True:
                errors.append(name + "_gate_failed")
            actual_total = metrics.get("cases_total")
            positive = metrics.get("positive_total", 0)
            numeric_counts = [metrics.get(key) for key in ("cases_total", "cases_run", "false_supported_count",
                              "allowed_match", "positive_total", "positive_correct")]
            if any(not isinstance(x, int) or isinstance(x, bool) or x < 0 for x in numeric_counts):
                errors.append(name + "_counts_invalid"); continue
            if (actual_total != total or metrics.get("cases_run") != total
                    or metrics.get("false_supported_count") != 0
                    or metrics.get("allowed_match", 0) < math.ceil(total * .9)
                    or not isinstance(positive, int) or isinstance(positive, bool) or positive <= 0
                    or metrics.get("positive_correct", 0) < math.ceil(positive * .9)):
                errors.append(name + "_metrics_failed")
            if name == "fields6" and metrics.get("allowed_match") != 6:
                errors.append("field_controls_not_all_correct")
    return errors


def _style_errors(data: dict, effect: dict, current: dict) -> dict[str, list[str]]:
    result = {"style_data": [], "style_effect": []}
    for component, row in (("style_data", data), ("style_effect", effect)):
        keys = ("candidate_hash", "index_generation_id", "trial_hash") if component == "style_effect" else ("candidate_hash", "index_generation_id")
        for key in keys:
            if not current.get(key) or row.get(key) != current.get(key):
                result[component].append(key + "_stale")
    gate = data.get("specificity") or {}
    counts = [gate.get(k) for k in ("grounded_rules", "author_patterns", "source_count")]
    if (gate.get("passed") is not True or any(not isinstance(x, int) or isinstance(x, bool) for x in counts)
            or counts[0] < 3 or counts[1] < 2 or counts[2] < 2):
        result["style_data"].append("author_specificity_unproven")
    if effect.get("run_kind") not in REAL:
        result["style_effect"].append("style_effect_not_real")
    pairs = effect.get("pairs") or []
    if len(pairs) != 3:
        result["style_effect"].append("three_pairs_required")
    gains = 0
    ids = set()
    for pair in pairs:
        if not isinstance(pair, dict):
            result["style_effect"].append("invalid_pair"); continue
        tid = pair.get("task_id")
        if not tid or tid in ids:
            result["style_effect"].append("duplicate_or_missing_pair")
        ids.add(tid)
        mean, low, count, gain = (pair.get(k) for k in ("author_mean", "author_min", "applicable_dimensions", "mean_gain"))
        numeric = lambda x: isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)
        if (pair.get("conditions_matched") is not True or pair.get("evaluation_valid") is not True
                or pair.get("author_basic_pass") is not True or not numeric(mean) or mean < 3
                or not numeric(low) or low < 2 or not isinstance(count, int) or count < 3):
            result["style_effect"].append("pair_evidence_or_style_floor_failed")
        if numeric(gain) and gain >= .4:
            gains += 1
    if gains < 2:
        result["style_effect"].append("paired_style_gain_unproven")
    return result


def _chapter_errors(record: dict) -> list[str]:
    errors = []
    if record.get("run_kind") not in REAL or record.get("real_effect") is not True:
        errors.append("two_chapters_not_real")
    chapters = record.get("chapters") or []
    if len(chapters) != 2:
        errors.append("two_actual_chapters_required")
    for chapter in chapters:
        if not isinstance(chapter, dict):
            errors.append("invalid_chapter"); continue
        if (chapter.get("state") != "DELIVERED" or chapter.get("quality_pass") is not True
                or chapter.get("style_pass") is not True or chapter.get("continuity_checked") is not True
                or chapter.get("outbox_consistent") is not True or chapter.get("stopped") is not True
                or not HEX.fullmatch(str(chapter.get("body_hash") or ""))
                or not isinstance(chapter.get("chars"), int) or not 2000 <= chapter["chars"] <= 3000):
            errors.append("chapter_acceptance_failed")
    replay = record.get("replay") or {}
    required = ("real_process_restart", "same_jobs", "same_bodies", "zero_added_calls", "zero_added_chapters", "zero_added_memory")
    if any(replay.get(key) is not True for key in required):
        errors.append("restart_or_replay_unproven")
    return errors


def derive_acceptance(summary: dict, evidence_root: str | Path, now: datetime | None = None) -> dict:
    """No I/O writes; hash only explicit artifacts under evidence_root."""
    assert_public_summary(summary)
    root = Path(evidence_root).resolve()
    current = summary.get("current") or {}
    checks = summary.get("checks") or {}
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    reasons, states = {}, {}
    for name in COMPONENTS:
        row = checks.get(name) or {}
        status = str(row.get("status") or "not_run")
        if status == "qualified": status = "pass"
        errors = _artifact_errors(row, root) if status == "pass" else [status]
        expected_fingerprint = (current.get("component_fingerprints") or {}).get(name)
        if status == "pass" and expected_fingerprint and row.get("dependency_fingerprint") != expected_fingerprint:
            errors.append("component_fingerprint_stale")
        if status == "pass" and name != "engineering":
            if any(e.get("run_kind") not in REAL for e in row.get("evidence", [])):
                errors.append("nonreal_effect_evidence")
        states[name] = "pass" if status == "pass" and not errors else "stale" if status == "pass" else status
        reasons[name] = errors
    if states["qualification"] == "pass":
        reasons["qualification"] += _qualification_errors(checks["qualification"], current, now)
    style = _style_errors(checks.get("style_data") or {}, checks.get("style_effect") or {}, current)
    for key, errors in style.items():
        if states[key] == "pass": reasons[key] += errors
    if states["two_chapters"] == "pass":
        reasons["two_chapters"] += _chapter_errors(checks["two_chapters"])
    for name in COMPONENTS:
        if states[name] == "pass" and reasons[name]: states[name] = "stale"

    author = summary.get("author_confirmation") or {}
    try:
        confirmed_at = datetime.fromisoformat(str(author.get("confirmed_at") or "").replace("Z", "+00:00"))
        confirmation_time_valid = confirmed_at.tzinfo is not None and confirmed_at <= now
    except ValueError:
        confirmation_time_valid = False
    author_current = (author.get("kind") == "author" and author.get("source") == "local_user_action"
                      and confirmation_time_valid and all(current.get(key) and author.get(key) == current[key]
                          for key in ("candidate_hash", "index_generation_id", "trial_hash")))
    api = summary.get("api") or {}
    missing_setup = []
    if api.get("required", True):
        if api.get("secret_ready") is not True: missing_setup.append("local_api_key")
        missing_setup += ["consent:"+str(scope) for scope in set(api.get("required_scopes") or []) - set(api.get("consented_scopes") or [])]
        if api.get("consent_ready") is False: missing_setup.append("specific_data_consent")
    if states["engineering"] != "pass": status = "engineering_incomplete"
    elif missing_setup: status = "awaiting_api_setup"
    elif any(states[name] != "pass" for name in COMPONENTS[1:]): status = "model_or_effect_blocked"
    elif not author_current: status = "ready_for_author_review"
    else: status = "accepted_for_trial_use"
    return {"status": status, "components": states, "reasons": reasons, "missing_setup": missing_setup,
            "engineering_verified": states["engineering"] == "pass", "model_qualified_current": states["qualification"] == "pass",
            "style_effect_provisional": states["style_data"] == states["style_effect"] == "pass",
            "two_chapter_verified": states["two_chapters"] == "pass", "author_confirmed_current": bool(author_current),
            "limitation": "本工具核对显式证据与一致性；开发者自查不等于第三方审计，试用通过不保证长期质量或收益。"}


def _cell(value: Any) -> str:
    return (str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace("`", "&#96;").replace("[", "\\[").replace("]", "\\]")
            .replace("\n", " ").replace("\r", " ").replace("|", "\\|"))


def build_delivery_report(summary: dict, evidence_root: str | Path, now: datetime | None = None) -> str:
    state = derive_acceptance(summary, evidence_root, now)
    lines = ["# Novel Agent v3.1 实际交付报告", "", "当前状态：`"+state["status"]+"`。", "",
             "任务登记或报告生成结束不代表产品通过；以下按当前证据派生。", "",
             "| 验收项 | 当前状态 | 未满足项 |", "|---|---|---|"]
    for name in COMPONENTS:
        lines.append("| "+name+" | "+state["components"][name]+" | "+_cell(", ".join(state["reasons"][name]) or "—")+" |")
    lines += ["", "作者整体确认："+("已确认当前候选版本。" if state["author_confirmed_current"] else "未确认当前版本；开发模拟与AI评分不计作者认可。"), ""]
    if state["missing_setup"]: lines += ["仍需本机操作："+_cell(", ".join(state["missing_setup"]))+"。", ""]
    lines += ["## 证据索引", ""]
    for name in COMPONENTS:
        for item in (summary.get("checks", {}).get(name, {}).get("evidence") or []):
            if isinstance(item, dict):
                lines.append("- "+_cell(name)+" / "+_cell(item.get("check_id", ""))+"：`"+_cell(item.get("artifact", ""))+"`，SHA-256 `"+_cell(item.get("artifact_sha256", ""))+"`。")
    changed = summary.get("changed_files") or []
    lines += ["", "## 已修文件与测试范围", ""]
    lines += ["- `"+_cell(path)+"`" for path in changed if isinstance(path, str) and "\n" not in path]
    tests = summary.get("tests") or {}
    if tests: lines += ["", "本轮测试："+_cell(tests.get("command", "未列命令"))+"；实际结果："+_cell(tests.get("result", "未列结果"))+"。"]
    current = summary.get("current") or {}
    lines += ["", "## 当前版本与效果", "", "核查依赖指纹：`"+_cell(current.get("qualification_fingerprint", "未验证"))+"`。",
              "候选文风：`"+_cell(current.get("candidate_hash", "未验证"))+"`；索引：`"+_cell(current.get("index_generation_id", "未验证"))+"`。",
              "", "文风评分、真实正文、连续性及重放详情请打开上列本地产物。可分享报告不复制作者原句或小说正文。"]
    external = summary.get("external_data") or {}
    lines += ["", "## 本次数据外发", "", "接收方："+_cell(external.get("destination", "未记录"))+"；类别："+_cell(", ".join(external.get("categories") or []))+"。",
              "实际调用统计："+_cell(external.get("call_summary", "未记录"))+"。"]
    entry = summary.get("user_entry") or {}
    lines += ["", "## 正常使用入口", "", _cell(entry.get("startup_command", "请使用项目已验证的启动入口。")),
              _cell(entry.get("url", "未记录本机地址")), "查看文风与试写后由作者整体确认；日常输入下一章自然语言指引，系统交付一章后停止。",
              "", state["limitation"], ""]
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="从显式安全摘要生成本地交付报告；不调用模型。")
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--report-root", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args(argv)
    if args.out.exists() and not args.overwrite: parser.error("输出已存在；保留历史后再显式 --overwrite")
    summary = json.loads(args.evidence.read_text(encoding="utf-8-sig"))
    report = build_delivery_report(summary, args.report_root)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(report, encoding="utf-8")
    print(json.dumps({"report": str(args.out), "status": derive_acceptance(summary, args.report_root)["status"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__": raise SystemExit(main())
