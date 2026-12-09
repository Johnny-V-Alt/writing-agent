"""B：小说记忆真源、证据、修正账本、原子提交与导出。"""
from __future__ import annotations

import json
import os
import re
import threading
from difflib import SequenceMatcher
from typing import Any

from ..errors import AppError
from ..providers import get_generation
from ..prompts import build_messages
from ..providers.base import GenerateRequest
from ..util import (
    atomic_write_text,
    count_han,
    count_unicode_nonspace,
    evidence_span,
    json_dumps,
    json_loads,
    new_id,
    now_iso,
    sha256_text,
)
from .claims_v3 import (CONTRACT_VERSION, TIME_SCOPES, REQUIRED_CLAIM_KEYS, ClaimSchemaInvalid, serialize_claim,
                        validate_claim)
from .polarity import MODAL_RE, NEGATION_RE, SUBJECTIVE_EPISTEMICS, affirmed, disaffirmed, occurrences
from .semantics import EVENT_ACTIONS, claim_verdict

DOWNGRADE = {
    "death": ("重伤", ("死亡", "牺牲", "去世", "杀死", "死")),
    "secret_reveal": ("露出线索", ("真相大白", "说出秘密", "公开身份", "揭晓")),
    "stance_change": ("动摇", ("叛变", "倒戈", "反水", "改换阵营")),
    "ability_loss": ("暂时受创", ("永久失去", "废掉修为", "能力尽失")),
    "relationship_major": ("产生裂痕", ("永久背叛", "彻底决裂", "断绝关系", "反目成仇")),
}

HIGH_IMPACT = {
    "death": ("死亡", "牺牲", "去世", "死了", "被杀", "遇害"),
    "secret_reveal": ("揭晓", "真相大白", "说出秘密", "公开身份"),
    "stance_change": ("叛变", "倒戈", "反水", "改换阵营"),
    "ability_loss": ("永久失去", "废掉修为", "能力尽失"),
    "relationship_major": ("永久背叛", "彻底决裂", "断绝关系", "反目成仇"),
}
NEGATORS = ("不要", "不能", "不准", "不许", "禁止", "避免", "别", "勿", "不可", "不得", "不允许",
            "取消", "撤回", "撤销", "作废", "收回")
CONDITIONALS = ("如果", "假如", "要是", "假设", "万一", "会不会", "是否", "只有", "除非", "只在",
                "梦", "听说", "传闻", "回忆")
ALLOW_MARKERS = ("让", "允许", "安排", "要求", "授权")
DEATH_SUBJECT_RE = re.compile(r"([\u4e00-\u9fff]{2,3})(?:死亡|牺牲|去世|死了|被杀|遇害)")
DEATH_WORDS = ("死亡", "牺牲", "去世", "死了", "被杀", "遇害", "断气", "没命")
QUESTION_MARKERS = ("会不会", "是否", "行不行", "好不好", "要不要", "能不能", "可不可以")


def match_authorization(actual_event: dict[str, Any], user_grants: list[dict[str, Any]],
                        denies: dict[str, Any]) -> str:
    """程序侧权限匹配：显式 deny 优先；只有绑定用户证据的 grant 且人物/范围/时效匹配才 allow。

    deny：用户原话否定/撤回，或落在否定人物；allow：用户明确许可且人物、本章时效匹配；
    unknown：没有可用授权（包括仅模型自授、全局兜底、无法绑定人物）。
    """
    event = actual_event if isinstance(actual_event, dict) else {}
    event_type = str(event.get("event_type") or "")
    subject = event.get("subject_id")
    chapter = event.get("chapter_no")
    block = denies or {}
    if event_type and event_type in (block.get("global") or []):
        return "deny"
    if subject and subject in ((block.get("subjects") or {}).get(event_type) or []):
        return "deny"
    for grant in user_grants or []:
        if str(grant.get("event_type") or "") != event_type:
            continue
        if grant.get("source") != "user_text" and not grant.get("verified"):
            continue  # 模型/系统授权不能自授
        if grant.get("global") or str(grant.get("scope") or "") in ("book", "all"):
            continue  # 全局/跨人物授权不能自动扩大
        expires = grant.get("expires_chapter")
        if expires is not None and chapter is not None and int(chapter) > int(expires):
            continue  # 过期授权不再生效
        if subject and subject in (grant.get("subjects") or []):
            return "allow"
    return "unknown"


ACTIVE_JOB_STATES = {
    "RECEIVED", "BRIEFED", "CONTEXT_READY", "PLANNED", "DRAFTED", "CHECKED", "REVISING",
    "FINAL_VALIDATED", "MEMORY_PREPARED",
}


