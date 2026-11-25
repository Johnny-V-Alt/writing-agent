from __future__ import annotations

from dataclasses import dataclass
from typing import Any

VALID_POV = ("first", "third_limited", "third_omniscient", "mixed", "unknown")
POV_TEXT_HINTS = {
    "first": ("第一人称", "以我叙述", "用我来叙述", "我用第一人称", "我叙述", "由我来讲"),
    "third_limited": ("第三人称限知", "第三限知", "限知视角"),
    "third_omniscient": ("第三人称全知", "全知", "上帝视角"),
}
LONG_TERM_HINTS = ("以后都", "长期", "一直", "今后都", "永远", "每次都", "接下来都", "全书都")


@dataclass
class EffectivePOV:
    """本章实际生效的视角；来源与作用域必须可追溯。"""
    pov: str
    source: str
    scope: str
    chapter_no: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"pov": self.pov, "source": self.source, "scope": self.scope,
                "chapter_no": self.chapter_no}


@dataclass
class VersionedPreference:
    """反馈作用域的判定结果；chapter 只作用于本章，book 才进入后续请求。"""
    dimension: str
    scope: str
    status: str
    effective_chapter: int | None
    evidence_chapters: list[int]
    deduplicated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {"dimension": self.dimension, "scope": self.scope, "status": self.status,
                "effective_chapter": self.effective_chapter,
                "evidence_chapters": list(self.evidence_chapters),
                "deduplicated": self.deduplicated}


def detect_pov(text: str) -> str:
    """只从用户明确表述判断视角；未说明返回 unknown，交给上层默认。"""
    raw = str(text or "")
    for pov, hints in POV_TEXT_HINTS.items():
        if any(hint in raw for hint in hints):
            return pov
    return "unknown"


def _normalize_user(user_chapter: Any) -> tuple[str, str, int | None]:
    if isinstance(user_chapter, str):
        pov = user_chapter if user_chapter in VALID_POV else "unknown"
        return pov, "chapter", None
    if not isinstance(user_chapter, dict):
        return "unknown", "chapter", None
    pov = str(user_chapter.get("pov") or "unknown")
    if pov not in VALID_POV:
        pov = detect_pov(str(user_chapter.get("text") or ""))
    scope = str(user_chapter.get("scope") or "chapter")
    if scope not in ("chapter", "book"):
        scope = "chapter"
    chapter_no = user_chapter.get("chapter_no")
    try:
        chapter_no = int(chapter_no) if chapter_no is not None else None
    except (TypeError, ValueError):
        chapter_no = None
    return pov, scope, chapter_no


def resolve_pov(user_chapter: Any, book_policy: Any, style_default: Any) -> EffectivePOV:
    """固定接口：本章用户明确 > 已确认书籍 > 风格默认 > third_limited。

    模型计划与样文推断都不进入这个优先级；调用方不得把 plan/scene 自报视角传进来。
    """
    pov, scope, chapter_no = _normalize_user(user_chapter)
    if pov != "unknown":
        return EffectivePOV(pov=pov, source="user_chapter", scope=scope, chapter_no=chapter_no)
    book = str(book_policy or "unknown")
    if book in VALID_POV and book != "unknown":
        return EffectivePOV(pov=book, source="book", scope="book", chapter_no=chapter_no)
    style = str(style_default or "unknown")
    if style in VALID_POV and style != "unknown":
        return EffectivePOV(pov=style, source="style_default", scope="book", chapter_no=chapter_no)
    return EffectivePOV(pov="third_limited", source="fallback", scope="book", chapter_no=chapter_no)


def resolve_feedback_scope(event: dict[str, Any]) -> VersionedPreference:
    """固定接口：纯函数判定一条反馈的作用域与版本生效章。

    event 由调用方补齐已采集的上下文：dimension/text/scope/chapter_no/duplicate/
    evidence_chapters(同义同向去重后的独立章号)/character_scoped/core_dimensions。
    同章重复不累计；反向或不同措辞不计入同向证据。
    """
    dimension = str(event.get("dimension") or "general")
    chapter_no = event.get("chapter_no")
    try:
        chapter_no = int(chapter_no) if chapter_no is not None else None
    except (TypeError, ValueError):
        chapter_no = None
    evidence = sorted({int(x) for x in (event.get("evidence_chapters") or []) if x is not None})
    core = set(event.get("core_dimensions") or {"pov", "genre", "tone"})
    if bool(event.get("duplicate")):
        return VersionedPreference(dimension, "chapter", "recorded", chapter_no, evidence, True)
    if bool(event.get("character_scoped")):
        return VersionedPreference(dimension, "character", "recorded", chapter_no, evidence)
    if bool(event.get("long_term")):
        if dimension in core:
            return VersionedPreference(dimension, "book", "pending_confirmation", None, evidence)
        return VersionedPreference(dimension, "book", "applied_long_term", None, evidence)
    if len(evidence) >= 3:
        if dimension in core:
            return VersionedPreference(dimension, "book", "pending_confirmation", None, evidence)
        next_chapter = (chapter_no + 1) if chapter_no is not None else None
        return VersionedPreference(dimension, "book", "applied_stable", next_chapter, evidence)
    return VersionedPreference(dimension, "chapter", "recorded", chapter_no, evidence)
