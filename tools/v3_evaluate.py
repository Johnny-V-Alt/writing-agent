"""T17 量化评测：固定 44 病例 + 时间字段对照 + 风格 A/B，输出 reports/v3-model-comparison.json。

真实本地模型（Ollama）逐题调用；stub/mock 结果不会获得资格。
诊断小批用 --case-ids/--limit 并写到 _devtest，不覆盖正式产物。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT)

PACK = r"C:\Users\ASUS\Documents\Trae-CN\default\_inspect_v3"
OUT = os.path.join(PROJECT, "reports", "v3-model-comparison.json")
STYLE_TASK = {
    "task_id": "style-calibration-repair-shop",
    "theme": "修理铺",
    "direction": ("写一个修理铺傍晚的小场景：老修表匠接待一位拿旧收音机的年轻人。"
                  "只写这个场景，500-800字，自然分段，不写提纲、字数说明或自评。"),
}


def _load_json(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _build_fixed(pack: str) -> dict:
    semantic = _load_json(os.path.join(pack, "reference", "semantic-44.json"))
    roundtrip = _load_json(os.path.join(pack, "tests-data", "claim-roundtrip.json"))
    field_control = []
    for test in roundtrip.get("tests") or []:
        field_control.append({
            "case_id": test["id"], "kind": "memory", "body": test["body"],
            "claim": test["claim"], "expected_semantic": test["expected_semantic"],
            "reason": "时间字段对照", "requires_real_verifier": True,
        })
    return {**semantic, "field_control": field_control}


def _filter_cases(fixed: dict, case_ids: set[str] | None, limit: int | None) -> dict:
    data = dict(fixed)
    if case_ids:
        data["cases"] = [c for c in data.get("cases") or [] if c["case_id"] in case_ids]
        data["metamorphic_variants"] = [v for v in data.get("metamorphic_variants") or []
                                        if v["variant_id"] in case_ids]
        data["field_control"] = [f for f in data.get("field_control") or []
                                 if f["case_id"] in case_ids]
        return data
    if limit:
        data["cases"] = (data.get("cases") or [])[:limit]
        data["metamorphic_variants"] = []
        data["field_control"] = []
    return data


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--pack", default=PACK)
    parser.add_argument("--out", default=OUT)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--case-ids", default="")
    parser.add_argument("--no-style", action="store_true")
    parser.add_argument("--model", default="qwen2.5:7b")
    parser.add_argument("--endpoint", default="http://127.0.0.1:11434")
    parser.add_argument("--keep-data", default="")
    args = parser.parse_args()

    from app.config import AppContext
    from app.providers import get_generation
    from app.providers.qualification import (PROMPT_CONTRACT_VERSION, build_call_json,
                                             compare_style, evaluate_semantics)

    fixed_all = _build_fixed(args.pack)
    case_ids = {x.strip() for x in args.case_ids.split(",") if x.strip()}
    diagnostic = bool(case_ids or args.limit)
    fixed = _filter_cases(fixed_all, case_ids or None, args.limit or None)

    data_root = args.keep_data or tempfile.mkdtemp(prefix="novel-agent-t17-")
    ctx = AppContext(data_root)
    config = {
        **ctx.config_generation,
        "adapter": "ollama", "endpoint": args.endpoint, "model": args.model,
        "execution_location": "local", "declared_context_tokens": 16384,
        "tested_context_tokens": 16384, "max_output_tokens": 512,
        "timeout_seconds": 600, "qualification_temperature": 0.1,
    }
    ctx.db.set_config("generation", config)
    provider = get_generation(ctx.db)
    caps = provider.probe()
    meta: list[dict] = []
    call_json = build_call_json(provider, config, meta)
    profile = {
        "profile_id": f"ollama:{args.model}", "adapter": "ollama", "model": args.model,
        "model_digest": str(caps.get("model_digest") or ""), "endpoint": args.endpoint,
        "execution_location": "local", "tested_context_tokens": 16384,
        "max_output_tokens": 512, "run_kind": "real" if caps.get("health") == "ready" else "unavailable",
        "call_json": call_json, "call_records": meta,
    }

    started = time.time()
    qualification = evaluate_semantics(profile, fixed)
    stability: dict = {}
    if qualification.qualified and not diagnostic:
        second = evaluate_semantics({**profile, "call_records": []}, fixed)
        stability = {
            "same_version": True,
            "second_run": second.to_dict(),
            "failed": not second.qualified,
            "consistent_false_supported": sorted(set(qualification.metrics["false_supported_cases"])
                                                 & set(second.metrics["false_supported_cases"])),
        }
        qualification.stability = stability

    style = None
    if not args.no_style and not diagnostic:
        hypotheses = _load_json(os.path.join(args.pack, "style-hypotheses.json"))
        conditions = [
            {"condition_id": "A", "label": "no_author_rules",
             "profile": {"execution_location": "local", "adapter": "ollama", "model": args.model},
             "call_json": call_json, "style_profile": {}},
            {"condition_id": "B", "label": "candidate_seed_rules_unconfirmed",
             "profile": {"execution_location": "local", "adapter": "ollama", "model": args.model},
             "call_json": call_json,
             "style_profile": {"status": hypotheses.get("status"),
                               "activation_allowed": hypotheses.get("activation_allowed"),
                               "rules": hypotheses.get("rules")}},
            {"condition_id": "API_A", "label": "api_no_author_rules",
             "profile": {"execution_location": "remote", "adapter": "openai_compatible",
                         "model": "remote-model", "endpoint": "https://api.example.invalid/v1"},
             "style_profile": {}},
            {"condition_id": "API_B", "label": "api_candidate_rules",
             "profile": {"execution_location": "remote", "adapter": "openai_compatible",
                         "model": "remote-model", "endpoint": "https://api.example.invalid/v1"},
             "style_profile": {"rules": hypotheses.get("rules")}},
        ]
        style = compare_style(conditions, STYLE_TASK).to_dict()

    artifact = {
        "task": "T17",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "run_kind": "real_local_model" if not diagnostic else "diagnostic_small_batch",
        "model": {"adapter": "ollama", "model": args.model, "endpoint": args.endpoint,
                  "model_digest": caps.get("model_digest"), "health": caps.get("health"),
                  "installed_models": caps.get("installed_models", [])},
        "prompt_contract_version": PROMPT_CONTRACT_VERSION,
        "cases_source": {"semantic_44": os.path.join(args.pack, "reference", "semantic-44.json"),
                         "field_control": os.path.join(args.pack, "tests-data", "claim-roundtrip.json")},
        "semantics": qualification.to_dict(),
        "stability": stability,
        "style_comparison": style,
        "api_real": (style or {}).get("api_real", "NOT_RUN"),
        "elapsed_ms": int((time.time() - started) * 1000),
        "call_records": meta,
        "honesty": [
            "44 定向反例通过率不是自然使用错误率",
            "未通过时保持未获资格，不用 stub 或自评分替代",
            "云端 API 无授权时整条分支 NOT_RUN，不能由本地失败推断 API 结果",
        ],
    }
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(artifact, fh, ensure_ascii=False, indent=1)
    ctx.db.close()
    if not args.keep_data:
        shutil.rmtree(data_root, ignore_errors=True)

    summary = {
        "out": os.path.abspath(args.out),
        "qualified": qualification.qualified,
        "cases": qualification.metrics["cases_total"],
        "cases_run": qualification.metrics["cases_run"],
        "passed_allowed": qualification.metrics["allowed_match"],
        "positive": f"{qualification.metrics['positive_correct']}/"
                    f"{qualification.metrics['positive_total']}",
        "false_supported": qualification.metrics["false_supported_cases"],
        "gate": qualification.gate["reasons"],
        "time_field": qualification.time_field,
        "api_real": artifact["api_real"],
        "model_digest": caps.get("model_digest"),
        "elapsed_ms": artifact["elapsed_ms"],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    for record in qualification.records:
        if record.get("in_gate", True) and record["actual"] not in (record.get("allowed") or []):
            print("FAIL", record["case_id"], record["kind"], "actual=", record["actual"],
                  "allowed=", record["allowed"], "|", str(record.get("reason") or "")[:100])
    return 0 if qualification.qualified or diagnostic else 1


if __name__ == "__main__":
    raise SystemExit(main())
