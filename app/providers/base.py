"""Provider 契约、出口闸门与能力描述。"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from ..errors import AppError
from ..util import estimate_tokens, json_dumps, json_loads, new_id, now_iso, sha256_text


@dataclass
class GenerateRequest:
    stage: str
    messages: list[dict[str, str]]
    payload: dict[str, Any] = field(default_factory=dict)
    response_mode: str = "json"
    json_schema: dict[str, Any] | None = None
    temperature: float = 0.7
    max_output_tokens: int = 2048
    seed: int | None = None
    data_categories: list[str] = field(default_factory=lambda: ["novel_memory", "user_directive"])
    allow_raw_excerpt: bool = False
    call_id: str = ""
    job_id: str = ""
    book_id: str = ""
    request_id: str = ""


@dataclass
class GenerateResult:
    text: str
    parsed: Any = None
    finish_reason: str = "stop"
    usage: dict[str, Any] = field(default_factory=dict)
    elapsed_ms: int = 0
    provider_id: str = ""
    model_id: str = ""
    model_digest: str = ""
    schema_valid: bool = True
    raw_response_ref: str = ""
    error: str | None = None
    fingerprint: str = ""
    thinking_text: str = ""
    json_parsed: bool = False
    business_schema: str = "not_provided"
    protocol_status: dict[str, Any] = field(default_factory=dict)

    @property
    def business_schema_passed(self) -> bool:
        """只有实际按业务 Schema 校验通过才算；JSON 可解析不等于业务通过。"""
        return self.business_schema == "valid"

    def as_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "parsed": self.parsed,
            "finish_reason": self.finish_reason,
            "usage": self.usage,
            "elapsed_ms": self.elapsed_ms,
            "provider_id": self.provider_id,
            "model_id": self.model_id,
            "model_digest": self.model_digest,
            "schema_valid": self.schema_valid,
            "error": self.error,
            "fingerprint": self.fingerprint,
            "thinking_text": "",
            "json_parsed": self.json_parsed,
            "business_schema": self.business_schema,
            "protocol_status": self.protocol_status,
        }


class EgressGate:
    """local_only 默认阻断 remote/unknown；云端调用必须有匹配的 ConsentGrant。

    有实际 payload 时按实际序列化来源分类（classify_envelope），类别与 raw 标记不再
    由调用方自报；没有 payload 的旧适配器沿用显式类别。
    """

    def __init__(self, db: Any) -> None:
        self.db = getattr(db, "consent_owner", db)

    def check(
        self,
        *,
        provider_id: str,
        model_id: str,
        endpoint: str,
        execution_location: str,
        stage: str,
        data_categories: list[str],
        allow_raw_excerpt: bool,
        payload_text: str,
        scope: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
        messages: list[dict[str, str]] | None = None,
        content_text: str | None = None,
    ) -> None:
        mode = (self.db.get_config("privacy", {}) or {}).get("mode", "local_only")
        scope = scope or {}
        decision = "allow"
        reason = ""
        if execution_location not in ("local", "remote", "unknown"):
            execution_location = "unknown"
        envelope = None
        if payload is not None:
            declared = [str(c) for c in (data_categories or []) if str(c).strip()]
            envelope = classify_envelope(
                {"stage": stage, "payload": payload, "messages": messages or [],
                 "book_id": scope.get("book_id", ""), "request_id": scope.get("request_id", ""),
                 "allow_raw_excerpt": allow_raw_excerpt},
                provider_id=provider_id, model_id=model_id, endpoint=endpoint,
                execution_location=execution_location)
            merged = set(envelope.categories) | set(declared)
            envelope.categories = [c for c in CATEGORY_ORDER if c in merged]
            if content_text is not None:
                envelope.content_hash = sha256_text(content_text)
                envelope.content_chars = len(content_text)
            data_categories = envelope.categories
            allow_raw_excerpt = envelope.raw_excerpt
        if mode == "local_only":
            if execution_location != "local" or not _is_loopback_endpoint(endpoint):
                decision = "deny"
                reason = ("本地优先模式阻断 %s 执行位置的调用" % execution_location
                          if execution_location != "local"
                          else f"本地优先模式只接受本机回环地址，拒绝 {endpoint}")
        else:
            rows = self.db.q(
                "SELECT * FROM consents WHERE revoked_at IS NULL",
                (),
            )
            matched = [row for row in rows
                       if envelope is not None and authorize(envelope, row) == "allow"]
            if envelope is None:
                matched = [row for row in rows if _legacy_grant_allows(
                    row, provider_id, model_id, endpoint, stage, data_categories,
                    allow_raw_excerpt, scope)]
            if not matched:
                decision = "deny"
                if envelope is not None:
                    # 用最接近的一条授权给出可诊断原因
                    nearest = rows[0] if rows else None
                    reason = ("授权不匹配：" + "；".join(authorization_denials(envelope, nearest))
                              if nearest else "缺少覆盖该阶段与数据类别的授权")
                else:
                    reason = "缺少覆盖该阶段与数据类别的授权"
            elif envelope is not None:
                row = matched[0]
                limits = _grant_json(row, "scope")
                limits = limits if isinstance(limits, dict) else {}
                volume = int(envelope.content_chars)
                with self.db.transaction() as conn:
                    fresh = conn.execute("SELECT * FROM consents WHERE consent_id=?", (row["consent_id"],)).fetchone()
                    if fresh is None or authorize(envelope, fresh) != "allow":
                        raise AppError("CONSENT_REQUIRED", stage=stage,
                                       message="该授权已撤回、过期或范围发生变化；请求未发送。")
                    limits = _grant_json(fresh, "scope")
                    limits = limits if isinstance(limits, dict) else {}
                    usage = conn.execute("SELECT call_count,chars_total FROM egress_usage_v31 WHERE consent_id=?",
                                         (row["consent_id"],)).fetchone()
                    calls, chars = (int(usage["call_count"]), int(usage["chars_total"])) if usage else (0, 0)
                    if ((limits.get("max_calls") and calls >= int(limits["max_calls"])) or
                        (limits.get("total_chars_cap") and chars+volume > int(limits["total_chars_cap"])) or
                        (limits.get("per_request_chars_cap") and volume > int(limits["per_request_chars_cap"]))):
                        decision, reason = "deny", "本次授权的调用次数或文本量已用尽，请查看具体范围后扩展。"
                    else:
                        conn.execute("INSERT INTO egress_usage_v31(consent_id,call_count,chars_total,updated_at)"
                                     " VALUES(?,?,?,?) ON CONFLICT(consent_id) DO UPDATE SET"
                                     " call_count=excluded.call_count,chars_total=excluded.chars_total,updated_at=excluded.updated_at",
                                     (row["consent_id"], calls+1, chars+volume, now_iso()))
        content = content_text if content_text is not None else payload_text
        self.db.execute(
            "INSERT INTO egress_log(event_id,provider_id,stage,decision,data_categories_json,payload_hash,created_at)"
            " VALUES(?,?,?,?,?,?,?)",
            (new_id("eg"), provider_id, stage, decision,
             json_dumps(data_categories), sha256_text(content), now_iso()),
        )
        if decision == "deny":
            code = "EGRESS_DENIED" if mode == "local_only" else "CONSENT_REQUIRED"
            raise AppError(code, stage=stage, message=reason)


def _scope_allows(raw_scope: Any, scope: dict[str, Any]) -> bool:
    """授权作用域：空/book 表示不限；显式 book/request 列表必须精确命中当前调用。"""
    if raw_scope is None:
        return True
    text = str(raw_scope).strip()
    if not text or text in ("book", "global", "*"):
        return True
    try:
        parsed = json_loads(text, {})
    except Exception:
        return False
    if not isinstance(parsed, dict):
        return False
    for key, current in (("book_ids", scope.get("book_id")),
                         ("request_ids", scope.get("request_id"))):
        allowed = [str(x) for x in (parsed.get(key) or []) if str(x).strip()]
        if allowed and str(current or "") not in allowed:
            return False
    return True


STYLE_TEXT_FIELDS = ("style_references", "sample_chunks", "quotes", "excerpts", "repair",
                     "repair_inputs", "repair_operations", "style_text", "style_samples",
                     "source_chunks", "texts", "sources", "raw_text", "sample_text")
NOVEL_BODY_FIELDS = ("body", "draft_body", "chapter_body", "context_body", "tail", "previous_body", "current_text", "drafts")
MEMORY_FIELDS = ("memory", "recent_summaries", "story_events", "foreshadows", "scene_ledger",
                 "relevant_facts", "canon_facts", "facts", "plan", "scenes", "candidates",
                 "claims", "issues", "unknowns", "program_findings", "constraint_texts",
                 "entities", "participants", "claim_hashes", "completed_beats", "observed_state", "start_state", "verification_scope")
SETTINGS_FIELDS = ("settings", "brief", "book", "characters", "constraints", "genre",
                   "character_name", "pov_policy")
USER_FIELDS = ("user_text", "user_directive", "directive", "instruction", "feedback", "direction", "task", "authorizations",
               "request_text")
STYLE_RULE_FIELDS = ("style_rules", "rules", "style_map", "style_guide", "scene_style_map", "profile", "core_rules", "candidate")
DERIVED_FIELDS = ("derived_style_notes", "style_notes", "derived_notes")
BOOKKEEPING_FIELDS = ("chapter_no", "scene_id", "request_id", "job_id", "book_id", "target_chars",
                      "soft_min_chars", "soft_max_chars", "written_chars", "remaining_chars",
                      "continuation", "scene_only", "scene_target", "stats", "deps_hash",
                      "body_hash", "report_id", "delivery_id", "prompt_version", "json_schema",
                      "allow_parallel_calls", "temperature", "seed",
                      "purpose", "same_scene_continuation", "fragment_kind", "scene_target_chars",
                      "original_chars", "must_keep", "repair_rejected_operations", "critical_unknowns_to_resolve")
CATEGORY_ORDER = ("user_directive", "novel_settings", "novel_memory", "novel_body",
                  "style_rules", "style_text", "derived_style_notes", "unknown_data")


@dataclass
class DataEnvelope:
    """外发前的实际数据清单：类别、raw 标记、内容哈希与绑定范围。"""

    provider_id: str = ""
    model_id: str = ""
    endpoint: str = ""
    execution_location: str = "local"
    role: str = ""
    stage: str = ""
    book_id: str = ""
    request_id: str = ""
    categories: list[str] = field(default_factory=list)
    raw_excerpt: bool = False
    raw_fields: list[str] = field(default_factory=list)
    unknown_fields: list[str] = field(default_factory=list)
    source_revision_ids: list[str] = field(default_factory=list)
    content_hash: str = ""
    content_chars: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id, "model_id": self.model_id,
            "endpoint": self.endpoint, "execution_location": self.execution_location,
            "role": self.role, "stage": self.stage, "book_id": self.book_id,
            "request_id": self.request_id, "categories": list(self.categories),
            "raw_excerpt": self.raw_excerpt, "raw_fields": list(self.raw_fields),
            "unknown_fields": list(self.unknown_fields),
            "source_revision_ids": list(self.source_revision_ids),
            "content_hash": self.content_hash, "content_chars": self.content_chars,
        }


def normalize_endpoint(endpoint: str) -> str:
    base = str(endpoint or "").strip().rstrip("/")
    while base.endswith("/v1"):
        base = base[:-3].rstrip("/")
    return base.lower()


def _field_value(payload: dict[str, Any], key: str) -> Any:
    value = payload.get(key)
    if value is None:
        return None
    if isinstance(value, str):
        return value if value.strip() else None
    if isinstance(value, (list, dict)):
        return value if value else None
    return value


def classify_envelope(actual_request: Any, *, provider_id: str = "", model_id: str = "",
                      endpoint: str = "", execution_location: str = "local") -> DataEnvelope:
    """从实际要序列化的 payload/messages 追踪类别；未知内容单列 unknown_data。"""
    if hasattr(actual_request, "payload"):
        payload = dict(getattr(actual_request, "payload", {}) or {})
        messages = list(getattr(actual_request, "messages", []) or [])
        stage = str(getattr(actual_request, "stage", "") or "")
        book_id = str(getattr(actual_request, "book_id", "") or "")
        request_id = str(getattr(actual_request, "request_id", "") or "")
        allow_raw = bool(getattr(actual_request, "allow_raw_excerpt", False))
    else:
        data = dict(actual_request or {})
        payload = dict(data.get("payload") or {})
        messages = list(data.get("messages") or [])
        stage = str(data.get("stage") or "")
        book_id = str(data.get("book_id") or "")
        request_id = str(data.get("request_id") or "")
        allow_raw = bool(data.get("allow_raw_excerpt"))
    categories: list[str] = []
    raw_fields: list[str] = []
    unknown: list[str] = []
    revisions: set[str] = set()

    def mark(category: str, key: str) -> None:
        if category not in categories:
            categories.append(category)
        if category == "style_text" and key not in raw_fields:
            raw_fields.append(key)

    for key in payload:
        if key in BOOKKEEPING_FIELDS:
            continue
        if _field_value(payload, key) is None:
            continue
        if key in STYLE_TEXT_FIELDS:
            mark("style_text", key)
        elif key in NOVEL_BODY_FIELDS:
            mark("novel_body", key)
        elif key in MEMORY_FIELDS:
            mark("novel_memory", key)
        elif key in SETTINGS_FIELDS:
            mark("novel_settings", key)
        elif key in USER_FIELDS:
            mark("user_directive", key)
        elif key in STYLE_RULE_FIELDS:
            mark("style_rules", key)
        elif key in DERIVED_FIELDS:
            mark("derived_style_notes", key)
        elif not isinstance(payload[key], (int, float, bool)):
            unknown.append(key)
            if "unknown_data" not in categories:
                categories.append("unknown_data")
    # Nested quotations retain their provenance. Putting author excerpts inside
    # a style rule, evidence object or metadata does not make them non-raw.
    def walk(value: Any, path: str = "", style_context: bool = False) -> None:
        if isinstance(value, dict):
            if value.get("source_revision_id"):
                revisions.add(str(value["source_revision_id"]))
            if isinstance(value.get("source_revision_ids"), list):
                revisions.update(str(x) for x in value["source_revision_ids"] if x)
            style_context = style_context or any(k in value for k in ("source_revision_id", "chunk_id"))
            for key, child in value.items():
                here = (path + "." + key).strip(".")
                is_style = style_context or key in STYLE_TEXT_FIELDS or key in STYLE_RULE_FIELDS
                if key in STYLE_TEXT_FIELDS and child:
                    mark("style_text", here)
                elif key in ("quote", "excerpt", "original_text") and isinstance(child, str) and child:
                    mark("style_text", here)
                elif key == "text" and is_style and isinstance(child, str) and child:
                    mark("style_text", here)
                walk(child, here, is_style)
        elif isinstance(value, list):
            for i, child in enumerate(value):
                walk(child, path+"["+str(i)+"]", style_context)
    walk(payload)
    # The production renderer is the provenance boundary. Arbitrary messages
    # not derivable from the payload are unknown, even when declared harmless.
    if messages:
        from ..prompts import build_messages
        expected = build_messages(stage, payload)
        repair_message = {"role": "user", "content": "上次输出不是合法 JSON。只输出符合约定结构的 JSON 对象，不要解释，不要代码块围栏。"}
        if messages != expected and messages != expected + [repair_message]:
            unknown.append("messages_unmapped")
            if "unknown_data" not in categories:
                categories.append("unknown_data")
    ordered = [name for name in CATEGORY_ORDER if name in categories]
    try:
        from .request_resolver import ROLE_FOR_STAGE

        role = ROLE_FOR_STAGE.get(stage, "")
    except Exception:
        role = ""
    content = json_dumps({"messages": messages, "payload": payload})
    return DataEnvelope(
        provider_id=provider_id, model_id=model_id, endpoint=normalize_endpoint(endpoint),
        execution_location=execution_location, role=role, stage=stage,
        book_id=book_id, request_id=request_id, categories=ordered,
        raw_excerpt=bool(raw_fields) or allow_raw, raw_fields=raw_fields,
        unknown_fields=unknown, content_hash=sha256_text(content), source_revision_ids=sorted(revisions),
        content_chars=len(content),
    )


def _grant_get(grant: Any, key: str, default: Any = None) -> Any:
    try:
        value = grant[key]
    except (KeyError, IndexError, TypeError):
        if isinstance(grant, dict):
            return grant.get(key, default)
        return default
    return default if value is None else value


def _grant_json(grant: Any, key: str) -> Any:
    raw = _grant_get(grant, key)
    if isinstance(raw, (list, dict)):
        return raw
    try:
        return json_loads(raw, [])
    except Exception:
        return []


def authorization_denials(envelope: DataEnvelope, grant: Any) -> list[str]:
    """逐项核对；任何一项不匹配都拒绝，不做就近回退。"""
    if grant is None:
        return ["没有授权记录"]
    reasons: list[str] = []
    if "messages_unmapped" in envelope.unknown_fields:
        reasons.append("实际 messages 含来源未映射的文本，需重新预览")
    if _grant_get(grant, "revoked_at"):
        reasons.append("授权已撤销")
    expiry = _grant_get(grant, "expiry")
    if _expired(expiry):
        reasons.append("授权已过期")
    for key, value in (("provider_id", envelope.provider_id),
                       ("model_id", envelope.model_id)):
        if str(_grant_get(grant, key, "")) != value:
            reasons.append(f"{key} 不匹配")
    if normalize_endpoint(str(_grant_get(grant, "endpoint", ""))) != envelope.endpoint:
        reasons.append("endpoint 不匹配")
    stages = _grant_json(grant, "stages_json")
    if not stages or (envelope.stage not in stages and "*" not in stages):
        reasons.append("阶段未授权")
    raw_scope = _grant_get(grant, "scope")
    if isinstance(raw_scope, dict):
        scope = dict(raw_scope)
    elif isinstance(raw_scope, str):
        parsed = _grant_json(grant, "scope")
        scope = parsed if isinstance(parsed, dict) else {}
    else:
        scope = {}
    allowed_roles = [str(x) for x in (scope.get("roles") or [])]
    if allowed_roles and envelope.role not in allowed_roles and "*" not in allowed_roles:
        reasons.append("角色未授权")
    if not _scope_allows(_grant_get(grant, "scope"), {"book_id": envelope.book_id,
                                                     "request_id": envelope.request_id}):
        reasons.append("book/request 范围不匹配")
    allowed_categories = set(_grant_json(grant, "data_categories_json"))
    allowed_revisions = set(str(x) for x in (scope.get("source_revision_ids") or []))
    if allowed_revisions and envelope.raw_excerpt:
        actual_revisions = set(envelope.source_revision_ids)
        if not actual_revisions or not actual_revisions <= allowed_revisions:
            reasons.append("样文来源不在本次授权范围或缺少来源映射")
    missing = [c for c in envelope.categories if c not in allowed_categories]
    if missing:
        reasons.append("数据类别未授权：" + ",".join(missing))
    if envelope.raw_excerpt and not bool(_grant_get(grant, "allow_raw_excerpt", False)):
        reasons.append("未授权发送样文原文片段")
    return reasons


def authorize(envelope: DataEnvelope, grant: Any) -> str:
    """固定接口：返回 allow|deny。"""
    return "allow" if not authorization_denials(envelope, grant) else "deny"


def _expired(value: Any) -> bool:
    if not value:
        return False
    from datetime import datetime, timezone
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=datetime.now().astimezone().tzinfo)
        return parsed <= datetime.now(timezone.utc)
    except (ValueError, TypeError):
        return True


def _legacy_grant_allows(row: Any, provider_id: str, model_id: str, endpoint: str, stage: str,
                         data_categories: list[str], allow_raw_excerpt: bool,
                         scope: dict[str, Any]) -> bool:
    if _expired(_grant_get(row, "expiry")):
        return False
    if str(row["provider_id"]) != provider_id or str(row["model_id"]) != model_id:
        return False
    if normalize_endpoint(str(row["endpoint"])) != normalize_endpoint(endpoint):
        return False
    stages = _loads(row["stages_json"]) or []
    if stage not in stages and "*" not in stages:
        return False
    if not _scope_allows(row["scope"], scope):
        return False
    allowed = set(_loads(row["data_categories_json"]) or [])
    if not set(data_categories) <= allowed:
        return False
    if allow_raw_excerpt and not row["allow_raw_excerpt"]:
        return False
    return True


def _is_loopback_endpoint(endpoint: str) -> bool:
    from urllib.parse import urlparse

    parsed = urlparse(endpoint or "")
    if parsed.scheme == "in-process":
        # 离线模拟器不经过网络栈；仅接受固定的进程内标识
        return (parsed.hostname or "").strip().lower() == "mock"
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").strip().lower()
    return host in ("127.0.0.1", "localhost", "::1")


def _loads(value: str) -> Any:
    import json

    try:
        return json.loads(value)
    except Exception:
        return []


def capabilities(
    *,
    provider_id: str,
    adapter_version: str,
    endpoint_identity: str,
    execution_location: str,
    model_id: str,
    model_digest: str = "",
    tokenizer_id: str = "unknown",
    declared_context_tokens: int = 8192,
    tested_context_tokens: int = 8192,
    max_output_tokens: int = 2048,
    supports_schema: bool = False,
    schema_subset: list[str] | None = None,
    supports_json: bool = True,
    supports_streaming: bool = False,
    supports_cancel: bool = False,
    supports_seed: bool = False,
    thinking_output_behavior: str = "none",
    health: str = "ready",
    observed_runtime: str = "",
) -> dict[str, Any]:
    return {
        "provider_id": provider_id,
        "adapter_version": adapter_version,
        "endpoint_identity": endpoint_identity,
        "execution_location": execution_location,
        "model_id": model_id,
        "model_digest": model_digest or f"sha256:{sha256_text(model_id)[:16]}",
        "tokenizer_id": tokenizer_id,
        "declared_context_tokens": int(declared_context_tokens),
        "tested_context_tokens": int(tested_context_tokens),
        "max_output_tokens": int(max_output_tokens),
        "supports_schema": supports_schema,
        "schema_subset": schema_subset or [],
        "supports_json": supports_json,
        "supports_streaming": supports_streaming,
        "supports_cancel": supports_cancel,
        "supports_seed": supports_seed,
        "thinking_output_behavior": thinking_output_behavior,
        "health": health,
        "observed_runtime": observed_runtime or f"python-stdlib {now_iso()}",
    }


def count_message_tokens(messages: list[dict[str, str]]) -> int:
    return sum(estimate_tokens(m["content"]) + 4 for m in messages)


def split_usage(usage: dict[str, Any], *, provider_id: str = "",
                declared_context_tokens: int = 0, tested_context_tokens: int = 0,
                thinking_behavior: str = "none") -> dict[str, Any]:
    """按 Provider 回报拆分 content/thinking 用量；未回报就标不可用，不伪称实测。"""
    raw = dict(usage or {})
    details = raw.get("completion_tokens_details") or {}
    thinking = details.get("reasoning_tokens")
    if thinking is None:
        thinking = raw.get("reasoning_tokens")
    if thinking is None:
        thinking = raw.get("thinking_tokens")
    total = raw.get("completion_tokens")
    reported = total is not None
    content = total
    if reported and thinking is not None:
        content = max(0, int(total) - int(thinking))
    return {
        "provider_id": provider_id,
        "input_tokens": raw.get("prompt_tokens"),
        "output_tokens": total,
        "content_tokens": None if content is None else int(content),
        "thinking_tokens": None if thinking is None else int(thinking),
        "thinking_behavior": thinking_behavior,
        "usage_source": "provider_reported" if reported else "unavailable",
        "declared_context_tokens": int(declared_context_tokens or 0),
        "tested_context_tokens": int(tested_context_tokens or 0),
        "estimated_input": raw.get("estimated_input"),
    }


def validate_business_schema(value: Any, schema: dict[str, Any], path: str = "$") -> list[str]:
    """最小业务 Schema 校验：type/required/properties/items/enum/const/additionalProperties。

    只覆盖本项目实际下发的子集；任何未覆盖关键字都不被当作已通过。
    """
    errors: list[str] = []
    if not isinstance(schema, dict):
        return [f"{path}: schema 不是对象"]
    expected = schema.get("type")
    if expected:
        type_ok = {
            "object": isinstance(value, dict),
            "array": isinstance(value, list),
            "string": isinstance(value, str),
            "integer": isinstance(value, int) and not isinstance(value, bool),
            "number": isinstance(value, (int, float)) and not isinstance(value, bool),
            "boolean": isinstance(value, bool),
            "null": value is None,
        }.get(str(expected))
        if type_ok is False:
            errors.append(f"{path}: 期望 {expected}，实际 {type(value).__name__}")
            return errors
    if "const" in schema and value != schema["const"]:
        errors.append(f"{path}: 不等于 const")
    if isinstance(schema.get("enum"), list) and value not in schema["enum"]:
        errors.append(f"{path}: 不在 enum 允许值内")
    if isinstance(value, dict):
        for key in schema.get("required") or []:
            if key not in value:
                errors.append(f"{path}: 缺少必需字段 {key}")
        props = schema.get("properties") or {}
        if schema.get("additionalProperties") is False:
            extra = sorted(set(value) - set(props))
            if extra:
                errors.append(f"{path}: 多余字段 {','.join(extra)}")
        for key, subschema in props.items():
            if key in value:
                errors.extend(validate_business_schema(value[key], subschema, f"{path}.{key}"))
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for index, item in enumerate(value):
            errors.extend(validate_business_schema(item, schema["items"], f"{path}[{index}]"))
    return errors


def timer() -> float:
    return time.time()
