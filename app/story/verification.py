"""独立语义核查：分批请求、程序定位证据、覆盖台账与可回执。

程序/正则只产生候选；supported/met/authorized 必须由独立 stage 输出并在本模块
由程序定位引文、核对覆盖后签发 receipt。缺结果或结果不合法一律 unknown/fail closed。
"""
from __future__ import annotations

from typing import Any, Callable
from .review_status import finding_status

from app.errors import AppError
from app.util import json_dumps, json_loads, sha256_text
from .claims_v3 import (CONTRACT_VERSION, TIME_SCOPES, ClaimSchemaInvalid, ClaimV3,
                        claim_hash, serialize_claim, validate_claim)

CLAIM_FIELDS = ("contract_version", "claim_id", "operation_id", "book_id", "subject", "relation",
                "typed_value", "epistemic", "holder_id", "effective_time", "critical",
                "source_operation")

BATCH_SIZE = 3
CLAIM_STATUSES = ("supported", "contradicted", "unknown")
PLOT_STATUSES = ("met", "unmet", "unknown")
IMPACT_STATUSES = ("authorized", "denied", "not_applicable", "unknown")
QUALITY_DIMENSIONS = ("continuity", "character", "style_pov", "style_rhythm", "style_dialogue",
                      "style_inner", "style_rhetoric", "progress", "ending", "format", "length", "reuse")
DIMENSION_VALUES = ("pass", "warn", "fail", "unknown")
SEVERITIES = ("hard", "major", "minor")
FINDING_STATUSES = ("open", "fixed", "false_positive", "unknown")

_QUOTE_MAP = str.maketrans({"\u2018": "\"", "\u2019": "\"", "\u201c": "\"", "\u201d": "\"",
                            "\u300c": "\"", "\u300d": "\"", "\u300e": "\"", "\u300f": "\""})
# 少于该长度的引文不足以证明命题，且容易命中重复的短子串
MIN_QUOTE_CHARS = 4


def locate_quote(body: str, text: Any) -> dict[str, Any] | None:
    """精确且唯一地定位引文；返回带 code point 偏移的证据，重复/缺失/过短返回 None。"""
    quote = str(text or "")
    if len("".join(quote.split())) < MIN_QUOTE_CHARS:
        return None
    pos = body.find(quote)
    if pos >= 0 and body.find(quote, pos + 1) < 0:
        return {"text": quote, "start": pos, "end": pos + len(quote)}
    norm_body = body.translate(_QUOTE_MAP)
    norm_quote = quote.translate(_QUOTE_MAP)
    pos = norm_body.find(norm_quote)
    if pos >= 0 and norm_body.find(norm_quote, pos + 1) < 0:
        return {"text": body[pos:pos + len(quote)], "start": pos, "end": pos + len(quote)}
    return None


def _evidence_list(raw: Any, body: str) -> tuple[list[dict[str, Any]], bool]:
    items = raw if isinstance(raw, list) else ([raw] if isinstance(raw, dict) else [])
    located: list[dict[str, Any]] = []
    for ev in items:
        text = ev.get("text") if isinstance(ev, dict) else ev
        span = locate_quote(body, text)
        if span is not None:
            located.append(span)
    return located, bool(items)


def receipt_id(body_hash: str, claim_id: str, status: str,
               evidence: list[dict[str, Any]], prompt_version: str, *,
               claim_hash: str = "", book_id: str = "",
               dependencies: dict[str, Any] | None = None) -> str:
    """回执身份覆盖正文、主张全字段、书、提示与依赖；任一变化都必须换 ID。"""
    digest = sha256_text(json_dumps({
        "body_hash": body_hash, "claim_id": claim_id, "claim_hash": claim_hash,
        "book_id": book_id, "status": status,
        "evidence": [e.get("text") for e in evidence], "prompt": prompt_version,
        "dependencies": dependencies or {},
    }))
    return f"vr-{digest[:16]}"


