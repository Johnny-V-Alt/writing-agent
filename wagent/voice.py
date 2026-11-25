"""文风库：只服务写作模块。

与事实库 I1、与 Skill 偏置隔离：
- kind='style' 只提供写法样本，不参与事实取材与核对
- 问答不注入文风；写作时对文风库全文做 RAG + 风格模仿
- 每次导入文章即切块入库，之后写作按要求检索全库
"""

from __future__ import annotations

from typing import Optional, Sequence

from .index.retrieve import Hit, search
from .index.store import STYLE, Store


def style_search(store: Store, query: str, k: int = 12) -> list[Hit]:
    """在文风库里做向量 + BM25 混合检索。"""
    if not store.book_ids(STYLE):
        return []
    return search(store, query, k=k, kind=STYLE)


def _cover_all_books(store: Store, hits: list[Hit], per_missing: int = 1) -> list[Hit]:
    """检索结果之外，给尚未覆盖的每篇文章补一小段，避免只学到一两篇。"""
    seen = {h.book_id for h in hits}
    extra: list[Hit] = []
    for b in store.books(STYLE):
        bid = b["id"]
        if bid in seen:
            continue
        rows = [r for r in store.chunks_of(bid) if len(r["text"] or "") >= 80]
        if not rows:
            continue
        n = min(per_missing, len(rows))
        step = max(1, len(rows) // (n + 1))
        for i in range(n):
            r = rows[min(len(rows) - 1, (i + 1) * step)]
            extra.append(
                Hit(
                    chunk_id=int(r["id"]),
                    book_id=bid,
                    book_title=b["title"],
                    chapter=r["chapter"] or "",
                    page_start=int(r["page_start"] or 0),
                    page_end=int(r["page_end"] or 0),
                    text=r["text"] or "",
                    score=0.0,
                )
            )
        seen.add(bid)
    return hits + extra


def style_examples_prompt(hits: Sequence[Hit], max_chars: int = 8000) -> str:
    if not hits:
        return ""
    lines = [
        "## 文风样本（来自文风库 RAG；只模仿节奏、句式、语气、用词；禁止搬用样本里的事实、人物或原句）",
    ]
    used = 0
    for i, h in enumerate(hits, 1):
        body = h.text.strip()[:900]
        if used + len(body) > max_chars:
            break
        used += len(body)
        lines.append(f"[{i}] 《{h.book_title}》{h.cite}\n{body}")
    return "\n\n".join(lines)


def style_pack(store: Store, query: str, max_chars: int = 8000) -> tuple[str, list[Hit]]:
    """写作专用：对文风库全部文章做 RAG，并尽量覆盖每篇至少一段。"""
    if not store.book_ids(STYLE):
        return "", []
    hits = style_search(store, query, k=16)
    hits = _cover_all_books(store, hits, per_missing=1)
    prompt = style_examples_prompt(hits, max_chars=max_chars)
    return prompt, hits
