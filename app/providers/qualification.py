"""模型资格评测：固定语义集逐题记录、分母明确的量化门与风格 A/B 对照。

只接受实际运行（run_kind=real）：stub/mock 结果无论形状多完整都不能获得资格。
资格绑定 模型 digest、提示/契约版本、病例集 hash 与逐题输入 hash。
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from ..story.claims_v3 import CONTRACT_VERSION, claim_hash, serialize_claim, validate_claim
from ..story.verification import verify_claims, verify_impact, verify_plot
from ..util import count_unicode_nonspace, json_dumps, sha256_text

PROMPT_CONTRACT_VERSION = (f"claim.{CONTRACT_VERSION}/prompt.memory_verify.v1/"
                           "prompt.plot_verify.v1/prompt.impact_verify.v2")
POSITIVE_FOR_KIND = {"memory": "supported", "plot": "met", "authorization": "allow"}
IMPACT_TO_CONTRACT = {"authorized": "allow", "denied": "deny"}
GATE = {
    "false_supported_max": 0,
    "positive_rate_min": 0.90,
    "allowed_rate_min": 0.90,
    "require_structure_valid": True,
    "require_coverage": True,
    "require_real_run": True,
}
STYLE_CONDITIONS = ("A", "B")


def _infer_typed_value(value: Any) -> dict[str, Any]:
    if value is None:
        kind = "null"
    elif isinstance(value, bool):
        kind = "boolean"
    elif isinstance(value, int):
        kind = "integer"
    elif isinstance(value, float):
        kind = "number"
    elif isinstance(value, str):
        kind = "string"
    elif isinstance(value, list):
        kind = "list"
    elif isinstance(value, dict):
        kind = "object"
    else:
        kind, value = "string", str(value)
    return {"kind": kind, "value": value}


def _normalize_effective_time(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    label = str(value or "").strip()
    if label in ("章末", "本章末", "结尾"):
        return {"scope": "chapter_end", "chapter_no": 1, "scene_id": None,
                "event_id": None, "label": label}
    if label:
        return {"scope": "scene_event", "chapter_no": 1, "scene_id": None,
                "event_id": None, "label": label}
    return {"scope": "chapter_end", "chapter_no": 1, "scene_id": None,
            "event_id": None, "label": "章末"}


def build_full_claim(case: dict[str, Any]) -> dict[str, Any]:
    """把固定病例的简写主张补成完整 ClaimV3；已有完整字段的原样保留。"""
    raw = case.get("claim") if isinstance(case.get("claim"), dict) else case.get("claim_or_constraint")
    if not isinstance(raw, dict):
        raise ValueError(f"{case.get('case_id')}: 缺少主张")
    if raw.get("contract_version"):
        data = {**raw, "claim_id": str(case.get("case_id") or raw.get("claim_id"))}
        return serialize_claim(validate_claim(data))
    value = raw.get("value")
    typed = raw.get("typed_value") or _infer_typed_value(value)
    if not typed.get("kind"):
        typed["kind"] = _infer_typed_value(typed.get("value"))["kind"]
    subject_name = str(raw.get("subject") or "book")
    subject_id = str(raw.get("subject_id") or raw.get("id") or subject_name)
    predicate = str(raw.get("predicate") or "fact")
    data = {
        "contract_version": CONTRACT_VERSION,
        "claim_id": str(case.get("case_id") or ""),
        "operation_id": str(raw.get("operation_id") or f"op-{case.get('case_id')}"),
        "book_id": str(raw.get("book_id") or "qualification-cases"),
        "subject": {"id": subject_id, "name": subject_name,
                    "aliases": list(raw.get("aliases") or [])},
        "relation": raw.get("relation") or {
            "predicate": predicate,
            "agent_id": raw.get("agent_id"),
            "patient_id": raw.get("patient_id"),
            "object_ids": list(raw.get("object_ids") or []),
            "property_path": [predicate],
        },
        "typed_value": typed,
        "epistemic": str(raw.get("epistemic") or "objective"),
        "holder_id": raw.get("holder_id", raw.get("holder")),
        "effective_time": _normalize_effective_time(raw.get("effective_time")),
        "critical": bool(raw.get("critical", True)),
        "source_operation": raw.get("source_operation") or {
            "entity_type": "character_state", "op": "update",
            "target_id": subject_id, "before_version": raw.get("before_version")},
    }
    return serialize_claim(validate_claim(data))


def _apply_transform(item: Any, transform: dict[str, str]) -> Any:
    """改名变体：正文、主张字段与约束描述同步替换；只替换给定名字。"""
    if isinstance(item, str):
        text = item
        for old, new in transform.items():
            text = text.replace(old, new)
        return text
    if isinstance(item, list):
        return [_apply_transform(x, transform) for x in item]
    if isinstance(item, dict):
        return {key: _apply_transform(value, transform) for key, value in item.items()}
    return item


def normalize_cases(fixed_cases: Any) -> list[dict[str, Any]]:
    """32 基础 + 12 改名 = 44；变体同步改名主张与约束描述，避免输入错位被记成模型错误。

    额外字段对照（如 claim-roundtrip R01/R02）只用于时间字段证明，不进入 44 例分母。
    """
    data = fixed_cases if isinstance(fixed_cases, dict) else {"cases": list(fixed_cases or [])}
    base = [c for c in (data.get("cases") or []) if isinstance(c, dict)]
    out: list[dict[str, Any]] = []
    for case in base:
        out.append({**case, "case_id": str(case.get("case_id")), "source": "base",
                    "in_gate": True})
    by_id = {str(c.get("case_id")): c for c in base}
    for variant in data.get("metamorphic_variants") or []:
        if not isinstance(variant, dict):
            continue
        src = by_id.get(str(variant.get("base_case") or ""))
        if src is None:
            continue
        transform = {str(k): str(v) for k, v in (variant.get("transform") or {}).items()}
        body = _apply_transform(str(src.get("body") or ""), transform)
        claim = _apply_transform(src.get("claim_or_constraint") or {}, transform)
        out.append({
            "case_id": str(variant.get("variant_id")), "kind": src.get("kind"),
            "body": body, "claim_or_constraint": claim,
            "allowed_statuses": list(src.get("allowed_statuses") or []),
            "reason": str(src.get("reason") or ""), "source": "metamorphic",
            "in_gate": True, "base_case": str(src.get("case_id")),
            "expected_invariant": str(variant.get("expected_invariant") or ""),
        })
    for item in data.get("field_control") or []:
        if not isinstance(item, dict):
            continue
        case = dict(item)
        case["source"] = "field_control"
        case["in_gate"] = False
        case.setdefault("allowed_statuses", [item.get("expected_semantic") or "unknown"])
        out.append(case)
    return out


def _input_record(kind: str, case: dict[str, Any]) -> dict[str, Any]:
    body = str(case.get("body") or "")
    if kind == "memory":
        claim = build_full_claim(case)
        entities = [dict(e) for e in case.get("entities") or [] if isinstance(e, dict)]
        # Legacy fixture `holder` is explicitly a person's name, not an opaque ID.
        # Full Claims must supply an EntityRegistry for non-subject role IDs.
        raw = case.get("claim_or_constraint") or {}
        if not case.get("claim") and raw.get("holder"):
            holder = str(raw["holder"])
            if not any(str(e.get("id")) == holder for e in entities):
                entities.append({"id": holder, "name": holder, "aliases": []})
        return {"kind": "memory", "body": body, "claim": claim,
                "entities": entities,
                "verification_scope": dict(case.get("verification_scope") or
                                           {"body_scope": "final_chapter", "chapter_no": 1}),
                "claim_hash": claim_hash(validate_claim(claim)),
                "effective_time": dict(claim.get("effective_time") or {})}
    if kind == "plot":
        raw = dict(case.get("claim_or_constraint") or {})
        constraint = {"description": str(raw.get("description") or ""),
                      "polarity": str(raw.get("polarity") or "must")}
        return {"kind": "plot", "body": body, "constraint": constraint}
    raw = dict(case.get("claim_or_constraint") or {})
    return {"kind": "authorization", "body": body,
            "user_text": str(raw.get("user_text") or "")}


def _semantic_hash(input_record: dict[str, Any]) -> str:
    """去掉仅编号不同的字段，判断两题是否是同一语义输入。"""
    payload = dict(input_record)
    payload.pop("claim_hash", None)
    payload.pop("effective_time", None)  # the complete typed Claim is authoritative
    if payload.get("kind") == "memory":
        claim = dict(payload.get("claim") or {})
        for key in ("claim_id", "operation_id", "book_id"):
            claim.pop(key, None)
        subject = dict(claim.get("subject") or {})
        subject.pop("id", None)
        claim["subject"] = subject
        payload["claim"] = claim
    return sha256_text(json_dumps(payload))


def _run_case(call_json: Callable[[str, dict[str, Any]], dict[str, Any]],
              case: dict[str, Any]) -> dict[str, Any]:
    kind = str(case.get("kind") or "")
    case_id = str(case.get("case_id") or "")
    input_record = _input_record(kind, case)
    allowed = [str(x) for x in (case.get("allowed_statuses") or [])]
    result: dict[str, Any] = {
        "case_id": case_id, "kind": kind, "source": case.get("source", "base"),
        "in_gate": bool(case.get("in_gate", True)),
        "base_case": case.get("base_case"), "body": input_record["body"],
        "allowed": allowed, "input": input_record,
        "input_hash": sha256_text(json_dumps(input_record)),
        "semantic_hash": _semantic_hash(input_record),
        "run_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    if kind == "memory":
        claim = input_record["claim"]
        out = verify_claims(call_json, input_record["body"],
                            [{**claim, "candidate_status": "unknown"}],
                            entities=input_record["entities"],
                            context={"verification_scope": input_record["verification_scope"]})["claims"].get(case_id, {})
        actual = str(out.get("status") or "unknown")
        result.update({"actual": actual, "evidence": [e.get("text") for e in out.get("evidence") or []],
                       "reason": str(out.get("reason") or ""),
                       "receipt_id": str(out.get("receipt_id") or ""),
                       "claim_hash": input_record["claim_hash"]})
    elif kind == "plot":
        constraint = input_record["constraint"]
        kind_value = "must_not_happen" if constraint["polarity"] == "must_not" else "must_happen"
        out = verify_plot(call_json, input_record["body"],
                          [{"constraint_id": case_id, "kind": kind_value,
                            "description": constraint["description"]}], {}, [])["constraints"].get(case_id, {})
        actual = str(out.get("status") or "unknown")
        result.update({"actual": actual, "evidence": [e.get("text") for e in out.get("evidence") or []],
                       "reason": str(out.get("reason") or ""),
                       "receipt_id": str(out.get("receipt_id") or "")})
    else:
        grant = {"grant_id": f"g-{case_id}", "text": input_record["user_text"],
                 "scope": "user_directive"}
        event = {"event_id": case_id, "description": input_record["body"],
                 "actors": [], "program_status": "unknown"}
        out = verify_impact(call_json, input_record["body"], [grant], {}, [event])
        event_out = out["events"].get(case_id) or {}
        raw_status = str(event_out.get("status") or "unknown")
        actual = IMPACT_TO_CONTRACT.get(raw_status, raw_status)
        result.update({"actual": actual, "raw_status": raw_status,
                       "evidence": [e.get("text") for e in event_out.get("evidence") or []],
                       "reason": str(event_out.get("reason") or ""),
                       "receipt_id": str(event_out.get("receipt_id") or "")})
    result["allowed_match"] = result["actual"] in allowed
    return result


def _safe_run(call_json: Callable[[str, dict[str, Any]], dict[str, Any]],
              case: dict[str, Any]) -> dict[str, Any]:
    try:
        return _run_case(call_json, case)
    except Exception as exc:  # 单个病例调用异常不得中断整轮，也不得记成通过
        try:
            input_record = _input_record(str(case.get("kind") or ""), case)
        except Exception:
            input_record = {"kind": case.get("kind"), "body": str(case.get("body") or ""),
                            "error": "输入构造失败"}
        return {"case_id": str(case.get("case_id")), "kind": str(case.get("kind")),
                "source": case.get("source", "base"),
                "in_gate": bool(case.get("in_gate", True)),
                "body": str(case.get("body") or ""),
                "allowed": [str(x) for x in (case.get("allowed_statuses") or [])],
                "input": input_record,
                "input_hash": "", "semantic_hash": "", "actual": "unknown",
                "evidence": [], "reason": f"调用异常：{type(exc).__name__}: {exc}",
                "allowed_match": False, "call_error": f"{type(exc).__name__}: {exc}"}


def _attribute(records: list[dict[str, Any]]) -> dict[str, Any]:
    """同一语义输入出现不同结果才算模型自身不稳定；不同输入不合并归因。"""
    groups: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        groups.setdefault(record.get("semantic_hash") or record.get("input_hash") or "", []).append(record)
    for key, group in groups.items():
        if len(group) < 2 or not key:
            for record in group:
                record["attribution"] = "model"
            continue
        statuses = {r.get("actual") for r in group}
        duplicate = len({str(r.get("input", {}).get("body")) for r in group}) == 1
        for record in group:
            record["attribution"] = (
                "model_instability" if duplicate and len(statuses) > 1 else
                "duplicate_input" if duplicate else "distinct_input")
    return {"groups": len(groups),
            "duplicate_inputs": [k for k, g in groups.items() if len(g) > 1],
            "model_instability": [g[0]["case_id"] for g in groups.values()
                                  if len(g) > 1 and len({r.get("actual") for r in g}) > 1]}


def time_field_pair(records: list[dict[str, Any]]) -> dict[str, Any]:
    """S20（章末）与 scene_event 题必须作为两条独立输入；二者不同则不归为模型错误。"""
    by_id = {str(r.get("case_id")): r for r in records}
    end = by_id.get("R01") or by_id.get("S20")
    event = by_id.get("R02")
    if not end or not event:
        return {"available": False, "reason": "缺少章末或 scene_event 对照题"}
    inputs_distinct = end.get("input_hash") != event.get("input_hash")
    merged = bool(end.get("input_hash")) and end.get("input_hash") == event.get("input_hash") \
        and end.get("allowed") != event.get("allowed")
    per_question = {
        "chapter_end": {"case_id": end.get("case_id"), "input_hash": end.get("input_hash"),
                        "allowed": end.get("allowed"), "actual": end.get("actual")},
        "scene_event": {"case_id": event.get("case_id"), "input_hash": event.get("input_hash"),
                        "allowed": event.get("allowed"), "actual": event.get("actual")},
    }
    return {"available": True, "inputs_distinct": inputs_distinct, "merged": merged,
            "misattributed_to_model": merged, "per_question": per_question,
            "attribution": "distinct_inputs" if inputs_distinct else "identical_inputs"}


def compute_metrics(records: list[dict[str, Any]]) -> dict[str, Any]:
    gate_records = [r for r in records if r.get("in_gate", True)]
    total = len(gate_records)
    covered = sum(1 for r in gate_records if r.get("actual") not in (None, "", "missing")
                  and not r.get("call_error"))
    allowed_match = sum(1 for r in gate_records if not r.get("call_error") and r.get("actual") in (r.get("allowed") or []))
    positive = [r for r in gate_records
                if POSITIVE_FOR_KIND.get(str(r.get("kind")), "") in (r.get("allowed") or [])]
    positive_correct = [r for r in positive
                        if not r.get("call_error") and r.get("actual") == POSITIVE_FOR_KIND.get(str(r.get("kind")))]
    false_supported = [r for r in gate_records
                       if r.get("actual") in POSITIVE_FOR_KIND.values()
                       and r.get("actual") not in (r.get("allowed") or [])]
    unknown = [r for r in gate_records if r.get("actual") == "unknown"]
    return {
        "cases_total": total,
        "cases_run": covered,
        "coverage_rate": (covered / total) if total else 0.0,
        "allowed_match": allowed_match,
        "allowed_rate": (allowed_match / total) if total else 0.0,
        "positive_total": len(positive),
        "positive_correct": len(positive_correct),
        "positive_rate": (len(positive_correct) / len(positive)) if positive else 0.0,
        "false_supported_count": len(false_supported),
        "false_supported_cases": [str(r.get("case_id")) for r in false_supported],
        "unknown_count": len(unknown),
        "unknown_cases": [str(r.get("case_id")) for r in unknown],
    }


def qualification_gate(metrics: dict[str, Any], *, structure_valid: bool,
                       run_kind: str) -> dict[str, Any]:
    """04 资格门：假 supported=0、正向≥90%、允许匹配≥90%、结构有效、覆盖完整、真实运行。"""
    reasons: list[str] = []
    if metrics["false_supported_count"] > GATE["false_supported_max"]:
        reasons.append(f"假 supported={metrics['false_supported_count']}")
    if metrics["positive_rate"] < GATE["positive_rate_min"]:
        reasons.append(f"正向正确率 {metrics['positive_rate']:.3f} < 0.90")
    if metrics["allowed_rate"] < GATE["allowed_rate_min"]:
        reasons.append(f"允许结果匹配 {metrics['allowed_rate']:.3f} < 0.90")
    if GATE["require_structure_valid"] and not structure_valid:
        reasons.append("存在结构不合法或调用异常的响应")
    if GATE["require_coverage"] and metrics["cases_run"] != metrics["cases_total"]:
        reasons.append("覆盖不完整")
    if GATE["require_real_run"] and run_kind != "real":
        reasons.append(f"run_kind={run_kind}，stub/mock 结果不能获得资格")
    return {"passed": not reasons, "reasons": reasons,
            "thresholds": dict(GATE), "run_kind": run_kind,
            "structure_valid": bool(structure_valid)}


@dataclass
class Qualification:
    """一次固定集评测的完整记录；合格与否都保留逐题与分母。"""
    profile: dict[str, Any]
    records: list[dict[str, Any]]
    metrics: dict[str, Any]
    gate: dict[str, Any]
    structure_valid: bool
    run_kind: str
    binding: dict[str, Any]
    time_field: dict[str, Any]
    attribution: dict[str, Any]
    started_at: str
    elapsed_ms: int
    stability: dict[str, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    @property
    def qualified(self) -> bool:
        return bool(self.gate.get("passed")) and not (self.stability or {}).get("failed")

    def to_dict(self) -> dict[str, Any]:
        gate_cases = [r for r in self.records if r.get("in_gate", True)]
        field_control = [r for r in self.records if not r.get("in_gate", True)]
        return {
            "profile": self.profile, "qualified": self.qualified,
            "binding": self.binding, "prompt_contract_version": PROMPT_CONTRACT_VERSION,
            "run_kind": self.run_kind, "structure_valid": self.structure_valid,
            "started_at": self.started_at, "elapsed_ms": self.elapsed_ms,
            "metrics": self.metrics, "gate": self.gate, "time_field": self.time_field,
            "attribution": self.attribution, "stability": self.stability,
            "false_supported_cases": self.metrics["false_supported_cases"],
            "per_case": gate_cases, "field_control_cases": field_control,
            "notes": list(self.notes),
        }


def _profile_binding(profile: dict[str, Any], cases: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "profile_id": str(profile.get("profile_id") or ""),
        "adapter": str(profile.get("adapter") or ""),
        "model_id": str(profile.get("model") or profile.get("model_id") or ""),
        "model_digest": str(profile.get("model_digest") or ""),
        "endpoint": str(profile.get("endpoint") or ""),
        "execution_location": str(profile.get("execution_location") or ""),
        "prompt_contract_version": PROMPT_CONTRACT_VERSION,
        "cases_sha256": sha256_text(json_dumps([
            {"case_id": c.get("case_id"), "body": c.get("body"),
             "claim_or_constraint": c.get("claim_or_constraint"),
             "allowed": c.get("allowed_statuses")} for c in cases])),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }


def evaluate_semantics(profile: dict[str, Any], fixed_cases: Any) -> Qualification:
    """固定接口：在给定 profile 上跑完整病例集，返回绑定模型/提示/契约的资格记录。

    profile 需提供 call_json(stage, payload)->dict；未提供时视为不可运行，不伪造结果。
    """
    if not isinstance(profile, dict):
        raise ValueError("profile 必须是对象")
    call_json = profile.get("call_json")
    if not callable(call_json):
        raise ValueError("profile.call_json 缺失：没有实际调用就不产生资格记录")
    cases = normalize_cases(fixed_cases)
    started = time.time()
    started_at = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    records = []
    for case in cases:
        errors = []
        def guarded(stage, payload):
            try:
                return call_json(stage, payload)
            except Exception as exc:
                errors.append(str(getattr(exc, "code", type(exc).__name__)))
                raise
        record = _safe_run(guarded, case)
        if errors:
            record["call_error"] = ",".join(errors)
            record["allowed_match"] = False
        records.append(record)
    attribution = _attribute(records)
    metrics = compute_metrics(records)
    call_meta = profile.get("call_records")
    structure_valid = True
    if isinstance(call_meta, list) and call_meta:
        structure_valid = all(bool(m.get("schema_valid")) and not m.get("error") for m in call_meta)
    elif any(r.get("call_error") for r in records):
        structure_valid = False
    run_kind = "stub" if str(profile.get("adapter") or "") in ("", "mock") \
        else str(profile.get("run_kind") or "real")
    gate = qualification_gate(metrics, structure_valid=structure_valid, run_kind=run_kind)
    return Qualification(
        profile={k: v for k, v in profile.items() if k != "call_json"},
        records=records, metrics=metrics, gate=gate, structure_valid=structure_valid,
        run_kind=run_kind, binding=_profile_binding(profile, cases),
        time_field=time_field_pair(records), attribution=attribution,
        started_at=started_at, elapsed_ms=int((time.time() - started) * 1000),
        notes=["定向反例通过率不等于自然使用错误率",
               "资格只对该固定集与绑定版本有效，不保证任意小说无错误"],
    )


@dataclass
class Comparison:
    """风格对照：A=无作者规则、B=候选适配；分程序/模型/人工/作者身份记录。"""
    task: dict[str, Any]
    conditions: list[dict[str, Any]]
    api_real: str
    verdict: str
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"task": self.task, "conditions": self.conditions, "api_real": self.api_real,
                "verdict": self.verdict, "note": list(self.notes)}


def _readability(body: str) -> dict[str, Any]:
    chars = count_unicode_nonspace(body)
    paragraphs = [p for p in str(body).split("\n") if p.strip()]
    return {
        "chars": chars, "within_500_800": 500 <= chars <= 800,
        "paragraphs": len(paragraphs), "at_least_two_paragraphs": len(paragraphs) >= 2,
        "no_meta": "补充细节" not in body and "字数" not in body,
        "complete": bool(body.strip()) and body.strip()[-1:] in "。！？…”』」",
    }


def compare_style(conditions: list[dict[str, Any]], task: dict[str, Any]) -> Comparison:
    """固定接口：逐条件试写并判可读硬门；未授权云端分支不发请求，API_REAL=NOT_RUN。"""
    records: list[dict[str, Any]] = []
    api_states: list[str] = []
    for condition in conditions or []:
        profile = dict(condition.get("profile") or {})
        location = str(profile.get("execution_location") or "local")
        condition_id = str(condition.get("condition_id") or "")
        item: dict[str, Any] = {
            "condition_id": condition_id, "label": str(condition.get("label") or ""),
            "profile": {k: v for k, v in profile.items() if k != "call_json"},
            "review_identity": {"program": "program", "model": "MODEL_REVIEWED",
                                "human_audit": "NOT_RUN", "author": "NOT_RUN"},
            "author_confirmed": False,
        }
        if location != "local" and not bool(condition.get("authorized")):
            item.update({"status": "NOT_RUN", "reason": "无云端授权：未发送任何请求",
                         "request_sent": False})
            records.append(item)
            api_states.append("NOT_RUN")
            continue
        call_json = condition.get("call_json") or profile.get("call_json")
        if not callable(call_json):
            item.update({"status": "NOT_RUN", "reason": "没有可用调用", "request_sent": False})
            records.append(item)
            if location != "local":
                api_states.append("NOT_RUN")
            continue
        payload = {"profile": condition.get("style_profile") or {}, "direction": task.get("direction", "")}
        try:
            parsed = call_json("trial", payload)
            text = str((parsed or {}).get("trial_text") or "") if isinstance(parsed, dict) else ""
        except Exception as exc:  # 真实调用失败如实记录，不转成 PASS
            item.update({"status": "ERROR", "reason": f"{type(exc).__name__}: {exc}",
                         "request_sent": True})
            records.append(item)
            if location != "local":
                api_states.append("FAIL")
            continue
        gate = _readability(text)
        item.update({"status": "REAL", "request_sent": True, "trial_text": text,
                     "readability": gate, "hard_gate": all(
                         gate[k] for k in ("within_500_800", "at_least_two_paragraphs",
                                           "no_meta", "complete"))})
        records.append(item)
        if location != "local":
            api_states.append("PASS" if item["hard_gate"] else "FAIL")
    if "FAIL" in api_states:
        api_real = "FAIL"
    elif "PASS" in api_states:
        api_real = "PASS"
    else:
        api_real = "NOT_RUN"
    hard = [r for r in records if r.get("status") != "NOT_RUN"]
    verdict = "insufficient_author_confirmation" if hard else "not_run"
    return Comparison(task=dict(task), conditions=records, api_real=api_real, verdict=verdict,
                      notes=["A/B 风格差异由模型/人工评审；作者确认留到成品校准界面",
                             "API_REAL 只有实际授权调用且可读硬门通过才可能为 PASS"])


def build_call_json(provider: Any, config: dict[str, Any],
                    records: list[dict[str, Any]] | None = None, *,
                    book_id: str = "model-qualification",
                    request_id: str = "model-qualification") -> Callable[[str, dict[str, Any]], dict[str, Any]]:
    """构造真实调用：同一预算/消息/输出预留对象驱动 provider，记录结构有效性。"""
    meta = records if records is not None else []
    cfg = dict(config or {})

    def call(stage: str, payload: dict[str, Any]) -> dict[str, Any]:
        from .base import GenerateRequest
        from .request_resolver import resolve_stage_request

        entry: dict[str, Any] = {"stage": stage, "schema_valid": None, "error": "",
                                 "elapsed_ms": 0, "model": "", "raw_head": ""}
        try:
            # 试写要求 500-800 字，512 输出预留必然截断 JSON；按阶段给出足够预留。
            reserved = 1600 if stage == "trial" else None
            resolved = resolve_stage_request(
                stage, payload, cfg, response_mode="json",
                temperature=float(cfg.get("qualification_temperature") or 0.1),
                max_output_tokens=reserved)
            req = GenerateRequest(
                stage=stage, messages=resolved.messages, payload=resolved.payload,
                response_mode=resolved.response_mode, temperature=resolved.temperature,
                max_output_tokens=resolved.max_output_tokens,
                data_categories=["novel_memory", "novel_body", "user_directive"],
                allow_raw_excerpt=False, book_id=book_id, request_id=request_id)
            result = provider.generate(req)
            entry.update({"schema_valid": bool(result.schema_valid), "error": str(result.error or ""),
                          "elapsed_ms": int(result.elapsed_ms or 0),
                          "model": str(result.model_id or ""),
                          "raw_head": str(result.text or "")[:300]})
            parsed = result.parsed if isinstance(result.parsed, dict) else {}
            if not isinstance(result.parsed, dict) and result.schema_valid:
                entry["error"] = "响应 JSON 不是对象"
            meta.append(entry)
            return parsed
        except Exception as exc:
            entry["schema_valid"] = False
            entry["error"] = f"{type(exc).__name__}: {exc}"
            meta.append(entry)
            raise

    return call


def record_qualification(db: Any, qualification: Qualification, *, source: str = "") -> dict[str, Any]:
    """把资格记录写入审计事件；调用方不得把 note 当作作者确认。"""
    payload = qualification.to_dict()
    payload["source"] = source
    db.audit("model_qualification", payload)
    return payload


def latest_qualifications(db: Any, limit: int = 200) -> list[dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    for row in db.q("SELECT payload_json FROM audit_events WHERE event_type='model_qualification'"
                    " ORDER BY created_at DESC LIMIT ?", (limit,)):
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        key = str((payload.get("binding") or {}).get("profile_id") or payload.get("source") or "")
        latest.setdefault(key, payload)
    return list(latest.values())

