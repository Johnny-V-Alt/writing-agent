"""源块结构标签：原件/解析文本/clean 之外的单层结构视图。

只做结构与表面文字类型判断（标题/落款/未完/编辑备注），保留一切不确定段落；
POV 与叙述层级必须由 corpus_analyze 给出，本模块的 pov 始终为 unknown。
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any

HEADING_RE = re.compile(r"^\s*(第[一二三四五六七八九十百千0-9]+[章节回卷]|Chapter\s+\d+)\s*", re.I)
BOLD_RE = re.compile(r"^\s*\*\*[^*]{1,40}\*\*\s*$|^\s*__[^_]{1,40}__\s*$")
DATE_RE = re.compile(r"^\s*(?:19|20)\d{2}\s*[.\-年/]\s*\d{1,2}\s*[.\-月/]\s*\d{1,2}(?:\s*日)?"
                     r"(?:\s+\d{1,2}[:：]\d{2}(?::\d{2})?)?\s*$")
PLACE_RE = re.compile(r"^\s*(?:于|写于|作于|地点[:：]|发于)\s*[^\n]{1,24}$")
BYLINE_RE = re.compile(r"^\s*(?:作者|文|撰稿|by)[:：]?\s*[^\n]{0,20}$|^\s*[——\-]{1,2}\s*[^\n]{1,12}$", re.I)
NOTE_RE = re.compile(r"^\s*(?:（|\(|【|\[)[^）\)】\]]{0,20}(?:未完|待续|草稿|修改|编辑|备注|删|勿|存稿)"
                     r"[^）\)】\]]{0,10}(?:）|\)|】|\])\s*$|^\s*(?:本章未完|未完待续|未完)\s*$")
BOILERPLATE_RE = re.compile(r"^\s*(?:本章由.{0,20}整理|请点击下一页|手机阅读|扫码阅读|加入书架|投推荐票)"
                             r".{0,30}$")
DIALOGUE_RE = re.compile(r"[“\"「『][^”\"」』]{1,200}[”\"」』]")
COMMENTARY_MARKERS = ("因为", "所以", "其实", "所谓", "意味着", "这说明", "换句话说", "也就是说",
                      "看来", "想必", "大概", "无非", "毕竟", "说到底", "与其说", "不如说",
                      "可见", "因此", "倘若", "既然")
REFLECTIVE_MARKERS = ("那时", "那年", "后来", "多年以后", "回想", "想起", "记得", "当年",
                      "小时候", "曾经", "那天", "回忆")
PRONOUNS = ("我", "我们", "你", "你们", "他", "他们", "她", "她们")
SENTENCE_MARKS = "。！？；!?;"
CLAUSE_MARKS = "，,。；;！？!?—…“”\"「」『』"


@dataclass
class SourceBlockV3:
    """单个源块：结构标签 + 文字类型 + 可回指证据；POV 留给语义分析。"""

    block_id: str
    text: str
    kind: str
    text_type: str
    pov: str
    narrator_layer: str
    span: dict[str, int]
    paragraph_ids: list[str] = field(default_factory=list)
    source_revision_id: str = ""
    parsed_revision_id: str = ""
    clean_revision_id: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def build_paragraph_map(text: str) -> list[dict[str, Any]]:
    """按空行/换行给出段落序号与原文跨度；空行不产生块。"""
    entries: list[dict[str, Any]] = []
    cursor = 0
    for index, line in enumerate((text or "").split("\n")):
        start = cursor
        end = start + len(line)
        cursor = end + 1
        entries.append({"paragraph_id": f"p-{index + 1:04d}", "index": index,
                        "start": start, "end": end, "text": line})
    return entries


def _trim(text: str, start: int, end: int) -> tuple[int, int]:
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    return start, end


def _is_note(line: str) -> bool:
    return bool(NOTE_RE.match(line) or BOILERPLATE_RE.match(line))


def _is_signature(line: str) -> bool:
    return bool(DATE_RE.match(line) or PLACE_RE.match(line) or BYLINE_RE.match(line))


def _is_heading(line: str, strict: bool) -> bool:
    body = line.strip()
    if BOLD_RE.match(body) or HEADING_RE.match(body):
        return True
    if strict or len(body) > 12:
        return False
    if any(ch in body for ch in CLAUSE_MARKS):
        return False  # 有标点/引号/破折号的短句更可能是正文
    if any(ch in body for ch in "的了着过吗呢吧"):
        return False  # 带助词/语气词的短句按 unknown 保留，不当标题删除
    if any(p in body for p in PRONOUNS):
        return False  # 带人称的短句按 unknown 保留，不当标题删除
    return True


def _text_type(text: str, kind: str) -> str:
    if kind != "body":
        return "unknown"
    quotes = DIALOGUE_RE.findall(text)
    dialogue_ratio = sum(len(q) for q in quotes) / max(1, len(text))
    sentences = [s for s in re.split(r"[。！？!?]+", text) if s.strip()]
    commentary = sum(1 for s in sentences if any(m in s for m in COMMENTARY_MARKERS))
    commentary_ratio = commentary / max(1, len(sentences))
    reflective = sum(1 for m in REFLECTIVE_MARKERS if m in text)
    if commentary_ratio >= 0.4 and reflective:
        return "mixed"
    if commentary_ratio >= 0.4:
        return "argumentative"
    if reflective and dialogue_ratio <= 0.1:
        return "reflective"
    return "narrative"


def parse_source_blocks(parsed_text: str, docx_map: list[dict[str, Any]] | dict[str, Any] | None = None
                        ) -> list[SourceBlockV3]:
    """把解析文本切成可回指的块；docx_map 提供段落 id/跨度，缺省按行推导。"""
    text = parsed_text or ""
    meta: dict[str, Any] = {}
    if isinstance(docx_map, dict):
        meta = dict(docx_map)
        entries = list(meta.get("paragraphs") or [])
    else:
        entries = list(docx_map or [])
    if not entries:
        entries = build_paragraph_map(text)
    blocks: list[SourceBlockV3] = []
    for entry in entries:
        start, end = int(entry.get("start") or 0), int(entry.get("end") or 0)
        start, end = _trim(text, start, end)
        if start >= end:
            continue
        line = text[start:end]
        if _is_note(line):
            kind = "editorial_note"
        elif _is_signature(line):
            kind = "signature"
        elif _is_heading(line, strict=False):
            kind = "heading"
        elif len(line) <= 16 and not any(ch in line for ch in SENTENCE_MARKS):
            kind = "unknown"
        else:
            kind = "body"
        block_id = f"blk-{len(blocks) + 1:03d}"
        paragraph_id = str(entry.get("paragraph_id") or f"p-{len(blocks) + 1:04d}")
        blocks.append(SourceBlockV3(
            block_id=block_id, text=line, kind=kind,
            text_type=_text_type(line, kind),
            pov="unknown",  # 程序统计不能决定视角；等 corpus_analyze
            narrator_layer="unknown",
            span={"start": start, "end": end, "offset_unit": "unicode_codepoint"},
            paragraph_ids=[paragraph_id],
            source_revision_id=str(meta.get("source_revision_id") or ""),
            parsed_revision_id=str(meta.get("parsed_revision_id") or ""),
            clean_revision_id=str(meta.get("clean_revision_id") or ""),
            evidence={"artifact_type": "sample", "text": line,
                      "start": start, "end": end, "paragraph_ids": [paragraph_id],
                      "parsed_revision_id": str(meta.get("parsed_revision_id") or ""),
                      "source_revision_id": str(meta.get("source_revision_id") or "")},
        ))
    return blocks


def compute_body_stats(blocks: list[SourceBlockV3]) -> dict[str, Any]:
    """只统计 body；unknown 保留但不计入正文，避免把标题/落款当文风证据。"""
    by_kind: dict[str, dict[str, int]] = {}
    text_types: dict[str, int] = {}
    body_chars = 0
    excluded_chars = 0
    unknown_retained: list[str] = []
    body_blocks: list[str] = []
    paragraph_ids: list[str] = []
    for block in blocks:
        entry = by_kind.setdefault(block.kind, {"blocks": 0, "chars": 0})
        entry["blocks"] += 1
        entry["chars"] += len([c for c in block.text if not c.isspace()])
        paragraph_ids.extend(block.paragraph_ids)
        if block.kind == "body":
            body_blocks.append(block.block_id)
            body_chars += len([c for c in block.text if not c.isspace()])
            text_types[block.text_type] = text_types.get(block.text_type, 0) + 1
        else:
            excluded_chars += len([c for c in block.text if not c.isspace()])
            if block.kind == "unknown":
                unknown_retained.append(block.block_id)
    return {
        "count_policy": "unicode_nonspace_v1",
        "total_blocks": len(blocks),
        "body_blocks": len(body_blocks),
        "body_chars": body_chars,
        "excluded_blocks": len(blocks) - len(body_blocks),
        "excluded_chars": excluded_chars,
        "by_kind": by_kind,
        "text_types": text_types,
        "body_block_ids": body_blocks,
        "unknown_retained": unknown_retained,
        "paragraph_ids": paragraph_ids,
        "pov": "unknown",
        "pov_source": "semantic_required",
    }