class CoverageLedger:
    """记录待验 ID、已验结果、关键未知与结果缺失；不允许静默丢项。"""

    def __init__(self, required_ids: list[str]) -> None:
        self.required = list(dict.fromkeys(str(i) for i in required_ids))
        self.results: dict[str, dict[str, Any]] = {}
        self.receipts: list[str] = []

    def record(self, claim_id: str, result: dict[str, Any]) -> None:
        self.results[str(claim_id)] = result
        if result.get("receipt_id"):
            self.receipts.append(str(result["receipt_id"]))

    def missing(self) -> list[str]:
        return [i for i in self.required if i not in self.results]

    def statuses(self) -> dict[str, str]:
        return {i: str((self.results.get(i) or {}).get("status") or "unknown") for i in self.required}

    def unresolved(self, blocking: tuple[str, ...]) -> list[str]:
        return [i for i in self.required if (self.results.get(i) or {}).get("status") in blocking]

    def summary(self) -> dict[str, Any]:
        return {"required": len(self.required), "verified": len(self.results),
                "missing": self.missing(), "receipts": self.receipts,
                "disagreements": [i for i, r in self.results.items() if r.get("disagreement")]}


def _batches(items: list[Any], size: int = BATCH_SIZE) -> list[list[Any]]:
    return [items[i:i + size] for i in range(0, len(items), size)]


def _unknown_claim(body_hash: str, claim: dict[str, Any], reason: str) -> dict[str, Any]:
    return {"claim_id": str(claim.get("claim_id")), "status": "unknown", "evidence": [],
            "reason": reason, "receipt_id": receipt_id(body_hash, str(claim.get("claim_id")),
                                                       "unknown", [], "prompt.memory_verify.v1"),
            "candidate": claim.get("candidate")}


def _inferred_typed_value(value: Any) -> dict[str, Any]:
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


def _find_entity(entities: list[Any], *, entity_id: Any = None, name: Any = None) -> dict[str, Any] | None:
    for item in entities:
        if not isinstance(item, dict):
            continue
        if entity_id and str(item.get("id") or "") == str(entity_id):
            return item
        if name and str(item.get("name") or "") == str(name):
            return item
        if name and str(name) in [str(a) for a in (item.get("aliases") or [])]:
            return item
    return None


