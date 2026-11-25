from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from ..config import Settings, get_settings

Progress = Optional[Callable[[str], None]]


@dataclass
class Chunk:
    ord: int
    page_start: int
    page_end: int
    chapter: str
    text: str


@dataclass
class Parsed:
    title: str
    pages: list[str]
    toc: list[tuple[int, str, int]]
    has_toc: bool
    empty_ratio: float


def path_key(path: Path) -> str:
    return hashlib.sha1(str(path).encode("utf-8")).hexdigest()


def _tick(progress: Progress, msg: str) -> None:
    if progress:
        progress(msg)


# --- OCR ---------------------------------------------------------------

_ocr_engine = None


def _get_ocr():
    global _ocr_engine
    if _ocr_engine is None:
        from rapidocr_onnxruntime import RapidOCR

        _ocr_engine = RapidOCR()
    return _ocr_engine


def ocr_page(page, cache_dir: Path, page_no: int, dpi: int) -> str:
    """OCR 单页，结果按页缓存，重跑同一本书不会重复付出算力。"""
    cache = cache_dir / f"{page_no:05d}.txt"
    if cache.exists():
        return cache.read_text(encoding="utf-8")

    import numpy as np

    pix = page.get_pixmap(dpi=dpi, colorspace="rgb")
    img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, 3)
    result, _ = _get_ocr()(img)
    text = "\n".join(line[1] for line in result) if result else ""
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(text, encoding="utf-8")
    return text


# --- 解析 --------------------------------------------------------------

_READABLE = re.compile(r"[\u4e00-\u9fff\u3000-\u303f\uff00-\uffefA-Za-z0-9\s.,;:!?()\[\]{}<>/\\\-—…“”‘’\"'%$#&*+=|~`^]")


def looks_garbled(text: str, threshold: float = 0.75) -> bool:
    """有些 PDF 内嵌字体错乱，能抽出「文字」但全是乱码，这种也要退回 OCR。"""
    if len(text) < 80:
        return False
    readable = len(_READABLE.findall(text))
    return readable / len(text) < threshold


TEXT_SUFFIXES = {".txt", ".md", ".markdown"}
OFFICE_SUFFIXES = {".docx"}
DOC_SUFFIXES = TEXT_SUFFIXES | OFFICE_SUFFIXES | {".pdf"}


def parse_document(path: Path, settings: Optional[Settings] = None, progress: Progress = None) -> Parsed:
    suf = path.suffix.lower()
    if suf in TEXT_SUFFIXES:
        return parse_text(path, settings, progress)
    if suf in OFFICE_SUFFIXES:
        return parse_docx(path, settings, progress)
    if suf == ".pdf":
        return parse_pdf(path, settings, progress)
    raise ValueError(f"不支持的格式：{suf}（支持 pdf / txt / md / docx）")


def parse_docx(path: Path, settings: Optional[Settings] = None, progress: Progress = None) -> Parsed:
    """Word .docx：从 document.xml 抽段落，再按长度切成伪页。"""
    import zipfile
    import xml.etree.ElementTree as ET

    _tick(progress, f"读入 {path.name}")
    try:
        with zipfile.ZipFile(path) as zf:
            xml = zf.read("word/document.xml")
    except KeyError as e:
        raise ValueError(f"不是有效的 docx：{path.name}") from e
    except zipfile.BadZipFile as e:
        raise ValueError(f"打不开这个 docx：{path.name}") from e

    root = ET.fromstring(xml)
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    paras: list[str] = []
    for p in root.findall(".//w:p", ns):
        texts = [t.text for t in p.findall(".//w:t", ns) if t.text]
        line = "".join(texts).strip()
        if line:
            paras.append(line)
    raw = "\n\n".join(paras)
    if not raw.strip():
        raise ValueError(f"docx 里没有文字：{path.name}")

    s = settings or get_settings()
    size = max(s.chunk_chars, 800)
    pages: list[str] = []
    buf: list[str] = []
    n = 0
    for p in paras:
        buf.append(p)
        n += len(p)
        if n >= size:
            pages.append("\n\n".join(buf))
            buf, n = [], 0
    if buf:
        pages.append("\n\n".join(buf))
    return Parsed(title=path.stem, pages=pages or [raw], toc=[], has_toc=False, empty_ratio=0.0)


def list_docs(path: Path) -> list[Path]:
    """列出目录里可导入的文档；给单文件则返回自身。"""
    path = Path(path)
    if path.is_dir():
        return sorted(f for f in path.iterdir() if f.is_file() and f.suffix.lower() in DOC_SUFFIXES)
    return [path]


