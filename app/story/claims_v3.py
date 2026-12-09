"""ClaimV3：完整主张的唯一表示、校验、规范化序列化与程序计算 hash。

约束（见 02-contracts）：
- 生产者→适配→verify→build_messages→Provider 全程字段值不变；
- 合法 false/0/空集合按属性语义保留，不用 if value 过滤；
- 缺字段报 CLAIM_SCHEMA_INVALID，不静默 None；
- hash 只由程序计算，覆盖身份、typed_value、holder、时间与角色。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

CONTRACT_VERSION = "3.0"
CLAIM_SCHEMA_INVALID = "CLAIM_SCHEMA_INVALID"

EPISTEMIC_VALUES = ("objective", "belief", "hearsay", "dream", "plan", "negation", "counterfactual", "hypothetical", "lie", "unknown")
TIME_SCOPES = ("chapter_end", "scene_event", "explicit", "unspecified")
VALUE_KINDS = ("null", "boolean", "integer", "number", "string", "list", "object")
ENTITY_TYPES = ("character_state", "canon_fact", "story_event", "foreshadow", "recent_summary",
                "pending_user_beat")
OPERATIONS = ("add", "update", "resolve", "supersede")


class ClaimSchemaInvalid(ValueError):
    """缺字段或类型不合法；调用方不得当作 unknown 放行，必须显式处理。"""

    code = CLAIM_SCHEMA_INVALID

    def __init__(self, path: str, message: str) -> None:
        self.path = path
        self.message = message
        super().__init__(f"{CLAIM_SCHEMA_INVALID}: {path}: {message}")


@dataclass(frozen=True)
class TypedValue:
    kind: str
    value: Any


@dataclass(frozen=True)
class EffectiveTime:
    scope: str
    chapter_no: int
    scene_id: str | None
    event_id: str | None
    label: str


@dataclass(frozen=True)
class Subject:
    id: str
    name: str
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class Relation:
    predicate: str
    agent_id: str | None
    patient_id: str | None
    object_ids: tuple[str, ...] = ()
    property_path: tuple[str, ...] = ()


@dataclass(frozen=True)
class SourceOperation:
    entity_type: str
    op: str
    target_id: str
    before_version: int | None


@dataclass(frozen=True)
class ClaimV3:
    contract_version: str
    claim_id: str
    operation_id: str
    book_id: str
    subject: Subject
    relation: Relation
    typed_value: TypedValue
    epistemic: str
    holder_id: str | None
    effective_time: EffectiveTime
    critical: bool
    source_operation: SourceOperation

    def to_dict(self) -> dict[str, Any]:
        return serialize_claim(self)


REQUIRED_CLAIM_KEYS = ("contract_version", "claim_id", "operation_id", "book_id", "subject",
                       "relation", "typed_value", "epistemic", "holder_id", "effective_time",
                       "critical", "source_operation")


def _require_mapping(data: Any, path: str, keys: tuple[str, ...]) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ClaimSchemaInvalid(path, "必须是对象")
    missing = [key for key in keys if key not in data]
    if missing:
        raise ClaimSchemaInvalid(path, "缺少字段：" + ",".join(missing))
    unknown = [key for key in data if key not in keys and not key.startswith("_")]
    if unknown:
        raise ClaimSchemaInvalid(path, "未定义字段：" + ",".join(sorted(unknown)))
    return data


def _require_text(value: Any, path: str, *, nullable: bool = False) -> str | None:
    if value is None:
        if nullable:
            return None
        raise ClaimSchemaInvalid(path, "不得为空")
    if not isinstance(value, str) or not value.strip():
        raise ClaimSchemaInvalid(path, "必须是非空字符串")
    return value


def _require_text_list(value: Any, path: str) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        raise ClaimSchemaInvalid(path, "必须是数组")
    items: list[str] = []
    for index, item in enumerate(value):
        text = _require_text(item, f"{path}[{index}]")
        items.append(text)
    return tuple(items)


def _require_int(value: Any, path: str, *, nullable: bool = False, minimum: int | None = None) -> int | None:
    if value is None:
        if nullable:
            return None
        raise ClaimSchemaInvalid(path, "不得为空")
    if isinstance(value, bool) or not isinstance(value, int):
        raise ClaimSchemaInvalid(path, "必须是整数")
    if minimum is not None and value < minimum:
        raise ClaimSchemaInvalid(path, f"必须≥{minimum}")
    return value


def _check_typed_value(kind: Any, value: Any, path: str) -> None:
    if kind not in VALUE_KINDS:
        raise ClaimSchemaInvalid(f"{path}.kind", f"非法类型：{kind!r}")
    checks = {
        "null": lambda item: item is None,
        "boolean": lambda item: isinstance(item, bool),
        "integer": lambda item: isinstance(item, int) and not isinstance(item, bool),
        "number": lambda item: isinstance(item, (int, float)) and not isinstance(item, bool),
        "string": lambda item: isinstance(item, str),
        "list": lambda item: isinstance(item, list),
        "object": lambda item: isinstance(item, dict),
    }
    if not checks[kind](value):
        raise ClaimSchemaInvalid(f"{path}.value", f"与 kind={kind} 不匹配：{type(value).__name__}")


def _parse_subject(data: Any) -> Subject:
    mapping = _require_mapping(data, "subject", ("id", "name", "aliases"))
    return Subject(id=_require_text(mapping["id"], "subject.id"),
                   name=_require_text(mapping["name"], "subject.name"),
                   aliases=_require_text_list(mapping["aliases"], "subject.aliases"))


def _parse_relation(data: Any) -> Relation:
    mapping = _require_mapping(data, "relation", ("predicate", "agent_id", "patient_id",
                                                  "object_ids", "property_path"))
    return Relation(predicate=_require_text(mapping["predicate"], "relation.predicate"),
                    agent_id=_require_text(mapping["agent_id"], "relation.agent_id", nullable=True),
                    patient_id=_require_text(mapping["patient_id"], "relation.patient_id", nullable=True),
                    object_ids=_require_text_list(mapping["object_ids"], "relation.object_ids"),
                    property_path=_require_text_list(mapping["property_path"], "relation.property_path"))


def _parse_time(data: Any) -> EffectiveTime:
    mapping = _require_mapping(data, "effective_time", ("scope", "chapter_no", "scene_id",
                                                        "event_id", "label"))
    scope = mapping["scope"]
    if scope not in TIME_SCOPES:
        raise ClaimSchemaInvalid("effective_time.scope", f"非法范围：{scope!r}")
    return EffectiveTime(scope=scope,
                         chapter_no=_require_int(mapping["chapter_no"], "effective_time.chapter_no",
                                                 minimum=1),
                         scene_id=_require_text(mapping["scene_id"], "effective_time.scene_id",
                                                nullable=True),
                         event_id=_require_text(mapping["event_id"], "effective_time.event_id",
                                                nullable=True),
                         label=_require_text(mapping["label"], "effective_time.label"))


def _parse_source_operation(data: Any) -> SourceOperation:
    mapping = _require_mapping(data, "source_operation",
                               ("entity_type", "op", "target_id", "before_version"))
    if mapping["entity_type"] not in ENTITY_TYPES:
        raise ClaimSchemaInvalid("source_operation.entity_type", f"非法实体类型：{mapping['entity_type']!r}")
    if mapping["op"] not in OPERATIONS:
        raise ClaimSchemaInvalid("source_operation.op", f"非法操作：{mapping['op']!r}")
    return SourceOperation(entity_type=mapping["entity_type"], op=mapping["op"],
                           target_id=_require_text(mapping["target_id"], "source_operation.target_id"),
                           before_version=_require_int(mapping["before_version"],
                                                       "source_operation.before_version",
                                                       nullable=True, minimum=0))


def validate_claim(data: Any) -> ClaimV3:
    """把完整主张解析为不可变 ClaimV3；任何缺失/非法字段抛 CLAIM_SCHEMA_INVALID。"""
    if isinstance(data, ClaimV3):
        return data
    mapping = _require_mapping(data, "claim", REQUIRED_CLAIM_KEYS)
    if mapping["contract_version"] != CONTRACT_VERSION:
        raise ClaimSchemaInvalid("claim.contract_version", f"期望 {CONTRACT_VERSION}")
    epistemic = mapping["epistemic"]
    if epistemic not in EPISTEMIC_VALUES:
        raise ClaimSchemaInvalid("claim.epistemic", f"非法认知层级：{epistemic!r}")
    typed = _require_mapping(mapping["typed_value"], "typed_value", ("kind", "value"))
    _check_typed_value(typed["kind"], typed["value"], "typed_value")
    critical = mapping["critical"]
    if not isinstance(critical, bool):
        raise ClaimSchemaInvalid("claim.critical", "必须是布尔值")
    return ClaimV3(
        contract_version=mapping["contract_version"],
        claim_id=_require_text(mapping["claim_id"], "claim.claim_id"),
        operation_id=_require_text(mapping["operation_id"], "claim.operation_id"),
        book_id=_require_text(mapping["book_id"], "claim.book_id"),
        subject=_parse_subject(mapping["subject"]),
        relation=_parse_relation(mapping["relation"]),
        typed_value=TypedValue(kind=typed["kind"], value=typed["value"]),
        epistemic=epistemic,
        holder_id=_require_text(mapping["holder_id"], "claim.holder_id", nullable=True),
        effective_time=_parse_time(mapping["effective_time"]),
        critical=critical,
        source_operation=_parse_source_operation(mapping["source_operation"]),
    )


def serialize_claim(claim: ClaimV3) -> dict[str, Any]:
    """只序列化已验证对象，按 schema 完整字段输出；不维护第二套白名单。"""
    if not isinstance(claim, ClaimV3):
        claim = validate_claim(claim)
    return {
        "contract_version": claim.contract_version,
        "claim_id": claim.claim_id,
        "operation_id": claim.operation_id,
        "book_id": claim.book_id,
        "subject": {"id": claim.subject.id, "name": claim.subject.name,
                    "aliases": list(claim.subject.aliases)},
        "relation": {"predicate": claim.relation.predicate,
                     "agent_id": claim.relation.agent_id,
                     "patient_id": claim.relation.patient_id,
                     "object_ids": list(claim.relation.object_ids),
                     "property_path": list(claim.relation.property_path)},
        "typed_value": {"kind": claim.typed_value.kind, "value": claim.typed_value.value},
        "epistemic": claim.epistemic,
        "holder_id": claim.holder_id,
        "effective_time": {"scope": claim.effective_time.scope,
                           "chapter_no": claim.effective_time.chapter_no,
                           "scene_id": claim.effective_time.scene_id,
                           "event_id": claim.effective_time.event_id,
                           "label": claim.effective_time.label},
        "critical": claim.critical,
        "source_operation": {"entity_type": claim.source_operation.entity_type,
                             "op": claim.source_operation.op,
                             "target_id": claim.source_operation.target_id,
                             "before_version": claim.source_operation.before_version},
    }


def canonical_json(value: Any) -> str:
    """固定 UTF-8、ensure_ascii=false、sort_keys=true、紧凑分隔符。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def claim_hash(claim: ClaimV3) -> str:
    """程序计算 sha256；输入含时间/角色/类型，任一差异即不同 hash。"""
    payload = serialize_claim(claim)
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


# 旧字段只在单一 adapter 接缝处理；新代码直接使用 ClaimV3。
LEGACY_FIELD_MAP = {
    "subject_name": ("subject", "name"),
    "knowledge_holder": ("holder_id",),
    "effective_at": ("effective_time",),
}


def adapt_legacy_claim(data: dict[str, Any]) -> dict[str, Any]:
    """把旧字段差异收敛成 ClaimV3 形状；不补语义、不猜名字。"""
    if not isinstance(data, dict):
        raise ClaimSchemaInvalid("claim", "必须是对象")
    adapted = {key: value for key, value in data.items() if key not in LEGACY_FIELD_MAP}
    subject = adapted.get("subject")
    if "subject_name" in data and isinstance(subject, dict):
        subject = dict(subject)
        subject.setdefault("name", data["subject_name"])
        adapted["subject"] = subject
    if "knowledge_holder" in data and adapted.get("holder_id") is None:
        adapted["holder_id"] = data["knowledge_holder"]
    if "effective_at" in data and adapted.get("effective_time") is None:
        adapted["effective_time"] = data["effective_at"]
    return adapted