def adapt_legacy_claim(old: Any, context: dict[str, Any] | None = None) -> ClaimV3:
    """旧字段只在唯一 adapter 接缝补齐为完整 ClaimV3；缺主体/谓词不猜、不静默丢时间。"""
    if isinstance(old, ClaimV3):
        return old
    if not isinstance(old, dict):
        raise ClaimSchemaInvalid("claim", "必须是对象")
    ctx = context or {}
    entities = [e for e in (ctx.get("entities") or []) if isinstance(e, dict)]
    subject_raw = old.get("subject") if isinstance(old.get("subject"), dict) else {}
    name = str(subject_raw.get("name") or old.get("subject_name") or "").strip()
    if not name:
        raise ClaimSchemaInvalid("claim.subject_name", "缺少主体名称，不能按空名放行")
    found = _find_entity(entities, entity_id=subject_raw.get("id") or old.get("subject_id"), name=name)
    subject_id = str(subject_raw.get("id") or old.get("subject_id")
                    or (found or {}).get("id") or name)
    aliases = subject_raw.get("aliases") or (found or {}).get("aliases") or []

    relation = old.get("relation") if isinstance(old.get("relation"), dict) else None
    if relation is None:
        predicate = str(old.get("predicate") or "").strip()
        if not predicate:
            raise ClaimSchemaInvalid("claim.predicate", "缺少谓词")
        agent = old.get("agent_id")
        if agent is None and str(ctx.get("entity_type") or "") == "character_state":
            agent = subject_id
        relation = {"predicate": predicate, "agent_id": agent, "patient_id": old.get("patient_id"),
                    "object_ids": list(old.get("object_ids") or []),
                    "property_path": list(old.get("property_path") or [predicate])}

    if isinstance(old.get("typed_value"), dict):
        typed_value = old["typed_value"]
    elif "value" in old:
        typed_value = _inferred_typed_value(old.get("value"))
    else:
        typed_value = {"kind": "null", "value": None}

    effective = old.get("effective_time") or old.get("effective_at") or ctx.get("effective_time")
    if not isinstance(effective, dict):
        scope = "scene_event" if str(ctx.get("entity_type") or "") == "story_event" else "chapter_end"
        effective = {"scope": scope, "chapter_no": int(ctx.get("chapter_no") or 1),
                     "scene_id": ctx.get("scene_id"), "event_id": ctx.get("event_id"),
                     "label": ctx.get("time_label") or ("事件" if scope == "scene_event" else "章末")}
    else:
        effective = dict(effective)
        scope = effective.get("scope")
        if scope not in TIME_SCOPES:
            effective["scope"] = ("scene_event" if str(ctx.get("entity_type") or "") == "story_event"
                                  else "chapter_end")
        effective.setdefault("chapter_no", int(ctx.get("chapter_no") or 1) or 1)
        effective.setdefault("scene_id", ctx.get("scene_id"))
        effective.setdefault("event_id", ctx.get("event_id"))
        effective.setdefault("label", ctx.get("time_label") or "章末")

    source = old.get("source_operation") if isinstance(old.get("source_operation"), dict) else None
    if source is None:
        source = {"entity_type": ctx.get("entity_type") or "character_state",
                  "op": ctx.get("op") or "update",
                  "target_id": ctx.get("target_id") or subject_id,
                  "before_version": ctx.get("before_version")}

    claim_id = str(old.get("claim_id") or "").strip()
    if not claim_id:
        raise ClaimSchemaInvalid("claim.claim_id", "缺少 claim_id")
    data = {
        "contract_version": CONTRACT_VERSION,
        "claim_id": claim_id,
        "operation_id": str(old.get("operation_id") or ctx.get("operation_id") or f"op-{claim_id}"),
        "book_id": str(old.get("book_id") or ctx.get("book_id") or "book-legacy"),
        "subject": {"id": subject_id, "name": name, "aliases": list(aliases)},
        "relation": relation,
        "typed_value": typed_value,
        "epistemic": str(old.get("epistemic") or ctx.get("epistemic") or "objective"),
        "holder_id": old.get("holder_id", old.get("knowledge_holder")),
        "effective_time": effective,
        "critical": bool(old.get("critical", ctx.get("critical", False))),
        "source_operation": source,
    }
    return validate_claim(data)


def _coerce_claims(claims: list[Any], context: dict[str, Any]) -> list[ClaimV3]:
    out: list[ClaimV3] = []
    for item in claims:
        if isinstance(item, ClaimV3):
            out.append(item)
            continue
        if not isinstance(item, dict):
            raise ClaimSchemaInvalid("claim", "必须是 ClaimV3 或对象")
        if all(key in item for key in CLAIM_FIELDS):
            out.append(validate_claim({key: item[key] for key in CLAIM_FIELDS}))
            continue
        ctx = dict(context)
        for key in ("book_id", "entity_type", "op", "target_id", "before_version", "scene_id",
                    "event_id", "chapter_no", "time_label"):
            if item.get(key) is not None:
                ctx[key] = item[key]
        out.append(adapt_legacy_claim(item, ctx))
    return out


def _default_entities(claims: list[ClaimV3], seed: list[Any] | None = None) -> list[dict[str, Any]]:
    entities: dict[str, dict[str, Any]] = {}
    for item in seed or []:
        if isinstance(item, dict) and str(item.get("id") or ""):
            entities[str(item["id"])] = {"id": str(item["id"]),
                                         "name": str(item.get("name") or item["id"]),
                                         "aliases": [str(a) for a in (item.get("aliases") or [])]}
    for claim in claims:
        entry = entities.get(claim.subject.id) or {"id": claim.subject.id, "name": claim.subject.name,
                                                   "aliases": []}
        entry["name"] = claim.subject.name
        entry["aliases"] = list(claim.subject.aliases)
        entities[claim.subject.id] = entry
    return list(entities.values())


def _receipt_dependencies(context: dict[str, Any]) -> dict[str, Any]:
    """提示版本单独比较；这里只放会因代码/模型/样文/规则变化而失效的依赖。"""
    deps = dict(context.get("dependencies") or {})
    for key in ("model_digest", "style_snapshot_id", "rules_hash", "revision", "verification_scope"):
        if context.get(key) is not None:
            deps.setdefault(key, context[key])
    return deps


