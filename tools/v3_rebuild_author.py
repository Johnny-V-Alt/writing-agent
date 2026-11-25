"""T20：从用户三篇原件重建真实作者候选，并做证据覆盖/试写对照/泄漏检查。

边界：
- 只读写隔离 development_test 数据根；原件只读，不改、不搬、不上传。
- 候选只生成新 profile_revisions 版本，不自动确认、不覆盖正式风格。
- 真实 Provider 结果与 stub/mock 结果分开记录；候选门不足时 DATA_FAIL，不拿单测顶替。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from typing import Any

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT)

PACK = r"C:\Users\ASUS\Documents\Trae-CN\default\_inspect_v3"
DEFAULT_MANIFEST = os.path.join(PACK, "corpus-manifest.json")
DEFAULT_DEV_ROOT = os.path.join(PROJECT, "_devtest", "v3_t20_author")
DEFAULT_REPORT = os.path.join(PROJECT, "reports", "v3-author-learning.json")
PREVIOUS_CARRYOVER = os.path.join(PACK, "reference", "previous-carryover.json")
# 本地小模型同一输入存在字数波动；允许有界重试，全部尝试逐次留证，不隐藏首次失败。
TRIAL_MAX_ATTEMPTS = 3

STYLE_TASK = {
    "task_id": "style-calibration-repair-shop-t20",
    "theme": "修理铺",
    "direction": (
        "写一个修理铺傍晚的小场景：老修表匠接待一位拿旧收音机的年轻人，"
        "拆开机器时发现机内夹着的记录与年轻人说的来历对不上。"
        "只写这个场景，600字左右，分四个自然段，不写提纲、字数说明或自评，"
        "不搬作者原文里的真人、学校、亲属、品牌和观点。"
    ),
}

EVIDENCED_STATUS = ("supported", "single_source", "cross_source")
DIMENSIONS = (
    ("observation_order", "观察与信息呈现顺序"),
    ("rhythm", "句段节奏"),
    ("emotion_turn", "情绪组织与转折"),
    ("dialogue_inner_action", "对白/心理/动作承接"),
    ("rhetoric_stance", "修辞/评论与立场表达"),
)
ACTION_WORDS = ("走", "跑", "推", "拉", "握", "转身", "抬头", "低头", "抬手", "坐下",
                "起身", "开门", "关门", "停", "退", "拿", "递", "放")
INNER_WORDS = ("想", "觉得", "心里", "知道", "记得", "意识到", "明白", "犹豫", "担心", "害怕")
COMMENTARY_WORDS = ("因为", "所以", "其实", "所谓", "意味着", "这说明", "换句话说", "也就是说")
# 三篇样文里的可识别经历/学校/品牌/观点锚点；只用于检查是否串入生成稿或记忆
LEAK_LEXICON = {
    "family_experience": ["我妈", "我爸", "牙签", "费列罗", "值日班长", "祖国的花朵"],
    "school": ["清华", "幼儿园", "大一"],
    "brand": ["费列罗", "雨花石", "江苏中烟", "爆珠"],
    "opinion_plot": ["波普化", "文化自信", "传统文化", "主旋律", "dejavu", "尊师重道", "加减法"],
}


class SourceIntegrityError(ValueError):
    """原件与来源清单不一致；不进入解析、不覆盖任何正式数据。"""


@dataclass
class LearningRun:
    """T20 固定返回值：候选、证据覆盖、试写对照、泄漏与绑定信息。"""

    development_root: str
    manifest_path: str
    book_id: str
    provider: dict[str, Any]
    sources: list[dict[str, Any]]
    profile: dict[str, Any]
    learning: dict[str, Any]
    rule_coverage: list[dict[str, Any]]
    candidate_gate: dict[str, Any]
    trial: dict[str, Any]
    leakage: dict[str, Any]
    confirmation: dict[str, Any]
    provenance: dict[str, Any]
    checks: dict[str, Any]
    status: str
    diagnostics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _load_json(path: str) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _load_manifest(source_manifest: Any) -> tuple[dict[str, Any], str]:
    if isinstance(source_manifest, dict):
        data = json.loads(json.dumps(source_manifest))
        return data, "<inline>"
    if isinstance(source_manifest, str) and source_manifest:
        return _load_json(source_manifest), os.path.abspath(source_manifest)
    raise TypeError("source_manifest 必须是清单路径或清单字典")


def _sha256_file(path: str) -> str:
    import hashlib

    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


def _configure_generation(ctx: Any) -> dict[str, Any]:
    """真实运行默认本机 Ollama；可用环境变量替换，不改正式数据根。"""
    adapter = os.environ.get("NOVEL_AGENT_T20_ADAPTER", "ollama")
    base = dict(ctx.config_generation or {})
    config = {
        **base,
        "adapter": adapter,
        "execution_location": "local",
        "declared_context_tokens": 16384,
        "tested_context_tokens": 16384,
        "max_output_tokens": int(os.environ.get("NOVEL_AGENT_T20_MAX_OUTPUT", "4096")),
        "timeout_seconds": float(os.environ.get("NOVEL_AGENT_T20_TIMEOUT", "600")),
        "temperature": {"draft": 0.1, "plan": 0.3, "check": 0.1},
    }
    if adapter == "ollama":
        config["endpoint"] = os.environ.get("NOVEL_AGENT_T20_ENDPOINT", "http://127.0.0.1:11434")
        config["model"] = os.environ.get("NOVEL_AGENT_T20_MODEL", "qwen2.5:7b")
    elif adapter == "mock":
        config["mock_mode"] = "normal"
    ctx.db.set_config("generation", config)
    return config


def _provider_meta(provider: Any, config: dict[str, Any]) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "adapter": str(config.get("adapter") or ""),
        "model": str(config.get("model") or ""),
        "endpoint": str(config.get("endpoint") or ""),
        "execution_location": str(config.get("execution_location") or "local"),
        "temperature": dict(config.get("temperature") or {}),
        "max_output_tokens": int(config.get("max_output_tokens") or 0),
    }
    try:
        caps = provider.probe()
        meta.update({
            "health": caps.get("health"),
            "provider_id": caps.get("provider_id"),
            "model_digest": caps.get("model_digest"),
            "installed_models": caps.get("installed_models", []),
            "error": caps.get("error", ""),
        })
    except Exception as exc:  # 探测失败如实记录，不阻断后续候选判定
        try:
            caps = provider.capabilities()
            meta.update({
                "health": caps.get("health"),
                "provider_id": caps.get("provider_id"),
                "model_digest": caps.get("model_digest"),
                "error": "",
                "note": "provider 无 probe，改用 capabilities",
            })
        except Exception:
            meta.update({"health": "probe_error", "error": f"{type(exc).__name__}: {exc}"})
    return meta


def _import_sources(style: Any, book_id: str, manifest: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    sources = manifest.get("sources")
    if not isinstance(sources, list) or not sources:
        raise ValueError("来源清单没有 sources")
    for item in sources:
        if not isinstance(item, dict):
            raise ValueError("来源清单的 source 项不是对象")
        source_id = str(item.get("source_id") or "")
        path = str(item.get("path") or "")
        expected = str(item.get("sha256") or "")
        if not source_id or not path or not expected:
            raise ValueError("来源项缺少 source_id/path/sha256")
        if not os.path.isfile(path):
            raise SourceIntegrityError(f"{source_id} 原件不存在：{path}")
        before = _sha256_file(path)
        if before != expected:
            raise SourceIntegrityError(
                f"{source_id} 原件哈希与清单不一致：{before} != {expected}")
        with open(path, "rb") as fh:
            data = fh.read()
        imported = style.import_source(
            book_id, str(item.get("filename") or os.path.basename(path)), data,
            note=f"T20 重建候选：{source_id}")
        after = _sha256_file(path)
        if after != expected:
            raise SourceIntegrityError(f"{source_id} 导入后原件被改动：{after} != {expected}")
        rows.append({
            "source_id": source_id,
            "filename": str(item.get("filename") or os.path.basename(path)),
            "path": path,
            "sha256_before": before,
            "sha256_after": after,
            "sha256_match_manifest": after == expected,
            "bytes": len(data),
            "manifest_nonspace_chars": item.get("nonspace_chars"),
            "revision_id": imported["revision"]["source_revision_id"],
            "deduplicated": bool(imported.get("deduplicated")),
            "chunks": imported.get("chunks"),
            "scenes": imported.get("scenes"),
        })
    return rows


def _rule_coverage(profile: dict[str, Any], source_map: dict[str, dict[str, Any]],
                   source_rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """逐条核对：声称已学习的规则必须能回链到当前片段、哈希与偏移。"""
    by_revision = {str(r["revision_id"]): r for r in source_rows}
    rows: list[dict[str, Any]] = []
    for rule in profile.get("core_rules") or []:
        if not isinstance(rule, dict):
            continue
        status = str(rule.get("evidence_status") or "")
        origin = str(rule.get("origin") or "")
        claimed = status in EVIDENCED_STATUS and origin != "generic_fallback"
        spans = [s for s in (rule.get("evidence") or []) if isinstance(s, dict)]
        valid_spans: list[dict[str, Any]] = []
        reasons: list[str] = []
        for span in spans:
            chunk_id = str(span.get("artifact_id") or "")
            chunk = source_map.get(chunk_id)
            if chunk is None:
                reasons.append(f"{chunk_id or '(空)'}: 片段不存在")
                continue
            if str(span.get("artifact_hash") or "") != str(chunk.get("text_sha256") or ""):
                reasons.append(f"{chunk_id}: 证据哈希与片段不一致")
                continue
            if str(span.get("source_revision_id") or "") != str(chunk.get("source_revision_id") or ""):
                reasons.append(f"{chunk_id}: 来源 ID 与片段不一致")
                continue
            text = str(chunk.get("text") or "")
            start, end = int(span.get("start", -1)), int(span.get("end", 0))
            if not (0 <= start < end <= len(text)):
                reasons.append(f"{chunk_id}: 偏移越界")
                continue
            snippet = text[start:end]
            if not snippet.strip():
                reasons.append(f"{chunk_id}: 证据片段为空")
                continue
            valid_spans.append({
                "chunk_id": chunk_id,
                "source_revision_id": str(chunk.get("source_revision_id") or ""),
                "source_id": by_revision.get(str(chunk.get("source_revision_id") or ""), {}).get("source_id", ""),
                "start": start,
                "end": end,
                "snippet": snippet[:120],
            })
        valid = bool(valid_spans) if claimed else not spans or bool(valid_spans)
        if claimed and not valid_spans:
            reasons.append("声称有依据但没有可回链的证据")
        if not claimed and origin != "generic_fallback":
            reasons.append(f"未通过证据核验（evidence_status={status or '(空)'}），不计入已学习")
        rule_text = " ".join(str(rule.get(k) or "") for k in
                             ("instruction", "applies_when", "allowed_variation"))
        contamination = sorted({term for items in LEAK_LEXICON.values()
                                for term in items if term in rule_text})
        if contamination:
            reasons.append("规则文本夹带样文专有内容：" + "、".join(contamination))
        rows.append({
            "rule_id": str(rule.get("rule_id") or ""),
            "dimension": str(rule.get("dimension") or ""),
            "instruction": str(rule.get("instruction") or ""),
            "applies_when": str(rule.get("applies_when") or ""),
            "origin": origin,
            "evidence_status": status,
            "claimed_learned": claimed,
            "valid": bool(valid),
            "valid_span_count": len(valid_spans),
            "contamination": contamination,
            "source_ids": sorted({s["source_id"] for s in valid_spans if s["source_id"]}),
            "spans": valid_spans,
            "reasons": reasons,
        })
    learned_rows = [r for r in rows if r["claimed_learned"]]
    summary = {
        "rule_count": len(rows),
        "claimed_learned_count": len(learned_rows),
        "all_claimed_learned_valid": all(r["valid"] for r in learned_rows),
        "fallback_count": sum(1 for r in rows if r["origin"] == "generic_fallback"),
        "invalid_claimed": [r["rule_id"] for r in learned_rows if not r["valid"]],
        "contaminated_rule_ids": [r["rule_id"] for r in learned_rows if r["contamination"]],
        "evidence_source_ids": sorted({sid for r in learned_rows for sid in r["source_ids"]}),
        "dimensions": sorted({r["dimension"] for r in learned_rows if r["valid"]}),
    }
    return rows, summary


def _readability(body: str) -> dict[str, Any]:
    from app.util import count_unicode_nonspace

    text = str(body or "")
    chars = count_unicode_nonspace(text)
    paragraphs = [p for p in text.split("\n") if p.strip()]
    return {
        "chars": chars,
        "within_500_800": 500 <= chars <= 800,
        "paragraphs": len(paragraphs),
        "at_least_two_paragraphs": len(paragraphs) >= 2,
        "no_meta": not any(k in text for k in ("补充细节", "字数", "提纲", "自评")),
        "complete": bool(text.strip()) and text.strip()[-1:] in "。！？…”』」",
    }


def _dimension_rows(text: str) -> list[dict[str, Any]]:
    """逐维记录可测代理；语义分不给，避免程序自评分冒充作者/人工评审。"""
    body = str(text or "")
    units = [s for s in re.split(r"(?<=[。！？!?；;])", body) if s.strip()]
    avg = round(sum(len(s) for s in units) / max(1, len(units)), 1)
    proxies = {
        "observation_order": sum(1 for w in ACTION_WORDS if w in body),
        "rhythm": {"sentence_units": len(units), "avg_sentence_chars": avg},
        "emotion_turn": body.count("但") + body.count("却") + body.count("只是"),
        "dialogue_inner_action": {
            "dialogue_lines": len(re.findall(r"[“\"「『][^”\"」』]{1,200}[”\"」』]", body)),
            "inner_markers": sum(body.count(w) for w in INNER_WORDS),
            "action_markers": sum(body.count(w) for w in ACTION_WORDS),
        },
        "rhetoric_stance": sum(body.count(w) for w in COMMENTARY_WORDS),
    }
    first = units[0][:60] if units else ""
    return [{
        "dimension": dim,
        "label": label,
        "score": None,
        "identity": "NOT_RUN",
        "applicable": None,
        "proxy": proxies[dim],
        "evidence": first,
        "note": "程序只记可测代理与可读硬门；语义式评分留给作者/人工，不代评。",
    } for dim, label in DIMENSIONS]


def _trial_from_db(style: Any, trial_id: str) -> dict[str, Any]:
    row = style.db.q1("SELECT * FROM trial_writes WHERE trial_id=?", (trial_id,))
    return dict(row) if row else {}


def _neutral_trial(ctx: Any, provider: Any, book_id: str, direction: str) -> dict[str, Any]:
    """中性对照 A：同一题材与指引，但不给任何作者规则。与主试写同样有界重试。"""
    from app.style.service import _make_request
    from app.util import new_id

    attempts: list[dict[str, Any]] = []
    last: dict[str, Any] = {}
    for attempt_no in range(1, TRIAL_MAX_ATTEMPTS + 1):
        payload = {
            "profile": {},
            "direction": direction,
            "character_name": "他",
            "request_id": new_id("t20-neutral"),
            "book_id": book_id,
        }
        try:
            result = provider.generate(_make_request("trial", payload, provider))
            parsed = result.parsed if isinstance(result.parsed, dict) else {}
            text = str(parsed.get("trial_text") or result.text or "")
        except Exception as exc:
            record = {"status": "ERROR", "request_sent": True, "attempt": attempt_no,
                      "reason": f"{type(exc).__name__}: {exc}", "text": "",
                      "provider_fingerprint": "", "mock": provider.provider_id == "mock"}
        else:
            gate = _readability(text)
            record = {
                "status": "REAL",
                "request_sent": True,
                "attempt": attempt_no,
                "text": text,
                "sha256": _sha256_text(text),
                "chars": gate["chars"],
                "readability": gate,
                "hard_gate": all(gate[k] for k in
                                 ("within_500_800", "at_least_two_paragraphs", "no_meta", "complete")),
                "dimensions": _dimension_rows(text),
                "provider_fingerprint": getattr(result, "fingerprint", ""),
                "mock": provider.provider_id == "mock",
            }
        attempts.append(record)
        last = record
        if record.get("hard_gate"):
            break
    last = dict(last)
    last["attempts"] = attempts
    return last


def _sha256_text(text: str) -> str:
    import hashlib

    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()


def _hits(text: str, tokens: list[str]) -> list[str]:
    return [token for token in tokens if token in str(text or "")]


def _leakage(main_text: str, neutral_text: str, rules_text: str, style: Any,
             book_id: str) -> dict[str, Any]:
    """C2：样文里的亲属经历/学校/品牌/观点不得串入生成稿、风格规则或记忆。"""
    main_hits = {group: _hits(main_text, items) for group, items in LEAK_LEXICON.items()}
    neutral_hits = {group: _hits(neutral_text, items) for group, items in LEAK_LEXICON.items()}
    rule_hits = {group: _hits(rules_text, items) for group, items in LEAK_LEXICON.items()}
    memory: dict[str, Any] = {}
    for table, column, key in (
        ("chapters", "body", "chapter"),
        ("canon_facts", "value_json", "fact"),
        ("story_events", "description", "event"),
        ("foreshadows", "truth", "foreshadow"),
        ("character_states", "state_json", "state"),
        ("trial_writes", "text", "trial"),
        ("effect_fragments", "text", "fragment"),
    ):
        values = style.db.q(f"SELECT {column} AS value FROM {table} WHERE book_id=?", (book_id,))
        memory[key] = [str(r["value"] or "") for r in values]
    memory_text = "\n".join(v for values in memory.values() for v in values)
    memory_hits = {group: _hits(memory_text, items) for group, items in LEAK_LEXICON.items()}
    empty = {group: [] for group in LEAK_LEXICON}
    rule_contaminated = any(hits for hits in rule_hits.values())
    # T20.C2 的口径是小说与 memory；规则文本里的样文专有词单独登记，由候选门阻断。
    passed = all(not hits for part in (main_hits, neutral_hits, memory_hits) for hits in part.values())
    return {
        "lexicon": LEAK_LEXICON,
        "main_hits": main_hits,
        "neutral_hits": neutral_hits,
        "rule_hits": rule_hits,
        "rule_contaminated": rule_contaminated,
        "memory_hits": memory_hits,
        "checked_memory_tables": list(memory.keys()),
        "passed": passed,
        "empty": empty,
    }


def _old_trial_evidence() -> dict[str, Any]:
    old = {"path": PREVIOUS_CARRYOVER, "found": False, "sha256": "", "chars": None,
           "case_id": "V2-STYLE-04"}
    if not os.path.isfile(PREVIOUS_CARRYOVER):
        return old
    try:
        data = _load_json(PREVIOUS_CARRYOVER)
    except Exception as exc:
        old["error"] = f"{type(exc).__name__}: {exc}"
        return old
    cases = data.get("items") or data.get("cases") or []
    for case in cases:
        if not isinstance(case, dict) or case.get("case_id") != old["case_id"]:
            continue
        for evidence in case.get("previous_evidence") or []:
            if isinstance(evidence, dict) and evidence.get("key") == "calibration_trial":
                old.update({
                    "found": True,
                    "sha256": str(evidence.get("trial_sha256") or ""),
                    "chars": evidence.get("trial_length"),
                    "mock": evidence.get("trial_mock"),
                    "report": evidence.get("report"),
                })
    return old


def _code_provenance() -> dict[str, Any]:
    from app.prompts import PROMPT_VERSIONS

    files = [
        os.path.join(PROJECT, "app", "style", "service.py"),
        os.path.join(PROJECT, "app", "style", "style_evidence.py"),
        os.path.join(PROJECT, "app", "style", "parsers.py"),
        os.path.join(PROJECT, "app", "style", "source_blocks.py"),
        os.path.join(PROJECT, "app", "prompts.py"),
        os.path.join(PROJECT, "app", "config.py"),
        os.path.abspath(__file__),
    ]
    return {
        "code_files": {os.path.relpath(p, PROJECT): _sha256_file(p) for p in files},
        "prompt_versions": dict(PROMPT_VERSIONS),
    }


def _check_manifest_binding(style: Any, book_id: str, profile: dict[str, Any]) -> dict[str, Any]:
    current = style._current_member_manifest(book_id)
    bound = str(profile.get("source_manifest_hash") or "")
    index_id = str(profile.get("index_generation_id") or "")
    index_row = style.db.q1("SELECT * FROM index_generations WHERE generation_id=?", (index_id,)) if index_id else None
    index_manifest = str(index_row["manifest_hash"]) if index_row else ""
    return {
        "current_member_manifest": current,
        "profile_source_manifest_hash": bound,
        "manifest_matches": bool(bound) and bound == current,
        "index_generation_id": index_id,
        "index_exists": bool(index_row),
        "index_status": str(index_row["status"]) if index_row else "",
        "index_manifest_matches": bool(index_id) and index_manifest == bound,
    }


def rebuild_user_corpus(development_root: str, source_manifest: Any) -> LearningRun:
    """固定接口：在隔离开发根里从用户三篇重建候选并返回完整学习结果。"""
    from app.config import AppContext, default_data_root
    from app.story.memory import StoryMemory
    from app.style import service as style_module
    from app.style.service import StyleService, is_development_root

    root = os.path.abspath(development_root)
    if not is_development_root(root):
        raise PermissionError("T20 只允许写入包含 _devtest 的隔离开发数据根，不能指向正式数据根")
    manifest, manifest_path = _load_manifest(source_manifest)
    if not isinstance(manifest.get("sources"), list) or not manifest["sources"]:
        raise ValueError("来源清单没有 sources")
    for item in manifest["sources"]:
        if not isinstance(item, dict) or not item.get("path"):
            raise ValueError("来源清单的 source 项缺少 path")

    ctx = AppContext(root)
    try:
        config = _configure_generation(ctx)
        provider = style_module.get_generation(ctx.db)
        provider_meta = _provider_meta(provider, config)
        style = StyleService(ctx)
        memory = StoryMemory(ctx)
        book_id = memory.create_book(
            STYLE_TASK["direction"],
            "修理铺的旧收音机",
        )["book"]["book_id"]
        source_rows = _import_sources(style, book_id, manifest)
        rebuilt = style.rebuild_candidate(book_id)
        profile = rebuilt["profile"]
        index = rebuilt["index"]
        learning = style.evaluate_learning_run(profile)
        source_map = style._source_map(book_id)
        coverage_rows, coverage_summary = _rule_coverage(profile, source_map, source_rows)
        gate = learning.to_dict()
        data_ok = (
            learning.learning_state in ("evidence_candidate", "author_confirmed")
            and learning.gate.get("passed") is True
            and coverage_summary["all_claimed_learned_valid"]
            and not coverage_summary["contaminated_rule_ids"]
            and coverage_summary["claimed_learned_count"] >= learning.gate["min_evidenced_rules"]
        )
        model_rules = [r for r in coverage_rows
                       if r["origin"] not in ("generic_fallback", "explicit_user_feedback")]
        degraded = style.db.q1(
            "SELECT payload_json FROM audit_events WHERE book_id=? AND event_type='style_profile_degraded'"
            " ORDER BY created_at DESC LIMIT 1", (book_id,))
        induction = {
            "model_rule_count": len(model_rules),
            "applied": bool(model_rules),
            "degraded_reason": "",
        }
        if degraded:
            try:
                payload = json.loads(degraded["payload_json"] or "{}")
            except (TypeError, ValueError):
                payload = {}
            induction["last_degraded"] = payload
            if not model_rules:
                induction["degraded_reason"] = str(payload.get("degraded_reason") or "")
        diagnostics = {
            "provider_health": provider_meta.get("health"),
            "provider_error": provider_meta.get("error", ""),
            "learning_state": learning.learning_state,
            "learning_reasons": learning.reasons,
            "gate_missing": learning.gate.get("missing"),
            "fallback_count": coverage_summary["fallback_count"],
            "invalid_claimed": coverage_summary["invalid_claimed"],
            "contaminated_rules": coverage_summary["contaminated_rule_ids"],
            "induction": induction,
            "rule_invalid_reasons": {
                r["rule_id"]: r["reasons"] for r in coverage_rows
                if r["claimed_learned"] and not r["valid"]
            },
            "index_status": index.get("status"),
            "index_reason": index.get("reason", ""),
            "sources": len(source_rows),
            "chunks": rebuilt["stats"]["chunk_count"],
        }

        trial: dict[str, Any] = {
            "task": STYLE_TASK,
            "main": {"status": "NOT_RUN", "reason": "候选未达证据门，未消耗真实主题试写"},
            "neutral": {"status": "NOT_RUN", "reason": "候选未达证据门，未消耗真实对照试写"},
        }
        leakage = {
            "passed": False,
            "reason": "候选未达证据门，未生成试写，不能宣称无泄漏",
            "main_hits": {}, "neutral_hits": {}, "rule_hits": {}, "memory_hits": {},
        }
        if data_ok:
            try:
                attempts: list[dict[str, Any]] = []
                chosen: dict[str, Any] | None = None
                for attempt_no in range(1, TRIAL_MAX_ATTEMPTS + 1):
                    main = style.trial_write(book_id, int(profile["version"]))
                    stored = _trial_from_db(style, main["trial_id"])
                    gate_main = _readability(main["text"])
                    record = {
                        "attempt": attempt_no,
                        "status": "REAL",
                        "trial_id": main["trial_id"],
                        "profile_version": main["profile_version"],
                        "text": main["text"],
                        "summary": main.get("summary") or [],
                        "sha256": _sha256_text(main["text"]),
                        "chars": gate_main["chars"],
                        "readability": gate_main,
                        "hard_gate": all(gate_main[k] for k in
                                         ("within_500_800", "at_least_two_paragraphs",
                                          "no_meta", "complete")),
                        "dimensions": _dimension_rows(main["text"]),
                        "provider_fingerprint": str(stored.get("provider_fingerprint") or ""),
                        "stored_at": str(stored.get("created_at") or ""),
                        "mock": bool(main.get("mock")),
                    }
                    attempts.append(record)
                    if record["hard_gate"]:
                        chosen = record
                        break
                if chosen is None:
                    chosen = attempts[-1]
                trial["main"] = chosen
                trial["main_attempts"] = attempts
                trial["neutral"] = _neutral_trial(
                    ctx, provider, book_id,
                    "{title}，{core}".format(**{
                        "title": memory.get_book(book_id)["title_working"],
                        "core": memory.get_book(book_id)["core_idea"],
                    }))
                rules_text = "\n".join(
                    f"{r.get('instruction', '')}\n{r.get('applies_when', '')}"
                    for r in profile.get("core_rules") or []
                )
                leakage = _leakage(trial["main"].get("text", ""), trial["neutral"].get("text", ""),
                                   rules_text, style, book_id)
            except Exception as exc:
                trial["main"] = {"status": "ERROR", "request_sent": True,
                                 "reason": f"{type(exc).__name__}: {exc}", "text": ""}
                trial["neutral"] = {"status": "NOT_RUN", "reason": "主试写失败，未发对照请求"}
                leakage = {"passed": False, "reason": "试写调用失败，无法判定泄漏",
                           "main_hits": {}, "neutral_hits": {}, "rule_hits": {}, "memory_hits": {}}

        old = _old_trial_evidence()
        new_main_hash = str((trial.get("main") or {}).get("sha256") or "")
        binding = _check_manifest_binding(style, book_id, profile)
        code = _code_provenance()
        count_snapshots = style.db.q1(
            "SELECT COUNT(*) AS n FROM style_snapshots WHERE book_id=?", (book_id,))["n"]
        book_pointer = style.db.q1("SELECT style_snapshot_id FROM books WHERE book_id=?", (book_id,))
        book_snapshot_id = book_pointer["style_snapshot_id"] if book_pointer is not None else None
        confirmation = {
            "author_confirmation": "AWAITING_USER",
            "entry": {
                "book_id": book_id,
                "profile_version": int(profile["version"]),
                "candidate_hash": str(profile.get("content_hash") or ""),
                "allowed_kinds": list(learning.allowed_confirmation_kinds),
            },
            "snapshot_written": int(count_snapshots or 0) > 0,
            "book_style_snapshot_id": book_snapshot_id,
            "profile_status": str(profile.get("status") or ""),
            "formal_root": default_data_root(),
            "formal_root_used": False,
            "note": "候选不自动覆盖正式风格；开发者只准备一次整体确认入口，作者未答保持 AWAITING_USER。",
        }
        provenance = {
            "code": code,
            "model": provider_meta,
            "profile_binding": binding,
            "profile_version": int(profile["version"]),
            "profile_content_hash": str(profile.get("content_hash") or ""),
            "index_generation_id": str(profile.get("index_generation_id") or ""),
            "source_manifest_hash": str(profile.get("source_manifest_hash") or ""),
            "new_trial": {
                "trial_id": str((trial.get("main") or {}).get("trial_id") or ""),
                "sha256": new_main_hash,
                "chars": (trial.get("main") or {}).get("chars"),
                "provider_fingerprint": str((trial.get("main") or {}).get("provider_fingerprint") or ""),
            },
            "previous_trial": {**old, "reused": bool(old.get("sha256")) and old.get("sha256") == new_main_hash},
            "old_trial_excluded": bool(old.get("sha256")) and old.get("sha256") != new_main_hash,
        }
        checks = {
            "T20.C1": bool(data_ok),
            "T20.C2": bool(leakage.get("passed")),
            "T20.C3": bool(
                new_main_hash
                and not provenance["previous_trial"]["reused"]
                and provenance["profile_binding"]["manifest_matches"]
                and provenance["profile_binding"]["index_generation_id"]
                and provenance["profile_binding"]["index_manifest_matches"]
                and bool(provider_meta.get("model_digest"))
                and bool(code.get("prompt_versions"))
            ),
            "T20.CODE": "SEE_UNIT_TESTS",
        }
        trial_main_gate = bool((trial.get("main") or {}).get("hard_gate"))
        trial_neutral_gate = bool((trial.get("neutral") or {}).get("hard_gate"))
        trial["hard_gate"] = {"main": trial_main_gate, "neutral": trial_neutral_gate}
        if not data_ok:
            status = "data_fail"
        elif not checks["T20.C2"]:
            status = "effect_fail"
        elif not checks["T20.C3"]:
            status = "provenance_fail"
        elif not trial_main_gate:
            status = "effect_fail"
        else:
            status = "pass"
        return LearningRun(
            development_root=root,
            manifest_path=manifest_path,
            book_id=book_id,
            provider=provider_meta,
            sources=source_rows,
            profile={
                "profile_id": profile.get("profile_id"),
                "version": profile.get("version"),
                "status": profile.get("status"),
                "content_hash": profile.get("content_hash"),
                "index_generation_id": profile.get("index_generation_id"),
                "source_manifest_hash": profile.get("source_manifest_hash"),
                "core_rules": profile.get("core_rules"),
                "created_at": profile.get("created_at"),
            },
            learning=gate,
            rule_coverage=coverage_rows,
            candidate_gate={
                "passed": bool(data_ok),
                "gate": learning.gate,
                "coverage": coverage_summary,
                "state": learning.learning_state,
                "reasons": learning.reasons,
            },
            trial=trial,
            leakage=leakage,
            confirmation=confirmation,
            provenance=provenance,
            checks=checks,
            status=status,
            diagnostics=diagnostics,
        )
    finally:
        ctx.db.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--development-root", default=DEFAULT_DEV_ROOT)
    parser.add_argument("--manifest", default=DEFAULT_MANIFEST)
    parser.add_argument("--out", default=DEFAULT_REPORT)
    parser.add_argument("--reset", action="store_true", default=True)
    args = parser.parse_args()
    root = os.path.abspath(args.development_root)
    if args.reset and "_devtest" in root.lower() and os.path.isdir(root):
        shutil.rmtree(root, ignore_errors=True)
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    started = time.time()
    run = rebuild_user_corpus(root, args.manifest)
    artifact = {
        "task": "T20",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "run_kind": "local_real" if run.provider.get("adapter") != "mock"
        and run.provider.get("provider_id") != "mock" else "mock",
        "elapsed_ms": int((time.time() - started) * 1000),
        **run.to_dict(),
    }
    with open(os.path.abspath(args.out), "w", encoding="utf-8", newline="\n") as fh:
        json.dump(artifact, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    print(json.dumps({
        "status": run.status,
        "checks": run.checks,
        "learning": run.learning.get("learning_state"),
        "evidenced": run.learning.get("evidenced_rule_count"),
        "provider": run.provider,
        "trial_chars": (run.trial.get("main") or {}).get("chars"),
        "out": os.path.abspath(args.out),
    }, ensure_ascii=False, indent=1))
    return 0 if run.status == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
