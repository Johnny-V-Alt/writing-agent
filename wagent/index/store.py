from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional, Sequence

import numpy as np

from ..config import Settings, get_settings
from .embed import from_blob, to_blob

FACT = "fact"
STYLE = "style"

SCHEMA = """
CREATE TABLE IF NOT EXISTS books(
    id TEXT PRIMARY KEY, title TEXT, path TEXT, pages INTEGER,
    n_chunks INTEGER, added_at TEXT, meta TEXT
);
CREATE TABLE IF NOT EXISTS chunks(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id TEXT NOT NULL, ord INTEGER, page_start INTEGER, page_end INTEGER,
    chapter TEXT, text TEXT, vec BLOB
);
CREATE INDEX IF NOT EXISTS idx_chunks_book ON chunks(book_id);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(tokens, content='');
CREATE TABLE IF NOT EXISTS notes(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id TEXT, kind TEXT, chapter TEXT, pages TEXT, text TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_notes_book ON notes(book_id);
"""


def book_id_for(path: Path, title: str) -> str:
    return f"{title}-{hashlib.sha1(str(path).encode('utf-8')).hexdigest()[:6]}"


def tokenize(text: str) -> str:
    """中文按 jieba 切词后交给 FTS5，英文数字原样保留。"""
    import jieba

    words = [w.strip() for w in jieba.cut(text)]
    return " ".join(w for w in words if w and not w.isspace())