def parse_text(path: Path, settings: Optional[Settings] = None, progress: Progress = None) -> Parsed:
    """纯文本／Markdown：按固定长度切成「页」，让引用仍能定位到大致位置。"""
    s = settings or get_settings()
    raw = ""
    for enc in ("utf-8-sig", "gbk", "utf-16"):
        try:
            raw = path.read_text(encoding=enc)
            break
        except (UnicodeDecodeError, UnicodeError):
            continue
    if not raw:
        raw = path.read_text(encoding="utf-8", errors="ignore")
    _tick(progress, f"读入 {path.name}")

    size = max(s.chunk_chars, 800)
    paras = [p.strip() for p in re.split(r"\n\s*\n", raw) if p.strip()]
    pages: list[str] = []
    buf: list[str] = []
    n = 0
    for p in paras:
        buf.append(p)
        n += len(p)
        if n >= size:
            pages.append("\n\n".join(buf))
            buf, n = [], 0
    if buf:
        pages.append("\n\n".join(buf))
    return Parsed(title=path.stem, pages=pages or [raw], toc=[], has_toc=False, empty_ratio=0.0)


def parse_pdf(path: Path, settings: Optional[Settings] = None, progress: Progress = None) -> Parsed:
    import fitz

    s = settings or get_settings()
    doc = fitz.open(path)
    cache_dir = s.ocr_dir / path_key(path)[:10]
    pages: list[str] = []
    n_empty = 0
    total = doc.page_count
    for i in range(total):
        page = doc[i]
        text = (page.get_text("text") or "").strip()
        if len(text) < s.ocr_min_chars or looks_garbled(text):
            _tick(progress, f"OCR 第 {i + 1}/{total} 页")
            text = ocr_page(page, cache_dir, i + 1, s.ocr_dpi).strip() or text
        elif i % 20 == 0:
            _tick(progress, f"解析 第 {i + 1}/{total} 页")
        if not text:
            n_empty += 1
        pages.append(text)

    toc = [(lvl, title.strip(), pno) for lvl, title, pno in doc.get_toc() if pno and pno > 0]
    title = (doc.metadata or {}).get("title") or ""
    doc.close()
    title = title.strip() or path.stem
    return Parsed(
        title=title,
        pages=pages,
        toc=toc,
        has_toc=bool(toc),
        empty_ratio=round(n_empty / max(total, 1), 3),
    )


# --- 切块 --------------------------------------------------------------

def chapter_map(toc: list[tuple[int, str, int]], n_pages: int, max_level: int = 2) -> list[str]:
    """每页对应的章节路径，如「第四部分　序列 > 第18章　特殊序列」。"""
    labels = [""] * (n_pages + 1)
    stack: list[tuple[int, str]] = []
    marks: list[tuple[int, str]] = []
    for lvl, title, pno in toc:
        stack = [x for x in stack if x[0] < lvl]
        stack.append((lvl, title))
        path = " > ".join(t for lv, t in stack if lv <= max_level)
        marks.append((pno, path or title))
    if not marks:
        return labels
    marks.sort(key=lambda x: x[0])
    cur = marks[0][1]
    idx = 0
    for p in range(1, n_pages + 1):
        while idx < len(marks) and marks[idx][0] <= p:
            cur = marks[idx][1]
            idx += 1
        labels[p] = cur
    for p in range(1, marks[0][0]):
        labels[p] = "封面"
    return labels


def build_chunks(parsed: Parsed, settings: Optional[Settings] = None) -> list[Chunk]:
    s = settings or get_settings()
    n = len(parsed.pages)
    labels = chapter_map(parsed.toc, n) if parsed.has_toc else [""] * (n + 1)

    chunks: list[Chunk] = []
    buf: list[str] = []
    buf_len = 0
    start_page = 1
    cur_label = labels[1] if n else ""

    def flush(end_page: int) -> None:
        nonlocal buf, buf_len, start_page
        text = _clean("\n".join(buf))
        if text.strip():
            chunks.append(
                Chunk(
                    ord=len(chunks),
                    page_start=start_page,
                    page_end=end_page,
                    chapter=cur_label or "正文",
                    text=text,
                )
            )
        tail = text[-s.chunk_overlap :] if s.chunk_overlap and text else ""
        buf = [tail] if tail else []
        buf_len = len(tail)
        start_page = end_page

    for p in range(1, n + 1):
        label = labels[p] if parsed.has_toc else ""
        if label != cur_label and buf_len:
            flush(p - 1)
            start_page = p
            cur_label = label
        text = parsed.pages[p - 1]
        if not text:
            continue
        buf.append(text)
        buf_len += len(text)
        if buf_len >= s.chunk_chars:
            flush(p)
            start_page = p
    if buf_len:
        flush(n)
    for i, c in enumerate(chunks):
        c.ord = i
    return chunks


def _clean(text: str) -> str:
    text = text.replace("\u3000", " ").replace("\xa0", " ")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()