class StoryMemory:
    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx
        self.db = ctx.db
        self._locks: dict[str, threading.Lock] = {}

    # ---------- 作品 ----------
    def create_book(self, user_text: str, title: str = "") -> dict[str, Any]:
        if not (user_text or "").strip():
            raise AppError("VALIDATION_ERROR", stage="create_book", message="请用自然语言描述题材、方向与边界。")
        parsed = self._parse_initialization(user_text)
        book_id = new_id("bk")
        title_working = title.strip() or parsed["title"]
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO books(book_id,title_working,genre_json,core_idea,story_direction,pov_policy,"
                "style_snapshot_id,memory_version,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (book_id, title_working, json_dumps(parsed["genre"]), parsed["core_idea"],
                 parsed["direction"], parsed["pov"], None, 0, "initializing", now_iso(), now_iso()),
            )
            for i, boundary in enumerate(parsed["boundaries"]):
                conn.execute(
                    "INSERT INTO boundaries(boundary_id,book_id,instruction,scope,active,source_json,created_at)"
                    " VALUES(?,?,?,?,?,?,?)",
                    (f"bd-{book_id[-6:]}-{i + 1:02d}", book_id, boundary, "全书", 1,
                     json_dumps({"source": "user_initialization", "text": user_text[:80]}), now_iso()),
                )
            conn.execute(
                "INSERT INTO canon_facts(fact_id,book_id,subject_id,predicate,value_json,epistemic,knowledge_holder,"
                "status,source_json,confidence,created_at,superseded_by,version)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (new_id("cf"), book_id, "book", "premise", json_dumps({
                    "core_idea": parsed["core_idea"], "direction": parsed["direction"],
                    "genre": parsed["genre"],
                }), "objective", None, "active",
                 json_dumps({"type": "user_initialization", "text": user_text[:200]}), 0.9, now_iso(), None, 1),
            )
            characters = parsed["characters"]
            if not characters:
                characters = ["主角"]
            for name in characters[:6]:
                cid = f"ch-{sha256_text(book_id + name)[:8]}"
                conn.execute(
                    "INSERT INTO character_states(character_id,book_id,name,aliases_json,state_json,version,status,"
                    "updated_at) VALUES(?,?,?,?,?,?,?,?)",
                    (cid, book_id, name, json_dumps([]),
                     json_dumps({"location": "未知", "goal": "未知", "known_facts": [], "condition": "正常"}),
                     1, "active", now_iso()),
                )
                conn.execute(
                    "INSERT INTO canon_facts(fact_id,book_id,subject_id,predicate,value_json,epistemic,"
                    "knowledge_holder,status,source_json,confidence,created_at,superseded_by,version)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (new_id("cf"), book_id, cid, "identity", json_dumps({"name": name, "role": "主要角色"}),
                     "objective", None, "active",
                     json_dumps({"type": "user_initialization"}), 0.7, now_iso(), None, 1),
                )
        book = self.get_book(book_id)
        self.db.audit("book_created", {"book_id": book_id, "title": title_working}, book_id)
        return {
            "book": book,
            "settings_summary": {
                "title": title_working,
                "genre": parsed["genre"],
                "core_idea": parsed["core_idea"],
                "direction": parsed["direction"],
                "boundaries": parsed["boundaries"],
                "characters": characters,
                "provisional": True,
            },
        }

    def _parse_initialization(self, text: str) -> dict[str, Any]:
        payload = {"user_text": text}
        try:
            provider = get_generation(self.db, stage="initialization")
            cfg = getattr(provider, "config", {})
            result = provider.generate(GenerateRequest(
                stage="initialization", messages=build_messages("initialization", payload), payload=payload,
                response_mode="json", temperature=0.3,
                max_output_tokens=int(cfg.get("max_output_tokens") or 2048),
                data_categories=["user_directive"],
            ))
            parsed = result.parsed if isinstance(result.parsed, dict) else {}
        except Exception:
            parsed = {}
        title_match = re.search(r"《([^》]{1,30})》", text)
        genre_map = {
            "悬疑": ["悬疑", "推理"], "科幻": ["科幻"], "玄幻": ["玄幻", "修仙"], "仙侠": ["仙侠"],
            "都市": ["都市", "现代"], "古言": ["古代", "古言"], "奇幻": ["奇幻"], "现实": ["现实"],
        }
        genre = parsed.get("genre") if isinstance(parsed.get("genre"), list) else None
        if not genre:
            genre = [label for label, keys in genre_map.items() if any(k in text for k in keys)] or ["未定"]
        boundaries = parsed.get("boundaries") if isinstance(parsed.get("boundaries"), list) else None
        if not boundaries:
            boundaries = []
            for clause in re.split(r"[。\n；;]+", text):
                if any(k in clause for k in ("不要", "不能", "禁止", "不许", "避免")):
                    boundaries.append(clause.strip())
        characters = parsed.get("characters") if isinstance(parsed.get("characters"), list) else None
        if not characters:
            characters = re.findall(r"主角(?:叫|是|名为)?\s*([\u4e00-\u9fff]{2,3})", text)
            characters = list(dict.fromkeys(characters))
        title = parsed.get("title") if isinstance(parsed.get("title"), str) and parsed.get("title") else ""
        if not title:
            title = title_match.group(1) if title_match else (text.strip().split("。")[0][:18] or "未命名作品")
        return {
            "title": title,
            "genre": genre,
            "core_idea": str(parsed.get("core_idea") or text.strip()[:300]),
            "direction": str(parsed.get("direction") or text.strip()[:300]),
            "boundaries": [str(b) for b in boundaries][:8],
            "characters": [str(c) for c in characters][:6],
            "pov": self._detect_pov(text),
        }

    @staticmethod
    def _detect_pov(text: str) -> str:
        """只有用户明确说明时才改变视角；未说明保持第三限知。"""
        raw = text or ""
        if any(k in raw for k in ("第一人称", "以我叙述", "用我来叙述", "我用第一人称", "我叙述")):
            return "first"
        if any(k in raw for k in ("全知", "上帝视角")):
            return "third_omniscient"
        if any(k in raw for k in ("第三人称限知", "第三限知", "限知视角")):
            return "third_limited"
        return "third_limited"

    def list_books(self) -> list[dict[str, Any]]:
        rows = self.db.q("SELECT * FROM books ORDER BY updated_at DESC")
        out = []
        for row in rows:
            chapter_count = self.db.q1("SELECT COUNT(*) AS n FROM chapters WHERE book_id=?", (row["book_id"],))["n"]
            out.append({
                "book_id": row["book_id"],
                "title_working": row["title_working"],
                "genre": json_loads(row["genre_json"], []),
                "core_idea": row["core_idea"],
                "status": row["status"],
                "style_snapshot_id": row["style_snapshot_id"],
                "memory_version": row["memory_version"],
                "chapter_count": chapter_count,
                "created_at": row["created_at"],
            })
        return out

    def get_book(self, book_id: str) -> dict[str, Any]:
        row = self.db.q1("SELECT * FROM books WHERE book_id=?", (book_id,))
        if row is None:
            raise AppError("NOT_FOUND", stage="book")
        return {
            "book_id": row["book_id"],
            "title_working": row["title_working"],
            "genre": json_loads(row["genre_json"], []),
            "core_idea": row["core_idea"],
            "story_direction": row["story_direction"],
            "pov_policy": row["pov_policy"],
            "style_snapshot_id": row["style_snapshot_id"],
            "memory_version": row["memory_version"],
            "status": row["status"],
            "created_at": row["created_at"],
            "boundaries": [
                {"boundary_id": b["boundary_id"], "instruction": b["instruction"], "scope": b["scope"],
                 "active": bool(b["active"])}
                for b in self.db.q("SELECT * FROM boundaries WHERE book_id=? AND active=1", (book_id,))
            ],
            "characters": [
                {"character_id": c["character_id"], "name": c["name"],
                 "aliases": json_loads(c["aliases_json"], []), "state": json_loads(c["state_json"], {})}
                for c in self.db.q("SELECT * FROM character_states WHERE book_id=? AND status='active'", (book_id,))
            ],
        }

    # ---------- 记忆检索 ----------
    def retrieve_bundle(self, book: dict[str, Any], brief: dict[str, Any],
                        user_text: str = "") -> dict[str, Any]:
        book_id = book["book_id"]
        from .provenance import require_current
        require_current(self.db,book_id)
        boundaries = [b["instruction"] for b in self.db.q(
            "SELECT instruction FROM boundaries WHERE book_id=? AND active=1", (book_id,))]
        names = self._mentioned_names(book_id, user_text)
        names |= self._names_in_text(book_id, json.dumps(brief, ensure_ascii=False))
        terms = self._query_terms(f"{user_text}\n{json.dumps(brief, ensure_ascii=False)}")
        fact_rows = self.db.q(
            "SELECT * FROM canon_facts WHERE book_id=? AND status='active' ORDER BY created_at", (book_id,))
        locked = {"rule", "constraint", "locked", "boundary"}
        core_facts: list[dict[str, Any]] = []
        relevant_facts: list[dict[str, Any]] = []
        for row in fact_rows:
            item = self._fact_dict(row)
            blob = f"{row['subject_id']} {row['predicate']} {row['value_json']} {row['knowledge_holder'] or ''}"
            score = sum(5 for name in names if name in blob)
            score += sum(1 for term in terms if term in blob)
            if row["predicate"] in locked or row["fact_id"].startswith("lock-"):
                item["recall_reason"] = "核心锁定约束"
                core_facts.append(item)
            elif score > 0:
                item["recall_reason"] = "实体/关键词相关"
                item["relevance_score"] = score
                relevant_facts.append(item)
        relevant_facts.sort(key=lambda x: (-x["relevance_score"], x["created_at"] if "created_at" in x else ""))
        # 无召回时才用近期事实兜底；不允许固定窗口挤掉相关问题
        fallback_facts = []
        if not relevant_facts and not names:
            fallback_facts = [dict(self._fact_dict(r), recall_reason="近期事实兜底")
                              for r in fact_rows[-20:]]
        fact_budget = 40
        facts = core_facts + relevant_facts[:fact_budget] + fallback_facts
        characters = []
        for row in self.db.q("SELECT * FROM character_states WHERE book_id=? AND status='active'", (book_id,)):
            if row["name"] in names or row["character_id"] in (user_text or ""):
                characters.append({
                    "character_id": row["character_id"], "name": row["name"],
                    "aliases": json_loads(row["aliases_json"], []),
                    "state": json_loads(row["state_json"], {}), "version": row["version"],
                    "known_facts": [
                        f["fact_id"] for f in facts
                        if (f.get("knowledge_holder") or "") in (row["name"], row["character_id"])
                    ],
                })
        event_rows = self.db.q("SELECT * FROM story_events WHERE book_id=? ORDER BY created_at", (book_id,))
        relevant_events: list[dict[str, Any]] = []
        for row in event_rows:
            blob = f"{row['description']} {row['actors_json']}"
            score = sum(5 for name in names if name in blob)
            score += sum(2 for term in terms if term in blob)
            if score > 0:
                relevant_events.append({
                    "event_id": row["event_id"], "chapter_no": row["chapter_no"],
                    "description": row["description"], "actors": json_loads(row["actors_json"], []),
                    "epistemic": row["epistemic"], "evidence": json_loads(row["evidence_json"], []),
                    "relevance_score": score, "recall_reason": "实体/物件/因果关键词召回",
                })
        relevant_events.sort(key=lambda x: (-x["relevance_score"], -(x["chapter_no"] or 0)))
        summaries = [{"chapter_no": r["chapter_no"], "summary": r["summary"]} for r in self.db.q(
            "SELECT chapter_no,summary FROM recent_summaries WHERE book_id=? ORDER BY chapter_no DESC LIMIT 3",
            (book_id,))]
        last_chapter = self.db.q1(
            "SELECT chapter_no,title,body FROM chapters WHERE book_id=? ORDER BY chapter_no DESC LIMIT 1",
            (book_id,))
        tail = last_chapter["body"][-600:] if last_chapter else ""
        open_foreshadows = []
        for r in self.db.q(
                "SELECT * FROM foreshadows WHERE book_id=? AND status IN ('open','advanced')"
                " ORDER BY created_at", (book_id,)):
            blob = f"{r['label']} {r['truth']}"
            score = sum(5 for name in names if name in blob) + sum(1 for term in terms if term in blob)
            open_foreshadows.append({
                "foreshadow_id": r["foreshadow_id"], "label": r["label"], "status": r["status"],
                "truth": r["truth"], "known_by": json_loads(r["known_by_json"], []),
                "author_only": True, "evidence": json_loads(r["evidence_json"], []),
                "relevance_score": score,
                "recall_reason": "与本章实体/关键词相关" if score else "近期未收线索",
            })
        relevant_shadows = sorted([f for f in open_foreshadows if f["relevance_score"] > 0],
                                  key=lambda x: -x["relevance_score"])
        other_shadows = sorted([f for f in open_foreshadows if f["relevance_score"] == 0],
                               key=lambda x: x["label"])
        foreshadows = (relevant_shadows + other_shadows)[:10]
        corrections = [{
            "correction_id": r["correction_id"], "user_text": r["user_text"], "scope": r["target_scope"],
            "supersedes": json_loads(r["supersedes_json"], []),
        } for r in self.db.q(
            "SELECT * FROM corrections WHERE book_id=? AND status='active' ORDER BY created_at DESC LIMIT 5",
            (book_id,))]
        intents = [{"intent_id": r["intent_id"], "text": r["text"], "chapter_no": r["chapter_no"],
                    "non_canon": True} for r in self.db.q(
            "SELECT * FROM plan_intents WHERE book_id=? AND status='pending' ORDER BY created_at DESC",
            (book_id,))]
        knowledge = {}
        for row in self.db.q("SELECT * FROM character_states WHERE book_id=? AND status='active'", (book_id,)):
            holder = row["name"]
            knowledge[holder] = {
                "character_id": row["character_id"],
                # Participation is not proof of awareness (asleep, deceived, or absent from a disclosure).
                "known_event_ids": json_loads(row["state_json"], {}).get("known_event_ids", []),
                "known_fact_ids": [f["fact_id"] for f in facts
                                   if f.get("knowledge_holder") in (holder, row["character_id"])],
            }
        from .provenance import evidence_view
        evidence_rows=evidence_view(self.db,book_id)
        matched_ids={c["character_id"] for c in characters}
        evidence_rows=[r for r in evidence_rows if r["subject"] in matched_ids
                       or any(term in r["value_json"] for term in terms)]
        provenance=[{k:r[k] for k in ("memory_id","chapter_id","chapter_revision","body_hash","kind","subject","predicate","epistemic","holder","evidence")}
                    | {"value":json_loads(r["value_json"],{}),"effective_time":json_loads(r["time_json"],{})}
                    for r in evidence_rows[-20:]]
        return {
            "boundaries": boundaries,
            "core_facts": core_facts,
            "relevant_facts": relevant_facts[:fact_budget],
            "fallback_facts": fallback_facts,
            "facts": facts,
            "characters": characters,
            "story_events": relevant_events[:12],
            "recent_summaries": summaries,
            "previous_chapter_tail": tail,
            "previous_chapter_no": last_chapter["chapter_no"] if last_chapter else 0,
            "foreshadows": foreshadows,
            "corrections": corrections,
            "recent_intents": intents,
            "character_knowledge": knowledge,
            "provenance": provenance,
            "memory_version": book["memory_version"],
        }

    def _names_in_text(self, book_id: str, text: str) -> set[str]:
        return self._mentioned_names(book_id, text)

    @staticmethod
    def _query_terms(text: str) -> set[str]:
        runs = re.findall(r"[\u4e00-\u9fff]{2,}", text or "")
        stop = ("本章", "这章", "主角", "故事", "内容", "可以", "不要", "必须", "然后", "已经", "自己")
        terms: set[str] = set()
        for run in runs:
            for i in range(len(run) - 1):
                gram = run[i:i + 2]
                if gram not in stop:
                    terms.add(gram)
        return terms

    @staticmethod
    def _beat_satisfied(text: str, body: str) -> bool:
        clean = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", text or "")
        if len(clean) < 4:
            return clean and clean in body
        grams = [clean[i:i + 4] for i in range(0, len(clean) - 3, 2)]
        return any(gram in body for gram in grams)

    def sync_pending_beats(self, book_id: str, brief: dict[str, Any], chapter_no: int,
                           user_text: str = "") -> dict[str, Any]:
        """把本章必须继续的beats写入pending；用户明确取消时改为overridden。"""
        cancel = ("取消", "不用", "不要", "放弃", "改为", "不再")
        with self.db.transaction() as conn:
            if any(word in (user_text or "") for word in cancel):
                for row in conn.execute(
                        "SELECT intent_id,text FROM plan_intents WHERE book_id=? AND status='pending'",
                        (book_id,)).fetchall():
                    if sum(1 for g in self._query_terms(row["text"]) if g in user_text) >= 2:
                        conn.execute("UPDATE plan_intents SET status='overridden'"
                                     " WHERE intent_id=? AND book_id=?", (row["intent_id"], book_id))
            for item in brief.get("pending_user_beats") or []:
                text = str(item.get("description") or item.get("text") or "").strip()
                if not text:
                    continue
                existing = conn.execute(
                    "SELECT intent_id FROM plan_intents WHERE book_id=? AND text=? AND status='pending'",
                    (book_id, text)).fetchone()
                if existing:
                    continue
                conn.execute(
                    "INSERT INTO plan_intents(intent_id,book_id,chapter_no,text,non_canon,"
                    "expires_after_delivery,status,origin,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (new_id("pi"), book_id, chapter_no, text, 1, 0, "pending", "brief", now_iso()),
                )
        return {"pending": len(self.db.q("SELECT 1 FROM plan_intents WHERE book_id=? AND status='pending'",
                                         (book_id,)))}

    def _mentioned_names(self, book_id: str, text: str) -> set[str]:
        names = set()
        for row in self.db.q("SELECT name,aliases_json FROM character_states WHERE book_id=?", (book_id,)):
            if row["name"] in (text or ""):
                names.add(row["name"])
            for alias in json_loads(row["aliases_json"], []):
                if alias and alias in (text or ""):
                    names.add(row["name"])
        return names

    # ---------- 冲突/授权 ----------
    def _char_index(self, book_id: str) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        for row in self.db.q("SELECT character_id,name,aliases_json FROM character_states WHERE book_id=?",
                             (book_id,)):
            out.append((row["name"], row["character_id"]))
            for alias in json_loads(row["aliases_json"], []):
                if alias:
                    out.append((str(alias), row["character_id"]))
        return out

    @staticmethod
    def _split_clauses(text: str) -> list[str]:
        return [c.strip() for c in re.split(r"[，,。；;！？!?\n]+", text or "") if c.strip()]

    @staticmethod
    def _clauses_with_questions(text: str) -> list[tuple[str, bool]]:
        """切句并保留“是否问句”标记；问句只能询问，不能算作授权。"""
        out: list[tuple[str, bool]] = []
        for raw in re.findall(r"[^，,。；;！？!?\n]+[？?]?", text or ""):
            clause = raw.strip().rstrip("？?").strip()
            if not clause:
                continue
            question = raw.strip().endswith(("？", "?")) or any(k in clause for k in QUESTION_MARKERS)
            out.append((clause, question))
        return out

    def _named_subjects(self, text: str, index: list[tuple[str, str]]) -> set[str]:
        found = set()
        for name, cid in index:
            if name and name in (text or ""):
                found.add(cid)
        return found

    def _scan_events(self, text: str, index: list[tuple[str, str]]) -> list[dict[str, Any]]:
        """从计划/正文提取高影响事件候选；候选自身没有授权。"""
        events: list[dict[str, Any]] = []
        for event_type, words in HIGH_IMPACT.items():
            for word in words:
                cursor = 0
                while True:
                    pos = text.find(word, cursor)
                    if pos < 0:
                        break
                    cursor = pos + len(word)
                    prefix = text[max(0, pos - 8):pos]
                    subject = None
                    for name, cid in index:
                        if name and name in prefix:
                            subject = cid
                    if event_type == "death":
                        block = text[max(0, pos - 12):pos + len(word)]
                        block = block.replace("\\", "")
                        for name, cid in index:
                            if name and name in block:
                                subject = cid
                    events.append({"event_type": event_type, "subject_id": subject,
                                   "word": word, "pos": pos})
        return events

    def authorization_check(self, book: dict[str, Any], user_text: str, plan: dict[str, Any],
                            brief: dict[str, Any]) -> dict[str, Any]:
        """结构化授权：否定/条件优先，grant 必须绑定事件类型与对象，不能按词共现放行。"""
        book_id = book["book_id"]
        index = self._char_index(book_id)
        chapter_no = int(book["memory_version"] or 0) + 1
        grants: list[dict[str, Any]] = []
        global_denies: set[str] = set()
        denied_subjects: dict[str, set[str]] = {}
        rejected_grants: list[dict[str, Any]] = []
        for clause, question in self._clauses_with_questions(user_text):
            negated = any(k in clause for k in NEGATORS)
            conditional = any(k in clause for k in CONDITIONALS)
            for event_type, words in HIGH_IMPACT.items():
                if not any(w in clause for w in words):
                    continue
                subjects = self._named_subjects(clause, index)
                if negated or conditional or question:
                    if subjects:
                        denied_subjects.setdefault(event_type, set()).update(subjects)
                    else:
                        global_denies.add(event_type)
                    continue
                if any(k in clause for k in ALLOW_MARKERS) and subjects:
                    grants.append({"event_type": event_type, "subjects": subjects,
                                   "source": "user_text", "scope": "chapter",
                                   "expires_chapter": chapter_no})
            if "死" in clause and (negated or conditional or question) and "death" not in global_denies:
                subjects = self._named_subjects(clause, index)
                if subjects:
                    denied_subjects.setdefault("death", set()).update(subjects)
                else:
                    global_denies.add("death")
            if any(k in clause for k in ("活着", "必须活", "不死")) and "death" not in global_denies:
                subjects = self._named_subjects(clause, index)
                if subjects:
                    denied_subjects.setdefault("death", set()).update(subjects)
        for event in brief.get("authorizations", []) or []:
            if not isinstance(event, dict):
                continue
            event_type = str(event.get("event_type") or "")
            if event_type not in HIGH_IMPACT:
                continue
            targets = [str(t) for t in (event.get("target_ids") or []) if str(t).strip()]
            span = event.get("user_evidence") if isinstance(event.get("user_evidence"), dict) else {}
            start, end = int(span.get("start") or 0), int(span.get("end") or 0)
            evidence_text = user_text[start:end] if 0 <= start < end <= len(user_text) else ""
            subjects = set()
            global_scope = False
            mismatch: list[str] = []
            for target in targets:
                resolved = {cid for name, cid in index if name == target or cid == target}
                if resolved:
                    names = {name for name, cid in index if cid in resolved}
                    if evidence_text and target not in evidence_text \
                            and not any(name in evidence_text for name in names):
                        mismatch.append(target)
                    else:
                        subjects.update(resolved)
                elif target in ("book", "all_characters", "all_major"):
                    global_scope = True
                else:
                    subjects.add(target)
            if mismatch:
                # 模型把授权扩到用户没说过的人物：该目标作废，不得借用别人的原话授权
                rejected_grants.append({"event_type": event_type, "targets": mismatch,
                                        "reason": "授权目标未出现在用户授权证据中（模型不得自授）"})
                continue
            if not event.get("active", True):
                # 撤回的授权立即失效：只能撤销权限，不能反过来继续放行死亡/巨变
                if subjects:
                    denied_subjects.setdefault(event_type, set()).update(subjects)
                else:
                    global_denies.add(event_type)
                continue
            grants.append({"event_type": event_type, "subjects": subjects, "global": global_scope,
                           "source": "brief", "verified": bool(evidence_text),
                           "scope": "chapter", "expires_chapter": chapter_no})
        authorized_types = {g["event_type"] for g in grants if g["event_type"] not in global_denies}
        subject_names = {cid: name for name, cid in index}
        grants_payload = [{
            "event_type": g["event_type"],
            "subject_ids": sorted(g.get("subjects") or []),
            "subject_names": sorted({subject_names.get(s, s) for s in (g.get("subjects") or [])}),
            "global": bool(g.get("global")),
        } for g in grants]
        denied_payload = {event_type: sorted({subject_names.get(s, s) for s in ids})
                          for event_type, ids in denied_subjects.items()}
        scope_payload = {
            "grants": grants_payload,
            "global_denies": sorted(global_denies),
            "denied_subjects": denied_payload,
            "rejected_grants": rejected_grants,
            "character_names": sorted({name for name, _cid in index if name}),
        }
        plan_text = json_dumps(plan)
        denies = {"global": sorted(global_denies),
                  "subjects": {k: sorted(v) for k, v in denied_subjects.items()}}
        unauthorized: list[dict[str, Any]] = []
        for event in self._scan_events(plan_text, index):
            verdict = match_authorization({**event, "chapter_no": chapter_no}, grants, denies)
            if verdict != "allow":
                unauthorized.append(event)
        assumptions: list[str] = []
        if unauthorized:
            # 只改未获授权的具体出现位置：同词但属于已授权人物的写法不能被连带降级
            cuts: list[tuple[int, str, str]] = []
            for event in unauthorized:
                event_type = event["event_type"]
                target, _phrases = DOWNGRADE[event_type]
                cuts.append((int(event.get("pos") or 0), str(event.get("word") or ""), target))
                assumptions.append(f"计划中的高影响事件“{event_type}”未获本章授权，已自动改为低影响写法")
            for pos, word, target in sorted(cuts, reverse=True):
                if word and 0 <= pos <= len(plan_text) and plan_text[pos:pos + len(word)] == word:
                    plan_text = plan_text[:pos] + target + plan_text[pos + len(word):]
            return {"decision": "downgrade", "authorized": sorted(authorized_types),
                    "assumptions": assumptions, "plan_text": plan_text, **scope_payload}
        # 已死亡角色无说明登场 → 重大歧义
        dead_chars = [f for f in self.db.q(
            "SELECT subject_id,value_json FROM canon_facts WHERE book_id=? AND status='active' AND predicate='condition'",
            (book_id,)) if "死亡" in (json_loads(f["value_json"], {}) or {}).get("status", "")]
        if dead_chars:
            for char in dead_chars:
                name_row = self.db.q1("SELECT name FROM character_states WHERE character_id=?",
                                      (char["subject_id"],))
                name = name_row["name"] if name_row else ""
                if name and name in user_text and not any(k in user_text for k in ("假死", "更正", "复活", "没死")):
                    return {
                        "decision": "clarify",
                        "authorized": sorted(authorized_types),
                        "question": {
                            "question_id": new_id("q"),
                            "text": f"上一章已确认{name}死亡，但本次指引暗示其现实登场。这是“假死/更正”，还是另一段回忆或误传？",
                            "options": ["更正：之前是假死，现实登场", "不是现实登场（回忆/误传/梦境）"],
                        },
                        "assumptions": assumptions,
                        **scope_payload,
                    }
        return {"decision": "proceed", "authorized": sorted(authorized_types), "assumptions": assumptions,
                **scope_payload}

    # ---------- 抽取验证 ----------
    @staticmethod
    def _normalized_locate(body: str, text: str) -> tuple[int, int] | None:
        """忽略引号字形与空白后再定位；仅用于抵消模型改写标点，不抵消实词差异。"""
        def norm(ch: str) -> str:
            if ch in "\u201c\u201d\u2018\u2019\u300c\u300d\u300e\u300f\u0022\u0027":
                return '"'
            return "" if ch.isspace() else ch

        key = "".join(norm(c) for c in text)
        if not key:
            return None
        chars: list[str] = []
        idx: list[int] = []
        for i, ch in enumerate(body):
            n = norm(ch)
            if n:
                chars.append(n)
                idx.append(i)
        norm_body = "".join(chars)
        pos = norm_body.find(key)
        if pos < 0 or norm_body.find(key, pos + 1) >= 0:
            # 找不到或存在多处，均不猜
            return None
        return idx[pos], idx[pos + len(key) - 1] + 1

    def _locate_evidence(self, body: str, ev: Any) -> dict[str, Any] | None:
        """证据必须与最终正文精确对应；允许唯一出现时纠正错误偏移，不猜同词。"""
        if not isinstance(ev, dict):
            return None
        text = str(ev.get("text") or "")
        if not text:
            return None
        start = int(ev.get("start") or 0)
        end = int(ev.get("end") or 0)
        if 0 <= start <= len(body) and end > start and body[start:end] == text:
            return evidence_span("chapter", "", "", start, end)
        if body.count(text) == 1:
            pos = body.find(text)
            return evidence_span("chapter", "", "", pos, pos + len(text))
        located = self._normalized_locate(body, text)
        if located is not None:
            return evidence_span("chapter", "", "", located[0], located[1])
        return self._common_span_locate(body, text)

    @staticmethod
    def _common_span_locate(body: str, text: str, min_chars: int = 10) -> dict[str, Any] | None:
        """模型把主语/代词改写时，仍需至少 10 字连续原文且全书唯一，才认作证据。"""
        match = SequenceMatcher(None, text, body, autojunk=False).find_longest_match(
            0, len(text), 0, len(body))
        if match.size < min_chars:
            return None
        block = body[match.b:match.b + match.size]
        if body.count(block) != 1:
            return None
        return evidence_span("chapter", "", "", match.b, match.b + match.size)

    @staticmethod
    def _support_tokens(value: str) -> list[str]:
        """把断言值拆成可供正文核对的词；地点值去掉“在/到/去”等介词。"""
        text = value.strip()
        if not text:
            return []
        tokens = [text]
        core = text
        for prefix in ("前往", "抵达", "来到", "回到", "赶往", "走到", "赶到", "走进",
                       "住进", "搬进", "在", "于", "到", "去"):
            if core.startswith(prefix) and len(core) > len(prefix):
                core = core[len(prefix):]
                break
        if core and core != text:
            tokens.append(core)
        if any(k in text for k in ("死亡", "死", "牺牲", "去世", "毙命", "丧命")):
            tokens.extend(DEATH_WORDS)
            tokens.append("死")
        if isinstance(tokens, list):
            cleaned = []
            for token in tokens:
                token = token.strip()
                if token and token not in cleaned:
                    cleaned.append(token)
            return cleaned
        return tokens

    @staticmethod
    def _support_verdict(value: Any, evidence_text: str,
                         epistemic: str = "objective") -> dict[str, Any]:
        """返回 {supported, reason, matched}；否定/模态/未遂不构成肯定事实。

        主观认知（梦/传闻/相信）允许模态证据，但仍不得用否定陈述冒充肯定。
        """
        if isinstance(value, dict):
            if not value:
                return {"supported": True, "reason": "空断言无需证据", "matched": None}
            details = [StoryMemory._support_verdict(v, evidence_text, epistemic) for v in value.values()]
            ok = all(d["supported"] for d in details)
            reason = "；".join(d["reason"] for d in details if not d["supported"]) or "全部字段有证据"
            return {"supported": ok, "reason": reason, "matched": None}
        if isinstance(value, list):
            if not value:
                return {"supported": True, "reason": "空断言无需证据", "matched": None}
            details = [StoryMemory._support_verdict(v, evidence_text, epistemic) for v in value]
            ok = all(d["supported"] for d in details)
            reason = "；".join(d["reason"] for d in details if not d["supported"]) or "全部条目有证据"
            return {"supported": ok, "reason": reason, "matched": None}
        if not isinstance(value, str):
            return {"supported": True, "reason": "非文本断言无需语义核对", "matched": None}
        tokens = StoryMemory._support_tokens(value)
        if not tokens:
            return {"supported": True, "reason": "空断言无需证据", "matched": None}
        good = affirmed(evidence_text, tokens)
        # 否定/模态/未遂/反事实均不算肯定证据
        bad = disaffirmed(evidence_text, tokens)
        if good:
            return {"supported": True, "reason": "正文有肯定证据",
                    "matched": {"token": good[0]["token"], "start": good[0]["start"],
                                "end": good[0]["end"]}}
        if bad and epistemic not in SUBJECTIVE_EPISTEMICS:
            kind = {"negated": "否定", "modal": "模态/梦境/未遂/条件"}.get(bad[0]["polarity"],
                                                                       bad[0]["polarity"])
            return {"supported": False,
                    "reason": f"正文只有{kind}表述“{bad[0]['text']}”，不构成肯定事实",
                    "matched": {"token": bad[0]["token"], "start": bad[0]["start"],
                                "end": bad[0]["end"], "polarity": bad[0]["polarity"]}}
        if epistemic in SUBJECTIVE_EPISTEMICS and bad:
            # 主观差量：模态出现可接受，但纯否定仍不可
            modal = [o for o in bad if o["polarity"] == "modal"]
            if modal:
                return {"supported": True, "reason": "梦境/传闻/主观认知证据",
                        "matched": {"token": modal[0]["token"], "start": modal[0]["start"],
                                    "end": modal[0]["end"], "polarity": "modal"}}
        return {"supported": False, "reason": "正文无该断言的可核对线索", "matched": None}

    @staticmethod
    def _value_supported(value: Any, evidence_text: str,
                         epistemic: str = "objective") -> bool:
        return StoryMemory._support_verdict(value, evidence_text, epistemic)["supported"]

    _SENTENCE_BREAKS = "。！？!?；;\n"

    def _grounded_event_text(self, body: str, located: list[dict[str, Any]]) -> str:
        """事件描述无法整体核实时，用模型自己定位的正文原句作为事件文本。

        只接受完整、唯一、含具体动作且非否定/模态的原句；否则不猜。
        """
        best = ""
        for span in located:
            start, end = span["start"], span["end"]
            left = max((body.rfind(ch, 0, start) for ch in self._SENTENCE_BREAKS), default=-1) + 1
            rights = [body.find(ch, end) for ch in self._SENTENCE_BREAKS]
            rights = [pos for pos in rights if pos >= 0]
            right = min(rights) + 1 if rights else len(body)
            text = body[left:right].strip()
            if len(text) < 6 or len(text) > 120:
                continue
            if not any(action in text for action in EVENT_ACTIONS):
                continue
            if NEGATION_RE.search(text) or MODAL_RE.search(text):
                continue
            if body.count(text) != 1:
                continue
            if len(text) >= len(best):
                best = text
        return best

    @staticmethod
    def _actor_name(value: Any) -> str:
        """actors/subject_name 可能是 {role,name} 对象，只取其中的名字。"""
        if isinstance(value, dict):
            return str(value.get("name") or value.get("role") or "").strip()
        return str(value or "").strip()

    @staticmethod
    def _value_kind(value: Any) -> str:
        if value is None:
            return "null"
        if isinstance(value, bool):
            return "boolean"
        if isinstance(value, int):
            return "integer"
        if isinstance(value, float):
            return "number"
        if isinstance(value, str):
            return "string"
        if isinstance(value, list):
            return "list"
        return "object"

    def _delta_claim_specs(self, entity: str, op: dict[str, Any], after: dict[str, Any],
                           subject_name: str, row: Any,
                           id_to_name: dict[str, str],
                           context: dict[str, Any] | None = None,
                           name_to_id: dict[str, str] | None = None,
                           aliases_by_id: dict[str, list[str]] | None = None) -> list[dict[str, Any]]:
        """把差量值拆成完整命题（含时间/角色/类型/来源），字段存在不等于被正文使用。"""
        ctx = context or {}
        name_to_id = name_to_id or {}
        aliases_by_id = aliases_by_id or {}
        epistemic = str(op.get("epistemic") or "objective")
        holder = op.get("knowledge_holder") or after.get("knowledge_holder")
        holder = name_to_id.get(holder,holder) if holder else None
        specs: list[dict[str, Any]] = []
        raw_time = op.get("effective_at") if isinstance(op.get("effective_at"), dict) else {}
        chapter_no = int(raw_time.get("chapter_no") or raw_time.get("chapter_order")
                         or ctx.get("chapter_no") or 1)
        scene_order = raw_time.get("scene_order")
        declared_scope = raw_time.get("scope") if raw_time.get("scope") in TIME_SCOPES else None
        scene_id = op.get("scene_id") or (f"scene-{scene_order}" if scene_order else ctx.get("scene_id"))
        event_sequence = int(raw_time.get("sequence") or 0)
        label = raw_time.get("story_time_label") or ctx.get("time_label")
        source = {"entity_type": entity, "op": str(op.get("op") or "update"),
                  "target_id": str(op.get("target_id") or ""),
                  "before_version": op.get("before_version")}

        def time_for(scene_event: bool) -> dict[str, Any]:
            chosen = declared_scope or ("scene_event" if scene_event else "chapter_end")
            return {"scope": chosen, "chapter_no": chapter_no, "scene_id": scene_id,
                    "event_id": ((op.get("event_id") or f"event-{event_sequence or 1}")
                                 if chosen == "scene_event" else op.get("event_id")),
                    "label": label or ("事件" if chosen == "scene_event" else "章末")}

        def add(predicate: str, value: Any, *, subject_id: str = "", subject: str = "",
                roles: dict[str, Any] | None = None, scene_event: bool = False) -> None:
            sid = subject_id or name_to_id.get(subject_name) or subject_name or "book"
            sname = subject or id_to_name.get(sid) or ""
            if not sname and subject_id == "book":
                sname = "本书"
            roles = roles or {"agent_id": sid, "patient_id": None, "object_ids": []}
            specs.append({
                "subject_name": sname, "subject_id": sid,
                "subject_aliases": list(aliases_by_id.get(sid) or []),
                "predicate": predicate, "value": value,
                "epistemic": epistemic, "knowledge_holder": holder,
                "typed_value": {"kind": self._value_kind(value), "value": value},
                "relation": {"predicate": predicate,
                             "agent_id": roles.get("agent_id"),
                             "patient_id": roles.get("patient_id"),
                             "object_ids": list(roles.get("object_ids") or []),
                             "property_path": [predicate]},
                "effective_time": time_for(scene_event),
                "source_operation": dict(source),
            })

        def flatten(predicate: str, value: Any, **kwargs: Any) -> None:
            if isinstance(value, dict):
                for key, item in value.items():
                    flatten(str(key), item, **kwargs)
            elif isinstance(value, list):
                for item in value:
                    flatten(predicate, item, **kwargs)
            elif value not in (None, "", [], {}):
                add(predicate, value, **kwargs)

        if entity == "character_state":
            payload = after.get("state") if isinstance(after.get("state"), dict) else after
            for key, value in payload.items():
                flatten(str(key), value)
        elif entity == "canon_fact":
            predicate = str(row["predicate"]) if row is not None else str(after.get("predicate") or op.get("predicate") or "fact")
            subject_id = str(row["subject_id"]) if row is not None else str(after.get("subject_id") or op.get("subject_id") or "")
            flatten(predicate, after.get("value", after), subject_id=subject_id,
                    subject=("本书" if subject_id == "book" else str(after.get("subject_name") or subject_name)))
        elif entity == "story_event":
            actors = [self._actor_name(a) for a in (after.get("actors") or op.get("actors") or [])]
            actors = [a for a in actors if a]
            actor_ids = [name_to_id.get(a, a) for a in actors]
            roles = {"agent_id": actor_ids[0] if actor_ids else None,
                     "patient_id": actor_ids[1] if len(actor_ids) > 1 else None,
                     "object_ids": actor_ids[2:]}
            add("event", after.get("description") or op.get("description") or after,
                subject_id=actor_ids[0] if actor_ids else "", subject=actors[0] if actors else "",
                roles=roles, scene_event=True)
        elif entity == "recent_summary":
            add("summary", after.get("summary") or after.get("description") or after)
        elif entity == "foreshadow":
            add("foreshadow", after.get("truth") or after.get("label") or after,
                subject_id=str(after.get("subject") or op.get("subject_id") or ""))
        return specs

    def validate_delta(self, body: str, delta: dict[str, Any],
                       character_map: dict[str, str] | None = None,
                       verifier: Any | None = None,
                       required_unknowns: list[Any] | None = None) -> dict[str, Any]:
        """prepare → 独立语义核查 → finalize。

        verifier 为 None 时只做结构/证据预检并 fail closed，不签发 verified；
        服务路径必须传入独立核查回调。
        required_unknowns 给出上一次遗留的 critical_unknowns：每个 unknown_id 必须在本次
        critical_unknown_resolutions 中逐条 resolved 且附可定位证据，否则继续阻断，
        不允许靠省略该 ID 或给一条被拒操作来“消失即解决”。
        """
        operations = delta.get("operations") or []
        if not isinstance(operations, list):
            raise AppError("MEMORY_EVIDENCE_INVALID", stage="extract", message="记忆差量结构不合法")
        book_id = str(delta.get("book_id") or "")
        char_rows = self.db.q("SELECT character_id,name,aliases_json FROM character_states WHERE book_id=?",
                              (book_id,)) if book_id else []
        if book_id:
            registered={r["character_id"] for r in char_rows}
            char_rows=list(char_rows)+[r for r in self.db.q("SELECT entity_id AS character_id,name,aliases_json FROM story_entities WHERE book_id=? AND status='active'",(book_id,)) if r["character_id"] not in registered]
        id_to_name: dict[str, str] = {}
        name_to_id: dict[str, str] = {}
        aliases_by_id: dict[str, list[str]] = {}
        all_names: list[str] = []
        entities: list[dict[str, Any]] = []
        for row in char_rows:
            character_id = str(row["character_id"])
            character_name = str(row["name"])
            id_to_name[character_id] = character_name
            name_to_id[character_name] = character_id
            all_names.append(character_name)
            aliases = [str(alias) for alias in json_loads(row["aliases_json"], []) if alias]
            aliases_by_id[character_id] = aliases
            all_names.extend(aliases)
            for alias in aliases:
                name_to_id.setdefault(alias, character_id)
            entities.append({"id": character_id, "name": character_name, "aliases": aliases})
        claim_context = {
            "book_id": book_id,
            "chapter_no": int(delta.get("chapter_no") or delta.get("chapter_order") or 1),
            "scene_id": delta.get("scene_id"),
            "time_label": delta.get("story_time_label"),
        }
        prepared: list[dict[str, Any]] = []
        rejected = []
        allowed_entities = {"canon_fact", "character_state", "story_event", "foreshadow",
                           "recent_summary", "pending_user_beat"}
        allowed_ops = {"add", "update", "supersede", "resolve"}
        body_hash = sha256_text(body)
        artifact_id = f"draft-{body_hash[:12]}"
        for op in operations:
            if not isinstance(op, dict) or op.get("entity_type") not in allowed_entities:
                rejected.append({"reason": "未知实体类型，只能用 canon_fact/character_state/story_event/"
                                          "foreshadow/recent_summary/pending_user_beat；人物状态用 character_state，"
                                          "事件用 story_event", "op": op})
                continue
            entity = op["entity_type"]
            target = str(op.get("target_id") or "")
            before_version = op.get("before_version")
            op_kind = str(op.get("op") or "update")
            if op_kind not in allowed_ops:
                rejected.append({"reason": f"非法操作 {op_kind}，只能用 add/update/supersede/resolve",
                                 "op": op})
                continue
            if op_kind == "resolve" and entity not in ("foreshadow", "pending_user_beat"):
                rejected.append({"reason": "resolve 只能用于 foreshadow 或 pending_user_beat",
                                 "op": op})
                continue
            # 对象归属与版本
            row = None
            if entity in ("character_state", "canon_fact"):
                table = "character_states" if entity == "character_state" else "canon_facts"
                key = "character_id" if entity == "character_state" else "fact_id"
                row = self.db.q1(f"SELECT * FROM {table} WHERE {key}=? AND book_id=?",
                                 (target, book_id)) if target else None
                if row is not None:
                    if op_kind in ("update", "supersede"):
                        if before_version is None or not str(before_version).isdigit():
                            rejected.append({"reason": "更新缺少精确 before_version", "op": op})
                            continue
                        if int(before_version) != int(row["version"]):
                            rejected.append({"reason": f"before_version {before_version} 与当前 {row['version']} 不一致",
                                             "op": op})
                            continue
                elif op_kind in ("update", "supersede"):
                    rejected.append({"reason": "更新目标不存在（未注册实体）", "op": op})
                    continue
                if op_kind == "add" and row is not None:
                    rejected.append({"reason": "新增目标已存在", "op": op})
                    continue
            elif entity == "story_event" and book_id and target:
                other = self.db.q1("SELECT book_id FROM story_events WHERE event_id=? AND book_id!=?",
                                   (target, book_id))
                if other is not None:
                    # 同ID跨书允许并存；不得覆盖另一本书
                    op = dict(op)
                    op["target_id"] = f"{target}@{book_id}"
            # 证据定位
            evidence = op.get("evidence") or []
            located: list[dict[str, Any]] = []
            for ev in evidence:
                span = self._locate_evidence(body, ev)
                if span is not None:
                    span["artifact_id"] = artifact_id
                    span["artifact_hash"] = body_hash
                    located.append(span)
            if not located:
                rejected.append({"reason": "证据无法精确定位到最终正文", "op": op})
                continue
            # 语义支持门（只对事实/状态的值）
            after = op.get("after") or {}
            if not isinstance(after, dict):
                # 模型有时把 after 直接写成字符串；按实体类型包成合法字段
                text_value = after if isinstance(after, str) else str(after)
                if entity in ("character_state", "canon_fact"):
                    rejected.append({"reason": "after 必须是对象（character_state 用 state，canon_fact 用 value）",
                                     "op": op})
                    continue
                field = {"recent_summary": "summary", "pending_user_beat": "text",
                         "foreshadow": "label", "story_event": "description"}.get(entity, "description")
                after = {field: text_value}
            evidence_text = "".join(body[s["start"]:s["end"]] for s in located)
            epistemic = str(op.get("epistemic") or "objective")
            if entity=="canon_fact":
                conflicts=[key for key in ("subject_id","predicate","knowledge_holder")
                           if key in op and key in after and op[key]!=after[key]]
                if row is not None:
                    conflicts += [key for key in ("subject_id","predicate") if key in after and after[key]!=row[key]]
                if conflicts:
                    rejected.append({"reason":"事实主体/属性元数据不一致，不能覆盖另一条事实："+",".join(conflicts),"op":op})
                    continue
            if entity == "character_state" and epistemic in SUBJECTIVE_EPISTEMICS:
                rejected.append({"reason": "梦/传闻/主观认知差量不得写入现实角色状态；"
                                          "应作为带 holder 的认知事实", "op": op})
                continue
            if (entity == "canon_fact" and row is not None and row["epistemic"] == "objective"
                    and epistemic != "objective"):
                rejected.append({"reason": "认知/计划/否定事实不能覆盖已有客观事实；应另建带认知层级的事实", "op": op})
                continue
            if entity == "character_state":
                subject_name = str(row["name"]) if row is not None else str(op.get("subject_name") or "")
            elif entity == "canon_fact":
                subject_id = str(row["subject_id"]) if row is not None else str(after.get("subject_id") or op.get("subject_id") or "")
                subject_name = id_to_name.get(subject_id, "" if subject_id == "book" else str(after.get("subject_name") or op.get("subject_name") or subject_id))
            else:
                subject_name = self._actor_name(op.get("subject_name"))
            claims = self._delta_claim_specs(entity, op, after, subject_name, row, id_to_name,
                                             claim_context, name_to_id, aliases_by_id)
            candidates: list[dict[str, Any]] = []
            failure: dict[str, Any] | None = None
            base_id = f"cl-{len(prepared) + 1}"
            for j, spec in enumerate(claims, start=1):
                verdict = claim_verdict(body, spec, all_names)
                candidates.append({**spec, "claim_id": f"{base_id}-{j}",
                                   "candidate_status": verdict["status"],
                                   "candidate_reason": verdict["reason"],
                                   "program_evidence": verdict.get("evidence")})
                if verdict["status"] != "supported" and failure is None:
                    failure = {"claim": spec, "reason": verdict["reason"],
                               "status": verdict["status"],
                               "coverage": verdict.get("coverage"),
                               "support": (verdict.get("evidence") or [None])[0]}
            grounded = ""
            if failure is not None and entity == "story_event" \
                    and failure["status"] != "contradicted" \
                    and float(failure.get("coverage") or 0) > 0:
                # 事件描述是概括时，退回到模型自己定位的正文原句；事实/状态不做这种回退。
                grounded = self._grounded_event_text(body, located)
                if grounded and grounded != str(after.get("description") or ""):
                    alt = dict(after)
                    alt["description"] = grounded
                    alt_claims = self._delta_claim_specs(entity, op, alt, subject_name, row,
                                                         id_to_name, claim_context, name_to_id,
                                                         aliases_by_id)
                    if all(claim_verdict(body, s, all_names)["status"] == "supported"
                           for s in alt_claims):
                        after = alt
                        candidates = []
                        for j, spec in enumerate(alt_claims, start=1):
                            verdict = claim_verdict(body, spec, all_names)
                            candidates.append({**spec, "claim_id": f"{base_id}-{j}",
                                               "candidate_status": verdict["status"],
                                               "candidate_reason": verdict["reason"]})
                        failure = None
                    else:
                        grounded = ""
            # 程序预检只登记候选，不签发 verified；是否成立交给独立语义核查。
            prepared_op = dict(op)
            prepared_op["after"] = after
            prepared_op["evidence"] = located
            prepared_op["validation"] = "proposed"
            prepared_op["description_source"] = "chapter_body" if grounded else "model"
            prepared_op.setdefault("before_version", before_version)
            prepared_op.setdefault("epistemic", "objective")
            raw_time = prepared_op.get("effective_at") if isinstance(prepared_op.get("effective_at"), dict) else {}
            prepared_op["effective_at"] = {
                "chapter_no": int(raw_time.get("chapter_no") or raw_time.get("chapter_order") or claim_context["chapter_no"]),
                "scene_order": int(raw_time.get("scene_order") or 0),
                "sequence": int(raw_time.get("sequence") or 0),
                "story_time_label": raw_time.get("story_time_label"),
            }
            prepared_op["_claims"] = candidates
            prepared_op["_book_id"] = book_id
            prepared_op["_entities"] = entities
            prepared_op["_critical"] = entity in ("character_state", "canon_fact") or \
                bool(op.get("critical"))
            prepared.append(prepared_op)
        result = self._finalize_prepared(body, prepared, rejected, verifier)
        # 模型抽取阶段自报的关键未知项同样阻断：定向核查后仍自报则视为未解决。
        declared = [{**(u if isinstance(u, dict) else {}),"unknown_id": f"declared-{i + 1}",
                     "reason": (u.get("reason") if isinstance(u, dict) else str(u)),"source": "model"}
                    for i, u in enumerate(delta.get("critical_unknowns") or []) if u]
        from .extraction_contract import uncertainty_satisfied
        resolved=[u for u in declared if uncertainty_satisfied(u,result['operations'])]
        if resolved:
            self.db.audit('extraction_uncertainty_resolved',{'body_hash':sha256_text(body),
                'unknowns':resolved,'basis':'Referenced operations independently supported; no mystery answer inferred'},book_id)
        result['resolved_declared_unknowns']=resolved
        declared=[u for u in declared if u not in resolved]
        result["critical_unknowns"] = declared + list(result.get("critical_unknowns") or [])
        if required_unknowns:
            result["critical_unknowns"] = self._merge_required_unknowns(
                body, delta, result, required_unknowns)
        return result

    def _merge_required_unknowns(self, body: str, delta: dict[str, Any],
                                 result: dict[str, Any],
                                 required: list[Any]) -> list[dict[str, Any]]:
        """定向重抽取的逐 ID 解决契约；只认可定位证据与已验证操作。"""
        resolutions = delta.get("critical_unknown_resolutions")
        by_id: dict[str, dict[str, Any]] = {}
        if isinstance(resolutions, list):
            for item in resolutions:
                if isinstance(item, dict) and str(item.get("unknown_id") or ""):
                    by_id[str(item["unknown_id"])] = item
        verified_keys = {self._op_key(op) for op in (result.get("operations") or [])}
        out = list(result.get("critical_unknowns") or [])
        for raw in required:
            entry = dict(raw) if isinstance(raw, dict) else {"unknown_id": str(raw), "reason": str(raw)}
            from .extraction_contract import uncertainty_satisfied
            if uncertainty_satisfied(entry,result.get('operations') or []):
                continue
            uid = str(entry.get("unknown_id") or "")
            resolution = by_id.get(uid)
            problem = ""
            if resolution is None:
                problem = "定向核查未返回该 unknown_id 的解决结果"
            elif str(resolution.get("status") or "") != "resolved":
                problem = str(resolution.get("reason") or "定向核查仍标记为 remaining")
            elif not self._locate_evidence(body, (resolution.get("evidence") or [None])[0]):
                problem = "解决结果缺少可定位到最终正文的证据"
            elif str(entry.get("target_key") or "") not in verified_keys:
                problem = "解决结果对应的操作仍被拒绝或缺失，不能视为已解决"
            if problem:
                out.append({**entry, "reason": problem, "resolution_status": "remaining"})
        return out

    def _finalize_prepared(self, body: str, prepared: list[dict[str, Any]],
                           rejected: list[dict[str, Any]],
                           verifier: Any | None) -> dict[str, Any]:
        """把独立核查结果并入操作；缺结果、缺覆盖或非 supported 一律拒绝（fail closed）。"""
        requests: list[dict[str, Any]] = []
        request_ids: set[str] = set()
        invalid: set[int] = set()
        for index, op in enumerate(prepared, start=1):
            payloads: list[tuple[dict[str, Any], dict[str, Any]]] = []
            for candidate in op["_claims"]:
                source = dict(candidate.get("source_operation") or {})
                if not str(source.get("target_id") or "").strip():
                    # 新建实体的最终 ID 在提交时才生成；主张里用稳定占位，不写空 target
                    source["target_id"] = (f"new-{source.get('entity_type') or op.get('entity_type')}"
                                           f"-{index}")
                data = {
                    "contract_version": CONTRACT_VERSION,
                    "claim_id": candidate["claim_id"],
                    "operation_id": f"op-{index}",
                    "book_id": op.get("_book_id") or "book-legacy",
                    "subject": {
                        "id": candidate["subject_id"],
                        "name": candidate["subject_name"] or candidate["subject_id"],
                        "aliases": list(candidate.get("subject_aliases") or []),
                    },
                    "relation": candidate["relation"],
                    "typed_value": candidate["typed_value"],
                    "epistemic": candidate.get("epistemic") or "objective",
                    "holder_id": candidate.get("knowledge_holder"),
                    "effective_time": candidate["effective_time"],
                    "critical": bool(op.get("_critical")),
                    "source_operation": source,
                }
                try:
                    payload=serialize_claim(validate_claim(data))
                    # Content-addressed IDs prevent independent extraction/repair batches
                    # from reusing ordinal cl-1-1 for different semantic claims.
                    payload['claim_id']='cl-'+sha256_text(json_dumps({k:v for k,v in payload.items() if k!='claim_id'}))[:24]
                    candidate['claim_id']=payload['claim_id']
                    payloads.append((payload, candidate))
                except ClaimSchemaInvalid as exc:
                    invalid.add(index)
                    rejected.append({"reason": f"{exc.code}: {exc.path} {exc.message}",
                                     "op": self._public_op(op), "claim_status": "invalid"})
                    payloads = []
                    break
            for payload, candidate in payloads:
                if payload['claim_id'] in request_ids:
                    continue  # Identical claims inside one operation need one independent verdict.
                request_ids.add(payload['claim_id'])
                requests.append({
                    **payload,
                    "entities": op.get("_entities") or [],
                    "candidate_status": candidate.get("candidate_status"),
                    "candidate_reason": candidate.get("candidate_reason"),
                    "candidate_evidence": candidate.get("program_evidence") or [],
                })
            op['_claims']=list({c['claim_id']:c for c in op['_claims']}.values())
        critical_unknowns: list[Any] = []
        if verifier is None:
            for op in prepared:
                bad = next((c for c in op["_claims"] if c.get("candidate_status") != "supported"),
                           None)
                reason = "缺少独立语义核查结果（fail closed）"
                if bad is not None:
                    reason += "：" + str(bad.get("candidate_reason") or "")
                rejected.append({"reason": reason, "op": self._public_op(op),
                                 "claim_status": (bad or {}).get("candidate_status")})
            return {"operations": [], "rejected": rejected, "critical_unknowns": []}
        try:
            verdicts = verifier(requests) or {}
        except AppError:
            raise
        except Exception:
            verdicts = {}  # 核查通道故障一律按未覆盖处理，fail closed
        results = verdicts.get("claims") if isinstance(verdicts, dict) else None
        results = results if isinstance(results, dict) else {}
        body_hash = sha256_text(body)
        artifact_id = f"draft-{body_hash[:12]}"

        def _contract_span(ev: Any) -> Any:
            if not isinstance(ev, dict):
                return ev
            if ev.get("artifact_type"):
                return ev
            return evidence_span("chapter", artifact_id, body_hash,
                                 ev.get("start") or 0, ev.get("end") or 0)
        valid_ops: list[dict[str, Any]] = []
        for index, op in enumerate(prepared, start=1):
            if index in invalid:
                continue
            missing = [c["claim_id"] for c in op["_claims"]
                       if str(c["claim_id"]) not in results]
            unsupported = [results[str(c["claim_id"])] for c in op["_claims"]
                           if str(c["claim_id"]) in results
                           and str(results[str(c["claim_id"])].get("status")) != "supported"]
            problem = None
            if missing:
                problem = {"reason": "独立核查未覆盖全部命题：" + "、".join(missing),
                           "status": "unknown", "claim_ids": missing}
            elif unsupported:
                first = unsupported[0]
                problem = {"reason": str(first.get("reason") or "独立核查未支持该命题"),
                           "status": str(first.get("status") or "unknown"),
                           "claim_ids": [str(first.get("claim_id") or "")],
                           "evidence": first.get("evidence") or []}
            if problem is not None:
                rejected.append({"reason": problem["reason"], "op": self._public_op(op),
                                 "claim_status": problem["status"], "claim": problem.get("claim_ids"),
                                 "support": (problem.get("evidence") or [None])[0]})
                if problem["status"] == "unknown" and op.get("_critical"):
                    for cid in problem["claim_ids"]:
                        critical_unknowns.append({
                            "unknown_id": str(cid),
                            "reason": problem["reason"],
                            "target_key": self._op_key(op),
                            "source": "verifier",
                        })
                continue
            final = self._public_op(op)
            final["validation"] = "verified"
            ids = {c["claim_id"] for c in op["_claims"]}
            final["verified_claims"] = [{k: v for k, v in request.items()
                                         if k in REQUIRED_CLAIM_KEYS}
                                        for request in requests if request["claim_id"] in ids]
            final["claims"] = [{"claim_id": c["claim_id"],
                                "status": results[str(c["claim_id"])]["status"],
                                "receipt_id": results[str(c["claim_id"])].get("receipt_id"),
                                "evidence": [_contract_span(ev) for ev in
                                             (results[str(c["claim_id"])].get("evidence") or [])]}
                               for c in op["_claims"]]
            final["claim_receipts"] = [c["receipt_id"] for c in final["claims"] if c.get("receipt_id")]
            valid_ops.append(final)
        claim_hashes = {str(cid): str(item.get("claim_hash") or "")
                        for cid, item in results.items() if item.get("claim_hash")}
        return {"operations": valid_ops, "rejected": rejected,
                "critical_unknowns": critical_unknowns, "claim_requests": requests,
                "claim_results": results, "claim_hashes": claim_hashes}

    @staticmethod
    def _op_key(op: dict[str, Any]) -> str:
        return f"{op.get('entity_type')}|{op.get('op') or 'update'}|{op.get('target_id') or ''}"

    @staticmethod
    def _public_op(op: dict[str, Any]) -> dict[str, Any]:
        out = {k: v for k, v in op.items() if not k.startswith("_")}
        return out

    # ---------- 原子提交 ----------
    def commit_chapter(self, book_id: str, expected_memory_version: int, title: str, body: str,
                       continuity: dict[str, Any], delta: dict[str, Any], style_snapshot_id: str,
                       check_report_id: str, counts: dict[str, Any], request_id: str, job_id: str,
                       length_exception_reason: str | None = None,
                       pinned_deps: dict[str, Any] | None = None) -> dict[str, Any]:
        body_hash = sha256_text(body)
        chapter_no = 1
        delivery_id = new_id("dlv")
        chapter_id = new_id("ch")
        with self.db.transaction() as conn:
            book = conn.execute("SELECT * FROM books WHERE book_id=?", (book_id,)).fetchone()
            if book is None:
                raise AppError("NOT_FOUND", stage="commit")
            replayed = conn.execute("SELECT delivery_id,payload_json FROM delivery_outbox WHERE job_id=?",
                                    (job_id,)).fetchone()
            if replayed is not None:
                # 崩溃后同一作业重放：已提交的正文必须原样返回，不得二次写入正史
                payload = json_loads(replayed["payload_json"], {})
                if (payload.get("body_hash") != body_hash or payload.get("book_id") != book_id
                        or payload.get("request_id") != request_id or payload.get("title") != title):
                    raise AppError("IDEMPOTENCY_CONFLICT", stage="commit",
                                   message="同一作业已提交过不同正文，拒绝覆盖已交付章节。")
                conn.execute("UPDATE jobs SET state='COMMITTED', updated_at=? WHERE job_id=?",
                             (now_iso(), job_id))
                return payload
            if int(book["memory_version"]) != int(expected_memory_version):
                raise AppError("VERSION_STALE", stage="commit",
                               message=f"记忆版本 {expected_memory_version} 已过期（当前 {book['memory_version']}）")
            # A newer failed qualification must veto an in-flight task's commit.
            # Historical outbox replay above remains available without a live model.
            from ..providers.registry import require_qualification
            require_qualification(self.db,"memory_verify")
            if pinned_deps is not None:
                # 事务内复核撤回代次与授权集合：写作期间发生变化必须在这里挡住，不写正史
                pinned_epoch = pinned_deps.get("revocation_epoch")
                if pinned_epoch is not None:
                    epoch_row = conn.execute(
                        "SELECT MAX(epoch) AS e FROM revocations WHERE book_id=?", (book_id,)).fetchone()
                    current_epoch = int((epoch_row["e"] if epoch_row else 0) or 0)
                    if current_epoch != int(pinned_epoch):
                        raise AppError("SNAPSHOT_INVALID", stage="commit",
                                       message=f"撤回集已变化（{pinned_epoch}→{current_epoch}），拒写正史。")
                pinned_auth = pinned_deps.get("authorization_ids")
                if pinned_auth is not None:
                    job_row = conn.execute("SELECT authorization_ids_json FROM jobs WHERE job_id=?",
                                           (job_id,)).fetchone()
                    current_auth = json_loads(job_row["authorization_ids_json"], []) if job_row else []
                    if sorted(str(x) for x in current_auth) != sorted(str(x) for x in pinned_auth):
                        raise AppError("CONSENT_REQUIRED", stage="commit",
                                       message="提交前授权集合与作业记录不一致，拒绝写入正史。")
            last = conn.execute("SELECT MAX(chapter_no) AS n FROM chapters WHERE book_id=?",
                                (book_id,)).fetchone()
            chapter_no = int(last["n"] or 0) + 1
            new_memory_version = int(book["memory_version"]) + 1
            conn.execute(
                "INSERT INTO chapters(chapter_id,book_id,chapter_no,revision,title,body,body_hash,style_snapshot_id,"
                "memory_version,continuity_json,check_report_id,counts_json,length_exception_reason,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (chapter_id, book_id, chapter_no, 1, title, body, body_hash, style_snapshot_id,
                 new_memory_version, json_dumps(continuity), check_report_id, json_dumps(counts),
                 length_exception_reason, now_iso()),
            )
            conn.execute(
                "INSERT INTO chapter_revisions(chapter_id,book_id,chapter_no,revision,title,body,body_hash,"
                "continuity_json,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (chapter_id, book_id, chapter_no, 1, title, body, body_hash, json_dumps(continuity), now_iso()),
            )
            ordinal = 0
            for op in delta.get("operations", []):
                ordinal += 1
                conn.execute(
                    "INSERT INTO memory_events(memory_event_id,book_id,chapter_id,chapter_no,ordinal,payload_json,"
                    "memory_version,created_at) VALUES(?,?,?,?,?,?,?,?)",
                    (new_id("me"), book_id, chapter_id, chapter_no, ordinal, json_dumps(op),
                     new_memory_version, now_iso()),
                )
                self._materialize(conn, book_id, chapter_id, chapter_no, op)
                from .provenance import index_operation
                index_operation(conn,book_id,chapter_id,1,body,op,ordinal)
            conn.execute("UPDATE books SET memory_version=?, updated_at=?, status='ready' WHERE book_id=?",
                         (new_memory_version, now_iso(), book_id))
            for intent in conn.execute(
                    "SELECT intent_id,text FROM plan_intents WHERE book_id=? AND status='pending'",
                    (book_id,)).fetchall():
                if self._beat_satisfied(intent["text"], body):
                    conn.execute("UPDATE plan_intents SET status='fulfilled' WHERE intent_id=? AND book_id=?",
                                 (intent["intent_id"], book_id))
            conn.execute("DELETE FROM plan_intents WHERE book_id=? AND expires_after_delivery=1", (book_id,))
            payload = {
                "schema_version": "1.0",
                "request_id": request_id,
                "delivery_id": delivery_id,
                "book_id": book_id,
                "chapter_id": chapter_id,
                "chapter_no": chapter_no,
                "revision": 1,
                "status": "committed",
                "title": title,
                "body": body,
                "body_hash": body_hash,
                "counts": counts,
                "length_exception_reason": length_exception_reason,
                "continuity_note": continuity,
                "memory_version": new_memory_version,
                "style_snapshot_id": style_snapshot_id,
                "check_report_id": check_report_id,
                "next_action": "wait_for_user_guidance",
            }
            conn.execute(
                "INSERT INTO delivery_outbox(delivery_id,job_id,book_id,chapter_id,payload_json,status,created_at)"
                " VALUES(?,?,?,?,?,?,?)",
                (delivery_id, job_id, book_id, chapter_id, json_dumps(payload), "pending", now_iso()),
            )
            conn.execute("UPDATE jobs SET state='COMMITTED', updated_at=? WHERE job_id=?", (now_iso(), job_id))
        return payload

    def _materialize(self, conn: Any, book_id: str, chapter_id: str, chapter_no: int,
                     op: dict[str, Any]) -> None:
        entity = op.get("entity_type")
        after = op.get("after") or {}
        target = op.get("target_id") or new_id("mem")
        evidence = json_dumps(op.get("evidence") or [])
        if entity == "story_event":
            existing = conn.execute(
                "SELECT event_id FROM story_events WHERE event_id=? AND book_id=?", (target, book_id)).fetchone()
            if existing:
                conn.execute(
                    "UPDATE story_events SET chapter_no=?, chapter_id=?, description=?, actors_json=?,"
                    " narrative_order=?, epistemic=?, evidence_json=? WHERE event_id=? AND book_id=?",
                    (chapter_no, chapter_id, str(after.get("description", "")),
                     json_dumps(after.get("actors", [])), int(after.get("narrative_order", chapter_no)),
                     op.get("epistemic", "objective"), evidence, target, book_id),
                )
            else:
                conn.execute(
                    "INSERT INTO story_events(event_id,book_id,chapter_no,chapter_id,description,actors_json,"
                    "narrative_order,epistemic,evidence_json,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (target, book_id, chapter_no, chapter_id, str(after.get("description", "")),
                     json_dumps(after.get("actors", [])), int(after.get("narrative_order", chapter_no)),
                     op.get("epistemic", "objective"), evidence, now_iso()),
                )
        elif entity == "recent_summary":
            summary = str(after.get("summary", ""))[:250]
            conn.execute(
                "INSERT INTO recent_summaries(book_id,chapter_no,summary,created_at) VALUES(?,?,?,?)"
                " ON CONFLICT(book_id,chapter_no) DO UPDATE SET summary=excluded.summary",
                (book_id, chapter_no, summary, now_iso()),
            )
        elif entity == "canon_fact":
            existing = conn.execute(
                "SELECT * FROM canon_facts WHERE fact_id=? AND book_id=?", (target, book_id)).fetchone()
            if existing:
                conn.execute(
                    "UPDATE canon_facts SET value_json=?, epistemic=?, source_json=?, version=version+1"
                    " WHERE fact_id=? AND book_id=?",
                    (json_dumps(after.get("value", after)), op.get("epistemic", "objective"), evidence,
                     target, book_id),
                )
            else:
                conn.execute(
                    "INSERT INTO canon_facts(fact_id,book_id,subject_id,predicate,value_json,epistemic,"
                    "knowledge_holder,status,source_json,confidence,created_at,superseded_by,version)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (target, book_id, str(after.get("subject_id", "book")),
                     str(after.get("predicate", "event")), json_dumps(after.get("value", after)),
                     op.get("epistemic", "objective"), after.get("knowledge_holder"), "active", evidence, 0.7,
                     now_iso(), None, 1),
                )
        elif entity == "character_state":
            existing = conn.execute(
                "SELECT * FROM character_states WHERE character_id=? AND book_id=?", (target, book_id)).fetchone()
            if existing:
                state = json_loads(existing["state_json"], {})
                if isinstance(after.get("state"), dict):
                    state.update(after["state"])
                elif isinstance(after, dict):
                    state.update(after)
                conn.execute("UPDATE character_states SET state_json=?, version=version+1, updated_at=?"
                             " WHERE character_id=? AND book_id=?",
                             (json_dumps(state), now_iso(), target, book_id))
            else:
                conn.execute(
                    "INSERT INTO character_states(character_id,book_id,name,aliases_json,state_json,version,status,"
                    "updated_at) VALUES(?,?,?,?,?,?,?,?)",
                    (target, book_id, str(after.get("name", "未命名角色")), json_dumps(after.get("aliases", [])),
                     json_dumps(after.get("state", after)), 1, "active", now_iso()),
                )
        elif entity == "foreshadow":
            existing = conn.execute(
                "SELECT * FROM foreshadows WHERE foreshadow_id=? AND book_id=?", (target, book_id)).fetchone()
            if existing:
                status = str(after.get("status") or
                             ("resolved" if op.get("op") == "resolve" else existing["status"]))
                conn.execute(
                    "UPDATE foreshadows SET status=?, truth=?, evidence_json=?, updated_at=?,"
                    " resolved_chapter=CASE WHEN ?='resolved' THEN ? ELSE resolved_chapter END"
                    " WHERE foreshadow_id=? AND book_id=?",
                    (status, str(after.get("truth", existing["truth"])), evidence, now_iso(),
                     status, chapter_no, target, book_id),
                )
            else:
                conn.execute(
                    "INSERT INTO foreshadows(foreshadow_id,book_id,label,planted_chapter,truth,known_by_json,status,"
                    "resolved_chapter,evidence_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (target, book_id, str(after.get("label", "未命名伏笔")), chapter_no,
                     str(after.get("truth", "")), json_dumps(after.get("known_by", [])), "open", None,
                     evidence, now_iso(), now_iso()),
                )
        elif entity == "pending_user_beat":
            if op.get("op") == "resolve":
                conn.execute("UPDATE plan_intents SET status='fulfilled' WHERE intent_id=? AND book_id=?",
                             (target, book_id))
                return
            conn.execute(
                "INSERT INTO plan_intents(intent_id,book_id,chapter_no,text,non_canon,expires_after_delivery,"
                "status,origin,created_at) VALUES(?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(intent_id, book_id) DO UPDATE SET text=excluded.text, status='pending'",
                (target, book_id, chapter_no, str(after.get("text", after)), 1, 0,
                 "pending", "extract", now_iso()),
            )

    # ---------- 查询与导出 ----------
    def list_chapters(self, book_id: str) -> list[dict[str, Any]]:
        return [{
            "chapter_id": r["chapter_id"], "chapter_no": r["chapter_no"], "revision": r["revision"],
            "title": r["title"], "body_hash": r["body_hash"], "memory_version": r["memory_version"],
            "counts": json_loads(r["counts_json"], {}), "created_at": r["created_at"],
            "continuity_note": json_loads(r["continuity_json"], {}),
        } for r in self.db.q(
            "SELECT * FROM chapters WHERE book_id=? ORDER BY chapter_no", (book_id,))]

    def get_chapter(self, book_id: str, chapter_no: int) -> dict[str, Any]:
        row = self.db.q1("SELECT * FROM chapters WHERE book_id=? AND chapter_no=?", (book_id, chapter_no))
        if row is None:
            raise AppError("NOT_FOUND", stage="chapter")
        return {
            "chapter_id": row["chapter_id"], "book_id": book_id, "chapter_no": row["chapter_no"],
            "revision": row["revision"], "title": row["title"], "body": row["body"],
            "body_hash": row["body_hash"], "counts": json_loads(row["counts_json"], {}),
            "continuity_note": json_loads(row["continuity_json"], {}),
            "memory_version": row["memory_version"], "created_at": row["created_at"],
        }

    def export_chapter(self, chapter_id: str, fmt: str = "txt") -> dict[str, Any]:
        row = self.db.q1("SELECT * FROM chapters WHERE chapter_id=?", (chapter_id,))
        if row is None:
            raise AppError("NOT_FOUND", stage="export")
        ext = "md" if fmt == "md" else "txt"
        content = f"# {row['title']}\n\n{row['body']}\n" if ext == "md" else f"{row['title']}\n\n{row['body']}\n"
        filename = f"{row['book_id']}-第{row['chapter_no']}章-{row['title'][:20]}.{ext}".replace("/", "_")
        path = os.path.join(self.ctx.dirs["exports"], filename)
        atomic_write_text(path, content)
        return {"path": path, "format": ext, "title": row["title"], "chapter_no": row["chapter_no"]}

    def correct_story(self, book_id: str, user_text: str, supersede_fact_ids: list[str] | None = None) -> dict[str, Any]:
        book = self.db.q1("SELECT * FROM books WHERE book_id=?", (book_id,))
        if book is None:
            raise AppError("NOT_FOUND", stage="correction")
        supersede = list(supersede_fact_ids or [])
        updates = self._parse_story_updates(book_id, user_text)
        changed: list[dict[str, Any]] = []
        superseded: list[str] = list(supersede)
        with self.db.transaction() as conn:
            version = int(book["memory_version"]) + 1
            evidence = json_dumps([evidence_span("user_message", new_id("cor"), sha256_text(user_text),
                                                  0, len(user_text))])
            for update in updates:
                char = conn.execute("SELECT * FROM character_states WHERE character_id=? AND book_id=?",
                                    (update["character_id"], book_id)).fetchone()
                if char is None:
                    continue
                state = json_loads(char["state_json"], {})
                if "location" in update:
                    state["location"] = update["location"]
                    old = self._record_fact_change(conn, book_id, char["character_id"], "location",
                                                   {"value": update["location"]}, evidence)
                    if old:
                        superseded.append(old)
                    changed.append({"character": char["name"], "location": update["location"]})
                if "alive" in update:
                    state["alive"] = update["alive"]
                    old = self._record_fact_change(conn, book_id, char["character_id"], "alive",
                                                   {"value": update["alive"]}, evidence)
                    if old:
                        superseded.append(old)
                    changed.append({"character": char["name"], "alive": update["alive"]})
                conn.execute("UPDATE character_states SET state_json=?, version=version+1, updated_at=?"
                             " WHERE character_id=? AND book_id=?",
                             (json_dumps(state), now_iso(), char["character_id"], book_id))
            for fact_id in supersede:
                conn.execute("UPDATE canon_facts SET status='superseded' WHERE fact_id=? AND book_id=?",
                             (fact_id, book_id))
            conn.execute(
                "INSERT INTO corrections(correction_id,book_id,user_text,target_scope,supersedes_json,status,"
                "created_at,memory_version) VALUES(?,?,?,?,?,?,?,?)",
                (new_id("cor"), book_id, user_text, "book", json_dumps(sorted(set(superseded))),
                 "active" if changed else "recorded", now_iso(), version),
            )
            conn.execute("UPDATE books SET memory_version=?, updated_at=? WHERE book_id=?",
                         (version, now_iso(), book_id))
        self.db.audit("story_correction", {"text": user_text, "supersedes": sorted(set(superseded)),
                                          "changes": changed, "memory_version": version}, book_id)
        return {"correction": {"user_text": user_text, "supersedes": sorted(set(superseded)),
                               "changes": changed},
                "memory_version": version}

    def _record_fact_change(self, conn: Any, book_id: str, subject_id: str, predicate: str,
                            value: Any, evidence: str, epistemic: str = "objective",
                            holder: str | None = None) -> str | None:
        """新增当前事实并把旧值置为superseded；旧值保留可追溯。返回被替换的旧fact_id。"""
        old = conn.execute(
            "SELECT * FROM canon_facts WHERE book_id=? AND subject_id=? AND predicate=? AND status='active'"
            " ORDER BY version DESC", (book_id, subject_id, predicate)).fetchall()
        target_value = json_dumps(value)
        if old and json_loads(old[0]["value_json"], {}) == value:
            return None
        new_fact = new_id("fact")
        conn.execute(
            "INSERT INTO canon_facts(fact_id,book_id,subject_id,predicate,value_json,epistemic,"
            "knowledge_holder,status,source_json,confidence,created_at,superseded_by,version)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (new_fact, book_id, subject_id, predicate, target_value, epistemic, holder, "active",
             evidence, 0.9, now_iso(), None, (int(old[0]["version"]) + 1) if old else 1),
        )
        for row in old:
            conn.execute("UPDATE canon_facts SET status='superseded', superseded_by=? WHERE fact_id=? AND book_id=?",
                         (new_fact, row["fact_id"], book_id))
        return old[0]["fact_id"] if old else None

    def _parse_story_updates(self, book_id: str, text: str) -> list[dict[str, Any]]:
        index = self._char_index(book_id)
        out: list[dict[str, Any]] = []
        for name, character_id in index:
            item: dict[str, Any] = {"character_id": character_id, "name": name}
            m = re.search(rf"{re.escape(name)}(?:现在|目前)?(?:在|来到|到了|回到|搬去|去了)"
                          r"([\u4e00-\u9fff]{2,8})", text or "")
            if m is None:
                m = re.search(rf"{re.escape(name)}(?:的)?(?:位置|所在地|所在)"
                              r".{{0,6}}(?:改为|改成|改到|换成|是)([\u4e00-\u9fff]{{2,8}})", text or "")
            if m:
                place = m.group(1).rstrip("了")
                if place and place not in ("这里", "那里", "哪里") and affirmed(text,[m.group(0)]):
                    item["location"] = place
            if re.search(rf"{re.escape(name)}(?:没死|还活着|活着|未死|假死)", text or ""):
                item["alive"] = True
            elif affirmed(text,[m.group(0) for m in re.finditer(rf"{re.escape(name)}(?:死亡|牺牲|去世|死了|被杀|遇害)",text or "")]):
                item["alive"] = False
            if len(item) > 2:
                out.append(item)
        return out

    def revise_chapter(self, chapter_id: str, user_feedback: str, new_body: str | None = None,
                       new_title: str | None = None) -> dict[str, Any]:
        row = self.db.q1("SELECT * FROM chapters WHERE chapter_id=?", (chapter_id,))
        if row is None:
            raise AppError("NOT_FOUND", stage="revise_chapter")
        body = new_body if new_body is not None else row["body"]
        title = new_title if new_title is not None else row["title"]
        body_hash = sha256_text(body)
        revision = int(row["revision"]) + 1
        changes: list[dict[str, Any]] = []
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO chapter_revisions(chapter_id,book_id,chapter_no,revision,title,body,body_hash,"
                "continuity_json,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (chapter_id, row["book_id"], row["chapter_no"], revision, title, body, body_hash,
                 row["continuity_json"], now_iso()),
            )
            conn.execute("UPDATE chapters SET revision=?, title=?, body=?, body_hash=?, counts_json=? WHERE chapter_id=?",
                         (revision, title, body, body_hash,
                          json_dumps({"count_policy": "unicode_nonspace_v1",
                                      "body_char_count": count_unicode_nonspace(body),
                                      "han_char_count": count_han(body)}), chapter_id))
            if new_body is not None and body_hash != row["body_hash"]:
                from .provenance import invalidate
                invalidate(conn,row["book_id"],row["chapter_no"])
                changes = self._rebuild_chapter_projections(conn, row["book_id"], row["chapter_no"], body,
                                                            row["body_hash"])
                book = conn.execute("SELECT memory_version FROM books WHERE book_id=?", (row["book_id"],)).fetchone()
                new_version = int(book["memory_version"]) + 1
                conn.execute("UPDATE books SET memory_version=?, updated_at=? WHERE book_id=?",
                             (new_version, now_iso(), row["book_id"]))
                # 已交付产物与修订后的正文保持一致，重放时不能拿到旧正文
                for item in conn.execute("SELECT delivery_id,payload_json FROM delivery_outbox"
                                         " WHERE chapter_id=?", (chapter_id,)).fetchall():
                    payload = json_loads(item["payload_json"], {})
                    payload.update({"revision": revision, "title": title, "body": body,
                                    "body_hash": body_hash, "memory_version": new_version,
                                    "counts": json_loads(json_dumps({"count_policy": "unicode_nonspace_v1",
                                                                     "body_char_count": count_unicode_nonspace(body),
                                                                     "han_char_count": count_han(body)})),
                                    })
                    conn.execute("UPDATE delivery_outbox SET payload_json=? WHERE delivery_id=?",
                                 (json_dumps(payload), item["delivery_id"]))
            else:
                # Title-only edit: exact prose evidence remains valid, and replay must show the new title.
                conn.execute("UPDATE memory_evidence SET chapter_revision=? WHERE chapter_id=? AND body_hash=? AND status='active'",
                             (revision, chapter_id, body_hash))
                for item in conn.execute("SELECT delivery_id,payload_json FROM delivery_outbox WHERE chapter_id=?", (chapter_id,)).fetchall():
                    payload = json_loads(item["payload_json"], {})
                    payload.update(revision=revision,title=title)
                    conn.execute("UPDATE delivery_outbox SET payload_json=? WHERE delivery_id=?", (json_dumps(payload),item["delivery_id"]))
        self.db.audit("chapter_revised", {"chapter_id": chapter_id, "revision": revision,
                                          "feedback": user_feedback[:200], "memory_changes": changes},
                      row["book_id"])
        return {"chapter_id": chapter_id, "revision": revision, "body": body, "title": title,
                "body_hash": body_hash, "feedback": user_feedback, "memory_changes": changes}

    def _rebuild_chapter_projections(self, conn: Any, book_id: str, chapter_no: int,
                                     body: str, old_body_hash: str = "") -> list[dict[str, Any]]:
        """正文修订后重验可识别事实；只重建投影，不改后续章节正文。"""
        updates = self._parse_story_updates(book_id, body)
        changed: list[dict[str, Any]] = []
        evidence = json_dumps([evidence_span("chapter", f"rev-{chapter_no}", sha256_text(body), 0, len(body))])
        # 旧正文来源的事实若在新正文找不到证据，则失效并回退对应角色状态
        changed.extend(self._invalidate_stale_facts(conn, book_id, body, old_body_hash))
        for update in updates:
            char = conn.execute("SELECT * FROM character_states WHERE character_id=? AND book_id=?",
                                (update["character_id"], book_id)).fetchone()
            if char is None:
                continue
            state = json_loads(char["state_json"], {})
            for key in ("location", "alive"):
                if key not in update:
                    continue
                state[key] = update[key]
                old = self._record_fact_change(conn, book_id, char["character_id"], key,
                                               {"value": update[key]}, evidence)
                if old:
                    changed.append({"chapter_no": chapter_no, "character": char["name"],
                                    "fact": key, "value": update[key], "superseded": old})
            conn.execute("UPDATE character_states SET state_json=?, version=version+1, updated_at=?"
                         " WHERE character_id=? AND book_id=?",
                         (json_dumps(state), now_iso(), char["character_id"], book_id))
        return changed

    def _invalidate_stale_facts(self, conn: Any, book_id: str, body: str,
                                old_body_hash: str) -> list[dict[str, Any]]:
        """修订移除事实：旧正文 hash 支撑的事实若在新正文无法定位，则失效并回退角色状态。"""
        if not old_body_hash:
            return []
        changed: list[dict[str, Any]] = []
        rows = conn.execute("SELECT * FROM canon_facts WHERE book_id=? AND status='active'",
                            (book_id,)).fetchall()
        for fact in rows:
            sources = json_loads(fact["source_json"], [])
            if not isinstance(sources, list):
                continue
            if not any(isinstance(s, dict) and str(s.get("artifact_hash") or "") == old_body_hash
                       for s in sources):
                continue
            if any(isinstance(s, dict) and str(s.get("text") or "") and str(s["text"]) in (body or "")
                   for s in sources):
                continue
            conn.execute("UPDATE canon_facts SET status='invalidated' WHERE fact_id=? AND book_id=?",
                         (fact["fact_id"], book_id))
            prev = conn.execute(
                "SELECT * FROM canon_facts WHERE book_id=? AND subject_id=? AND predicate=?"
                " AND version<? ORDER BY version DESC LIMIT 1",
                (book_id, fact["subject_id"], fact["predicate"], int(fact["version"]))).fetchone()
            char = conn.execute("SELECT * FROM character_states WHERE character_id=? AND book_id=?",
                                (fact["subject_id"], book_id)).fetchone()
            if char is not None:
                state = json_loads(char["state_json"], {})
                value = json_loads(fact["value_json"], {})
                value = value.get("value") if isinstance(value, dict) and "value" in value else value
                key = str(fact["predicate"])
                if key in state and state[key] == value:
                    if prev is None:
                        state.pop(key, None)
                    else:
                        old_value = json_loads(prev["value_json"], {})
                        state[key] = (old_value.get("value") if isinstance(old_value, dict)
                                      and "value" in old_value else old_value)
                    conn.execute("UPDATE character_states SET state_json=?, version=version+1, updated_at=?"
                                 " WHERE character_id=? AND book_id=?",
                                 (json_dumps(state), now_iso(), char["character_id"], book_id))
            changed.append({"chapter_no": 0, "character": fact["subject_id"],
                            "fact": fact["predicate"], "value": None,
                            "invalidated": fact["fact_id"]})
        return changed

    def get_delivery(self, delivery_id: str) -> dict[str, Any]:
        row = self.db.q1("SELECT * FROM delivery_outbox WHERE delivery_id=?", (delivery_id,))
        if row is None:
            raise AppError("NOT_FOUND", stage="delivery")
        return json_loads(row["payload_json"], {})

    def mark_delivered(self, delivery_id: str, job_id: str) -> dict[str, Any]:
        row = self.db.q1("SELECT * FROM delivery_outbox WHERE delivery_id=?", (delivery_id,))
        if row is None:
            raise AppError("NOT_FOUND", stage="delivery")
        if row["status"] != "delivered":
            with self.db.transaction() as conn:
                conn.execute("UPDATE delivery_outbox SET status='delivered', delivered_at=? WHERE delivery_id=?",
                             (now_iso(), delivery_id))
                conn.execute("UPDATE jobs SET state='DELIVERED', updated_at=? WHERE job_id=?", (now_iso(), job_id))
        return json_loads(row["payload_json"], {})

    @staticmethod
    def _fact_dict(row: Any) -> dict[str, Any]:
        return {
            "fact_id": row["fact_id"],
            "subject_id": row["subject_id"],
            "predicate": row["predicate"],
            "value": json_loads(row["value_json"], {}),
            "epistemic": row["epistemic"],
            "knowledge_holder": row["knowledge_holder"],
            "status": row["status"],
            "version": row["version"],
            "source": json_loads(row["source_json"], {}),
        }