def validate_verdicts(claims: list[Any], raw: Any,
                      context: dict[str, Any] | None = None) -> dict[str, Any]:
    """把模型声明按每条主张收敛成 receipt：覆盖、引文、状态、claim_hash 与依赖。"""
    ctx = context or {}
    body = str(ctx.get("body") or "")
    body_hash = str(ctx.get("body_hash") or sha256_text(body))
    prompt = str(ctx.get("prompt_version") or "prompt.memory_verify.v1")
    deps = _receipt_dependencies(ctx)
    candidates = ctx.get("candidate_by_id") or {}
    items = raw.get("claims") if isinstance(raw, dict) else raw
    items = [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []
    resolved = [claim if isinstance(claim, ClaimV3) else validate_claim(claim) for claim in claims]
    results: dict[str, dict[str, Any]] = {}
    missing: list[str] = []
    for claim in resolved:
        if claim.claim_id in results:
            continue
        item = next((raw_item for raw_item in items
                     if str(raw_item.get("claim_id") or "") == claim.claim_id), None)
        if item is None:
            missing.append(claim.claim_id)
            status, evidence, reason = "unknown", [], "独立核查未返回该命题结果"
        else:
            status = str(item.get("status") or "unknown")
            evidence, had_evidence = _evidence_list(item.get("evidence"), body)
            reason = str(item.get("reason") or "")
            if status not in CLAIM_STATUSES:
                status, reason = "unknown", f"非法状态；{reason}"
            if status in ("supported", "contradicted") and not evidence:
                status = "unknown"
                reason = ("引文缺失或无法唯一定位；" + reason).strip("；")
            if status == "supported" and had_evidence and not evidence:
                status = "unknown"
        candidate = str((candidates.get(claim.claim_id) or {}).get("candidate_status") or "unknown")
        results[claim.claim_id] = {
            "claim_id": claim.claim_id, "status": status, "evidence": evidence,
            "reason": reason, "candidate_status": candidate,
            "disagreement": status != "unknown" and candidate != status,
            "critical": bool(claim.critical), "claim": serialize_claim(claim),
            "claim_hash": claim_hash(claim),
            "dependencies": deps,
            "receipt_id": receipt_id(body_hash, claim.claim_id, status, evidence, prompt,
                                     claim_hash=claim_hash(claim), book_id=claim.book_id,
                                     dependencies=deps),
        }
    return {"results": results, "missing": missing, "body_hash": body_hash,
            "dependencies": deps, "receipts": [r["receipt_id"] for r in results.values()]}


def record_receipts(db: Any, verification: dict[str, Any], *, job_id: str, request_id: str,
                    book_id: str) -> list[str]:
    """把核查结果持久化为可被 gate 反查的 receipt；字段与 consume 校验项一一对应。"""
    receipts: list[str] = []
    for claim_id, item in (verification.get("claims") or {}).items():
        rid = str(item.get("receipt_id") or "")
        if not rid:
            continue
        receipts.append(rid)
        db.audit("verification_receipt", {
            "receipt_id": rid, "claim_id": claim_id, "claim_hash": item.get("claim_hash"),
            "claim": item.get("claim"), "status": item.get("status"),
            "evidence": [e.get("text") for e in item.get("evidence") or []],
            "body_hash": verification.get("body_hash"),
            "prompt_version": "prompt.memory_verify.v1",
            "dependencies": verification.get("dependencies") or {},
            "job_id": job_id, "request_id": request_id, "book_id": book_id,
            "stage": "memory_verify",
        }, book_id)
    return receipts


def verify_claims(call_json: Callable[[str, dict[str, Any]], dict[str, Any]],
                  body: str, claims: list[Any], *, entities: list[Any] | None = None,
                  context: dict[str, Any] | None = None) -> dict[str, Any]:
    """分批核查完整主张。模型只给状态与原样引文；偏移、覆盖、hash 与 receipt 由程序生成。"""
    body_hash = sha256_text(body)
    ctx = context or {}
    raw_claims = [c for c in claims if isinstance(c, dict)]
    seed = entities or next((c.get("entities") for c in raw_claims if c.get("entities")), None)
    resolved = _coerce_claims(claims, ctx)
    by_id = {c.claim_id: c for c in resolved}
    payload_claims = [serialize_claim(c) for c in resolved]
    raw_by_id = {str(c.get("claim_id")): c for c in raw_claims}
    entity_snapshot = _default_entities(resolved, seed)
    deps = _receipt_dependencies(ctx)
    ledger = CoverageLedger(list(by_id))
    for start in range(0, len(resolved), BATCH_SIZE):
        batch = resolved[start:start + BATCH_SIZE]
        ids = [c.claim_id for c in batch]
        payload = {
            "body": body,
            "verification_scope": dict(ctx.get("verification_scope") or {}),
            "book_id": batch[0].book_id,
            "entities": entity_snapshot,
            "claims": [serialize_claim(c) for c in batch],
            "claim_hashes": {c.claim_id: claim_hash(c) for c in batch},
            "candidates": [{"claim_id": cid,
                            "candidate_status": (raw_by_id.get(cid) or {}).get("candidate_status"),
                            "candidate_reason": (raw_by_id.get(cid) or {}).get("candidate_reason"),
                            "candidate_evidence": (raw_by_id.get(cid) or {}).get("candidate_evidence") or []}
                           for cid in ids],
        }
        try:
            parsed = call_json("memory_verify", payload)
        except AppError:
            raise  # Operational failure is not a semantic unknown.
        except Exception:
            parsed = {}
        batch_out = validate_verdicts(
            batch, parsed,
            {"body": body, "body_hash": body_hash, "dependencies": deps,
             "candidate_by_id": {cid: raw_by_id.get(cid) or {} for cid in ids}})
        for claim_id, item in batch_out["results"].items():
            if claim_id in ledger.results:
                continue
            ledger.record(claim_id, item)
    for claim_id in ledger.missing():
        claim = by_id[claim_id]
        result = validate_verdicts([claim], [], {"body": body, "body_hash": body_hash,
                                                 "dependencies": deps})["results"][claim_id]
        ledger.record(claim_id, result)
    return {"claims": ledger.results, "ledger": ledger.summary(), "body_hash": body_hash,
            "dependencies": deps, "entities": entity_snapshot, "input_claims": payload_claims}


def verify_plot(call_json: Callable[[str, dict[str, Any]], dict[str, Any]], body: str,
                constraints: list[dict[str, Any]], memory: Any,
                candidates: list[dict[str, Any]]) -> dict[str, Any]:
    """逐约束核查 met/unmet/unknown；程序只提供候选，不直接判定。"""
    body_hash = sha256_text(body)
    ledger = CoverageLedger([str(c["constraint_id"]) for c in constraints])
    by_id = {str(c["constraint_id"]): c for c in constraints}
    for batch in _batches(constraints):
        payload = {"body": body, "memory": memory, "candidates": candidates,
                   "constraints": [{"constraint_id": c["constraint_id"], "kind": c.get("kind", "must_happen"),
                                    "description": c.get("description", "")} for c in batch]}
        try:
            parsed = call_json("plot_verify", payload)
        except AppError:
            raise
        except Exception:
            parsed = {}
        items = parsed.get("constraints") if isinstance(parsed, dict) else None
        items = items if isinstance(items, list) else []
        for item in items:
            if not isinstance(item, dict):
                continue
            cid = str(item.get("constraint_id") or "")
            if cid not in by_id or cid in ledger.results:
                continue
            status = str(item.get("status") or "unknown")
            evidence, had_evidence = _evidence_list(item.get("evidence"), body)
            reason = str(item.get("explanation") or item.get("reason") or "")
            if status not in PLOT_STATUSES:
                status, reason = "unknown", f"非法状态；{reason}"
            if status in ("met", "unmet") and not evidence:
                # 禁令类 met 允许没有引文（未出现即满足），其余 met/unmet 必须有正文证据
                if not (by_id[cid].get("kind") == "must_not_happen" and status == "met"):
                    status, reason = "unknown", ("缺少可定位证据；" + reason).strip("；")
            basis=None
            if by_id[cid].get('kind')=='must_not_happen' and status=='met' and not evidence:
                from .provenance import absence_review
                if body.strip() and reason.strip() and not had_evidence:basis=absence_review(body,cid)
                else:status,reason='unknown','全文缺席核查缺少正文或说明，或含不可定位引文'
            ledger.record(cid, {"constraint_id": cid, "kind":by_id[cid].get('kind','must_happen'),
                                "status": status, "evidence": evidence,"review_basis":basis,
                                "reason": reason,
                                "receipt_id": receipt_id(body_hash, cid, status, evidence,
                                                         "prompt.plot_verify.v1")})
    for cid in ledger.missing():
        ledger.record(cid, {"constraint_id": cid, "status": "unknown", "evidence": [],
                            "reason": "独立剧情核查未返回该约束结果",
                            "receipt_id": receipt_id(body_hash, cid, "unknown", [],
                                                     "prompt.plot_verify.v1")})
    return {"constraints": ledger.results, "ledger": ledger.summary(), "body_hash": body_hash}


def verify_impact(call_json: Callable[[str, dict[str, Any]], dict[str, Any]], body: str,
                  authorizations: list[Any], memory: Any,
                  candidates: list[dict[str, Any]]) -> dict[str, Any]:
    """正文高影响事件逐事件授权；候选未覆盖 → unknown，由调用方阻断。"""
    body_hash = sha256_text(body)
    ledger = CoverageLedger([str(c.get("event_id")) for c in candidates])
    by_id = {str(c.get("event_id")): c for c in candidates}
    payload = {"body": body, "authorizations": authorizations, "memory": memory,
               "candidates": [{k: c.get(k) for k in
                               ("event_id", "description", "actors", "action", "subject_name",
                                "program_status", "grant_id")} for c in candidates[:24]]}
    try:
        parsed = call_json("impact_verify", payload)
    except AppError:
        raise
    except Exception:
        parsed = {}
    items = parsed.get("events") if isinstance(parsed, dict) else None
    items = items if isinstance(items, list) else []
    for item in items:
        if not isinstance(item, dict):
            continue
        eid = str(item.get("event_id") or "")
        status = str(item.get("status") or "unknown")
        evidence, had_evidence = _evidence_list(item.get("evidence"), body)
        reason = str(item.get("explanation") or item.get("reason") or "")
        if status not in IMPACT_STATUSES:
            status, reason = "unknown", f"非法状态；{reason}"
        if status == "authorized" and not evidence:
            status, reason = "unknown", "授权通过缺少可定位正文证据"
        if status == "denied" and not evidence:
            status, reason = "unknown", "拒绝缺少可定位反证"
        basis=None
        if status=='not_applicable':
            if eid in by_id and body.strip() and reason.strip() and (not had_evidence or evidence):
                basis={'type':'impact_nonoccurrence','reviewer':'impact_verify','event_id':eid,
                       'body_hash':body_hash,'start':0,'end':len(body)}
            else:status,reason='unknown','未发生核查缺少正文、说明、候选身份或包含不可定位引文'
        if eid and eid in by_id:
            ledger.record(eid, {"event_id": eid, "status": status, "evidence": evidence,
                                "reason": reason, "grant_id": item.get("grant_id"),"review_basis":basis,
                                "receipt_id": receipt_id(body_hash, eid, status, evidence,
                                                         "prompt.impact_verify.v2")})
        elif status in ("denied", "unknown"):
            # 模型识别出候选之外的高影响事件也必须阻断，不能因未登记而放行
            ledger.required.append(eid or "event-unnamed")
            ledger.record(ledger.required[-1], {"event_id": eid, "status": status,
                                                "evidence": evidence, "reason": reason,
                                                "receipt_id": receipt_id(body_hash, eid or "event-unnamed",
                                                                         status, evidence,
                                                                         "prompt.impact_verify.v2")})
    for eid in ledger.missing():
        ledger.record(eid, {"event_id": eid, "status": "unknown", "evidence": [],
                            "reason": "独立授权核查未覆盖该候选事件",
                            "receipt_id": receipt_id(body_hash, eid, "unknown", [],
                                                     "prompt.impact_verify.v2")})
    statuses = ledger.statuses()
    if any(status == "denied" for status in statuses.values()):
        dimension = "fail"
    elif any(status == "unknown" for status in statuses.values()):
        dimension = "unknown"
    else:
        dimension = "pass"
    return {"events": ledger.results, "dimensions": {"authorization": dimension},
            "ledger": ledger.summary(), "body_hash": body_hash}


def review_quality(call_json: Callable[[str, dict[str, Any]], dict[str, Any]], body: str,
                   payload_base: dict[str, Any]) -> dict[str, Any]:
    """非关键维度与问题清单；direction/authorization 不在此阶段。"""
    parsed = call_json("quality_review", {**payload_base, "body": body})
    body_hash = sha256_text(body)
    if not isinstance(parsed, dict):
        raise AppError("MODEL_SCHEMA_INVALID", stage="quality_review",
                       message="quality_review 返回的不是对象")
    if isinstance(parsed.get("dims"), dict) and not isinstance(parsed.get("dimensions"), dict):
        parsed = {**parsed, "dimensions": parsed["dims"]}
    dimensions: dict[str, str] = {}
    raw_dims = parsed.get("dimensions")
    if isinstance(raw_dims, dict):
        raw_dims = dict(raw_dims)
        # 模型常写 fmt/len 缩写键；换成规范名再判定，未知键仍拒绝
        for alias, canonical in (("fmt", "format"), ("len", "length"), ("chars", "length"),
                                 ("pov", "style_pov"), ("rhythm", "style_rhythm"),
                                 ("dialogue", "style_dialogue"), ("inner", "style_inner"),
                                 ("rhetoric", "style_rhetoric")):
            if alias in raw_dims:
                raw_dims.setdefault(canonical, raw_dims.pop(alias))
        for key, value in raw_dims.items():
            if key == "direction" or key == "authorization":
                continue  # 只能由逐约束/逐事件核查产出
            if key not in QUALITY_DIMENSIONS:
                continue  # 非质量维度不参与判定，更不能当成 pass
            if value not in DIMENSION_VALUES:
                # 结构不合法的取值一律落 unknown，绝不静默通过
                value = "unknown"
            dimensions[key] = value
    findings = []
    raw_findings = parsed.get("findings")
    if isinstance(raw_findings, list):
        for i, item in enumerate(raw_findings):
            if not isinstance(item, dict):
                raise AppError("MODEL_SCHEMA_INVALID", stage="quality_review",
                               message=f"findings[{i}] 不是对象")
            category = item.get("category")
            if isinstance(category, str):
                category = {"fmt": "format", "len": "length"}.get(category, category)
            if category not in QUALITY_DIMENSIONS:
                raise AppError("MODEL_SCHEMA_INVALID", stage="quality_review",
                               message=f"findings[{i}].category 非法：{category!r}")
            severity = str(item.get("severity") or "").strip().lower()
            if severity not in SEVERITIES:
                severity = {"critical": "hard", "blocker": "hard", "high": "hard",
                            "medium": "major", "moderate": "major", "low": "minor",
                            "trivial": "minor", "info": "minor"}.get(severity, "major")
            status = finding_status(item.get('status'))
            evidence, _ = _evidence_list(item.get("evidence"), body)
            if severity in ("hard", "major") and status == "open" and not evidence:
                # 重要问题缺证据只能阻断；不得降级成 minor，也不得删除 finding
                raise AppError(
                    "EVIDENCE_INVALID", stage="quality_review",
                    message=f"findings[{i}]（{severity}/{category}）没有可定位正文证据，复核不能通过",
                    detail={"finding_id": str(item.get("finding_id") or f"qf-{i + 1}"),
                            "category": category, "severity": severity, "status": status,
                            "recovery": "补齐可定位引文后复核；无法补齐则保持阻断，不得降级或删项"})
            findings.append({
                "finding_id": str(item.get("finding_id") or f"qf-{i + 1}"),
                "checker": "model", "category": category, "severity": severity,
                "status": status, "evidence": evidence,
                "constraint_or_memory_ids": item.get("constraint_or_memory_ids") or [],
                "explanation": str(item.get("explanation") or ""),
                "suggested_minimal_fix": str(item.get("suggested_minimal_fix") or ""),
                "resolution_evidence": [],
            })
    return {"dimensions": dimensions, "findings": findings,
            "receipt_id": receipt_id(body_hash, "quality", "reviewed", [],
                                     "prompt.quality_review.v1")}


def consume_receipts(db: Any, receipt_ids: list[str], body_hash: str | None = None, *,
                     context: dict[str, Any] | None = None,
                     job_id: str | None = None, request_id: str | None = None,
                     book_id: str | None = None) -> dict[str, Any]:
    """Gate 消费：回执必须存在、正文/书/主张全字段/提示/依赖一致，不能跨次或跨书复用。

    context 可携带 body_hash、job_id、request_id、book_id、claim_hashes、
    prompt_version 与 dependencies；任一不一致即拒，不按“找到字符串”放行。
    """
    ctx = dict(context or {})
    body_hash = ctx.get("body_hash", body_hash)
    job_id = ctx.get("job_id", job_id)
    request_id = ctx.get("request_id", request_id)
    book_id = ctx.get("book_id", book_id)
    expected_hashes = {str(k): str(v) for k, v in (ctx.get("claim_hashes") or {}).items()}
    expected_prompt = str(ctx.get("prompt_version") or ctx.get("prompt") or "")
    expected_deps = _receipt_dependencies(ctx)
    raw_need = [str(x) for x in receipt_ids if str(x or "")]
    need = list(dict.fromkeys(raw_need))
    if not need:
        return {"valid": False, "missing": ["无回执"], "invalid": [], "checked": 0,
                "reasons": ["无回执"]}
    if len(need) != len(raw_need):
        return {"valid": False, "missing": [], "invalid": ["重复回执 ID"], "checked": 0,
                "reasons": ["重复回执 ID"]}
    found: set[str] = set()
    problems: list[dict[str, Any]] = []
    for row in db.q("SELECT payload_json, book_id FROM audit_events"
                    " WHERE event_type='verification_receipt'"
                    " ORDER BY created_at DESC"):
        payload = json_loads(row["payload_json"], None)
        if not isinstance(payload, dict):
            continue
        rid = str(payload.get("receipt_id") or "")
        if rid not in need or rid in found:
            continue
        reasons: list[str] = []
        if body_hash is not None and payload.get("body_hash") != body_hash:
            reasons.append("正文 hash 不一致")
        if job_id and str(payload.get("job_id") or "") != str(job_id):
            reasons.append("job 不一致")
        if request_id and str(payload.get("request_id") or "") != str(request_id):
            reasons.append("request 不一致")
        if book_id and str(payload.get("book_id") or row["book_id"] or "") != str(book_id):
            reasons.append("book 不一致")
        if str(payload.get("status") or "") != "supported":
            reasons.append("回执状态非 supported")
        if expected_prompt and str(payload.get("prompt_version") or "") != expected_prompt:
            reasons.append("prompt 版本不一致")
        recorded = payload.get("dependencies") if isinstance(payload.get("dependencies"), dict) else {}
        for key, value in expected_deps.items():
            if recorded.get(key) != value:
                reasons.append(f"依赖 {key} 不一致")
        if expected_hashes:
            claim_id = str(payload.get("claim_id") or "")
            if claim_id not in expected_hashes:
                reasons.append("回执主张不在当前操作")
            elif str(payload.get("claim_hash") or "") != expected_hashes[claim_id]:
                reasons.append("claim hash 不一致（时间/角色/类型已变）")
        if reasons:
            problems.append({"receipt_id": rid, "reasons": reasons})
            continue
        found.add(rid)
    missing = [r for r in need if r not in found]
    return {"valid": not missing and not problems, "missing": missing, "invalid": problems,
            "checked": len(found), "reasons": [p for p in problems]}