class Store:
    def __init__(self, settings: Optional[Settings] = None):
        self.s = settings or get_settings()
        self.s.ensure_dirs()
        self.db = sqlite3.connect(self.s.db_path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self._migrate()
        self.db.commit()
        self._ids: np.ndarray | None = None
        self._mat: np.ndarray | None = None

    def _migrate(self) -> None:
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(books)")}
        if "kind" not in cols:
            self.db.execute(f"ALTER TABLE books ADD COLUMN kind TEXT DEFAULT '{FACT}'")
            self.db.execute("UPDATE books SET kind=? WHERE kind IS NULL", (FACT,))
        if "weight" not in cols:
            self.db.execute("ALTER TABLE books ADD COLUMN weight REAL DEFAULT 1.0")
            self.db.execute("UPDATE books SET weight=1.0 WHERE weight IS NULL")

    # --- 书 ---------------------------------------------------------

    def books(self, kind: Optional[str] = None) -> list[sqlite3.Row]:
        if kind:
            return list(self.db.execute("SELECT * FROM books WHERE kind=? ORDER BY added_at", (kind,)))
        return list(self.db.execute("SELECT * FROM books ORDER BY added_at"))

    def book_ids(self, kind: Optional[str] = None) -> list[str]:
        return [r["id"] for r in self.books(kind)]

    def get_book(self, book_id: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()

    def has_book(self, book_id: str) -> bool:
        return self.get_book(book_id) is not None

    def resolve_books(self, keys: Optional[Sequence[str]], kind: Optional[str] = None) -> list[str]:
        """把书名关键词/id 解析成 book_id 列表；给空则返回该类别全部。"""
        if not keys:
            return [r["id"] for r in self.books(kind)]
        out: list[str] = []
        for key in keys:
            k = key.strip().lower()
            for r in self.books(kind):
                if k == r["id"].lower() or k in r["title"].lower() or k in r["id"].lower():
                    if r["id"] not in out:
                        out.append(r["id"])
        return out

    def add_book(
        self, book_id: str, title: str, path: Path, pages: int, meta: dict, kind: str = FACT, weight: float = 1.0
    ) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO books(id,title,path,pages,n_chunks,added_at,meta,kind,weight)"
            " VALUES(?,?,?,?,0,?,?,?,?)",
            (
                book_id,
                title,
                str(path),
                pages,
                datetime.now().strftime("%Y-%m-%d %H:%M"),
                json.dumps(meta, ensure_ascii=False),
                kind,
                weight,
            ),
        )
        self.db.commit()

    def drop_book(self, book_id: str) -> None:
        self.db.execute("DELETE FROM chunks WHERE book_id=?", (book_id,))
        self.db.execute("DELETE FROM notes WHERE book_id=?", (book_id,))
        self.db.execute("DELETE FROM books WHERE id=?", (book_id,))
        self.db.commit()
        self.rebuild_fts()

    # --- 块 ---------------------------------------------------------

    def add_chunks(self, book_id: str, rows: Iterable[tuple[int, int, int, str, str, np.ndarray]]) -> int:
        n = 0
        for ord_, p0, p1, chapter, text, vec in rows:
            cur = self.db.execute(
                "INSERT INTO chunks(book_id,ord,page_start,page_end,chapter,text,vec) VALUES(?,?,?,?,?,?,?)",
                (book_id, ord_, p0, p1, chapter, text, to_blob(vec)),
            )
            self.db.execute(
                "INSERT INTO chunks_fts(rowid,tokens) VALUES(?,?)", (cur.lastrowid, tokenize(text))
            )
            n += 1
        self.db.execute("UPDATE books SET n_chunks=(SELECT COUNT(*) FROM chunks WHERE book_id=?) WHERE id=?", (book_id, book_id))
        self.db.commit()
        self._ids = self._mat = None
        return n

    def chunks_of(self, book_id: str) -> list[sqlite3.Row]:
        return list(self.db.execute("SELECT * FROM chunks WHERE book_id=? ORDER BY ord", (book_id,)))

    def chunks_by_ids(self, ids: Sequence[int]) -> dict[int, sqlite3.Row]:
        if not ids:
            return {}
        q = ",".join("?" * len(ids))
        rows = self.db.execute(
            f"SELECT c.*, b.title AS book_title FROM chunks c JOIN books b ON b.id=c.book_id WHERE c.id IN ({q})",
            tuple(ids),
        )
        return {r["id"]: r for r in rows}

    # --- 向量 -------------------------------------------------------

    def vectors(self) -> tuple[np.ndarray, np.ndarray]:
        """(ids, 矩阵)，优先读 npy 缓存，缺了就从 sqlite 重建。"""
        if self._ids is not None and self._mat is not None:
            return self._ids, self._mat
        if self.s.vectors_path.exists() and self.s.vector_ids_path.exists():
            mat = np.load(self.s.vectors_path)
            ids = np.load(self.s.vector_ids_path)
            if len(ids) == self.db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]:
                self._ids, self._mat = ids, mat
                return ids, mat
        self.rebuild_vector_cache()
        return self._ids, self._mat  # type: ignore[return-value]

    def rebuild_vector_cache(self) -> int:
        ids: list[int] = []
        vecs: list[np.ndarray] = []
        for r in self.db.execute("SELECT id, vec FROM chunks ORDER BY id"):
            if r["vec"] is None:
                continue
            ids.append(r["id"])
            vecs.append(from_blob(r["vec"]))
        if vecs:
            mat = np.vstack(vecs).astype(np.float32)
            id_arr = np.asarray(ids, dtype=np.int64)
        else:
            mat = np.zeros((0, 0), dtype=np.float32)
            id_arr = np.zeros((0,), dtype=np.int64)
        np.save(self.s.vectors_path, mat)
        np.save(self.s.vector_ids_path, id_arr)
        self._ids, self._mat = id_arr, mat
        return len(ids)

    # --- 全文索引 ---------------------------------------------------

    def rebuild_fts(self) -> int:
        self.db.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('delete-all')")
        n = 0
        for r in self.db.execute("SELECT id, text FROM chunks ORDER BY id"):
            self.db.execute("INSERT INTO chunks_fts(rowid,tokens) VALUES(?,?)", (r["id"], tokenize(r["text"])))
            n += 1
        self.db.commit()
        return n

    def fts_search(self, query: str, limit: int = 40) -> list[tuple[int, float]]:
        terms = [t for t in tokenize(query).split() if len(t) > 1 or t.isalnum()]
        if not terms:
            return []
        match = " OR ".join(f'"{t}"' for t in dict.fromkeys(terms))
        try:
            rows = self.db.execute(
                "SELECT rowid, bm25(chunks_fts) AS score FROM chunks_fts WHERE chunks_fts MATCH ? ORDER BY score LIMIT ?",
                (match, limit),
            ).fetchall()
        except sqlite3.OperationalError:
            return []
        return [(r["rowid"], -float(r["score"])) for r in rows]

    # --- 知识卡片 ---------------------------------------------------

    def add_note(self, book_id: str, kind: str, chapter: str, pages: str, text: str) -> None:
        self.db.execute(
            "INSERT INTO notes(book_id,kind,chapter,pages,text,created_at) VALUES(?,?,?,?,?,?)",
            (book_id, kind, chapter, pages, text, datetime.now().strftime("%Y-%m-%d %H:%M")),
        )
        self.db.commit()

    def notes(self, book_ids: Optional[Sequence[str]] = None, limit: int = 50) -> list[sqlite3.Row]:
        if book_ids:
            q = ",".join("?" * len(book_ids))
            sql = f"SELECT n.*, b.title AS book_title FROM notes n JOIN books b ON b.id=n.book_id WHERE n.book_id IN ({q}) ORDER BY n.id LIMIT ?"
            return list(self.db.execute(sql, (*book_ids, limit)))
        return list(
            self.db.execute(
                "SELECT n.*, b.title AS book_title FROM notes n JOIN books b ON b.id=n.book_id ORDER BY n.id LIMIT ?",
                (limit,),
            )
        )

    def notes_for_chapters(self, pairs: Sequence[tuple[str, str]], limit: int = 6) -> list[sqlite3.Row]:
        """按（书, 章节）取内化卡片，用于把检索命中的段落补上该章的整体要点。"""
        out: list[sqlite3.Row] = []
        seen: set[tuple[str, str]] = set()
        for book_id, chapter in pairs:
            key = (book_id, chapter)
            if not chapter or key in seen:
                continue
            seen.add(key)
            rows = self.db.execute(
                "SELECT n.*, b.title AS book_title FROM notes n JOIN books b ON b.id=n.book_id"
                " WHERE n.book_id=? AND n.chapter=? ORDER BY n.id",
                (book_id, chapter),
            ).fetchall()
            out.extend(rows)
            if len(out) >= limit:
                break
        return out[:limit]

    def clear_notes(self, book_id: str) -> None:
        self.db.execute("DELETE FROM notes WHERE book_id=?", (book_id,))
        self.db.commit()

    def close(self) -> None:
        self.db.commit()
        self.db.close()
