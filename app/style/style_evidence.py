"""T06：文风归纳小契约与逐规则证据落地。

职责边界：
- 模型只返回规则文本、适用范围、来源 ID 与原样 quote；
- hash/偏移/来源合并全部由本模块计算，模型不得自带；
- 证据不存在、多义、来源已删除 → 不允许 learned；
- 统计（对白比例、句长）只作诊断，不生成规则。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from ..util import sha256_text

SENTENCE_END = re.compile(r"[。！？!?]")
LEARNING_STATES = ("cross_source", "single_source", "fallback_only", "invalid", "unlearned")
ACTIVE_STATUS = ("active", "ready", "ok")


def _sentence_units(text: str) -> list[str]:
    parts: list[str] = []
    buffer = ""
    for char in text:
        buffer += char
        if SENTENCE_END.match(char):
            if buffer.strip():
                parts.append(buffer)
            buffer = ""
    if buffer.strip():
        parts.append(buffer)
    return parts


def _sentence_windows(text: str, min_chars: int = 80, max_chars: int = 260) -> list[str]:
    """按自然句群切片；只在句末断开，不在半句截断。"""
    units = _sentence_units(text)
    windows: list[str] = []
    current = ""
    for unit in units:
        if len(current) + len(unit) > max_chars and current:
            windows.append(current)
            current = ""
        current += unit
        if len(current) >= min_chars:
            windows.append(current)
            current = ""
    if current.strip():
        windows.append(current)
    return windows


@dataclass
class RuleCandidates:
    """交给模型的归纳输入；samples 同时带文本与 source/chunk ID。"""

    source_count: int
    allowed_source_ids: list[str] = field(default_factory=list)
    samples: list[dict[str, Any]] = field(default_factory=list)
    diagnostics: dict[str, Any] = field(default_factory=dict)
    contract: dict[str, Any] = field(default_factory=dict)

    def to_payload(self) -> dict[str, Any]:
        return {
            "source_count": self.source_count,
            "allowed_source_ids": self.allowed_source_ids,
            "samples": self.samples,
            "diagnostics": self.diagnostics,
            "return_contract": self.contract,
        }


@dataclass
class StyleRuleV3:
    rule_id: str
    dimension: str
    instruction: str
    applies_when: str
    allowed_variation: str
    confidence: float
    origin: str
    evidence_status: str
    learning_state: str
    supports: list[dict[str, Any]] = field(default_factory=list)
    counterevidence: list[dict[str, Any]] = field(default_factory=list)
    source_count: int = 0
    degradation_reason: str = ""
    limitations: list[str] = field(default_factory=list)
    kind: str = "general_support"
    pattern: str = ""
    technique_steps: list[str] = field(default_factory=list)
    avoid_overgeneralization: list[str] = field(default_factory=list)
    counterevidence_search: str = "not_run"
    semantic_support: str = "not_run"

    @property
    def learned(self) -> bool:
        return self.learning_state == "cross_source"

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "dimension": self.dimension,
            "instruction": self.instruction,
            "applies_when": self.applies_when,
            "allowed_variation": self.allowed_variation,
            "confidence": round(self.confidence, 3),
            "evidence": self.supports,
            "counterevidence": self.counterevidence,
            "evidence_status": self.evidence_status,
            "learning_state": self.learning_state,
            "source_count": self.source_count,
            "origin": self.origin,
            "degradation_reason": self.degradation_reason,
            "limitations": self.limitations,
            "kind": self.kind, "pattern": self.pattern,
            "technique_steps": self.technique_steps,
            "avoid_overgeneralization": self.avoid_overgeneralization,
            "counterevidence_search": self.counterevidence_search,
            "semantic_support": self.semantic_support,
        }


def synthesize_style(blocks: list[Any], balanced_samples: list[dict[str, Any]]) -> RuleCandidates:
    """按来源均衡选自然句群，文本与 source/chunk ID 同时给出；统计只作诊断。"""
    samples: list[dict[str, Any]] = []
    for item in balanced_samples or []:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "")
        chunk_id = str(item.get("chunk_id") or "")
        source_id = str(item.get("source_revision_id") or "")
        if not text.strip() or not chunk_id or not source_id:
            continue
        for window in _sentence_windows(text):
            start = text.find(window)
            if start < 0:
                continue
            samples.append({
                "source_revision_id": source_id,
                "chunk_id": chunk_id,
                "text": window,
                "start": start,
                "end": start + len(window),
                "offset_unit": "unicode_codepoint",
            })
    allowed = sorted({s["source_revision_id"] for s in samples})

    kind_counts: dict[str, int] = {}
    type_counts: dict[str, int] = {}
    body_chars = 0
    for block in blocks or []:
        kind = str(getattr(block, "kind", "") or (block.get("kind") if isinstance(block, dict) else ""))
        text_type = str(getattr(block, "text_type", "") or
                        (block.get("text_type") if isinstance(block, dict) else ""))
        text = str(getattr(block, "text", "") or (block.get("text") if isinstance(block, dict) else ""))
        kind_counts[kind] = kind_counts.get(kind, 0) + 1
        if kind == "body":
            type_counts[text_type] = type_counts.get(text_type, 0) + 1
            body_chars += len(text)
    diagnostics = {
        "role": "diagnostic_only",
        "not_rule_basis": True,
        "block_kind_counts": kind_counts,
        "body_text_type_counts": type_counts,
        "body_chars": body_chars,
        "note": "对白比例/句长等统计只用于诊断，不直接生成小说规则",
    }
    contract = {
        "fields_per_rule": ["rule_id", "dimension", "instruction", "applies_when",
                            "allowed_variation", "confidence", "supports"],
        "supports_item": ["source_revision_id", "chunk_id", "quote", "counter_quote"],
        "forbidden": ["hash", "offset", "evidence_status", "source_count"],
        "quote_rule": "quote 必须从对应 chunk 原文连续复制；程序负责定位与计数",
        "returned_rule_scope": "单源技巧(single_source)、跨来源底色(cross_source)需分开",
    }
    return RuleCandidates(source_count=len(allowed), allowed_source_ids=allowed,
                          samples=samples, diagnostics=diagnostics, contract=contract)


def _locate(quote: str, text: str) -> tuple[int, int, str]:
    """唯一定位：0 次→not_found，1 次→ok，多次→ambiguous。"""
    if not quote:
        return -1, -1, "empty"
    first = text.find(quote)
    if first < 0:
        return -1, -1, "not_found"
    if text.find(quote, first + 1) >= 0:
        return -1, -1, "ambiguous"
    return first, first + len(quote), "ok"


def _coerce_confidence(value: Any, default: float = 0.6) -> float:
    """模型可能返回“高/中/低”等文字，统一折算为 0-1；非法值回默认。"""
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return max(0.0, min(1.0, float(value)))
    text = str(value or "").strip().lower()
    if not text:
        return default
    labels = {"高": 0.9, "较高": 0.8, "中高": 0.8, "中": 0.7, "中等": 0.7,
              "较低": 0.5, "低": 0.4, "high": 0.9, "medium": 0.7, "low": 0.4}
    if text in labels:
        return labels[text]
    try:
        return max(0.0, min(1.0, float(text)))
    except ValueError:
        return default


def ground_rule(candidate: dict[str, Any], source_map: dict[str, dict[str, Any]]) -> StyleRuleV3:
    """逐规则唯一定位支持/反例，按不同有效来源数定状态；无效证据不得 learned。"""
    rule_id = str(candidate.get("rule_id") or "r-unknown")
    supports_raw = [s for s in (candidate.get("supports") or []) if isinstance(s, dict)]
    located: list[dict[str, Any]] = []
    reasons: list[str] = []
    revoked = False
    for support in supports_raw:
        chunk_id = str(support.get("chunk_id") or "")
        source_id = str(support.get("source_revision_id") or "")
        quote = str(support.get("quote") or "")
        chunk = source_map.get(chunk_id)
        if not chunk:
            reasons.append(f"{chunk_id or '(空 chunk)'}: 片段不存在")
            continue
        if str(chunk.get("source_revision_id") or "") != source_id:
            reasons.append(f"{chunk_id}: 来源 ID 与片段不一致")
            continue
        status = str(chunk.get("status") or "active")
        if status not in ACTIVE_STATUS:
            revoked = True
            reasons.append(f"{chunk_id}: 来源已{status}，不得作为支持证据")
            continue
        text = str(chunk.get("text") or "")
        start, end, verdict = _locate(quote, text)
        if verdict != "ok":
            label = {"not_found": "引用不在原文中", "ambiguous": "引用出现多次无法唯一确定",
                     "empty": "未提供引用"}[verdict]
            reasons.append(f"{chunk_id}: {label}")
            continue
        located.append({
            "source_revision_id": source_id,
            "artifact_type": "sample",
            "artifact_id": chunk_id,
            "artifact_hash": str(chunk.get("text_sha256") or sha256_text(text)),
            "start": start,
            "end": end,
            "offset_unit": "unicode_codepoint",
        })

    counter_raw = [c for c in (candidate.get("counter_supports") or []) if isinstance(c, dict)]
    counterevidence: list[dict[str, Any]] = []
    limitations: list[str] = []
    for support in counter_raw:
        chunk = source_map.get(str(support.get("chunk_id") or ""))
        if not chunk or str(chunk.get("status") or "active") not in ACTIVE_STATUS:
            continue
        start, end, verdict = _locate(str(support.get("quote") or ""), str(chunk.get("text") or ""))
        if verdict != "ok":
            continue
        counterevidence.append({
            "source_revision_id": str(chunk.get("source_revision_id") or ""),
            "artifact_type": "sample",
            "artifact_id": str(support.get("chunk_id") or ""),
            "artifact_hash": str(chunk.get("text_sha256") or sha256_text(str(chunk.get("text") or ""))),
            "start": start,
            "end": end,
            "offset_unit": "unicode_codepoint",
        })
    if counterevidence:
        limitations.append("存在可定位反例，规则只在 applies_when 范围内成立")
    applies_when = str(candidate.get("applies_when") or "全章")
    if applies_when not in ("", "全章"):
        limitations.append(f"适用范围限于：{applies_when}")

    origin = str(candidate.get("origin") or "sample_inference")
    if origin == "generic_fallback":
        state = "fallback_only"
        evidence_status = "unlearned"
    elif revoked:
        state = "invalid"
        evidence_status = "unlearned"
    elif not located:
        state = "invalid"
        evidence_status = "unlearned"
        reasons.append("没有任何可唯一定位的支持证据")
    else:
        distinct = {item["source_revision_id"] for item in located}
        if len(distinct) >= 2:
            state = "cross_source"
            evidence_status = "cross_source"
        else:
            state = "single_source"
            evidence_status = "single_source"
            limitations.append("单一来源，暂定技巧，不作为作者底色")

    return StyleRuleV3(
        rule_id=rule_id,
        dimension=str(candidate.get("dimension") or "rhythm"),
        instruction=str(candidate.get("instruction") or "按已确认底色表达"),
        applies_when=applies_when,
        allowed_variation=str(candidate.get("allowed_variation") or "情绪高点可适度放宽"),
        confidence=_coerce_confidence(candidate.get("confidence")),
        origin=origin,
        evidence_status=evidence_status,
        learning_state=state,
        supports=located,
        counterevidence=counterevidence,
        source_count=len({item["source_revision_id"] for item in located}),
        degradation_reason="" if state in ("cross_source", "single_source") else
        "；".join(reasons[:4]) or "证据不足",
        limitations=limitations,
        kind=str(candidate.get("kind") or "general_support"),
        pattern=str(candidate.get("pattern") or candidate.get("instruction") or ""),
        technique_steps=[str(s) for s in candidate.get("technique_steps") or []],
        avoid_overgeneralization=[str(s) for s in candidate.get("avoid_overgeneralization") or []],
        counterevidence_search=str(candidate.get("counterevidence_search") or "not_run"),
    )


def learning_summary(rules: list[Any]) -> dict[str, Any]:
    """汇总逐规则状态；全为兜底时明确 fallback_only，作者确认始终另算。"""
    rows = [r.to_dict() if hasattr(r, "to_dict") else dict(r) for r in rules or []]
    states = [str(r.get("learning_state") or "unlearned") for r in rows]
    learned = [r for r in rows if str(r.get("learning_state")) == "cross_source"]
    if not rows:
        state = "unlearned"
    elif all(s in ("fallback_only",) for s in states):
        state = "fallback_only"
    elif learned:
        state = "cross_source" if len(learned) == len(rows) else "partial"
    elif any(s == "single_source" for s in states):
        state = "single_source"
    else:
        state = "invalid"
    return {
        "learning_state": state,
        "evidenced_rule_count": len(learned),
        "rule_count": len(rows),
        "states": {s: states.count(s) for s in sorted(set(states))},
        "author_confirmed": False,
    }
