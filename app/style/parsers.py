"""样文解析：TXT/MD 编码检测与 DOCX 正文提取。不执行任何宏、链接或文件内指令。"""
from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass
from xml.etree import ElementTree as ET

from ..errors import AppError
from ..util import normalize_ws

WORD_NS = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}


@dataclass
class ParsedSample:
    text: str
    fmt: str
    encoding: str
    diagnostic: str


def detect_text(data: bytes) -> tuple[str, str]:
    """按可信度顺序尝试严格解码；CJK 字符数量不能当作编码证据（乱码同样全是汉字）。"""
    if not data:
        raise AppError("SOURCE_ENCODING_UNCERTAIN", stage="parse",
                       message="样文为空或无法读取；原件已保留。")
    if data.startswith(b"\xef\xbb\xbf"):
        try:
            return data.decode("utf-8-sig"), "utf-8-sig"
        except UnicodeDecodeError:
            pass
    for enc in ("utf-8", "gb18030", "gbk", "big5"):
        try:
            decoded = data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
        if "\ufffd" not in decoded:
            return decoded, enc
    # 严格解码全部失败：仅用于诊断，选替换字符最少的结果；无法可靠还原则隔离原件
    best: tuple[str, str] | None = None
    best_score = 10**9
    for enc in ("utf-8", "gb18030", "gbk", "big5"):
        try:
            decoded = data.decode(enc, errors="replace")
        except LookupError:
            continue
        score = decoded.count("\ufffd")
        if score < best_score:
            best_score = score
            best = (decoded, enc)
    if best is None:
        raise AppError("SOURCE_ENCODING_UNCERTAIN", stage="parse",
                       message="无法确定样文编码；原件已保留。")
    decoded, enc = best
    if decoded.count("\ufffd") > max(3, len(decoded) // 2000):
        raise AppError("SOURCE_ENCODING_UNCERTAIN", stage="parse",
                       message="样文疑似编码损坏，解码结果不可靠；原件已保留。")
    return decoded, enc


def parse_docx(data: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = archive.namelist()
            if "word/document.xml" not in names:
                raise AppError("SOURCE_PARSE_FAILED", stage="parse",
                               message="DOCX 缺少 word/document.xml")
            xml = archive.read("word/document.xml")
    except zipfile.BadZipFile as exc:
        raise AppError("SOURCE_PARSE_FAILED", stage="parse", message=f"DOCX 文件损坏: {exc}")
    root = ET.fromstring(xml)
    paragraphs: list[str] = []
    for p in root.iter("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}p"):
        texts = []
        for t in p.iter("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}t"):
            texts.append(t.text or "")
        line = "".join(texts).strip()
        if line:
            paragraphs.append(line)
    if not paragraphs:
        raise AppError("SOURCE_PARSE_FAILED", stage="parse", message="DOCX 未提取到正文段落")
    return "\n\n".join(paragraphs)


def parse_sample(filename: str, data: bytes) -> ParsedSample:
    name = (filename or "").lower()
    if name.endswith(".docx"):
        text = parse_docx(data)
        return ParsedSample(normalize_ws(text), "docx", "docx-xml", "")
    if name.endswith(".txt") or name.endswith(".md"):
        decoded, enc = detect_text(data)
        fmt = "md" if name.endswith(".md") else "txt"
        return ParsedSample(normalize_ws(decoded), fmt, enc, "")
    raise AppError("SOURCE_PARSE_FAILED", stage="parse",
                   message="最小版本仅支持 TXT/MD/DOCX；原件已保留，未进入索引。")


PAGE_NUMBER_RE = re.compile(r"^\s*[-—–]?\s*(第\s*)?\d+\s*(页)?\s*[-—–]?\s*$")
BOILERPLATE_PATTERNS = [
    re.compile(r"^\s*(本章未完|未完待续|请点击下一页|手机阅读|扫码阅读|加入书架|投推荐票).*$"),
    re.compile(r"^\s*本章由.{0,20}整理.*$"),
]


def conservative_clean(text: str) -> tuple[str, list[dict], list[dict]]:
    """只剔除可证明的非叙事行；保留方言、重复、怪标点与口头禅。

    返回 (clean_text, mapping, operations)。mapping 为 clean 区间到原文区间的映射。
    """
    original = text
    lines: list[str] = []
    mapping: list[dict] = []
    operations: list[dict] = []
    paragraphs = re.split(r"\n", original)
    pos = 0
    for raw_line in paragraphs:
        line_len = len(raw_line)
        line_start = pos
        pos += line_len + 1
        stripped = raw_line.strip()
        drop_reason = ""
        if stripped and PAGE_NUMBER_RE.match(stripped):
            drop_reason = "page_number"
        elif stripped and any(p.match(stripped) for p in BOILERPLATE_PATTERNS):
            drop_reason = "boilerplate"
        if drop_reason:
            operations.append({
                "type": drop_reason,
                "original_start": line_start,
                "original_end": line_start + line_len,
                "text": stripped[:80],
                "reason": "疑似非叙事重复行/页码/导流语，仅排除检索，不修改底本",
            })
            continue
        clean_start = sum(len(x) + 1 for x in lines)
        lines.append(raw_line)
        mapping.append({
            "clean_start": clean_start,
            "clean_end": clean_start + line_len,
            "original_start": line_start,
            "original_end": line_start + line_len,
        })
    clean = "\n".join(lines)
    return clean, mapping, operations
