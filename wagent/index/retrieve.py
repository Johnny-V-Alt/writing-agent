from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional, Sequence

import numpy as np

from .embed import embed_query
from .store import Store

RRF_K = 60


@dataclass
class Hit:
    chunk_id: int
    book_id: str
    book_title: str
    chapter: str
    page_start: int
    page_end: int
    text: str
    score: float

    @property
    def cite(self) -> str:
        if self.page_start == self.page_end:
            return f"p.{self.page_start}"
        return f"p.{self.page_start}-{self.page_end}"

    @property
    def source(self) -> str:
        return f"《{self.book_title}》{self.chapter} {self.cite}".replace("  ", " ").strip()


def _vector_hits(store: Store, query: str, limit: int) -> list[int]:
    ids, mat = store.vectors()
    if mat is None or len(ids) == 0 or mat.size == 0:
        return []
    q = embed_query(query, store.s)
    if q.shape[0] != mat.shape[1]:
        return []
    sims = mat @ q
    top = np.argsort(-sims)[:limit]
    return [int(ids[i]) for i in top]


_CJK = re.compile(r"[\u4e00-\u9fff]")
_SENT_END = re.compile(r"[。！？；]")


def is_low_signal(text: str) -> bool:
    """OCR 出来的表格残渣：满屏数字、几乎没有成句的中文，核验时用不上。"""
    body = text.strip()
    if len(body) < 120:
        return False
    cjk = len(_CJK.findall(body)) / len(body)
    sentences = len(_SENT_END.findall(body))
    return cjk < 0.35 or sentences <= 1


def search(
    store: Store,
    query: str,
    k: Optional[int] = None,
    books: Optional[Sequence[str]] = None,
    pool: Optional[int] = None,
    kind: Optional[str] = "fact",
) -> list[Hit]:
    """向量检索 + BM25 全文检索，用 RRF 融合。

    k=None：候选池里相关的全返回，不人为截成 8 条；真正裁剪留给塞进提示时的字数上限。
    默认只在事实库（kind='fact'）里检索：风格语料永远不参与事实核对与取材。
    """
    allowed = set(store.resolve_books(books, kind=kind))
    if kind and not books:
        allowed = set(store.book_ids(kind))
    elif kind and books:
        allowed &= set(store.book_ids(kind))

    if pool is None:
        # 不设 k 时尽量扩大候选；设了 k 则按倍数扩池
        pool = 200 if k is None else max(40, k * 5)

    vec_ids = _vector_hits(store, query, pool)
    fts_ids = [cid for cid, _ in store.fts_search(query, pool)]

    scores: dict[int, float] = {}
    for rank, cid in enumerate(vec_ids):
        scores[cid] = scores.get(cid, 0.0) + 1.0 / (RRF_K + rank + 1)
    for rank, cid in enumerate(fts_ids):
        scores[cid] = scores.get(cid, 0.0) + 1.0 / (RRF_K + rank + 1)
    if not scores:
        return []

    rows = store.chunks_by_ids(list(scores))
    for cid in list(scores):
        r = rows.get(cid)
        if r is not None and is_low_signal(r["text"] or ""):
            scores[cid] *= 0.35

    hits: list[Hit] = []
    for cid, sc in sorted(scores.items(), key=lambda x: -x[1]):
        r = rows.get(cid)
        if r is None or (allowed is not None and r["book_id"] not in allowed):
            continue
        hits.append(
            Hit(
                chunk_id=cid,
                book_id=r["book_id"],
                book_title=r["book_title"],
                chapter=r["chapter"] or "",
                page_start=r["page_start"],
                page_end=r["page_end"],
                text=r["text"],
                score=sc,
            )
        )
        if k is not None and len(hits) >= k:
            break
    return hits


def multi_search(
    store: Store,
    queries: Sequence[str],
    k: Optional[int] = None,
    books: Optional[Sequence[str]] = None,
    kind: Optional[str] = "fact",
) -> list[Hit]:
    """多路查询去重合并。k=None 时各路全收再按分排序。"""
    seen: dict[int, Hit] = {}
    for q in queries:
        for h in search(store, q, k=k, books=books, kind=kind):
            cur = seen.get(h.chunk_id)
            if cur is None or h.score > cur.score:
                seen[h.chunk_id] = h
    ranked = sorted(seen.values(), key=lambda h: -h.score)
    if k is None:
        return ranked
    return ranked[: k * 2]


def format_context(hits: Sequence[Hit], max_chars: int = 12000) -> str:
    parts: list[str] = []
    used = 0
    for i, h in enumerate(hits, 1):
        body = h.text.strip()
        block = f"[{i}] {h.source}\n{body}"
        if used + len(block) > max_chars:
            block = f"[{i}] {h.source}\n{body[: max(0, max_chars - used)]}"
            parts.append(block)
            break
        parts.append(block)
        used += len(block)
    return "\n\n".join(parts)


