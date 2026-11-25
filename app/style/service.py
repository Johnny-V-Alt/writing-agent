"""A：文风库（样文导入、保守清理、切片、标签、候选档案、索引、检索、撤回、回滚）。"""
from __future__ import annotations

import os
import re
import statistics
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from ..errors import AppError
from ..config import append_deletion_ledger
from ..providers import get_embedding, get_generation
from ..providers.embedding import cosine
from ..story.policy import LONG_TERM_HINTS, detect_pov, resolve_feedback_scope
from ..util import (
    atomic_write_text,
    ensure_dir,
    json_dumps,
    json_loads,
    new_id,
    normalize_for_fingerprint,
    now_iso,
    sha256_bytes,
    sha256_text,
    clamp,
    safe_filename,
)
from .parsers import conservative_clean, parse_sample
from .source_blocks import compute_body_stats, parse_source_blocks
from .style_evidence import ground_rule, synthesize_style, _coerce_confidence

CHUNKER_VERSION = "chunker.v1"
TAGGER_VERSION = "tagger.v1"
CLEANER_VERSION = "cleaner.v1"
SUBSTYLE_POLICY_VERSION = "substyle.v1"
LEARNING_GATE = {"min_evidenced_rules": 3, "min_dimensions": 2, "min_evidence_sources": 2}
CONFIRMATION_KINDS = ("author", "development_test")
VALID_POV = ("first", "third_limited", "third_omniscient", "mixed", "unknown")
DEVELOPMENT_ROOT_MARKER = "_devtest"
EVIDENCED_STATUS = ("supported", "single_source", "cross_source")

DIALOGUE_RE = re.compile(r"[“\"「『][^”\"」』]{1,200}[”\"」』]")
SENTENCE_END = re.compile(r"[。！？；!?;]|[^。！？；!?;]\n")

ACTION_WORDS = ("走", "跑", "推", "拉", "握", "转身", "抬头", "低头", "抬手", "坐下", "起身", "开门", "关门", "停", "退")
INNER_WORDS = ("想", "觉得", "心里", "知道", "记得", "意识到", "明白", "犹豫", "担心", "害怕", "恨")
ENV_WORDS = ("风", "雨", "灯", "光", "夜", "天空", "街道", "房间", "窗", "声音", "气味")
TONE_LEXICON = {
    "紧张": ("紧", "急", "冷汗", "心跳", "屏住", "盯"),
    "克制": ("没有", "只是", "停", "沉默", "轻轻"),
    "轻松": ("笑", "轻松", "玩笑", "随口"),
    "讥讽": ("冷笑", "讥", "讽", "嘲"),
    "沉静": ("安静", "静", "缓慢", "夜"),
}
CHAPTER_RE = re.compile(r"^\s*(第[一二三四五六七八九十百千0-9]+[章节回卷]|Chapter\s+\d+)\s*", re.I)
BYLINE_RE = re.compile(r"^\s*(?:作者|文|撰稿|by)[:：]?\s*[^\n]{0,20}$|^\s*[——\-]{1,2}\s*[^\n]{1,12}$", re.I)


def content_only(text: str) -> str:
    """去掉标题、章节名与落款行，只留正文；不改错字、不去重，原件保持原样。"""
    kept = []
    for line in (text or "").splitlines():
        stripped = line.strip()
        if not stripped:
            kept.append(line)
            continue
        if CHAPTER_RE.match(stripped) and len(stripped) <= 24:
            continue
        if BYLINE_RE.match(stripped):
            continue
        kept.append(line)
    return "\n".join(kept).strip() or (text or "")
NAME_RE = re.compile(r"([\u4e00-\u9fff]{2,3})(说|道|问|答|笑|点头|摇头|低声|沉声|开口)")
# 议论/解释标记与回忆标记：用于区分叙事单元与议论单元，不机械按句长切分
COMMENTARY_RE = re.compile(r"(?:因为|所以|其实|所谓|意味着|这说明|换句话说|也就是说|看来|"
                           r"想必|大概|无非|毕竟|说到底|与其说|不如说|可见|因此|倘若|既然)")
MEMORY_CUE_RE = re.compile(r"(?:那时|那年|后来|多年以后|回想|想起|记得|当年|小时候|曾经|那天)")
GENRE_HINTS = {
    "现代悬疑": ("刑警", "监控", "手机", "报警", "案卷", "DNA", "指纹", "审讯"),
    "古代": ("皇帝", "皇宫", "江湖", "客栈", "衙门", "刀剑", "御前", "兵马"),
    "科幻": ("星舰", "飞船", "火星", "飞船", "机器人", "ai", "AI", "虫洞", "基因"),
    "言情": ("吻", "心动", "恋人", "暧昧", "求婚", "婚礼", "暗恋"),
    "武侠": ("内力", "轻功", "掌门", "剑法", "镖局", "江湖"),
}
FUNCTION_LABEL = {
    "dialogue": ("对白推进", ("对白短促，台词之间用动作或停顿承接", "冲突靠信息差推进，不靠解释")),
    "action": ("动作推进", ("动作句短、动词具体，因果在先后动作中体现", "少用概括性形容替代动作")),
    "inner": ("内心独白", ("心理贴近当下反应，不在段末总结情绪原因", "内心判断只写角色当下能确知的部分")),
    "environment": ("环境铺陈", ("环境描写服务于信息与压迫感，不铺陈无关景物", "感官细节少而准，按视角人物可感知范围写")),
    "transition": ("过渡叙述", ("过渡简洁，交代时空转换后立刻回到动作", "不重复交代读者已知道的信息")),
    "exposition": ("议论/回望", ("议论落在具体观察之后，先给可验证的细节再下结论", "回忆段落保留当时视角，不把现在的判断塞进旧场景")),
}
TONE_CONFLICT = {"紧张": {"轻松"}, "轻松": {"紧张"}, "讥讽": {"沉静"}, "沉静": {"讥讽"}}
ERA_HINTS = {
    "当代": ("手机", "监控", "报警", "微信", "出租车"),
    "近代": ("洋车", "报馆", "学堂", "军阀"),
    "古代": ("皇帝", "衙门", "客栈", "刀剑", "御前", "轿子"),
    "未来": ("星舰", "飞船", "机器人", "虫洞", "基因"),
}
SUBTYLE_RULE_DIMENSION = {
    "dialogue": "dialogue", "action": "rhythm", "inner": "inner",
    "environment": "distance", "transition": "rhythm",
}
FEEDBACK_RULE_DIMENSION = {
    "rhetoric": "rhetoric", "dialogue": "dialogue", "rhythm": "rhythm", "inner": "inner",
    "environment": "distance", "pov": "pov", "tone": "diction", "genre": "diction",
    "length": "rhythm", "general": "diction",
}


@dataclass
class StyleLearningRun:
    """02 的四态学习结果；作者确认与“有证据候选”分开计算，旧 confirmed 不自动算已学习。"""

    learning_state: str
    evidenced_rule_count: int
    rule_count: int
    dimensions: list[str]
    evidence_source_ids: list[str]
    gate: dict[str, Any]
    rules: list[dict[str, Any]]
    author_confirmed: bool
    confirmation_provenance: str
    legacy_status: str
    allowed_confirmation_kinds: list[str]
    reasons: list[str] = field(default_factory=list)

    @property
    def learned(self) -> bool:
        return self.learning_state == "evidence_candidate" and self.gate.get("passed") is True

    def to_dict(self) -> dict[str, Any]:
        return {
            "learning_state": self.learning_state,
            "evidenced_rule_count": self.evidenced_rule_count,
            "rule_count": self.rule_count,
            "dimensions": self.dimensions,
            "evidence_source_ids": self.evidence_source_ids,
            "gate": self.gate,
            "rules": self.rules,
            "author_confirmed": self.author_confirmed,
            "confirmation_provenance": self.confirmation_provenance,
            "legacy_status": self.legacy_status,
            "allowed_confirmation_kinds": self.allowed_confirmation_kinds,
            "reasons": self.reasons,
        }


def is_development_root(data_root: str) -> bool:
    return DEVELOPMENT_ROOT_MARKER in str(data_root or "").lower()


def _profile_book_id(profile: dict[str, Any]) -> str:
    profile_id = str(profile.get("profile_id") or "")
    return profile_id[len("profile-"):] if profile_id.startswith("profile-") else ""


def evaluate_learning_run(profile: dict[str, Any], *, source_map: dict[str, dict[str, Any]] | None = None,
                          data_root: str = "") -> StyleLearningRun:
    """逐条核对规则是否真有可定位样文证据；不足门槛保留 partial，不把兜底说成已学习。"""
    raw_rules = [r for r in (profile.get("core_rules") or []) if isinstance(r, dict)]
    reasons: list[str] = []
    rows: list[dict[str, Any]] = []
    evidenced: list[dict[str, Any]] = []
    unresolved_sources = False
    for rule in raw_rules:
        if str(rule.get("evidence_status") or "") == "user_preference":
            rows.append({"rule_id": str(rule.get("rule_id") or ""), "dimension": rule.get("dimension"),
                         "evidence_status": "user_preference", "evidenced": False,
                         "source_count": 0, "origin": rule.get("origin"),
                         "note": "用户反馈不是样文证据，不计入候选门"})
            continue
        status = str(rule.get("evidence_status") or "")
        origin = str(rule.get("origin") or "")
        spans = [s for s in (rule.get("evidence") or []) if isinstance(s, dict)]
        counted = False
        source_ids: list[str] = []
        note = ""
        if origin == "generic_fallback":
            note = "generic_fallback：通用兜底，不因状态曾 confirmed 而算已学习"
        elif status not in EVIDENCED_STATUS:
            note = f"evidence_status={status or 'unrecorded'}，不计为有依据规则"
        elif not spans:
            note = "没有可定位的调查证据"
        elif source_map is None:
            unresolved_sources = True
            note = "缺少片段到来源的映射，来源数无法核对"
        else:
            located = []
            for span in spans:
                chunk = source_map.get(str(span.get("artifact_id") or ""))
                if not chunk or str(chunk.get("status") or "active") not in ("active", "ready", "ok"):
                    continue
                if str(span.get("artifact_hash") or "") != str(chunk.get("text_sha256") or ""):
                    continue
                text = str(chunk.get("text") or "")
                start, end = int(span.get("start", -1)), int(span.get("end", 0))
                if not (0 <= start < end <= len(text)):
                    continue
                located.append(span)
                source_ids.append(str(chunk.get("source_revision_id") or ""))
            source_ids = sorted({sid for sid in source_ids if sid})
            counted = bool(located) and bool(source_ids)
            if spans and not located:
                note = "证据无法回链到当前样文片段"
        row = {"rule_id": str(rule.get("rule_id") or ""), "dimension": rule.get("dimension"),
               "evidence_status": status, "origin": origin, "evidenced": counted,
               "source_count": len(source_ids), "note": note}
        rows.append(row)
        if counted:
            evidenced.append({"dimension": str(rule.get("dimension") or "unknown"),
                              "source_ids": source_ids})

    dimensions = sorted({item["dimension"] for item in evidenced})
    all_sources = sorted({sid for item in evidenced for sid in item["source_ids"]})
    missing: list[str] = []
    need_rules = LEARNING_GATE["min_evidenced_rules"]
    need_dims = LEARNING_GATE["min_dimensions"]
    need_sources = LEARNING_GATE["min_evidence_sources"]
    if len(evidenced) < need_rules:
        missing.append(f"有依据规则 {len(evidenced)}/{need_rules}")
    if len(dimensions) < need_dims:
        missing.append(f"有依据维度 {len(dimensions)}/{need_dims}")
    if len(all_sources) < need_sources:
        missing.append(f"证据来源 {len(all_sources)}/{need_sources}")
    if unresolved_sources:
        missing.append("证据来源无法核对：缺少片段到来源映射")
    gate_passed = not missing

    status = str(profile.get("status") or "")
    dev_root = is_development_root(data_root)
    provenance = str(profile.get("confirmation_provenance") or profile.get("confirmation_kind") or "")
    legacy_status = str(profile.get("legacy_status") or "")
    if not provenance:
        if status == "confirmed":
            provenance = "development_test" if dev_root else "legacy_unknown"
            legacy_status = legacy_status or "confirmed"
            reasons.append("旧确认缺少来源标记，已补为 " + provenance + "；不视为作者整体确认")
        else:
            provenance = "unconfirmed"
    author_confirmed = provenance == "author" and status == "confirmed" and gate_passed

    if author_confirmed:
        state = "author_confirmed"
    elif not evidenced:
        state = "fallback_only"
        reasons.append("没有任何规则附可定位样文证据")
    elif gate_passed:
        state = "evidence_candidate"
    else:
        state = "partial"
        reasons.append("候选未达整体确认门槛：" + "；".join(missing))
    if not raw_rules:
        reasons.append("档案没有核心规则")

    if dev_root:
        allowed = ["development_test"]
    else:
        allowed = ["author"] if gate_passed else []
    return StyleLearningRun(
        learning_state=state,
        evidenced_rule_count=len(evidenced),
        rule_count=len(raw_rules),
        dimensions=dimensions,
        evidence_source_ids=all_sources,
        gate={"min_evidenced_rules": need_rules, "min_dimensions": need_dims,
              "min_evidence_sources": need_sources, "passed": gate_passed,
              "missing": missing, "sources_resolved": not unresolved_sources},
        rules=rows,
        author_confirmed=author_confirmed,
        confirmation_provenance=provenance,
        legacy_status=legacy_status,
        allowed_confirmation_kinds=allowed,
        reasons=reasons,
    )


class StyleService:
    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx
        self.db = ctx.db

    # ---------- 导入与生命周期 ----------
    def import_source(self, book_id: str, filename: str, data: bytes, note: str = "",
                      operation_id: str = "") -> dict[str, Any]:
        self._require_book(book_id)
        if not data:
            raise AppError("SOURCE_PARSE_FAILED", stage="import", message="文件为空")
        digest = sha256_bytes(data)
        existing = self.db.q1(
            "SELECT * FROM source_revisions WHERE book_id=? AND raw_sha256=? AND status!='revoked'",
            (book_id, digest),
        )
        if existing:
            return {"revision": self._revision_dict(existing), "deduplicated": True}
        parsed = parse_sample(filename, data)
        source_id = new_id("src")
        revision_id = new_id("rev")
        raw_name = f"{revision_id}-{safe_filename(filename)}"
        raw_path = os.path.join(self.ctx.dirs["style_raw"], raw_name)
        ensure_dir(os.path.dirname(raw_path))
        with open(raw_path, "wb") as fh:
            fh.write(data)
        clean_text, mapping, operations = conservative_clean(parsed.text)
        clean_id = new_id("cln")
        parsed_id = new_id("prs")
        with self.db.transaction() as conn:
            conn.execute("INSERT INTO sources(source_id,book_id,note,status,created_at) VALUES(?,?,?,?,?)",
                         (source_id, book_id, note, "active", now_iso()))
            conn.execute(
                "INSERT INTO source_revisions(source_revision_id,source_id,book_id,file_name,format,raw_path,"
                "raw_sha256,source_note,imported_at,author_period,period_basis,status,parser_version,"
                "parsed_revision_id,clean_revision_id,replaces_revision_id,parsed_text,parse_diagnostic)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (revision_id, source_id, book_id, filename, parsed.fmt, raw_path, digest, note, now_iso(),
                 None, "unknown", "parsed", "parser.v1", parsed_id, clean_id, None, parsed.text,
                 parsed.diagnostic),
            )
            conn.execute(
                "INSERT INTO clean_revisions(clean_revision_id,source_revision_id,text,mapping_json,"
                "operations_json,cleaner_version,created_at) VALUES(?,?,?,?,?,?,?)",
                (clean_id, revision_id, clean_text, json_dumps(mapping), json_dumps(operations),
                 CLEANER_VERSION, now_iso()),
            )
        counts = self._chunk_source(book_id, revision_id, clean_id, clean_text)
        self.db.audit("style_source_imported",
                      {"revision_id": revision_id, "sha256": digest, "chunks": counts,
                       "cleaned_ops": len(operations), "operation_id": operation_id}, book_id)
        return {
            "revision": self._revision_dict(self.db.q1("SELECT * FROM source_revisions WHERE source_revision_id=?",
                                                       (revision_id,))),
            "scenes": counts["scenes"],
            "chunks": counts["chunks"],
            "clean_operations": operations,
            "deduplicated": False,
        }

    def list_sources(self, book_id: str) -> list[dict[str, Any]]:
        self._require_book(book_id)
        rows = self.db.q(
            "SELECT * FROM source_revisions WHERE book_id=? ORDER BY imported_at DESC", (book_id,)
        )
        revoked = {r["source_revision_id"] for r in self.db.q(
            "SELECT source_revision_id FROM revocations WHERE book_id=?", (book_id,))}
        out = []
        for row in rows:
            item = self._revision_dict(row)
            item["revoked"] = row["source_revision_id"] in revoked
            item["chunk_count"] = self.db.q1(
                "SELECT COUNT(*) AS n FROM chunks WHERE source_revision_id=? AND retrieval_eligible=1",
                (row["source_revision_id"],))["n"]
            out.append(item)
        return out

    def revoke_source(self, book_id: str, revision_id: str, operation_id: str = "") -> dict[str, Any]:
        row = self.db.q1("SELECT * FROM source_revisions WHERE book_id=? AND source_revision_id=?",
                         (book_id, revision_id))
        if row is None:
            raise AppError("NOT_FOUND", stage="revoke")
        # 先落持久删除意图：中途崩溃后重启可续做，不会被旧库恢复复活
        append_deletion_ledger(self.ctx.data_root, {"book_id": book_id, "source_revision_id": revision_id,
                                                    "op": "revoke", "state": "pending"})
        with self.db.transaction() as conn:
            epoch = self._bump_revocation(conn, book_id, revision_id)
            conn.execute("UPDATE chunks SET retrieval_eligible=0 WHERE source_revision_id=?", (revision_id,))
            conn.execute("DELETE FROM chunks_fts WHERE chunk_id IN (SELECT chunk_id FROM chunks WHERE source_revision_id=?)",
                         (revision_id,))
            conn.execute("UPDATE source_revisions SET status='revoked' WHERE source_revision_id=?", (revision_id,))
            conn.execute("UPDATE sources SET status='revoked' WHERE source_id=?", (row["source_id"],))
            conn.execute("UPDATE style_snapshots SET status='invalid' WHERE book_id=? AND status='confirmed'",
                         (book_id,))
            conn.execute("UPDATE books SET style_snapshot_id=NULL WHERE book_id=?", (book_id,))
            conn.execute("INSERT INTO audit_events(event_id,book_id,event_type,payload_json,created_at)"
                         " VALUES(?,?,?,?,?)",
                         (new_id("ae"), book_id, "style_source_revoked",
                          json_dumps({"revision_id": revision_id, "epoch": epoch, "operation_id": operation_id}),
                          now_iso()))
        # 清理派生文件（原件保留以支持审计；永久删除走 delete_source）
        cleanup_failed: list[dict[str, Any]] = []
        clean = self.db.q1("SELECT * FROM clean_revisions WHERE source_revision_id=?", (revision_id,))
        if clean:
            derived = os.path.join(self.ctx.dirs["style_derived"], f"{clean['clean_revision_id']}.txt")
            if os.path.exists(derived):
                try:
                    os.remove(derived)
                except OSError as exc:
                    cleanup_failed.append({"path": derived, "error": str(exc)})
        append_deletion_ledger(self.ctx.data_root, {"book_id": book_id, "source_revision_id": revision_id,
                                                    "op": "revoke", "epoch": epoch,
                                                    "state": "pending" if cleanup_failed else "applied",
                                                    "failures": cleanup_failed})
        return {"revoked": revision_id, "revocation_epoch": epoch, "pending": cleanup_failed}

    def delete_source(self, book_id: str, revision_id: str, operation_id: str = "") -> dict[str, Any]:
        """真正删除样文：原件、清洗文本、片段、索引与派生文件；写入不可恢复账本。"""
        row = self.db.q1("SELECT * FROM source_revisions WHERE book_id=? AND source_revision_id=?",
                         (book_id, revision_id))
        if row is None:
            raise AppError("NOT_FOUND", stage="delete")
        raw_path = row["raw_path"]
        clean_row = self.db.q1("SELECT * FROM clean_revisions WHERE source_revision_id=?", (revision_id,))
        append_deletion_ledger(self.ctx.data_root, {"book_id": book_id, "source_revision_id": revision_id,
                                                    "op": "delete", "state": "pending"})
        with self.db.transaction() as conn:
            epoch = self._bump_revocation(conn, book_id, revision_id)
            chunk_ids = [r["chunk_id"] for r in conn.execute(
                "SELECT chunk_id FROM chunks WHERE source_revision_id=?", (revision_id,)).fetchall()]
            for chunk_id in chunk_ids:
                conn.execute("DELETE FROM chunks_fts WHERE chunk_id=?", (chunk_id,))
            conn.execute("DELETE FROM chunks WHERE source_revision_id=?", (revision_id,))
            conn.execute("DELETE FROM scenes WHERE source_revision_id=?", (revision_id,))
            conn.execute("DELETE FROM clean_revisions WHERE source_revision_id=?", (revision_id,))
            conn.execute("UPDATE source_revisions SET status='deleted' WHERE source_revision_id=?",
                         (revision_id,))
            conn.execute("UPDATE sources SET status='revoked' WHERE source_id=?", (row["source_id"],))
            conn.execute("UPDATE style_snapshots SET status='invalid' WHERE book_id=? AND status='confirmed'",
                         (book_id,))
            conn.execute("UPDATE books SET style_snapshot_id=NULL WHERE book_id=?", (book_id,))
            conn.execute("INSERT INTO audit_events(event_id,book_id,event_type,payload_json,created_at)"
                         " VALUES(?,?,?,?,?)",
                         (new_id("ae"), book_id, "style_source_deleted",
                          json_dumps({"revision_id": revision_id, "epoch": epoch,
                                      "operation_id": operation_id}), now_iso()))
        cleanup_failed: list[dict[str, Any]] = []
        for target in (raw_path, os.path.join(self.ctx.dirs["style_derived"],
                                              f"{clean_row['clean_revision_id']}.txt") if clean_row else None):
            if not target or not os.path.exists(target):
                continue
            try:
                os.remove(target)
            except OSError as exc:
                cleanup_failed.append({"path": target, "error": str(exc)})
        append_deletion_ledger(self.ctx.data_root, {"book_id": book_id, "source_revision_id": revision_id,
                                                    "op": "delete", "epoch": epoch,
                                                    "state": "pending" if cleanup_failed else "applied",
                                                    "failures": cleanup_failed})
        return {"deleted": revision_id, "revocation_epoch": epoch, "pending": cleanup_failed}

    def replace_source(self, book_id: str, revision_id: str, filename: str, data: bytes) -> dict[str, Any]:
        old = self.db.q1("SELECT * FROM source_revisions WHERE book_id=? AND source_revision_id=?",
                         (book_id, revision_id))
        if old is None:
            raise AppError("NOT_FOUND", stage="replace")
        parsed = parse_sample(filename, data)
        clean_text, mapping, operations = conservative_clean(parsed.text)
        new_revision_id = new_id("rev")
        raw_name = f"{new_revision_id}-{safe_filename(filename)}"
        raw_path = os.path.join(self.ctx.dirs["style_raw"], raw_name)
        with open(raw_path, "wb") as fh:
            fh.write(data)
        clean_id = new_id("cln")
        parsed_id = new_id("prs")
        digest = sha256_bytes(data)
        # 暂存：先只插入新 revision/clean，不动旧版与活动快照
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO source_revisions(source_revision_id,source_id,book_id,file_name,format,raw_path,"
                "raw_sha256,source_note,imported_at,author_period,period_basis,status,parser_version,"
                "parsed_revision_id,clean_revision_id,replaces_revision_id,parsed_text,parse_diagnostic)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (new_revision_id, old["source_id"], book_id, filename, parsed.fmt, raw_path, digest,
                 old["source_note"], now_iso(), old["author_period"], old["period_basis"], "parsed", "parser.v1",
                 parsed_id, clean_id, revision_id, parsed.text, parsed.diagnostic),
            )
            conn.execute(
                "INSERT INTO clean_revisions(clean_revision_id,source_revision_id,text,mapping_json,operations_json,"
                "cleaner_version,created_at) VALUES(?,?,?,?,?,?,?)",
                (clean_id, new_revision_id, clean_text, json_dumps(mapping), json_dumps(operations),
                 CLEANER_VERSION, now_iso()),
            )
        try:
            counts = self._chunk_source(book_id, new_revision_id, clean_id, clean_text)
        except Exception:
            self._discard_staged_revision(new_revision_id, clean_id, raw_path)
            raise
        # 新版本构建成功后再原子切换，失败时旧活动快照保持不变
        append_deletion_ledger(self.ctx.data_root, {"book_id": book_id, "source_revision_id": revision_id,
                                                    "op": "revoke", "state": "pending"})
        with self.db.transaction() as conn:
            epoch = self._bump_revocation(conn, book_id, revision_id)
            conn.execute("UPDATE chunks SET retrieval_eligible=0 WHERE source_revision_id=?", (revision_id,))
            conn.execute("DELETE FROM chunks_fts WHERE chunk_id IN (SELECT chunk_id FROM chunks WHERE source_revision_id=?)",
                         (revision_id,))
            conn.execute("UPDATE source_revisions SET status='replaced' WHERE source_revision_id=?", (revision_id,))
            conn.execute("UPDATE style_snapshots SET status='invalid' WHERE book_id=? AND status='confirmed'",
                         (book_id,))
            conn.execute("UPDATE books SET style_snapshot_id=NULL WHERE book_id=?", (book_id,))
        append_deletion_ledger(self.ctx.data_root, {"book_id": book_id, "source_revision_id": revision_id,
                                                    "op": "revoke", "epoch": epoch, "state": "applied"})
        return {"revision_id": new_revision_id, "replaces": revision_id, "chunks": counts["chunks"],
                "revocation_epoch": epoch}

    def _discard_staged_revision(self, revision_id: str, clean_id: str, raw_path: str) -> None:
        with self.db.transaction() as conn:
            chunk_ids = [r["chunk_id"] for r in conn.execute(
                "SELECT chunk_id FROM chunks WHERE source_revision_id=?", (revision_id,)).fetchall()]
            for chunk_id in chunk_ids:
                conn.execute("DELETE FROM chunks_fts WHERE chunk_id=?", (chunk_id,))
            conn.execute("DELETE FROM chunks WHERE source_revision_id=?", (revision_id,))
            conn.execute("DELETE FROM scenes WHERE source_revision_id=?", (revision_id,))
            conn.execute("DELETE FROM clean_revisions WHERE clean_revision_id=?", (clean_id,))
            conn.execute("DELETE FROM source_revisions WHERE source_revision_id=?", (revision_id,))
        try:
            if os.path.exists(raw_path):
                os.remove(raw_path)
        except OSError:
            pass

    # ---------- 切片与标签 ----------
    def _chunk_source(self, book_id: str, revision_id: str, clean_id: str, text: str) -> dict[str, int]:
        scenes = self._segment_scenes(book_id, revision_id, clean_id, text)
        chunks_total = 0
        with self.db.transaction() as conn:
            for scene in scenes:
                conn.execute(
                    "INSERT INTO scenes(scene_id,book_id,source_revision_id,clean_revision_id,ordinal,start,\"end\","
                    "text,boundary_reason,chunker_version) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (scene["scene_id"], book_id, revision_id, clean_id, scene["ordinal"], scene["start"],
                     scene["end"], scene["text"], scene["reason"], CHUNKER_VERSION),
                )
                chunks = self._chunk_scene(scene)
                chunks_total += len(chunks)
                for idx, chunk in enumerate(chunks):
                    labels = self._tag_chunk(chunk["text"], chunk["chunk_id"])
                    chunk_id = chunk["chunk_id"]
                    conn.execute(
                        "INSERT INTO chunks(chunk_id,book_id,source_revision_id,clean_revision_id,scene_id,"
                        "parent_scene_id,previous_chunk_id,next_chunk_id,ordinal,text,text_sha256,start,\"end\","
                        "functions_json,pov,narrator_distance,tones_json,genre_tags_json,story_era_tags_json,"
                        "author_period,register,dialogue_characterized,foreign_entities_json,retrieval_eligible,"
                        "substyle_ids_json,statistics_json,chunker_version,tagger_version)"
                        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (chunk_id, book_id, revision_id, clean_id, scene["scene_id"], scene["scene_id"],
                         chunks[idx - 1]["chunk_id"] if idx > 0 else None,
                         None, idx, chunk["text"], sha256_text(chunk["text"]), chunk["start"], chunk["end"],
                         json_dumps(labels["functions"]), labels["pov"], labels["narrator_distance"],
                         json_dumps(labels["tones"]), json_dumps(labels["genre_tags"]),
                         json_dumps(labels["story_era_tags"]), labels["author_period"], labels["register"],
                         1 if labels["dialogue_characterized"] else 0, json_dumps(labels["foreign_entities"]),
                         1, "[]", json_dumps(labels["statistics"]), CHUNKER_VERSION, TAGGER_VERSION),
                    )
                    conn.execute("INSERT INTO chunks_fts(chunk_id,text) VALUES(?,?)", (chunk_id, chunk["text"]))
            # 回填 next_chunk_id
            for scene in scenes:
                rows = conn.execute("SELECT chunk_id FROM chunks WHERE scene_id=? ORDER BY ordinal",
                                    (scene["scene_id"],)).fetchall()
                for i, row in enumerate(rows[:-1]):
                    conn.execute("UPDATE chunks SET next_chunk_id=? WHERE chunk_id=?",
                                 (rows[i + 1]["chunk_id"], row["chunk_id"]))
        return {"scenes": len(scenes), "chunks": chunks_total}

    def _segment_scenes(self, book_id: str, revision_id: str, clean_id: str, text: str) -> list[dict[str, Any]]:
        blocks: list[tuple[int, int, str]] = []
        pattern = re.compile(r"(?:\n\s*\n)+")
        cursor = 0
        for match in pattern.finditer(text):
            if match.start() > cursor:
                seg = text[cursor:match.start()]
                if seg.strip():
                    blocks.append((cursor, match.start(), seg))
            cursor = match.end()
        if cursor < len(text) and text[cursor:].strip():
            blocks.append((cursor, len(text), text[cursor:]))
        if not blocks:
            blocks = [(0, len(text), text)]

        scenes: list[dict[str, Any]] = []
        current_start = blocks[0][0]
        current_end = blocks[0][1]
        current_parts: list[str] = [blocks[0][2]]
        reason = "完整段落分组"
        for start, end, block in blocks[1:]:
            heading = bool(CHAPTER_RE.match(block.strip()[:20]))
            if heading or (len("".join(current_parts)) >= 900 and len(current_parts) >= 2):
                scenes.append(self._make_scene(book_id, revision_id, clean_id, len(scenes) + 1,
                                               current_start, current_end,
                                               text[current_start:current_end],
                                               "章节/空行边界" if heading else reason))
                current_start, current_end, current_parts = start, end, [block]
            else:
                current_parts.append(block)
                current_end = end
        scenes.append(self._make_scene(book_id, revision_id, clean_id, len(scenes) + 1,
                                       current_start, current_end, text[current_start:current_end], reason))
        return scenes

    def _make_scene(self, book_id: str, revision_id: str, clean_id: str, ordinal: int,
                    start: int, end: int, text: str, reason: str) -> dict[str, Any]:
        return {
            "scene_id": f"scn-{revision_id[-8:]}-{ordinal:03d}",
            "ordinal": ordinal, "start": start, "end": end, "text": text, "reason": reason,
        }

    def _chunk_scene(self, scene: dict[str, Any]) -> list[dict[str, Any]]:
        text = scene["text"]
        base = scene["start"]
        paragraphs = [(m.start(), m.end()) for m in re.finditer(r"[^\n]+(?:\n[^\n]+)*", text) if m.group().strip()]
        chunks: list[dict[str, Any]] = []
        cur_start = None
        cur_end = None
        buf: list[str] = []
        size = 0
        target = 600
        minimum = 400
        maximum = 900

        def flush() -> None:
            nonlocal cur_start, cur_end, buf, size
            if cur_start is None:
                return
            chunk_text = text[cur_start:cur_end]
            chunks.append({
                "chunk_id": f"chk-{scene['scene_id'][-8:]}-{len(chunks) + 1:02d}",
                "text": chunk_text,
                "start": base + cur_start,
                "end": base + cur_end,
            })
            buf, size, cur_start, cur_end = [], 0, None, None

        for p_start, p_end in paragraphs:
            p_text = text[p_start:p_end]
            if size and size + len(p_text) > maximum:
                flush()
            if cur_start is None:
                cur_start, cur_end = p_start, p_end
            else:
                cur_end = p_end
            buf.append(p_text)
            size += len(p_text)
            if size >= target:
                flush()
        if buf and cur_start is not None:
            if size < minimum and len(chunks) > 0 and (size + len(text[cur_start:cur_end])) <= maximum:
                # 尾部不足 minimum 时并入上一块，避免碎片化
                prev = chunks[-1]
                if (prev["end"] - prev["start"]) + size <= maximum:
                    prev["end"] = base + cur_end
                    prev["text"] = text[(prev["start"] - base):cur_end]
                    cur_start = None
                    buf, size = [], 0
            if cur_start is not None:
                flush()
        if not chunks:
            chunks.append({"chunk_id": f"chk-{scene['scene_id'][-8:]}-01", "text": text,
                           "start": base, "end": base + len(text)})
        return chunks

    def _tag_chunk(self, text: str, chunk_id: str = "") -> dict[str, Any]:
        # 先做结构分层：标题/落款/未完/编辑备注不参与风格统计；unknown 保留但不计入正文
        blocks = parse_source_blocks(text)
        block_stats = compute_body_stats(blocks)
        content = "\n".join(block.text for block in blocks if block.kind == "body")
        dlg = DIALOGUE_RE.findall(content)
        dialogue_chars = sum(len(d) for d in dlg)
        quote_ratio = dialogue_chars / max(1, len(content))
        sentences = [s for s in re.split(r"[。！？!?]+", content) if s.strip()]
        commentary = sum(1 for s in sentences if COMMENTARY_RE.search(s))
        commentary_ratio = commentary / max(1, len(sentences))
        # 议论/回望是独立语义单元：不加 exposition 却硬贴 action 会把解释段误训练成动作段
        exposition = commentary_ratio >= 0.4 or (
            bool(MEMORY_CUE_RE.search(content)) and quote_ratio <= 0.05)
        functions = []
        if quote_ratio > 0.15:
            functions.append("dialogue")
        if exposition:
            functions.append("exposition")
        if sum(content.count(w) for w in ACTION_WORDS) >= 2 and not exposition:
            functions.append("action")
        if any(w in content for w in INNER_WORDS):
            functions.append("inner")
        if any(w in content for w in ENV_WORDS):
            functions.append("environment")
        if not functions:
            functions.append("transition")
        # 代词计数只作诊断；POV/叙述层级必须由 corpus_analyze 给出可定位证据
        first_pronoun = content.count("我") + content.count("我们")
        third_pronoun = content.count("他") + content.count("她") + content.count("他们")
        if first_pronoun > third_pronoun and first_pronoun >= 2:
            pov_statistical = "first"
        elif third_pronoun > 0:
            pov_statistical = "third_limited"
        else:
            pov_statistical = "unknown"
        tones = []
        for tone, words in TONE_LEXICON.items():
            if any(w in content for w in words):
                tones.append({"value": tone, "confidence": 0.55, "evidence": []})
        art_hash = sha256_text(text)
        art_id = chunk_id or "chunk-preview"
        genres = self._inferred_labels(content, GENRE_HINTS, art_id, art_hash)
        era = self._inferred_labels(content, ERA_HINTS, art_id, art_hash)
        entities = []
        for m in NAME_RE.finditer(content):
            name = m.group(1)
            if name not in ("他们", "你们", "我们", "自己", "对方", "有人", "一个"):
                entities.append(name)
        entities = list(dict.fromkeys(entities))[:12]
        median = float(statistics.median([len(s) for s in sentences])) if sentences else float(len(content))
        stats = {
            "count_policy": "unicode_nonspace_v1",
            "char_count": len([c for c in content if not c.isspace()]),
            "median_sentence_chars": round(median, 1),
            "dialogue_char_ratio": round(min(1.0, quote_ratio), 3),
            # 代词统计仅诊断，不作为视角结论
            "pov_statistical": pov_statistical,
            "pov_source": "semantic_required",
        }
        return {
            "functions": functions,
            "pov": "unknown",
            "pov_source": "semantic_required",
            "narrator_distance": "unknown",
            "tones": tones,
            "genre_tags": genres,
            "story_era_tags": era,
            "author_period": None,
            "foreign_entities": entities,
            "statistics": stats,
            "dialogue_characterized": quote_ratio > 0.15,
            "register": "日常口语" if quote_ratio > 0.15 else "书面叙述",
        }

    @staticmethod
    def _inferred_labels(text: str, lexicon: dict[str, tuple[str, ...]], artifact_id: str,
                         artifact_hash: str) -> list[dict[str, Any]]:
        labels = []
        for value, words in lexicon.items():
            hits = [w for w in words if w in text]
            if not hits:
                continue
            spans = []
            for word in hits[:4]:
                start = text.find(word)
                if start >= 0:
                    spans.append({"artifact_type": "sample", "artifact_id": artifact_id,
                                  "artifact_hash": artifact_hash, "start": start,
                                  "end": start + len(word), "offset_unit": "unicode_codepoint"})
            labels.append({"value": value,
                           "confidence": round(min(0.9, 0.5 + 0.1 * len(hits)), 2),
                           "evidence": spans})
        if not labels:
            labels = [{"value": "unknown", "confidence": 0.3, "evidence": []}]
        return labels

    # ---------- 档案与索引 ----------
    def rebuild_candidate(self, book_id: str) -> dict[str, Any]:
        self._require_book(book_id)
        epoch_row = self.db.q1("SELECT MAX(epoch) AS e FROM revocations WHERE book_id=?", (book_id,))
        epoch = int(epoch_row["e"] or 0)
        active_revisions = [r["source_revision_id"] for r in self.db.q(
            "SELECT source_revision_id FROM source_revisions WHERE book_id=? AND status IN ('parsed','active')",
            (book_id,))]
        chunks = self.db.q(
            "SELECT * FROM chunks WHERE book_id=? AND retrieval_eligible=1 ORDER BY source_revision_id, ordinal",
            (book_id,))
        if not chunks:
            raise AppError("STYLE_NO_MATCH", stage="profile", message="没有可用于建档的样文片段。")
        stats = self._aggregate_stats(chunks, active_revisions)
        profile_payload = self._infer_profile(book_id, chunks, stats)
        analysis = profile_payload.get("pov_analysis") or {}
        stats["pov_analysis"] = analysis
        stats["pov"] = str(analysis.get("pov") or "unknown")
        stats["pov_source"] = "corpus_analyze"
        prev = self.db.q1(
            "SELECT version,status FROM profile_revisions WHERE profile_id=? AND book_id=? ORDER BY version DESC",
            (f"profile-{book_id}", book_id))
        version = (prev["version"] if prev else 0) + 1
        profile = {
            "schema_version": "1.0",
            "profile_id": f"profile-{book_id}",
            "version": version,
            "parent_version": prev["version"] if prev else None,
            "status": "candidate",
            "evidence_quality": stats["evidence_quality"],
            "core_rules": profile_payload["core_rules"],
            "substyles": profile_payload["substyles"],
            "pov_analysis": profile_payload.get("pov_analysis") or {},
            "style_induction": profile_payload.get("induction") or {},
            "source_revision_ids": active_revisions,
            "feedback_event_ids": [],
            "created_at": now_iso(),
            "confirmed_at": None,
            "confirmation_event_id": None,
            "change_summary": f"基于 {len(active_revisions)} 个来源、{len(chunks)} 个片段生成候选档案",
            "content_hash": "",
        }
        profile["content_hash"] = sha256_text(json_dumps({k: v for k, v in profile.items() if k != "content_hash"}))
        pending = self.db.q(
            "SELECT * FROM style_preferences WHERE book_id=? AND status='pending_confirmation'"
            " AND revoked_at IS NULL", (book_id,))
        for pref in pending:
            profile["core_rules"].append({
                "rule_id": pref["preference_id"],
                "dimension": FEEDBACK_RULE_DIMENSION.get(pref["dimension"], "diction"),
                "instruction": pref["instruction"], "applies_when": "全章",
                "allowed_variation": "与已确认底色冲突时不覆盖底色",
                "confidence": 0.9, "evidence": [], "counterevidence": [],
                "evidence_status": "user_preference", "origin": "explicit_user_feedback",
            })
        profile["content_hash"] = sha256_text(json_dumps({k: v for k, v in profile.items() if k != "content_hash"}))
        index = self._build_index(book_id, chunks)
        profile["index_generation_id"] = index["generation"] or index.get("keyword_generation_id")
        profile["source_manifest_hash"] = index["manifest_hash"]
        profile["content_hash"] = sha256_text(json_dumps({k: v for k, v in profile.items() if k != "content_hash"}))
        with self.db.transaction() as conn:
            for source_id, pov in (analysis.get("source_pov") or {}).items():
                if pov and pov != "unknown":
                    conn.execute("UPDATE chunks SET pov=? WHERE book_id=? AND source_revision_id=?",
                                 (pov, book_id, source_id))
            conn.execute(
                "INSERT INTO profile_revisions(profile_id,version,book_id,status,payload_json,content_hash,"
                "created_at,confirmed_at,confirmation_event_id) VALUES(?,?,?,?,?,?,?,?,?)",
                (profile["profile_id"], version, book_id, "candidate", json_dumps(profile),
                 profile["content_hash"], profile["created_at"], None, None),
            )
        return {"profile": profile, "stats": stats, "index": index, "revocation_epoch": epoch}

    def _aggregate_stats(self, chunks: list[Any], revisions: list[str]) -> dict[str, Any]:
        per_source: dict[str, list[Any]] = {}
        for chunk in chunks:
            per_source.setdefault(chunk["source_revision_id"], []).append(chunk)
        medians: list[float] = []
        ratios: list[float] = []
        pov_counts: dict[str, int] = {}
        for rev, items in per_source.items():
            weight = 1.0 / max(1, len(items))
            for item in items:
                st = json_loads(item["statistics_json"], {})
                if float(st.get("char_count") or 0) <= 0:
                    continue  # 纯标题/落款块没有正文，不参与句长与对白统计
                medians.append(float(st.get("median_sentence_chars", 30)) * weight)
                ratios.append(float(st.get("dialogue_char_ratio", 0.2)) * weight)
                pov_counts[item["pov"]] = pov_counts.get(item["pov"], 0) + 1
        total = sum(1 for _ in chunks)
        dominant_pov = max(pov_counts.items(), key=lambda kv: kv[1])[0] if pov_counts else "unknown"
        return {
            "source_count": len(per_source),
            "chunk_count": total,
            "evidence_quality": "multi_source" if len(per_source) >= 2 else "single_source",
            "median_sentence_chars": round(sum(medians) / max(1, len(medians)), 1),
            "dialogue_char_ratio": round(sum(ratios) / max(1, len(ratios)), 3),
            "pov": dominant_pov,
            "source_ids": list(per_source.keys()),
        }

    def _infer_profile(self, book_id: str, chunks: list[Any], stats: dict[str, Any]) -> dict[str, Any]:
        """模型归纳核心规则；子风格必须来自真实片段簇，模型结果只作补充。"""
        sample, coverage = self._profile_samples(chunks)
        analysis = self._analyze_corpus(book_id, chunks)
        rules = self._fallback_rules(stats, analysis)
        substyles = self._fallback_substyles(stats, chunks, analysis)
        induction = {"model_rule_count": 0, "applied": False, "degraded_reason": "",
                     "sample_coverage": coverage,"structure_repair_calls":0}
        try:
            provider = get_generation(self.db, stage="style_profile")
            analysis_summary={"pov":analysis.get("pov"),"source_pov":analysis.get("source_pov",{}),
                "source_forms":{sid:{k:form.get(k) for k in ("genre","notes","status")}
                                for sid,form in (analysis.get("source_forms") or {}).items()}}
            payload = {
                "stats": {**stats, "pov": analysis.get("pov") or "unknown",
                          "corpus_analysis": analysis_summary},
                "sample_chunks": sample,
                "book_id": book_id,
            }
            def fit_payload(value):
                from ..prompts import build_messages
                from ..providers.request_resolver import BudgetExceeded
                while True:
                    candidate_payload=synthesize_style([],value["sample_chunks"]).to_payload()
                    candidate_payload["return_contract"].update(self._profile_output_contract())
                    # This is trusted program schema, not sample provenance.
                    # Keep its local object contract, but render it as JSON text
                    # so source_revision_id property definitions cannot be
                    # mistaken for actual author-source identifiers.
                    candidate_payload["return_contract"]["required_output"]=json_dumps(
                        candidate_payload["return_contract"]["required_output"])
                    if value.get("candidates",{}).get("structure_repair"):
                        candidate_payload["structure_repair"]=value["candidates"]["structure_repair"]
                    value["candidates"]=candidate_payload
                    fits=len(json_dumps(build_messages("style_profile",value))) <= 28000
                    if fits:
                        try:_make_request("style_profile",value,provider)
                        except BudgetExceeded:fits=False
                    if fits:
                        break
                    if not value["sample_chunks"]:
                        raise AppError("CONTEXT_OVERFLOW",stage="style_profile",message="结构修复材料超出本次外发预算，未截断证据。")
                    value["sample_chunks"].pop()
                induction["sample_coverage"]=self._sample_coverage(chunks,value["sample_chunks"])
                return value
            payload=fit_payload(payload)
            req = provider.generate(_make_request("style_profile",payload,provider))
            parsed = req.parsed
            missing=self._profile_missing_fields(parsed)
            if missing and provider.provider_id != "mock":
                repair={**payload,"sample_chunks":list(sample),"candidates":dict(payload["candidates"])}
                repair["candidates"]["structure_repair"]={"previous_candidate":parsed,
                    "missing_or_invalid_fields":missing,"max_additional_calls":1,
                    "instruction":"只补齐或修正缺项，保留原文证据与有效规则。general_support可以合法保留，"
                        "不要为过门将通用技巧改称作者特征；没有证据的机制应删去或标明限制。"
                        "author_pattern才要求具体步骤和不适用界限。substyles只能引用已返回rule_id。"}
                repair=fit_payload(repair)
                induction["structure_repair_calls"]=1
                req=provider.generate(_make_request("style_profile",repair,provider))
                parsed=req.parsed
                missing=self._profile_missing_fields(parsed)
            induction["unresolved_output_fields"]=missing
            if isinstance(parsed, dict) and parsed.get("core_rules"):
                by_id = {str(c["chunk_id"]): c for c in chunks}
                rules = [_normalize_rule(r, i, stats, by_id)
                         for i, r in enumerate(parsed["core_rules"])]
                induction["model_rule_count"] = len(rules)
                induction["applied"] = True
                if provider.provider_id != "mock":
                    from .evaluation import review_rules, specificity_gate
                    rules = review_rules(self.ctx, rules, self._source_map(book_id), book_id)
                    induction["specificity_gate"] = specificity_gate(rules)
                    induction["support_review"] = "same_model_isolated"
                model_substyles, rejected = self._normalize_model_substyles(
                    parsed.get("substyles"), rules, chunks, analysis)
                if model_substyles:
                    substyles = model_substyles
                induction["model_substyle_count"] = len(model_substyles)
                induction["substyle_rejections"] = rejected
            else:
                induction["response_chars"] = len(req.text or "")
                induction["parsed_keys"] = sorted(parsed.keys()) if isinstance(parsed, dict) else []
                induction["parse_empty"] = not bool(parsed)
                induction["degraded_reason"] = (
                    "模型返回未能解析成 JSON（可能被输出上限截断）" if not parsed
                    else "模型返回 JSON 但没有 core_rules 数组")
        except Exception as exc:
            induction["degraded_reason"] = f"{type(exc).__name__}: {exc}"
        if not induction["applied"]:
            try:
                with self.db.transaction() as conn:
                    conn.execute(
                        "INSERT INTO audit_events(event_id,book_id,event_type,payload_json,created_at)"
                        " VALUES(?,?,?,?,?)",
                        (new_id("ae"), book_id, "style_profile_degraded",
                         json_dumps(induction), now_iso()))
            except Exception:
                pass
        return {"core_rules": rules, "substyles": substyles,
                "pov_analysis": analysis, "induction": induction}

    @staticmethod
    def _profile_output_contract():
        rule_fields=["rule_id","dimension","instruction","applies_when","allowed_variation",
            "confidence","supports","kind","pattern","technique_steps","avoid_overgeneralization",
            "counterevidence_search"]
        return {"required_output":{
            "type":"object","required":["core_rules","substyles"],"properties":{
                "core_rules":{"type":"array","items":{"type":"object","required":rule_fields,
                    "properties":{"rule_id":{"type":"string"},"dimension":{"enum":["pov","distance","rhythm","dialogue","inner","rhetoric","diction","avoid"]},
                        "instruction":{"type":"string"},"applies_when":{"type":"string"},
                        "allowed_variation":{"type":"string"},"confidence":{"type":"number"},
                        "kind":{"enum":["general_support","author_pattern","substyle"]},
                        "pattern":{"type":"string"},"technique_steps":{"type":"array","items":{"type":"string"}},
                        "avoid_overgeneralization":{"type":"array","items":{"type":"string"}},
                        "counterevidence_search":{"type":"string","description":"说明在已提供样文中实际检查的反例与限制，不得假装搜索未提供材料"},
                        "supports":{"type":"array","items":{"type":"object","required":["source_revision_id","chunk_id","quote"],
                            "properties":{"source_revision_id":{"type":"string"},"chunk_id":{"type":"string"},"quote":{"type":"string"},"counter_quote":{"type":"string"}}}}}}},
                "substyles":{"type":"array","items":{"type":"object","required":["substyle_id","label","applicability","rule_ids","source_revision_ids"],
                    "properties":{"substyle_id":{"type":"string"},"label":{"type":"string"},"rule_ids":{"type":"array","items":{"type":"string"}},
                        "source_revision_ids":{"type":"array","items":{"type":"string"}},
                        "incompatible_substyle_ids":{"type":"array","items":{"type":"string"}},
                        "applicability":{"type":"object","required":["functions","pov","tones","genres"],"properties":{
                            "functions":{"type":"array","items":{"enum":list(FUNCTION_LABEL)}},
                            "pov":{"type":"array","items":{"enum":list(VALID_POV)}},
                            "tones":{"type":"array","items":{"type":"string"}},"genres":{"type":"array","items":{"type":"string"}}}}}}}}},
            "classification_policy":"general_support可以steps/avoid空数组；author_pattern必须给具体组织机制、非空步骤及不适用界限。"
                "检验长短句落差、铺陈到判断、回望与现场等全过程时，引用应覆盖足够上下文，不能只引末尾口号。"
                "不得为了达到数量将通用技巧冒充作者机制；第一人称样文不锁死未来小说视角。"}

    @staticmethod
    def _profile_missing_fields(parsed):
        if not isinstance(parsed,dict):return ["root:需要对象"]
        missing=[]
        rows=parsed.get("core_rules")
        if not isinstance(rows,list) or not rows:return ["core_rules:需要非空列表"]
        for i,row in enumerate(rows):
            if not isinstance(row,dict):missing.append(f"core_rules[{i}]:需要对象");continue
            for key in ("kind","pattern","technique_steps","avoid_overgeneralization","counterevidence_search"):
                if key not in row:missing.append(f"core_rules[{i}].{key}:缺失")
            if "kind" in row and row.get("kind") not in ("general_support","author_pattern","substyle"):
                missing.append(f"core_rules[{i}].kind:值非法")
            for key in ("pattern","counterevidence_search"):
                if key in row and not isinstance(row[key],str):missing.append(f"core_rules[{i}].{key}:需要字符串")
            for key in ("technique_steps","avoid_overgeneralization"):
                if key in row and (not isinstance(row[key],list) or any(not isinstance(s,str) for s in row[key])):
                    missing.append(f"core_rules[{i}].{key}:需要字符串列表")
            if row.get("kind")=="author_pattern" and (not row.get("technique_steps") or not row.get("avoid_overgeneralization")):
                missing.append(f"core_rules[{i}]:作者机制缺少步骤或不适用界限")
        subs=parsed.get("substyles")
        if not isinstance(subs,list):missing.append("substyles:需要列表")
        for i,sub in enumerate(subs if isinstance(subs,list) else []):
            if not isinstance(sub,dict):missing.append(f"substyles[{i}]:需要对象");continue
            app=sub.get("applicability")
            if not isinstance(app,dict):missing.append(f"substyles[{i}].applicability:需要对象");continue
            for key in ("functions","pov","tones","genres"):
                if not isinstance(app.get(key),list):missing.append(f"substyles[{i}].applicability.{key}:需要列表")
            for key,allowed in (("functions",FUNCTION_LABEL),("pov",VALID_POV)):
                if isinstance(app.get(key),list) and any(v not in allowed for v in app[key]):
                    missing.append(f"substyles[{i}].applicability.{key}:值非法")
            if not isinstance(sub.get("rule_ids"),list):missing.append(f"substyles[{i}].rule_ids:需要列表")
        return missing

    @staticmethod
    def _sample_coverage(chunks,samples):
        totals={};selected={}
        for chunk in chunks:
            source=str(chunk["source_revision_id"])
            totals[source]=totals.get(source,0)+sum(not c.isspace() for c in chunk["text"])
        for sample in samples:
            source=str(sample["source_revision_id"])
            selected[source]=selected.get(source,0)+sum(not c.isspace() for c in sample["text"])
        return {source:{"available_nonspace_chars":total,"selected_nonspace_chars":selected.get(source,0),
            "coverage_ratio":round(selected.get(source,0)/max(1,total),4),
            "uncovered_reason":"" if selected.get(source,0)==total else "本次输入预算限制，按首中尾自然分块均衡选择；未截断半句，未覆盖部分不作已学习保证"}
                for source,total in totals.items()}

    @classmethod
    def _profile_samples(cls,chunks,char_budget=8000):
        groups={}
        for chunk in chunks:groups.setdefault(str(chunk["source_revision_id"]),[]).append(chunk)
        order={}
        for source,items in groups.items():
            positions=list(dict.fromkeys([0,len(items)//2,len(items)-1]+list(range(len(items)))))
            order[source]=[items[i] for i in positions]
        samples=[];used=0
        for depth in range(max((len(v) for v in order.values()),default=0)):
            for source,items in order.items():
                if depth>=len(items):continue
                chunk=items[depth];text=str(chunk["text"])
                if used+len(text)>char_budget:
                    units=re.split(r"(?<=[。！？!?；;])|(?<=\n)",text)
                    kept=[]
                    for unit in units:
                        if used+sum(map(len,kept))+len(unit)>char_budget:break
                        kept.append(unit)
                    text="".join(kept)
                if not text.strip():continue
                samples.append({"chunk_id":chunk["chunk_id"],"source_revision_id":source,"text":text,
                    "pov":chunk["pov"],"functions":json_loads(chunk["functions_json"],[])})
                used+=len(text)
        return samples,cls._sample_coverage(chunks,samples)

    def _analyze_corpus(self, book_id: str, chunks: list[Any]) -> dict[str, Any]:
        """语义分析叙述层级；引文必须可定位，失败即 unknown，不以代词统计作结论。"""
        groups: dict[str, list[Any]] = {}
        for chunk in chunks:
            groups.setdefault(chunk["source_revision_id"], []).append(chunk)
        sources = []
        for source_id, items in groups.items():
            picked = items[:1] + items[len(items) // 2:len(items) // 2 + 1] + items[-1:]
            samples = []
            seen = set()
            for item in picked:
                if item["chunk_id"] in seen:
                    continue
                seen.add(item["chunk_id"])
                samples.append({"chunk_id": item["chunk_id"], "text": item["text"]})
            sources.append({"source_revision_id": source_id, "samples": samples})
        result = {"pov": "unknown", "source_pov": {}, "source_forms": {}, "evidence": [],
                  "method": "corpus_analyze", "degraded_reason": ""}
        try:
            provider = get_generation(self.db, stage="corpus_analyze")
            req = provider.generate(_make_request("corpus_analyze", {
                "book_id": book_id, "sources": sources,
            }, provider))
            parsed = req.parsed if isinstance(req.parsed, dict) else {}
        except Exception as exc:
            result["degraded_reason"] = f"corpus_analyze 不可用：{exc}"
            return result
        valid: dict[str, str] = {}
        evidence: list[dict[str, Any]] = []
        rows = parsed.get("sources") or []
        if not isinstance(rows, list):
            rows = []
        seen_sources = set()
        duplicate_sources = {str(item.get("source_revision_id") or "") for item in rows
                             if isinstance(item, dict) and
                             sum(isinstance(other, dict) and other.get("source_revision_id") == item.get("source_revision_id")
                                 for other in rows) > 1}
        for item in rows:
            if not isinstance(item, dict):
                continue
            source_id = str(item.get("source_revision_id") or "")
            if source_id not in groups or source_id in duplicate_sources or source_id in seen_sources:
                continue
            seen_sources.add(source_id)
            pov = str(item.get("pov") or "unknown")
            if pov not in ("first", "third_limited", "third_omniscient", "mixed", "unknown"):
                pov = "unknown"
            raw_evidence = item.get("evidence") or []
            if not isinstance(raw_evidence, list):
                raw_evidence = []
            quotes = [e.get("text") for e in raw_evidence
                      if isinstance(e, dict) and str(e.get("text") or "").strip()]
            located = None
            corpus = "".join(c["text"] for c in groups[source_id])
            for quote in quotes:
                if corpus.count(str(quote)) == 1 and any(str(quote) in c["text"] for c in groups[source_id]):
                    located = {"source_revision_id": source_id, "text": str(quote)}
                    break
            if located is None:
                continue
            # Preserve the semantic document-form assessment with the exact
            # source evidence; never infer it from a filename or pronoun count.
            genre = str(item.get("genre") or "unknown").strip()[:128]
            notes = str(item.get("notes") or "").strip()[:1024]
            result["source_forms"][source_id] = {
                "genre": genre or "unknown", "notes": notes,
                "evidence": [located], "status": "model_inferred"}
            if pov != "unknown":
                valid[source_id] = pov
            evidence.append(located)
        result["source_pov"] = valid
        result["evidence"] = evidence
        distinct = {p for p in valid.values() if p != "unknown"}
        if len(distinct) == 1:
            result["pov"] = next(iter(distinct))
        elif len(distinct) > 1:
            result["pov"] = "mixed"
        else:
            result["degraded_reason"] = result["degraded_reason"] or "语义视角证据不足"
        return result

    @staticmethod
    def _normalize_model_substyles(raw_substyles, rules, chunks, analysis):
        """A model may group supported rules; it cannot invent executable rules.

        Membership is tied to active, located rule evidence. Applicability may
        narrow those rules, while the book's POV remains the final authority.
        """
        if not isinstance(raw_substyles, list):
            return [], ["substyles 不是列表"]
        rules_by_id = {str(r.get("rule_id")): r for r in rules if isinstance(r, dict)
                       and r.get("evidence") and r.get("semantic_support") == "supported"}
        chunks_by_id = {str(c["chunk_id"]): c for c in chunks if int(c["retrieval_eligible"] or 0)}
        active_sources = {str(c["source_revision_id"]) for c in chunks_by_id.values()}
        ids = [str(s.get("substyle_id") or "") for s in raw_substyles if isinstance(s, dict)]
        out, rejected = [], []
        for raw in raw_substyles:
            if not isinstance(raw, dict):
                rejected.append("子风格不是对象"); continue
            sid = str(raw.get("substyle_id") or "").strip()
            label = str(raw.get("label") or "").strip()
            references = raw.get("rule_ids")
            if references is None:
                nested = raw.get("rules") or []
                references = [r.get("rule_id") for r in nested if isinstance(r, dict)] if isinstance(nested, list) else []
            if (not sid or ids.count(sid) != 1 or not label or not isinstance(references, list)
                    or not references or any(str(rid) not in rules_by_id for rid in references)):
                rejected.append(f"{sid or '(空ID)'}: ID/标签/已核查规则引用不完整"); continue
            selected = [rules_by_id[rid] for rid in dict.fromkeys(map(str, references))]
            supporting = [chunks_by_id.get(str(e.get("artifact_id") or ""))
                          for rule in selected for e in rule.get("evidence", [])]
            if not supporting or any(c is None for c in supporting):
                rejected.append(f"{sid}: 支持片段已失效"); continue
            spans = [e for rule in selected for e in rule.get("evidence", [])]
            def current_span(span, chunk):
                a, b = span.get("start"), span.get("end")
                return (isinstance(a, int) and not isinstance(a, bool) and isinstance(b, int)
                        and not isinstance(b, bool) and 0 <= a < b <= len(chunk["text"])
                        and str(span.get("artifact_hash") or "") == str(chunk["text_sha256"])
                        and str(span.get("source_revision_id") or chunk["source_revision_id"]) == str(chunk["source_revision_id"]))
            if any(not current_span(span, chunk) for span, chunk in zip(spans, supporting)):
                rejected.append(f"{sid}: 规则证据与当前片段不一致"); continue
            evidence_sources = {str(c["source_revision_id"]) for c in supporting}
            declared = raw.get("source_revision_ids")
            if (declared is not None and (not isinstance(declared, list) or
                    not set(map(str, declared)).issubset(active_sources) or
                    evidence_sources != set(map(str, declared)))):
                rejected.append(f"{sid}: 来源与规则证据不一致"); continue
            app = raw.get("applicability") or {}
            description = app if isinstance(app, str) else ""
            app = app if isinstance(app, dict) else {}
            functions = app.get("functions")
            if functions is None:
                functions = sorted({fn for c in supporting for fn in json_loads(c["functions_json"], [])})
            if (not isinstance(functions, list) or not functions or
                    any(fn not in FUNCTION_LABEL for fn in functions)):
                rejected.append(f"{sid}: 无有效场景功能"); continue
            povs = app.get("pov") or []
            if not isinstance(povs, list) or any(p not in VALID_POV for p in povs):
                rejected.append(f"{sid}: 视角范围非法"); continue
            forms = sorted({str((analysis.get("source_forms", {}).get(source) or {}).get("genre") or "unknown")
                            for source in evidence_sources} - {"unknown", ""})
            genres = app.get("genres") or []
            tones = app.get("tones") or []
            if any(not isinstance(values, list) or any(not isinstance(v, str) for v in values)
                   for values in (genres, tones)):
                rejected.append(f"{sid}: 题材/语气范围非法"); continue
            out.append({"substyle_id": sid, "label": label,
                "applicability": {"functions": list(dict.fromkeys(functions)),
                    "pov": [p for p in povs if p != "unknown"], "tones": tones,
                    "genres": genres, "document_forms": forms, "description": description,
                    "author_period": None},
                "rules": selected, "source_revision_ids": sorted(evidence_sources),
                "origin": "model_grouped_supported_rules", "semantic_support": "supported",
                "incompatible_substyle_ids": raw.get("incompatible_substyle_ids") or []})
        kept_ids = {s["substyle_id"] for s in out}
        for sub in out:
            refs = sub["incompatible_substyle_ids"]
            sub["incompatible_substyle_ids"] = [str(x) for x in refs if str(x) in kept_ids and str(x) != sub["substyle_id"]] if isinstance(refs, list) else []
        return out, rejected

    @staticmethod
    def _balanced_sample(chunks: list[Any], per_source: int = 2, limit: int = 8) -> list[dict[str, Any]]:
        """按来源均衡取样；按自然句群切片，不在半句处截断。"""
        groups: dict[str, list[Any]] = {}
        for chunk in chunks:
            groups.setdefault(chunk["source_revision_id"], []).append(chunk)
        out: list[dict[str, Any]] = []
        for offset in range(per_source):
            for items in groups.values():
                if offset < len(items) and len(out) < limit:
                    item = items[offset]
                    text = StyleService._sentence_window(item["text"], 180, 400)
                    out.append({"chunk_id": item["chunk_id"],
                                "source_revision_id": item["source_revision_id"],
                                "text": text,
                                "pov": item["pov"], "functions": json_loads(item["functions_json"], [])})
        return out

    @staticmethod
    def _valid_substyles(items: list[Any]) -> list[dict[str, Any]]:
        out = []
        for item in items:
            if not isinstance(item, dict):
                continue
            if not item.get("substyle_id") or not item.get("applicability"):
                continue
            if not item.get("source_revision_ids"):
                continue
            out.append(item)
        return out

    def _compute_tags(self, chunks: list[Any]) -> dict[str, Any]:
        genre_counts: dict[str, int] = {}
        evidence: dict[str, list[str]] = {}
        period_evidence: list[str] = []
        for chunk in chunks:
            for tag in json_loads(chunk["genre_tags_json"], []):
                value = str(tag.get("value") or "unknown")
                if value == "unknown":
                    continue
                genre_counts[value] = genre_counts.get(value, 0) + 1
                evidence.setdefault(value, []).extend(str(x) for x in tag.get("evidence") or [])
        genres = [{"value": value, "count": count, "evidence": sorted(set(evidence.get(value, [])))[:6]}
                  for value, count in sorted(genre_counts.items(), key=lambda kv: -kv[1])]
        if not genres:
            genres = [{"value": "unknown", "count": 0, "evidence": [], "reason": "样文无足够题材证据"}]
        # 文件mtime不作为创作时期证据；无用户标签时只能unknown
        return {
            "genres": genres,
            "author_period": {"value": "unknown", "evidence": period_evidence,
                              "reason": "未提供作者创作时期；不使用文件修改时间推断"},
        }

    def _fallback_rules(self, stats: dict[str, Any],
                        analysis: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        pov = (analysis or {}).get("pov") or "unknown"
        median = int(stats["median_sentence_chars"])
        ratio = int(stats["dialogue_char_ratio"] * 100)
        quality = "unlearned"
        pov_text = (f"沿用样文经语义核对的叙述视角（{pov}），不擅自切换"
                    if pov != "unknown" else "叙述视角尚未获得可定位证据，保持本书已确认视角，不模仿未证实的人称")
        base = [
            ("pov", "叙述视角", pov_text, 0.7),
            ("rhythm", "句段节奏", f"句段节奏参考样文：中位句长约{median}字，短句推进为主", 0.6),
            ("dialogue", "对白承接", f"对白约占{ratio}%，台词之间用动作或停顿承接，不逐句解释", 0.65),
            ("inner", "心理呈现", "心理贴近当下动作与短内心反应，避免段末总结情绪原因", 0.6),
            ("rhetoric", "修辞密度", "修辞克制，不用成串比喻替代动作与信息推进", 0.55),
            ("avoid", "避用", "避免模板套话、重复解释已明白的信息、为凑字数而无事发生", 0.6),
        ]
        return [
            {
                "rule_id": f"r-{dim}", "dimension": dim, "instruction": text,
                "applies_when": "全章", "allowed_variation": "情绪高点或场景转换处可适度放宽",
                "confidence": conf, "evidence": [], "counterevidence": [],
                "evidence_status": quality, "origin": "generic_fallback",
                "degradation_reason": "通用底色兜底：未能获得逐条样文证据",
            }
            for dim, _label, text, conf in base
        ]

    def _fallback_substyles(self, stats: dict[str, Any], chunks: list[Any] | None = None,
                            analysis: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """按功能/视角聚类生成可解释子风格；视角优先使用语义核对结果。"""
        groups: dict[tuple[str, str], list[Any]] = {}
        source_pov = (analysis or {}).get("source_pov") or {}
        for chunk in chunks or []:
            functions = json_loads(chunk["functions_json"], []) or ["transition"]
            pov = source_pov.get(chunk["source_revision_id"]) or chunk["pov"]
            key = (functions[0], pov)
            groups.setdefault(key, []).append(chunk)
        substyles = []
        for (function, pov), items in groups.items():
            label, rules_text = FUNCTION_LABEL.get(function, FUNCTION_LABEL["transition"])
            tones = []
            for item in items:
                tones.extend(str(t.get("value")) for t in json_loads(item["tones_json"], []))
            tone = max(set(tones), key=tones.count) if tones else "克制"
            sources = sorted({i["source_revision_id"] for i in items})
            sub_id = f"sub-{function}-{pov}"
            supporting = items[:4]
            spans = [{"artifact_type": "sample", "artifact_id": i["chunk_id"],
                      "artifact_hash": i["text_sha256"], "start": i["start"], "end": i["end"],
                      "offset_unit": "unicode_codepoint"} for i in supporting]
            substyles.append({
                "substyle_id": sub_id,
                "label": f"{label}（{pov}）",
                "applicability": {"functions": [function], "pov": [pov], "tones": [tone],
                                  "genres": ["unknown"], "author_period": None},
                "rules": [{
                    "rule_id": f"{sub_id}-r{i}",
                    "dimension": SUBTYLE_RULE_DIMENSION.get(function, "rhythm"),
                    "instruction": text, "applies_when": label,
                    "allowed_variation": "场景功能变化时可换用其他兼容子风格",
                    "confidence": 0.6, "evidence": spans,
                    "counterevidence": [],
                    "evidence_status": "single_source" if len(sources) == 1 else "unlearned",
                    "origin": "sample_inference",
                    "degradation_reason": "子风格规则为功能模板，未逐条语义确认",
                } for i, text in enumerate(rules_text, 1)],
                "source_revision_ids": sources,
                "incompatible_substyle_ids": [
                    f"sub-{other_function}-{other_pov}"
                    for (other_function, other_pov), other_items in groups.items()
                    if other_function == function and (other_pov != pov or any(
                        tone in TONE_CONFLICT.get(str(t.get("value")), set())
                        for item in other_items for t in json_loads(item["tones_json"], [])))
                ],
            })
        if not substyles:
            substyles = [{
                "substyle_id": "sub-default", "label": "通用叙述与对白",
                "applicability": {"functions": ["dialogue", "action", "inner"], "pov": [stats["pov"]],
                                  "tones": ["克制"], "genres": ["unknown"], "author_period": None},
                "rules": [], "incompatible_substyle_ids": [],
                "source_revision_ids": stats["source_ids"],
            }]
        return substyles

    def _build_index(self, book_id: str, chunks: list[Any]) -> dict[str, Any]:
        """每次重建只写入新索引代；活动代与已确认快照绑定，不看新模型结果覆盖。"""
        manifest = sha256_text(json_dumps([c["text_sha256"] for c in chunks]))
        provider = get_embedding(self.db)
        vectors: list[list[float]] = []
        probe: dict[str, Any] = {}
        reason = ""
        if provider is None:
            reason = "未配置嵌入模型；仅使用元数据与中文全文检索"
        else:
            probe = provider.probe()
            if not probe.get("available"):
                reason = probe.get("error") or "嵌入服务不可用"
            else:
                texts = [c["text"] for c in chunks]
                try:
                    for i in range(0, len(texts), 16):
                        res = provider.embed(texts[i:i + 16], purpose="document")
                        vectors.extend(res.vectors)
                except AppError as exc:
                    reason = exc.user_message
        dims = len(vectors[0]) if vectors else 0
        if vectors and (dims <= 0 or len(vectors) != len(chunks)):
            reason = reason or "嵌入结果数量或维度不完整"
            vectors = []
            dims = 0
        if not vectors:
            generation_id = new_id("idx")
            with self.db.transaction() as conn:
                conn.execute(
                    "INSERT INTO index_generations(generation_id,book_id,status,embedding_provider_id,"
                    "embedding_model_id,embedding_model_digest,dimensions,normalized,distance,"
                    "embedding_recipe_version,chunker_version,tagger_version,source_revision_ids_json,"
                    "chunk_count,manifest_hash,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (generation_id, book_id, "keyword_only", "none", "keyword_only",
                     sha256_text(f"keyword-only:{manifest}"), 0, 0, "cosine", "keyword-only-v1",
                     CHUNKER_VERSION, TAGGER_VERSION,
                     json_dumps(sorted({c["source_revision_id"] for c in chunks})), len(chunks),
                     manifest, now_iso()),
                )
            return {"status": "degraded_keyword_only", "reason": reason or "嵌入不可用",
                    "generation": None, "keyword_generation_id": generation_id,
                    "manifest_hash": manifest, "chunk_count": len(chunks)}
        generation_id = new_id("idx")
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO index_generations(generation_id,book_id,status,embedding_provider_id,"
                "embedding_model_id,embedding_model_digest,dimensions,normalized,distance,embedding_recipe_version,"
                "chunker_version,tagger_version,source_revision_ids_json,chunk_count,manifest_hash,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (generation_id, book_id, "ready", probe["provider_id"], probe["model_id"],
                 probe.get("model_digest") or f"embedding:{probe['model_id']}", dims,
                 1 if probe.get("normalized") else 0, "cosine", "style-query-v1", CHUNKER_VERSION,
                 TAGGER_VERSION, json_dumps(sorted({c["source_revision_id"] for c in chunks})), len(chunks),
                 manifest, now_iso()),
            )
            for chunk, vec in zip(chunks, vectors):
                conn.execute("INSERT OR REPLACE INTO chunk_vectors(generation_id,chunk_id,book_id,vector_json)"
                             " VALUES(?,?,?,?)",
                             (generation_id, chunk["chunk_id"], book_id, json_dumps(vec)))
        return {"status": "ready", "generation": generation_id, "generation_id": generation_id,
                "manifest_hash": manifest, "dimensions": dims,
                "model": probe["model_id"], "chunk_count": len(chunks)}

    # ---------- 试写与确认 ----------
    def evaluate_learning_run(self, profile: dict[str, Any]) -> StyleLearningRun:
        """用当前片段把 profile 的证据逐条回链；返回四态学习结果，不修改任何数据。"""
        book_id = _profile_book_id(profile)
        return evaluate_learning_run(profile, source_map=self._source_map(book_id),
                                     data_root=self.ctx.data_root)

    def _source_map(self, book_id: str) -> dict[str, dict[str, Any]]:
        if not book_id:
            return {}
        rows = self.db.q(
            "SELECT chunk_id,text,source_revision_id,text_sha256,retrieval_eligible"
            " FROM chunks WHERE book_id=?", (book_id,))
        return {
            str(row["chunk_id"]): {
                "text": row["text"],
                "source_revision_id": row["source_revision_id"],
                "text_sha256": row["text_sha256"],
                "status": "active" if int(row["retrieval_eligible"] or 0) else "revoked",
            } for row in rows
        }

    def _current_member_manifest(self, book_id: str) -> str:
        rows = self.db.q(
            "SELECT text_sha256 FROM chunks WHERE book_id=? AND retrieval_eligible=1"
            " ORDER BY source_revision_id, ordinal", (book_id,))
        return sha256_text(json_dumps([str(r["text_sha256"]) for r in rows]))

    def _verify_candidate_bindings(self, profile: dict[str, Any], book_id: str) -> str:
        """确认绑定当前显示的成员/索引；新增或撤回样文后旧候选不得直接生效。"""
        manifest = self._current_member_manifest(book_id)
        if profile.get("source_manifest_hash") and manifest != profile["source_manifest_hash"]:
            raise AppError("IDEMPOTENCY_CONFLICT", stage="confirm_candidate",
                           message="候选构建后样文成员已变化（新增或撤回）；请重新构建候选后再确认，新增样文不会自动激活。")
        bound = str(profile.get("index_generation_id") or "")
        if bound:
            index_row = self.db.q1("SELECT * FROM index_generations WHERE generation_id=? AND book_id=?",
                                   (bound, book_id))
            if index_row is None or index_row["status"] not in ("ready", "keyword_only"):
                raise AppError("INDEX_BINDING_MISMATCH", stage="confirm_candidate",
                               message="候选绑定的索引代不可用；请重新构建候选。")
            if profile.get("source_manifest_hash") and \
                    index_row["manifest_hash"] != profile["source_manifest_hash"]:
                raise AppError("INDEX_BINDING_MISMATCH", stage="confirm_candidate",
                               message="候选绑定的索引内容已变化；请重新构建候选。")
            return bound
        index_row = self.db.q1(
            "SELECT generation_id FROM index_generations WHERE book_id=? AND status='ready'"
            " ORDER BY created_at DESC", (book_id,))
        return index_row["generation_id"] if index_row else "idx-keyword-only"

    def confirm_candidate(self, candidate_hash: str, operation_id: str, confirmation_kind: str,
                          *, book_id: str | None = None, profile_version: int | None = None,
                          trial_id: str | None = None, confirmation_source: str = "internal") -> dict[str, Any]:
        """按当前显示的候选哈希确认；开发模拟只在 development_test 根生效，正式根需作者整体确认。"""
        kind = str(confirmation_kind or "")
        if kind not in CONFIRMATION_KINDS:
            raise AppError("VALIDATION_ERROR", stage="confirm_candidate",
                           message="确认类型必须是 author（作者整体确认）或 development_test（开发模拟）。")
        dev_root = is_development_root(self.ctx.data_root)
        if kind == "development_test" and not dev_root:
            raise AppError("VALIDATION_ERROR", stage="confirm_candidate",
                           message="模拟确认只作用 development_test 数据根；正式数据根只接受作者整体确认。")
        if kind == "author" and dev_root:
            raise AppError("VALIDATION_ERROR", stage="confirm_candidate",
                           message="development_test 数据根只允许模拟确认，不能把开发模拟写成作者认可。")
        if not candidate_hash:
            raise AppError("VALIDATION_ERROR", stage="confirm_candidate", message="缺少候选内容哈希。")
        rows = self.db.q("SELECT * FROM profile_revisions WHERE content_hash=?", (candidate_hash,))
        if book_id:
            rows = [r for r in rows if r["book_id"] == book_id]
        if profile_version is not None:
            rows = [r for r in rows if int(r["version"]) == int(profile_version)]
        if not rows:
            raise AppError("IDEMPOTENCY_CONFLICT", stage="confirm_candidate",
                           message="确认的候选与当前候选内容不一致；请重新查看候选档案。")
        row = rows[0]
        book_id = str(row["book_id"])
        book = self._require_book(book_id)
        profile = json_loads(row["payload_json"], {})
        run = self.evaluate_learning_run(profile)
        if kind == "author" and not run.gate["passed"]:
            raise AppError("VALIDATION_ERROR", stage="confirm_candidate",
                           message="候选未达到整体确认门槛：" + "；".join(run.gate["missing"]))
        confirmation_source=("local_user_action" if kind=="author" and confirmation_source=="local_user_action"
                             else "internal")
        confirmed_trial=None
        if trial_id or confirmation_source=="local_user_action":
            confirmed_trial=self.db.q1("SELECT trial_id,text FROM trial_writes WHERE trial_id=? AND book_id=? AND profile_version=?",
                                      (trial_id or "",book_id,int(row["version"])))
            if confirmed_trial is None:
                raise AppError("VALIDATION_ERROR",stage="confirm_candidate",
                               message="作者确认需要当前作品、当前候选版本对应的试写，请重新查看试写。")
        if operation_id:
            existing = self.db.q1(
                "SELECT payload_json FROM audit_events WHERE book_id=? AND event_type='style_candidate_confirmed'"
                " AND payload_json LIKE ?", (book_id, f'%"operation_id":"{operation_id}"%'))
            if existing:
                payload = json_loads(existing["payload_json"], {})
                snap = self.db.q1("SELECT * FROM style_snapshots WHERE snapshot_id=?",
                                  (payload.get("snapshot_id"),))
                return {"snapshot": self._snapshot_dict(snap), "idempotent": True,
                        "learning_run": self.evaluate_learning_run(profile).to_dict()}
        index_id = self._verify_candidate_bindings(profile, book_id)
        epoch = int((self.db.q1("SELECT MAX(epoch) AS e FROM revocations WHERE book_id=?", (book_id,)) or
                     {"e": 0})["e"] or 0)
        now = now_iso()
        snapshot_id = new_id("ss")
        snap_status = "confirmed" if kind == "author" else "development_test"
        profile["status"] = "confirmed"
        profile["confirmed_at"] = now
        profile["confirmation_event_id"] = operation_id
        profile["confirmation_kind"] = kind
        profile["confirmation_provenance"] = kind
        profile["confirmation_source"] = confirmation_source
        if kind=="author" and confirmed_trial is not None:
            profile["confirmed_trial_id"]=confirmed_trial["trial_id"]
            profile["confirmed_trial_hash"]=sha256_text(confirmed_trial["text"])
        profile["legacy_status"] = row["status"]
        profile["learning_state"] = run.learning_state
        profile["learning_gate"] = run.gate
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE profile_revisions SET status='confirmed', payload_json=?, confirmed_at=?,"
                " confirmation_event_id=? WHERE profile_id=? AND version=?",
                (json_dumps(profile), now, operation_id, row["profile_id"], row["version"]),
            )
            conn.execute(
                "INSERT INTO style_snapshots(snapshot_id,book_id,profile_id,profile_version,"
                "index_generation_id,source_revision_ids_json,status,substyle_policy_version,"
                "revocation_epoch,parent_snapshot_id,created_at,confirmed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (snapshot_id, book_id, row["profile_id"], row["version"], index_id,
                 json_dumps(profile.get("source_revision_ids", [])), snap_status, SUBSTYLE_POLICY_VERSION,
                 epoch, book["style_snapshot_id"], now, now),
            )
            if kind == "author":
                # 只保留历史快照，不覆盖正式主风格之外的任何正文
                conn.execute("UPDATE style_snapshots SET status='retired' WHERE book_id=? AND status='confirmed'"
                             " AND snapshot_id!=?", (book_id, snapshot_id))
                conn.execute("UPDATE books SET style_snapshot_id=?, status='ready', updated_at=? WHERE book_id=?",
                             (snapshot_id, now, book_id))
            conn.execute("INSERT INTO audit_events(event_id,book_id,event_type,payload_json,created_at)"
                         " VALUES(?,?,?,?,?)",
                         (new_id("ae"), book_id, "style_candidate_confirmed",
                          json_dumps({"snapshot_id": snapshot_id, "profile_version": row["version"],
                                      "operation_id": operation_id, "candidate_hash": candidate_hash,
                                      "confirmation_kind": kind, "learning_state": run.learning_state,
                                      "confirmation_source": confirmation_source,
                                      "confirmed_trial_id":profile.get("confirmed_trial_id"),
                                      "confirmed_trial_hash":profile.get("confirmed_trial_hash"),
                                      "confirmed_at":now,
                                      "gate_passed": run.gate["passed"],
                                      "evidenced_rule_count": run.evidenced_rule_count}), now))
        snap = self.db.q1("SELECT * FROM style_snapshots WHERE snapshot_id=?", (snapshot_id,))
        return {"snapshot": self._snapshot_dict(snap), "profile": profile,
                "learning_run": self.evaluate_learning_run(profile).to_dict(), "idempotent": False}

    def trial_write(self, book_id: str, profile_version: int | None = None) -> dict[str, Any]:
        book = self._require_book(book_id)
        if profile_version is None:
            row = self.db.q1("SELECT version FROM profile_revisions WHERE book_id=? ORDER BY version DESC",
                             (book_id,))
            if row is None:
                raise AppError("STYLE_NOT_CONFIRMED", stage="trial")
            profile_version = row["version"]
        profile_row = self.db.q1("SELECT * FROM profile_revisions WHERE profile_id=? AND version=?",
                                 (f"profile-{book_id}", profile_version))
        if profile_row is None:
            raise AppError("NOT_FOUND", stage="trial")
        profile = json_loads(profile_row["payload_json"], {})
        try:
            provider = get_generation(self.db, stage="trial")
            from ..prompts import build_messages

            result = provider.generate(_make_request("trial", {
                "profile": profile,
                "direction": f"{book['title_working']}，{book['core_idea']}",
                "character_name": "他",
                "request_id": new_id("trial"),
                "book_id": book_id,
            }, provider))
            parsed = result.parsed or {}
            trial_text = str(parsed.get("trial_text") or result.text or "")[:1200]
            summary = parsed.get("summary") or []
        except AppError:
            raise
        except Exception as exc:
            raise AppError("MODEL_UNAVAILABLE", stage="trial", detail=str(exc))
        if not trial_text.strip():
            raise AppError("MODEL_UNAVAILABLE", stage="trial", message="模型未返回试写文本")
        trial_id = new_id("trial")
        self.db.execute(
            "INSERT INTO trial_writes(trial_id,book_id,profile_version,text,summary_json,provider_fingerprint,"
            "created_at) VALUES(?,?,?,?,?,?,?)",
            (trial_id, book_id, profile_version, trial_text, json_dumps(summary), result.fingerprint, now_iso()),
        )
        return {"trial_id": trial_id, "profile_version": profile_version, "text": trial_text,
                "summary": summary, "mock": provider.provider_id == "mock"}

    def effect_fragments(self, book_id: str, profile_version: int | None = None,
                         kinds: tuple[str, ...] = ("dialogue", "inner", "action")) -> dict[str, Any]:
        """开发效果集：分别生成对话/心理/行动片段；动作无样文支撑时标 generic_fallback。"""
        book = self._require_book(book_id)
        if profile_version is None:
            row = self.db.q1("SELECT version FROM profile_revisions WHERE book_id=? ORDER BY version DESC",
                             (book_id,))
            if row is None:
                raise AppError("STYLE_NOT_CONFIRMED", stage="fragment")
            profile_version = row["version"]
        profile_row = self.db.q1("SELECT payload_json FROM profile_revisions WHERE profile_id=? AND version=?",
                                 (f"profile-{book_id}", profile_version))
        if profile_row is None:
            raise AppError("NOT_FOUND", stage="fragment")
        profile = json_loads(profile_row["payload_json"], {})
        action_chunks = int((self.db.q1(
            "SELECT COUNT(*) AS n FROM chunks WHERE book_id=? AND retrieval_eligible=1"
            " AND functions_json LIKE '%\"action\"%'", (book_id,)) or {"n": 0})["n"] or 0)
        direction = f"{book['title_working']}，{book['core_idea']}"
        provider = get_generation(self.db, stage="effect_fragment")
        out: list[dict[str, Any]] = []
        for kind in kinds:
            try:
                result = provider.generate(_make_request("effect_fragment", {
                    "profile": profile, "fragment_kind": kind, "direction": direction,
                    "request_id": new_id("fragment"), "book_id": book_id,
                }, provider))
            except AppError:
                raise
            except Exception as exc:
                raise AppError("MODEL_UNAVAILABLE", stage="fragment", detail=str(exc))
            parsed = result.parsed or {}
            text = str(parsed.get("fragment") or "").strip()[:400]
            if not text:
                raise AppError("MODEL_UNAVAILABLE", stage="fragment", message="模型未返回可用片段")
            support = str(parsed.get("support") or "").lower()
            fallback = "generic_fallback" if kind == "action" and (action_chunks == 0 or support != "direct") else ""
            fragment_id = new_id("fragment")
            self.db.execute(
                "INSERT INTO effect_fragments(fragment_id,book_id,profile_version,kind,text,basis_json,"
                "fallback,provider_fingerprint,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (fragment_id, book_id, profile_version, kind, text,
                 json_dumps(parsed.get("basis") or []), fallback, result.fingerprint, now_iso()),
            )
            out.append({"fragment_id": fragment_id, "kind": kind, "text": text,
                        "basis": parsed.get("basis") or [], "fallback": fallback,
                        "mock": provider.provider_id == "mock"})
        return {"profile_version": profile_version, "fragments": out,
                "action_sample_chunks": action_chunks}

    def confirm(self, book_id: str, profile_version: int, trial_id: str | None,
                operation_id: str, candidate_hash: str) -> dict[str, Any]:
        self._require_book(book_id)
        row = self.db.q1("SELECT * FROM profile_revisions WHERE profile_id=? AND version=? AND book_id=?",
                         (f"profile-{book_id}", profile_version, book_id))
        if row is None:
            raise AppError("NOT_FOUND", stage="confirm")
        existing_op = self.db.q1(
            "SELECT payload_json FROM audit_events WHERE book_id=? AND event_type='style_confirmed'"
            " AND payload_json LIKE ?", (book_id, f'%"operation_id":"{operation_id}"%'))
        if existing_op:
            payload = json_loads(existing_op["payload_json"], {})
            snap = self.db.q1("SELECT * FROM style_snapshots WHERE snapshot_id=?",
                              (payload.get("snapshot_id"),))
            return {"snapshot": self._snapshot_dict(snap), "idempotent": True}
        if candidate_hash and candidate_hash != row["content_hash"]:
            raise AppError("IDEMPOTENCY_CONFLICT", stage="confirm",
                           message="确认的候选与当前候选内容不一致；请重新查看候选档案。")
        if not trial_id:
            trial = self.db.q1("SELECT * FROM trial_writes WHERE book_id=? ORDER BY created_at DESC", (book_id,))
            if trial is None:
                raise AppError("STYLE_NOT_CONFIRMED", stage="confirm",
                               message="请先进行一次试写校准，再进行整体确认。")
            trial_id = trial["trial_id"]
        profile = json_loads(row["payload_json"], {})
        profile["status"] = "confirmed"
        profile["confirmed_at"] = now_iso()
        profile["confirmation_event_id"] = operation_id
        learned, learning_reasons = _learning_status(profile)
        profile["learning_status"] = learned
        profile["learning_reasons"] = learning_reasons
        bound = str(profile.get("index_generation_id") or "")
        if bound:
            index_row = self.db.q1("SELECT * FROM index_generations WHERE generation_id=? AND book_id=?",
                                   (bound, book_id))
            if index_row is None or index_row["status"] not in ("ready", "keyword_only"):
                raise AppError("INDEX_BINDING_MISMATCH", stage="confirm",
                               message="候选绑定的索引代不可用；请重新构建候选。")
            if profile.get("source_manifest_hash") and \
                    index_row["manifest_hash"] != profile["source_manifest_hash"]:
                raise AppError("INDEX_BINDING_MISMATCH", stage="confirm",
                               message="候选绑定的索引内容已变化；请重新构建候选。")
            index_id = bound
        else:
            index_row = self.db.q1(
                "SELECT generation_id FROM index_generations WHERE book_id=? AND status='ready'"
                " ORDER BY created_at DESC", (book_id,))
            index_id = index_row["generation_id"] if index_row else "idx-keyword-only"
        epoch = int((self.db.q1("SELECT MAX(epoch) AS e FROM revocations WHERE book_id=?", (book_id,)) or {"e": 0})["e"] or 0)
        snapshot_id = new_id("ss")
        sources = profile.get("source_revision_ids", [])
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE profile_revisions SET status='confirmed', payload_json=?, confirmed_at=?,"
                " confirmation_event_id=? WHERE profile_id=? AND version=?",
                (json_dumps(profile), profile["confirmed_at"], operation_id, f"profile-{book_id}", profile_version),
            )
            conn.execute(
                "INSERT INTO style_snapshots(snapshot_id,book_id,profile_id,profile_version,index_generation_id,"
                "source_revision_ids_json,status,substyle_policy_version,revocation_epoch,parent_snapshot_id,"
                "created_at,confirmed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (snapshot_id, book_id, f"profile-{book_id}", profile_version, index_id, json_dumps(sources),
                 "confirmed", SUBSTYLE_POLICY_VERSION, epoch,
                 (self.db.q1("SELECT style_snapshot_id FROM books WHERE book_id=?", (book_id,)) or {})[
                     "style_snapshot_id"] if self.db.q1("SELECT style_snapshot_id FROM books WHERE book_id=?", (book_id,)) else None,
                 now_iso(), now_iso()),
            )
            conn.execute("UPDATE style_snapshots SET status='retired' WHERE book_id=? AND status='confirmed'"
                         " AND snapshot_id!=?", (book_id, snapshot_id))
            conn.execute("UPDATE books SET style_snapshot_id=?, status='ready', updated_at=? WHERE book_id=?",
                         (snapshot_id, now_iso(), book_id))
            conn.execute("UPDATE trial_writes SET confirmed_at=? WHERE trial_id=?", (now_iso(), trial_id))
            conn.execute("UPDATE style_preferences SET status='active', applied_profile_version=?,"
                         " updated_at=? WHERE book_id=? AND status='pending_confirmation'"
                         " AND revoked_at IS NULL", (profile_version, now_iso(), book_id))
            # 视角是结构性指令：确认后的长期 POV 偏好要真正落到书籍视角，而不只是存在规则表里。
            pov_row = conn.execute(
                "SELECT instruction FROM style_preferences WHERE book_id=? AND dimension='pov'"
                " AND status='active' AND revoked_at IS NULL ORDER BY created_at DESC LIMIT 1",
                (book_id,)).fetchone()
            pov = detect_pov(pov_row["instruction"]) if pov_row else "unknown"
            if pov != "unknown":
                conn.execute("UPDATE books SET pov_policy=?, updated_at=? WHERE book_id=?",
                             (pov, now_iso(), book_id))
            conn.execute("INSERT INTO audit_events(event_id,book_id,event_type,payload_json,created_at)"
                         " VALUES(?,?,?,?,?)",
                         (new_id("ae"), book_id, "style_confirmed",
                          json_dumps({"snapshot_id": snapshot_id, "profile_version": profile_version,
                                      "operation_id": operation_id, "trial_id": trial_id,
                                      "candidate_hash": row["content_hash"]}), now_iso()))
        snap = self.db.q1("SELECT * FROM style_snapshots WHERE snapshot_id=?", (snapshot_id,))
        return {"snapshot": self._snapshot_dict(snap), "profile": profile}

    def rollback(self, book_id: str, snapshot_id: str, operation_id: str = "") -> dict[str, Any]:
        snap = self.db.q1("SELECT * FROM style_snapshots WHERE book_id=? AND snapshot_id=?",
                          (book_id, snapshot_id))
        if snap is None:
            raise AppError("NOT_FOUND", stage="rollback")
        valid = self.validate_snapshot(snapshot_id, 0, json_loads(snap["source_revision_ids_json"], []))
        if not valid["valid"]:
            raise AppError("SNAPSHOT_INVALID", stage="rollback", message="目标快照含已撤回/缺失来源，不能回滚。")
        with self.db.transaction() as conn:
            conn.execute("UPDATE style_snapshots SET status='retired' WHERE book_id=? AND status='confirmed'",
                         (book_id,))
            conn.execute("UPDATE style_snapshots SET status='confirmed' WHERE snapshot_id=?", (snapshot_id,))
            conn.execute("UPDATE books SET style_snapshot_id=?, updated_at=? WHERE book_id=?",
                         (snapshot_id, now_iso(), book_id))
            conn.execute("INSERT INTO audit_events(event_id,book_id,event_type,payload_json,created_at)"
                         " VALUES(?,?,?,?,?)",
                         (new_id("ae"), book_id, "style_rollback",
                          json_dumps({"snapshot_id": snapshot_id, "operation_id": operation_id}), now_iso()))
        return {"snapshot": self._snapshot_dict(self.db.q1(
            "SELECT * FROM style_snapshots WHERE snapshot_id=?", (snapshot_id,)))}

    # ---------- 查询与检索 ----------
    def validate_snapshot(self, snapshot_id: str, seen_epoch: int, used_revision_ids: list[str]) -> dict[str, Any]:
        snap = self.db.q1("SELECT * FROM style_snapshots WHERE snapshot_id=?", (snapshot_id,))
        if snap is None:
            return {"valid": False, "current_epoch": 0, "revoked_ids": [], "reason": "快照不存在"}
        current = int((self.db.q1("SELECT MAX(epoch) AS e FROM revocations WHERE book_id=?",
                                  (snap["book_id"],)) or {"e": 0})["e"] or 0)
        revoked = {r["source_revision_id"] for r in self.db.q(
            "SELECT source_revision_id FROM revocations WHERE book_id=?", (snap["book_id"],))}
        used = set(used_revision_ids or [])
        missing = [str(r["source_revision_id"]) for r in self.db.q(
            "SELECT source_revision_id FROM source_revisions WHERE book_id=? AND status IN ('revoked','replaced')",
            (snap["book_id"],))]
        revoked_used = sorted((used | set(json_loads(snap["source_revision_ids_json"], []))) & (revoked | set(missing)))
        # retired 表示“曾被确认、当前不是活动版本”，仍可作为回滚目标；invalid 不可用
        # development_test 只在本机开发根内可用于受控流程验证，不代表作者确认
        usable_status = snap["status"] in ("confirmed", "retired") or (
            snap["status"] == "development_test" and is_development_root(self.ctx.data_root))
        valid = usable_status and current == int(snap["revocation_epoch"]) and not revoked_used
        reason = ""
        if not usable_status:
            reason = "快照已失效（已撤回或被替换）"
        elif current != int(snap["revocation_epoch"]):
            reason = f"撤回集已变化（{snap['revocation_epoch']}→{current}）"
        elif revoked_used:
            reason = "使用了已撤回来源"
        return {"valid": bool(valid), "current_epoch": current, "revoked_ids": revoked_used, "reason": reason}

    def get_profile(self, snapshot_id: str, book_id: str) -> dict[str, Any]:
        snap = self.db.q1("SELECT * FROM style_snapshots WHERE snapshot_id=? AND book_id=?",
                          (snapshot_id, book_id))
        if snap is None:
            raise AppError("SNAPSHOT_INVALID", stage="get_profile")
        row = self.db.q1("SELECT * FROM profile_revisions WHERE profile_id=? AND version=?",
                         (snap["profile_id"], snap["profile_version"]))
        if row is None:
            raise AppError("SNAPSHOT_INVALID", stage="get_profile")
        return {"profile": json_loads(row["payload_json"], {}), "snapshot": self._snapshot_dict(snap)}

    def retrieve_style(self, query: dict[str, Any]) -> dict[str, Any]:
        book_id = query["book_id"]
        snapshot_id = query["style_snapshot_id"]
        snap = self.db.q1("SELECT * FROM style_snapshots WHERE snapshot_id=? AND book_id=?",
                          (snapshot_id, book_id))
        if snap is None:
            raise AppError("SNAPSHOT_INVALID", stage="retrieve")
        epoch = int((self.db.q1("SELECT MAX(epoch) AS e FROM revocations WHERE book_id=?", (book_id,)) or
                     {"e": 0})["e"] or 0)
        usable = snap["status"] == "confirmed" or (
            snap["status"] == "development_test" and is_development_root(self.ctx.data_root))
        if not usable or epoch != int(snap["revocation_epoch"]):
            raise AppError("SNAPSHOT_INVALID", stage="retrieve")
        profile_row = self.db.q1("SELECT payload_json FROM profile_revisions WHERE profile_id=? AND version=?",
                                 (snap["profile_id"], snap["profile_version"]))
        profile = json_loads(profile_row["payload_json"], {}) if profile_row else {}
        targets = query.get("scene_targets") or []
        max_tokens = int(query.get("max_reference_tokens") or 1600)
        chunks = [c for c in self.db.q(
            "SELECT * FROM chunks WHERE book_id=? AND retrieval_eligible=1 AND source_revision_id IN"
            " (SELECT source_revision_id FROM source_revisions WHERE book_id=? AND status IN ('parsed','active'))",
            (book_id, book_id)) if c["source_revision_id"] in set(json_loads(snap["source_revision_ids_json"], []))]
        vector_provider = get_embedding(self.db)
        query_text = " ".join(
            " ".join(t.get("functions", [])) + " " + t.get("expression_need", "") + " " + " ".join(t.get("tone", []))
            for t in targets
        )
        keyword_rank = self._keyword_rank(chunks, targets)
        vector_rank: list[str] = []
        vector_skip = ""
        generation = self.db.q1("SELECT * FROM index_generations WHERE generation_id=?",
                                (snap["index_generation_id"],))
        if not generation or generation["status"] != "ready":
            vector_skip = "快照索引代未就绪，使用元数据+中文全文检索"
        else:
            vector_provider = get_embedding(self.db)
            if vector_provider is None:
                vector_skip = "嵌入模型未配置，使用元数据+中文全文检索"
            elif str(getattr(vector_provider, "model", "") or "") != generation["embedding_model_id"]:
                vector_skip = (f"当前嵌入模型 {getattr(vector_provider, 'model', '')} 与快照绑定模型 "
                               f"{generation['embedding_model_id']} 不一致，按关键词降级")
            else:
                probe = vector_provider.probe()
                if not probe.get("available") or str(probe.get("model_digest") or "") != \
                        generation["embedding_model_digest"]:
                    vector_skip = "快照绑定的嵌入模型摘要不可用，按关键词降级"
        if generation and generation["status"] == "ready" and not vector_skip:
            stored = {r["chunk_id"]: json_loads(r["vector_json"], []) for r in self.db.q(
                "SELECT chunk_id,vector_json FROM chunk_vectors WHERE generation_id=? AND book_id=?",
                (generation["generation_id"], book_id))}
            if stored and chunks:
                try:
                    res = vector_provider.embed([query_text], purpose="query",
                                                expected_dimensions=int(generation["dimensions"]))
                    qvec = res.vectors[0]
                    scored = [(c["chunk_id"], cosine(qvec, stored.get(c["chunk_id"], []))) for c in chunks]
                    vector_rank = [cid for cid, score in sorted(scored, key=lambda x: -x[1])
                                   if score > 0.25][:24]
                except AppError:
                    vector_rank = []
                    vector_skip = "查询向量化失败，使用元数据+中文全文检索"
        fused = self._rrf(keyword_rank, vector_rank, k=60)
        by_id = {c["chunk_id"]: c for c in chunks}
        selected: list[dict[str, Any]] = []
        used_scenes: set[str] = set()
        source_counts: dict[str, int] = {}
        missing_functions = self._missing_functions(chunks, targets)
        used_tokens = 0
        entity_map: dict[str, str] = {}
        for cid, _score in fused:
            chunk = by_id.get(cid)
            if chunk is None:
                continue
            target = self._best_target(chunk, targets)
            if target and target["scene_id"] in used_scenes:
                continue
            if source_counts.get(chunk["source_revision_id"], 0) >= 2:
                continue
            target_pov = str((target or {}).get("pov") or "")
            pov_conflict = bool(target_pov) and target_pov != "unknown" and \
                str(chunk["pov"] or "unknown") not in ("unknown", target_pov)
            if pov_conflict:
                # 视角不兼容：摘录会污染叙述人称，只保留可迁移技巧并明确 mode
                item = self._technique_only(chunk, target)
                item["match_reason"] = (f"视角 {chunk['pov']} 与目标 {target_pov} 不兼容，"
                                        "不提供摘录，仅迁移句段技巧")
                selected.append(item)
            else:
                excerpt, masked = self._mask_excerpt(chunk, entity_map)
                if excerpt is None:
                    selected.append(self._technique_only(chunk, target))
                else:
                    tokens = int(len(excerpt) * 0.75) + 1
                    if used_tokens + tokens > max_tokens:
                        continue
                    used_tokens += tokens
                    selected.append({
                        "chunk_id": chunk["chunk_id"],
                        "source_revision_id": chunk["source_revision_id"],
                        "source_scene_id": chunk["scene_id"],
                        "target_scene_ids": [target["scene_id"]] if target else [],
                        "functions": json_loads(chunk["functions_json"], []),
                        "pov": chunk["pov"],
                        "excerpt": excerpt,
                        "technique_notes": ["参考其句段推进与对白承接方式", "仅学表达组织，不迁移人物、设定与情节"],
                        "match_reason": f"视角/功能匹配：{'、'.join(json_loads(chunk['functions_json'], []))}",
                        "entity_masked": masked,
                        "fingerprint_ref": chunk["text_sha256"][:16],
                        "foreign_entity_check_ref": f"entities:{chunk['chunk_id']}",
                        "used_tokens": tokens,
                    })
            if target:
                used_scenes.add(target["scene_id"])
            source_counts[chunk["source_revision_id"]] = source_counts.get(chunk["source_revision_id"], 0) + 1
            if len(selected) >= 5:
                break
        status = "ok" if any(s.get("excerpt") for s in selected) else ("degraded" if profile else "no_match")
        reasons = []
        if not vector_rank:
            reasons.append(vector_skip or "向量检索未启用或不可用，已使用元数据+中文全文融合")
        if not selected:
            reasons.append("没有找到合适参考，改用已确认底色规则")
        prefs, pref_notes = self._preference_rules(book_id, query.get("chapter_no"))
        selected_substyles, substyle_reason = self._select_substyles(
            profile.get("substyles") or [], targets, chunks)
        if substyle_reason and not selected_substyles:
            reasons.append(substyle_reason)
        core_rules = list(profile.get("core_rules", [])) + prefs
        for sub in selected_substyles:
            core_rules.extend(sub.get("rules", []))
        if not selected_substyles and not reasons:
            reasons.append("未找到匹配的子风格，沿用已确认底色")
        return {
            "contract_version": "1.0",
            "request_id": query.get("request_id") or new_id("req"),
            "status": status,
            "style_snapshot_id": snapshot_id,
            "profile_id": snap["profile_id"],
            "profile_version": int(snap["profile_version"]),
            "index_generation": snap["index_generation_id"],
            "revocation_epoch": int(snap["revocation_epoch"]),
            "core_rules": core_rules,
            "selected_substyles": [s["substyle_id"] for s in selected_substyles],
            "references": selected[:5],
            "missing_functions": missing_functions,
            "degradation_reasons": reasons,
            "style_only": True,
            "forbid_plot_transfer": True,
            "tokenizer_id": query.get("tokenizer_id") or "provider-selected-tokenizer",
            "token_count_method": "estimated",
            "used_reference_tokens": used_tokens,
        }

    # ---------- SceneStyleMap ----------
    def profile_for_snapshot(self, book_id: str, snapshot_id: str) -> dict[str, Any]:
        """读取快照绑定的已确认档案；adapt_style 只认快照版本，不读最新候选。"""
        snap = self.db.q1("SELECT * FROM style_snapshots WHERE snapshot_id=? AND book_id=?",
                          (snapshot_id, book_id))
        if snap is None:
            raise AppError("SNAPSHOT_INVALID", stage="adapt")
        row = self.db.q1("SELECT payload_json FROM profile_revisions WHERE profile_id=? AND version=?",
                         (snap["profile_id"], snap["profile_version"]))
        profile = json_loads(row["payload_json"], {}) if row else {}
        profile["_snapshot_id"] = snap["snapshot_id"]
        profile["_generation_id"] = snap["index_generation_id"]
        profile["_profile_version"] = int(snap["profile_version"])
        return profile

    VALID_POV = VALID_POV

    def adapt_style(self, book_policy: str, scene_target: dict[str, Any],
                    confirmed_profile: dict[str, Any],
                    retrieved_candidates: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """把已确认档案适配到单个场景。书籍 POV 强约束，计划自报不得覆盖。"""
        return build_scene_style_map(book_policy, scene_target, confirmed_profile,
                                     retrieved_candidates)

    def _keyword_rank(self, chunks: list[Any], targets: list[dict[str, Any]]) -> list[str]:
        text = " ".join((t.get("expression_need", "") + " " + " ".join(t.get("tone", [])) +
                         " " + " ".join(t.get("functions", [])) + " " + str(t.get("genre_hint", "")))
                        for t in targets)
        bigrams = {text[i:i + 2] for i in range(len(text) - 1)} - {"  ", "，。"}
        scored = []
        for chunk in chunks:
            body = chunk["text"]
            score = sum(1 for g in bigrams if g in body) / max(1, len(bigrams))
            meta = 0.0
            if targets:
                meta += 0.2 if any(chunk["pov"] == t.get("pov") for t in targets) else 0.0
                chunk_functions = set(json_loads(chunk["functions_json"], []))
                meta += 0.2 * len(chunk_functions & set(sum((t.get("functions", []) for t in targets), [])))
            scored.append((chunk["chunk_id"], score * 0.6 + meta))
        return [cid for cid, score in sorted(scored, key=lambda x: -x[1])[:24]]

    @staticmethod
    def _rrf(keyword: list[str], vector: list[str], k: int = 60) -> list[tuple[str, float]]:
        scores: dict[str, float] = {}
        for rank, cid in enumerate(keyword):
            scores[cid] = scores.get(cid, 0.0) + 1.0 / (k + rank + 1)
        for rank, cid in enumerate(vector):
            scores[cid] = scores.get(cid, 0.0) + 1.0 / (k + rank + 1)
        return sorted(scores.items(), key=lambda kv: -kv[1])

    def _best_target(self, chunk: Any, targets: list[dict[str, Any]]) -> dict[str, Any] | None:
        if not targets:
            return None
        chunk_functions = set(json_loads(chunk["functions_json"], []))
        best = None
        best_score = -1
        for target in targets:
            score = 0.0
            if chunk["pov"] == target.get("pov"):
                score += 2
            score += len(chunk_functions & set(target.get("functions", [])))
            score += sum(1 for tone in target.get("tone", []) if tone in chunk["text"])
            if score > best_score:
                best, best_score = target, score
        return best if best_score > 0 else targets[0]

    def _mask_excerpt(self, chunk: Any, entity_map: dict[str, str]) -> tuple[str | None, bool]:
        text = chunk["text"]
        entities = json_loads(chunk["foreign_entities_json"], [])
        if len(entities) > 6:
            return None, False
        for entity in entities:
            if entity not in entity_map:
                entity_map[entity] = f"[人物{'甲乙丙丁戊己庚辛'[min(len(entity_map), 7)]}]"
            text = text.replace(entity, entity_map[entity])
        if len(text) < 60:
            return None, False
        excerpt = self._sentence_window(text, 120, 220)
        return excerpt, bool(entities)

    @staticmethod
    def _sentence_window(text: str, low: int, high: int) -> str:
        sentences = [s for s in re.split(r"(?<=[。！？!?；;])", text) if s.strip()]
        out = ""
        for sentence in sentences:
            if len(out) + len(sentence) > high:
                break
            out += sentence
            if len(out) >= low:
                break
        if not out:
            out = text[:high]
        return out.strip()

    @staticmethod
    def _missing_functions(chunks: list[Any], targets: list[dict[str, Any]]) -> list[str]:
        wanted = set(sum((t.get("functions", []) for t in targets), []))
        available = set()
        for chunk in chunks:
            available |= set(json_loads(chunk["functions_json"], []))
        return sorted(wanted - available)

    @staticmethod
    def _substyle_fit(sub: dict[str, Any], target: dict[str, Any]) -> tuple[float, list[str]]:
        app = sub.get("applicability") or {}
        score = 0.0
        reasons: list[str] = []
        hit = set(app.get("functions") or []) & set(target.get("functions") or [])
        if hit:
            score += 3
            reasons.append(f"功能匹配：{'、'.join(sorted(hit))}")
        if target.get("pov") and target["pov"] in (app.get("pov") or []):
            score += 2
            reasons.append(f"视角匹配：{target['pov']}")
        tone_hit = set(app.get("tones") or []) & set(target.get("tone") or [])
        if tone_hit:
            score += 1
            reasons.append(f"语气匹配：{'、'.join(sorted(tone_hit))}")
        if target.get("document_form_hint") and target["document_form_hint"] in (app.get("document_forms") or []):
            score += 2
            reasons.append(f"文体匹配：{target['document_form_hint']}")
        if target.get("genre_hint") and target["genre_hint"] in (app.get("genres") or []):
            score += 1
            reasons.append(f"题材匹配：{target['genre_hint']}")
        return score, reasons

    @classmethod
    def _select_substyles(cls, substyles: list[dict[str, Any]], targets: list[dict[str, Any]],
                          chunks: list[Any]) -> tuple[list[dict[str, Any]], str]:
        """底色之外选定一个主要子风格，再按场景补充兼容局部技巧；冲突子风格与视角不兼容项不混套。"""
        usable = [s for s in substyles if s.get("substyle_id")]
        if not usable:
            return [], "档案中没有可用子风格，仅沿用底色规则"

        def pov_ok(sub: dict[str, Any], target: dict[str, Any]) -> bool:
            pov = str(target.get("pov") or "").strip()
            app = sub.get("applicability") or {}
            allowed = app.get("pov") or []
            functions = set(app.get("functions") or [])
            wanted = set(target.get("functions") or [])
            form = target.get("document_form_hint")
            if form and app.get("document_forms") and form not in app["document_forms"]:
                return False
            if functions and wanted and not functions.intersection(wanted):
                return False
            return not pov or not allowed or pov in allowed

        eligible = [s for s in usable if any(pov_ok(s, t) for t in targets)] if targets else list(usable)
        if not eligible:
            wanted = sorted({str(t.get("pov")) for t in targets if t.get("pov")})
            available = sorted({str(p) for s in usable for p in ((s.get("applicability") or {}).get("pov") or [])})
            return [], (f"样文子风格视角（{'、'.join(available) or '未知'}）与目标视角"
                        f"（{'、'.join(wanted) or '未指定'}）不兼容，沿用底色规则")
        usable = eligible
        valid_ids = {c["chunk_id"] for c in chunks}
        total = {s["substyle_id"]: sum(cls._substyle_fit(s, t)[0] for t in targets if pov_ok(s, t))
                 for s in usable}
        primary = max(usable, key=lambda s: total[s["substyle_id"]])
        primary_id = primary["substyle_id"]
        incompatible = set(primary.get("incompatible_substyle_ids") or [])
        chosen: dict[str, dict[str, Any]] = {}
        for target in targets:
            candidates = [s for s in usable if pov_ok(s, target)]
            if not candidates:
                continue
            best = primary if primary in candidates else candidates[0]
            best_score, best_reasons = cls._substyle_fit(best, target)
            for sub in candidates:
                sid = sub["substyle_id"]
                if sid == best["substyle_id"] or sid in incompatible:
                    continue
                score, reasons = cls._substyle_fit(sub, target)
                if score > best_score:
                    best, best_score, best_reasons = sub, score, reasons
            if best_score <= 0:
                # 零匹配不默认套用主要子风格，避免把无关样文强塞进场景
                continue
            sid = best["substyle_id"]
            sid_incompat = set(best.get("incompatible_substyle_ids") or [])
            if (primary_id in sid_incompat or sid in incompatible) and primary in candidates:
                best, best_reasons = primary, ["与主要子风格冲突，退回主要子风格"]
                sid = primary_id
            entry = chosen.setdefault(sid, {
                "substyle_id": sid,
                "label": best.get("label", sid),
                "role": "primary" if sid == primary_id else "local",
                "target_scene_ids": [],
                "match_reason": "",
                "supporting_chunk_ids": [
                    span.get("artifact_id") for rule in (best.get("rules") or [])
                    for span in (rule.get("evidence") or [])
                    if span.get("artifact_id") in valid_ids][:4],
                "rules": best.get("rules", []),
            })
            entry["target_scene_ids"].append(target.get("scene_id"))
            if best_reasons:
                existing = [r for r in entry["match_reason"].split("；") if r]
                merged = sorted(set(existing + best_reasons))
                entry["match_reason"] = "；".join(merged)
        ordered = sorted(chosen.values(), key=lambda e: 0 if e["role"] == "primary" else 1)
        if not ordered:
            return [], "场景与所有样文子风格零匹配，不默认套用主要子风格"
        return ordered, ""

    def _preference_rules(self, book_id: str, chapter_no: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        rows = self.db.q(
            "SELECT * FROM style_preferences WHERE book_id=? AND status='active' AND revoked_at IS NULL",
            (book_id,))
        rules: list[dict[str, Any]] = []
        notes: list[dict[str, Any]] = []
        for row in rows:
            scope = row["scope"]
            if scope == "character":
                notes.append({"preference_id": row["preference_id"], "dimension": row["dimension"],
                              "instruction": row["instruction"],
                              "note": "仅限该角色台词/行为，不作为叙述者规则套用"})
                continue
            if scope == "chapter" and row["chapter_no"] not in (None, chapter_no):
                continue
            if scope == "book" and row["chapter_no"] is not None and chapter_no is not None \
                    and int(chapter_no) < int(row["chapter_no"]):
                continue
            rules.append({
                "rule_id": row["preference_id"],
                "dimension": FEEDBACK_RULE_DIMENSION.get(row["dimension"], "diction"),
                "instruction": row["instruction"], "applies_when": "全章" if scope == "book" else "本章",
                "allowed_variation": "冲突时以已确认底色与剧情需要为准",
                "confidence": 0.9, "evidence": [], "counterevidence": [],
                "evidence_status": "user_preference", "origin": "explicit_user_feedback",
            })
        return rules, notes

    # ---------- 文风反馈 ----------
    FEEDBACK_DIMENSIONS = {
        "rhetoric": ("比喻", "修辞", "意象", "形容词", "排比"),
        "dialogue": ("对白", "台词", "对话", "说话"),
        "rhythm": ("节奏", "长短句", "句长", "语速", "拖沓"),
        "inner": ("心理", "内心", "独白"),
        "environment": ("环境", "景物", "场景描写", "氛围"),
        "pov": ("视角", "人称", "第一人称", "第三人称", "全知"),
        "tone": ("语气", "口吻", "基调", "冷峻", "幽默"),
        "genre": ("题材", "类型", "风格", "基调"),
        "length": ("字数", "篇幅", "长一点", "短一点"),
    }
    CORE_DIMENSIONS = {"pov", "genre", "tone"}
    LONG_TERM_HINTS = LONG_TERM_HINTS  # 与 story.policy 共用一份长期词表，避免两处判定分叉

    def _detect_dimension(self, text: str) -> tuple[str, str]:
        scores: dict[str, int] = {}
        for dim, hints in self.FEEDBACK_DIMENSIONS.items():
            scores[dim] = sum(1 for h in hints if h in text)
        best = max(scores.items(), key=lambda kv: kv[1])[0]
        return (best, "general") if scores[best] > 0 else ("general", "general")

    def record_feedback(self, book_id: str, text: str, scope: str = "current",
                        chapter_no: int | None = None, request_id: str = "") -> dict[str, Any]:
        """自然语言反馈：默认只作用于当前文本；显式长期或跨章重复证据才升级为偏好。"""
        self._require_book(book_id)
        text = str(text or "").strip()
        if not text:
            raise AppError("VALIDATION_ERROR", stage="feedback", message="反馈内容不能为空。")
        dimension, _ = self._detect_dimension(text)
        explicit_long = scope == "long_term" or any(h in text for h in self.LONG_TERM_HINTS)
        character_scoped = dimension not in self.CORE_DIMENSIONS and any(
            w in text for w in ("这个角色", "该角色", "主角", "这个人物", "只让她", "只让他"))
        normalized = re.sub(r"[，。！？、\s]", "", text)
        rows = self.db.q(
            "SELECT * FROM style_feedback WHERE book_id=? AND dimension=? ORDER BY created_at DESC",
            (book_id, dimension))
        same_chapter = [r for r in rows if chapter_no is not None and r["chapter_no"] == chapter_no]
        duplicate = next((r for r in same_chapter
                          if re.sub(r"[，。！？、\s]", "", r["text"]) == normalized
                          or (request_id and r["request_id"] == request_id)), None)
        if duplicate is not None:
            return {"feedback_id": duplicate["feedback_id"], "duplicate": True,
                    "status": duplicate["status"], "scope": duplicate["scope"],
                    "dimension": dimension, "preference": None,
                    "message": "同一章内重复反馈只记一次。"}
        prior = [r for r in rows if r["chapter_no"] is not None and
                 (chapter_no is None or int(r["chapter_no"]) <= int(chapter_no))]
        window_chapters = sorted({int(r["chapter_no"]) for r in prior})[-5:]
        # 同义同向只按独立章节计数：同章重复与反向措辞都不累计。
        evidence_chapters = {int(r["chapter_no"]) for r in prior
                             if int(r["chapter_no"]) in window_chapters and
                             re.sub(r"[，。！？、\s]", "", r["text"]) == normalized}
        if chapter_no is not None:
            evidence_chapters.add(int(chapter_no))
        decision = resolve_feedback_scope({
            "dimension": dimension, "chapter_no": chapter_no,
            "character_scoped": character_scoped, "long_term": explicit_long,
            "evidence_chapters": sorted(evidence_chapters),
            "core_dimensions": self.CORE_DIMENSIONS,
        })
        stable = len(evidence_chapters) >= 3
        feedback_id = new_id("fb")
        preference = None
        status = decision.status
        message = "反馈已记录，仅作用于当前文本，不改变已确认底色。"
        pref_scope = decision.scope
        if pref_scope == "character":
            message = "已记录为角色专属反馈，不会扩成全书叙述者规则。"
        elif decision.status == "pending_confirmation":
            preference = self._upsert_preference(
                book_id, dimension, text, "book", [feedback_id],
                "作者明确要求长期生效" if explicit_long else "最近5个独立章节中至少3章同维度重复反馈",
                "pending_confirmation", chapter_no=None)
            message = ("涉及视角/主要底色，已生成待确认的合并候选，不自动改动已确认档案。")
        elif decision.status == "applied_long_term":
            preference = self._upsert_preference(
                book_id, dimension, text, "book", [feedback_id], "作者明确要求长期生效",
                "active", chapter_no=None)
            message = "已按明确授权设为长期偏好，下一章生效，可撤销。"
        elif decision.status == "applied_stable":
            preference = self._upsert_preference(
                book_id, dimension, text, "book", [feedback_id],
                "最近5个独立章节中至少3章同维度重复反馈",
                "active", chapter_no=decision.effective_chapter)
            message = "重复反馈已形成稳定偏好，低影响偏好将于下一章采用，可撤销。"
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO style_feedback(feedback_id,book_id,text,scope,chapter_no,dimension,request_id,"
                "status,applied_profile_version,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (feedback_id, book_id, text, pref_scope, chapter_no, dimension, request_id,
                 status, preference["version"] if preference else None, now_iso()))
            if preference:
                pref_row = self.db.q1("SELECT * FROM style_preferences WHERE preference_id=?",
                                     (preference["preference_id"],))
                ids = set(json_loads(pref_row["source_feedback_ids_json"], []))
                ids.add(feedback_id)
                conn.execute("UPDATE style_preferences SET source_feedback_ids_json=?, updated_at=?"
                             " WHERE preference_id=?",
                             (json_dumps(sorted(ids)), now_iso(), preference["preference_id"]))
            conn.execute("INSERT INTO audit_events(event_id,book_id,event_type,payload_json,created_at)"
                         " VALUES(?,?,?,?,?)",
                         (new_id("ae"), book_id, "style_feedback",
                          json_dumps({"feedback_id": feedback_id, "dimension": dimension,
                                      "scope": pref_scope, "chapter_no": chapter_no,
                                      "status": status,
                                      "preference_id": preference["preference_id"] if preference else None}),
                          now_iso()))
        return {"feedback_id": feedback_id, "duplicate": False, "status": status,
                "scope": pref_scope, "dimension": dimension, "preference": preference,
                "stable_evidence": stable, "message": message}

    def _upsert_preference(self, book_id: str, dimension: str, text: str, scope: str,
                           feedback_ids: list[str], reason: str, status: str,
                           chapter_no: int | None) -> dict[str, Any]:
        normalized = re.sub(r"[，。！？、\s]", "", text)
        row = self.db.q1(
            "SELECT * FROM style_preferences WHERE book_id=? AND dimension=? AND revoked_at IS NULL",
            (book_id, dimension))
        if row is not None and re.sub(r"[，。！？、\s]", "", row["instruction"]) == normalized:
            return {"preference_id": row["preference_id"], "status": row["status"],
                    "instruction": row["instruction"], "version": 1, "idempotent": True}
        preference_id = new_id("pref")
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO style_preferences(preference_id,book_id,dimension,instruction,scope,chapter_no,"
                "status,source_feedback_ids_json,reason,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (preference_id, book_id, dimension, text, scope, chapter_no, status,
                 json_dumps(feedback_ids), reason, now_iso(), now_iso()))
        return {"preference_id": preference_id, "status": status, "instruction": text,
                "scope": scope, "version": 1, "idempotent": False}

    def list_feedback(self, book_id: str) -> dict[str, Any]:
        self._require_book(book_id)
        rows = self.db.q("SELECT * FROM style_feedback WHERE book_id=? ORDER BY created_at DESC LIMIT 40",
                         (book_id,))
        prefs = self.db.q("SELECT * FROM style_preferences WHERE book_id=? ORDER BY created_at DESC",
                          (book_id,))
        return {
            "feedback": [{"feedback_id": r["feedback_id"], "text": r["text"], "scope": r["scope"],
                          "dimension": r["dimension"], "chapter_no": r["chapter_no"],
                          "status": r["status"], "created_at": r["created_at"]} for r in rows],
            "preferences": [{"preference_id": r["preference_id"], "dimension": r["dimension"],
                             "instruction": r["instruction"], "scope": r["scope"],
                             "status": r["status"], "reason": r["reason"],
                             "source_feedback_ids": json_loads(r["source_feedback_ids_json"], []),
                             "created_at": r["created_at"], "revoked_at": r["revoked_at"],
                             "revoked_reason": r["revoked_reason"]} for r in prefs],
        }

    def revoke_preference(self, book_id: str, preference_id: str, reason: str = "") -> dict[str, Any]:
        self._require_book(book_id)
        row = self.db.q1("SELECT * FROM style_preferences WHERE book_id=? AND preference_id=?",
                         (book_id, preference_id))
        if row is None:
            raise AppError("NOT_FOUND", stage="preference")
        self.db.execute(
            "UPDATE style_preferences SET status='revoked', revoked_at=?, revoked_reason=?, updated_at=?"
            " WHERE preference_id=?", (now_iso(), reason, now_iso(), preference_id))
        self.db.audit("style_preference_revoked", {"preference_id": preference_id, "reason": reason}, book_id)
        return {"preference_id": preference_id, "status": "revoked"}

    def _technique_only(self, chunk: Any, target: dict[str, Any] | None) -> dict[str, Any]:
        return {
            "chunk_id": chunk["chunk_id"],
            "source_revision_id": chunk["source_revision_id"],
            "source_scene_id": chunk["scene_id"],
            "target_scene_ids": [target["scene_id"]] if target else [],
            "functions": json_loads(chunk["functions_json"], []),
            "pov": chunk["pov"],
            "excerpt": None,
            "technique_notes": ["该片段专名或设定过密，仅提取技术要点", "以动作承接对白，心理贴近当下，不在段末解释情绪"],
            "match_reason": "脱实体风险高，仅返回技术提示",
            "entity_masked": False,
            "fingerprint_ref": chunk["text_sha256"][:16],
            "foreign_entity_check_ref": f"entities:{chunk['chunk_id']}",
            "used_tokens": 0,
        }

    # ---------- 复用检测 ----------
    def check_style_reuse(self, book_id: str, candidate_text: str,
                          allowed_entity_ids: list[str] | None = None) -> dict[str, Any]:
        epoch = int((self.db.q1("SELECT MAX(epoch) AS e FROM revocations WHERE book_id=?", (book_id,)) or
                     {"e": 0})["e"] or 0)
        rows = self.db.q(
            "SELECT c.* FROM chunks c JOIN source_revisions s ON c.source_revision_id=s.source_revision_id"
            " WHERE c.book_id=? AND s.status IN ('parsed','active')", (book_id,))
        normalized, cand_map = _normalized_with_map(candidate_text)
        findings: list[dict[str, Any]] = []
        scanned = sorted({r["source_revision_id"] for r in rows})
        for chunk in rows:
            source_norm = normalize_for_fingerprint(chunk["text"])
            match = _longest_common_substring(normalized, source_norm, min_len=18)
            if not match:
                continue
            entities = [e for e in json_loads(chunk["foreign_entities_json"], []) if e in candidate_text]
            allowed = set(allowed_entity_ids or [])
            entities = [e for e in entities if e not in allowed]
            length = match["length"]
            severity = "major" if length >= 30 or entities else ("minor" if length >= 18 else "info")
            # 规范化索引必须映射回原正文偏移，否则 UI/审阅定位会落在错误位置
            cand_start = cand_map[match["a_start"]]
            cand_end = cand_map[match["a_end"] - 1] + 1
            findings.append({
                "chunk_id": chunk["chunk_id"],
                "source_revision_id": chunk["source_revision_id"],
                "match_length": length,
                "match_type": "连续文字匹配" if not entities else "文字+专属实体命中",
                "candidate_span": [cand_start, cand_end],
                "foreign_entities": entities,
                "severity": severity,
                "needs_context_review": True,
            })
        return {"findings": findings[:20], "scanned_source_revisions": scanned, "revocation_epoch": epoch}

    # ---------- 状态 ----------
    def status(self, book_id: str) -> dict[str, Any]:
        book = self._require_book(book_id)
        profile = self.db.q1("SELECT * FROM profile_revisions WHERE book_id=? ORDER BY version DESC", (book_id,))
        snap = self.db.q1("SELECT * FROM style_snapshots WHERE snapshot_id=?", (book["style_snapshot_id"],)) \
            if book["style_snapshot_id"] else None
        index = self.db.q1("SELECT * FROM index_generations WHERE book_id=? ORDER BY created_at DESC", (book_id,))
        candidate = json_loads(profile["payload_json"], {}) if profile else None
        trial=self.db.q1("SELECT trial_id,profile_version,text,summary_json FROM trial_writes"
                        " WHERE book_id=? AND profile_version=? ORDER BY rowid DESC LIMIT 1",
                        (book_id,profile["version"])) if profile else None
        learned, learning_reasons = _learning_status(candidate or {})
        run = self.evaluate_learning_run(candidate or {})
        return {
            "book_id": book_id,
            "confirmed_snapshot": self._snapshot_dict(snap) if snap else None,
            "candidate_profile": candidate,
            "latest_trial":({"trial_id":trial["trial_id"],"profile_version":int(trial["profile_version"]),
                             "text":trial["text"],"summary":json_loads(trial["summary_json"],[])} if trial else None),
            "learning_status": learned,
            "learning_reasons": learning_reasons,
            "learning_run": run.to_dict(),
            "index": {
                "generation_id": index["generation_id"] if index else "idx-keyword-only",
                "dimensions": index["dimensions"] if index else 0,
                "status": "ready" if index else "degraded_keyword_only",
            },
            "sources": self.list_sources(book_id),
            "revocation_epoch": int((self.db.q1("SELECT MAX(epoch) AS e FROM revocations WHERE book_id=?",
                                               (book_id,)) or {"e": 0})["e"] or 0),
            "trial": self.db.q1("SELECT * FROM trial_writes WHERE book_id=? ORDER BY created_at DESC",
                                (book_id,)) is not None,
        }

    # ---------- 辅助 ----------
    def _require_book(self, book_id: str) -> Any:
        row = self.db.q1("SELECT * FROM books WHERE book_id=?", (book_id,))
        if row is None:
            raise AppError("NOT_FOUND", stage="book")
        return row

    def _bump_revocation(self, conn: Any, book_id: str, revision_id: str) -> int:
        row = conn.execute("SELECT MAX(epoch) AS e FROM revocations WHERE book_id=?", (book_id,)).fetchone()
        epoch = int(row["e"] or 0) + 1
        conn.execute("INSERT OR REPLACE INTO revocations(book_id,source_revision_id,epoch,revoked_at)"
                     " VALUES(?,?,?,?)", (book_id, revision_id, epoch, now_iso()))
        return epoch

    @staticmethod
    def _revision_dict(row: Any) -> dict[str, Any]:
        return {
            "source_id": row["source_id"],
            "source_revision_id": row["source_revision_id"],
            "file_name": row["file_name"],
            "format": row["format"],
            "raw_sha256": row["raw_sha256"],
            "source_note": row["source_note"],
            "imported_at": row["imported_at"],
            "author_period": row["author_period"],
            "period_basis": row["period_basis"],
            "status": row["status"],
            "parser_version": row["parser_version"],
            "parsed_revision_id": row["parsed_revision_id"],
            "clean_revision_id": row["clean_revision_id"],
            "replaces_revision_id": row["replaces_revision_id"],
        }

    @staticmethod
    def _snapshot_dict(row: Any) -> dict[str, Any] | None:
        if row is None:
            return None
        return {
            "snapshot_id": row["snapshot_id"],
            "book_id": row["book_id"],
            "profile_id": row["profile_id"],
            "profile_version": row["profile_version"],
            "index_generation": row["index_generation_id"],
            "source_revision_ids": json_loads(row["source_revision_ids_json"], []),
            "status": row["status"],
            "substyle_policy_version": row["substyle_policy_version"],
            "revocation_epoch": row["revocation_epoch"],
            "parent_snapshot_id": row["parent_snapshot_id"],
            "created_at": row["created_at"],
            "confirmed_at": row["confirmed_at"],
        }


def _valid_spans(items: Any) -> list[dict[str, Any]]:
    out = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        if not {"artifact_type", "artifact_id", "artifact_hash", "start", "end", "offset_unit"} <= set(item):
            continue
        out.append(item)
    return out


def _book_pov(book: Any) -> str:
    """书籍视角；sqlite3.Row 与普通映射都要能读。缺省 unknown，交给场景自报。"""
    try:
        value = book.get("pov_policy") if isinstance(book, dict) else book["pov_policy"]
    except (KeyError, TypeError, IndexError):
        value = getattr(book, "pov_policy", "")
    return str(value or "unknown")


def resolve_scene_style(scene: dict[str, Any], book: Any, profile: dict[str, Any],
                        retrieved_candidates: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """固定接口：书籍/用户当前视角优先；样文摘录与模型计划不得越权。"""
    return build_scene_style_map(_book_pov(book), scene, profile, retrieved_candidates)


def build_scene_style_map(book_policy: str, scene_target: dict[str, Any],
                          confirmed_profile: dict[str, Any],
                          retrieved_candidates: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """把已确认档案适配到单个场景。书籍视角强约束，计划自报不得覆盖。"""
    scene_id = str(scene_target.get("scene_id") or new_id("sc"))
    book_pov = str(book_policy or "unknown")
    if book_pov not in VALID_POV:
        book_pov = "unknown"
    plan_pov = str(scene_target.get("pov") or "unknown")
    effective_pov = book_pov if book_pov != "unknown" else (
        plan_pov if plan_pov in VALID_POV else "unknown")
    exclusions: list[str] = []
    if plan_pov != "unknown" and book_pov != "unknown" and plan_pov != book_pov:
        exclusions.append(f"计划自报视角 {plan_pov} 与书籍视角 {book_pov} 冲突，以书籍视角为准")
    profile_pov = str((confirmed_profile.get("pov_analysis") or {}).get("pov") or "unknown")
    functions = set(scene_target.get("functions") or ["transition"])
    active: list[dict[str, Any]] = []

    def add_rule(rule: dict[str, Any], source: str, substyle_id: str = "") -> None:
        instruction = str(rule.get("instruction") or "").strip()
        if not instruction:
            return
        rule_id = str(rule.get("rule_id") or new_id("r"))
        dimension = str(rule.get("dimension") or "rhythm")
        if dimension == "pov" and effective_pov != "unknown" and profile_pov != effective_pov:
            instruction = f"叙述视角固定为{effective_pov}，不得切换"
            exclusions.append(f"规则 {rule_id} 原视角 {profile_pov} 与书籍视角 {effective_pov} 不兼容，已改为书籍约束")
        active.append({
            "rule_id": rule_id, "dimension": dimension, "instruction": instruction,
            "applies_when": str(rule.get("applies_when") or "全章"),
            "evidence_status": str(rule.get("evidence_status") or "unlearned"),
            "origin": str(rule.get("origin") or "sample_inference"),
            "source": source, "substyle_id": substyle_id,
            "evidence": rule.get("evidence") or [],
        })

    for rule in confirmed_profile.get("core_rules") or []:
        if isinstance(rule, dict):
            add_rule(rule, "core")
    used_substyles: list[str] = []
    selected, _ = StyleService._select_substyles(
        confirmed_profile.get("substyles") or [],
        [{**scene_target, "pov": effective_pov}], [])
    selected_ids = {s["substyle_id"] for s in selected}
    for sub in confirmed_profile.get("substyles") or []:
        if not isinstance(sub, dict) or not sub.get("substyle_id"):
            continue
        app = sub.get("applicability") or {}
        if not (functions & set(app.get("functions") or [])):
            continue
        allowed_pov = app.get("pov") or []
        if effective_pov != "unknown" and allowed_pov and effective_pov not in allowed_pov:
            exclusions.append(
                f"子风格 {sub['substyle_id']} 视角（{'、'.join(allowed_pov)}）与书籍视角"
                f" {effective_pov} 不兼容，未采用")
            continue
        if sub["substyle_id"] not in selected_ids:
            continue
        used_substyles.append(str(sub["substyle_id"]))
        for rule in sub.get("rules") or []:
            if isinstance(rule, dict):
                add_rule(rule, "substyle", str(sub["substyle_id"]))
    # 去重：同一可执行文本只保留一次
    deduped: list[dict[str, Any]] = []
    seen_text: set[str] = set()
    for item in active:
        key = item["instruction"]
        if key in seen_text:
            continue
        seen_text.add(key)
        deduped.append(item)
    active = deduped

    refs = retrieved_candidates or []
    scene_refs = [r for r in refs if scene_id in (r.get("target_scene_ids") or [])]

    def ref_pov_compatible(ref: dict[str, Any]) -> bool:
        # 视角不兼容的样文只给可迁移技巧，绝不把 first 摘录塞进 third_limited 请求
        ref_pov = str(ref.get("pov") or "unknown")
        return (effective_pov in ("", "unknown") or ref_pov in ("", "unknown")
                or ref_pov == effective_pov)

    reference_modes = []
    downgraded = 0
    for ref in scene_refs:
        compatible = ref_pov_compatible(ref)
        reason = str(ref.get("match_reason") or "")
        if not compatible:
            downgraded += 1
            reason = (f"摘录视角 {ref.get('pov')} 与目标视角 {effective_pov} 不兼容，"
                      "不提供摘录，仅迁移句段技巧")
            exclusions.append(reason)
        reference_modes.append({
            "chunk_id": ref.get("chunk_id"),
            "mode": "excerpt" if compatible and ref.get("excerpt") else "technique_only",
            "match_reason": reason,
            "source_pov": str(ref.get("pov") or "unknown"),
        })
    # technique_only 即使没有摘录，也保留可执行技巧文本
    for ref in scene_refs:
        if ref_pov_compatible(ref) and ref.get("excerpt"):
            continue
        notes = [str(n).strip() for n in ref.get("technique_notes") or [] if str(n).strip()]
        if not notes:
            continue
        active.append({
            "rule_id": f"tech-{ref.get('chunk_id')}", "dimension": "rhythm",
            "instruction": "；".join(notes), "applies_when": "本场景",
            "evidence_status": "single_source", "origin": "technique_only",
            "source": "reference", "substyle_id": "",
            "evidence": [{"artifact_type": "sample", "artifact_id": ref.get("chunk_id"),
                          "artifact_hash": str(ref.get("fingerprint_ref") or "")}],
        })
    evidence_refs = []
    for item in active:
        for span in item.get("evidence") or []:
            if not isinstance(span, dict):
                continue
            evidence_refs.append({
                "rule_id": item["rule_id"],
                "artifact_type": span.get("artifact_type") or "sample",
                "artifact_id": span.get("artifact_id"),
                "artifact_hash": span.get("artifact_hash"),
                "start": span.get("start"), "end": span.get("end"),
            })
    degradation: list[str] = []
    for item in active:
        if item["evidence_status"] == "unlearned" or item["origin"] == "generic_fallback":
            degradation.append(f"{item['rule_id']} 为通用兜底/未学习规则，不计为已学会")
    if scene_target.get("functions") and not used_substyles:
        degradation.append("没有与场景功能/视角兼容的子风格，仅使用底色规则与技巧")
    if downgraded:
        degradation.append(f"{downgraded} 条样文参考视角不兼容，仅迁移技巧、未提供摘录")
    text_list = [f"{item['rule_id']}:{item['instruction']}" for item in active]
    return {
        "scene_id": scene_id,
        "effective_pov": effective_pov,
        "active_rule_ids": [item["rule_id"] for item in active],
        "rules": active,
        "rules_hash": sha256_text(json_dumps(text_list)),
        "profile_version": int(confirmed_profile.get("_profile_version")
                               or confirmed_profile.get("version") or 0),
        "snapshot_id": str(confirmed_profile.get("_snapshot_id") or ""),
        "generation_id": str(confirmed_profile.get("_generation_id")
                             or confirmed_profile.get("index_generation_id") or ""),
        "substyle_ids": used_substyles,
        "reference_modes": reference_modes,
        "evidence_refs": evidence_refs,
        "exclusions": exclusions,
        "degradation_reason": "；".join(dict.fromkeys(degradation)),
    }


def _learning_status(profile: dict[str, Any]) -> tuple[str, list[str]]:
    """只有逐条规则都有可定位样文证据且 POV 通过语义核对才签发 AUTHOR_STYLE_LEARNED。"""
    rules = [r for r in profile.get("core_rules") or []
             if isinstance(r, dict) and r.get("evidence_status") != "user_preference"]
    reasons: list[str] = []
    if not rules:
        return "unlearned", ["档案没有可核对的核心规则"]
    if any(r.get("origin") == "generic_fallback" or r.get("evidence_status") == "unlearned"
           for r in rules):
        reasons.append("存在 generic_fallback/unlearned 规则，不能签发 AUTHOR_STYLE_LEARNED")
    learned = [r for r in rules if r.get("evidence_status") == "supported"
               or (r.get("evidence_status") == "single_source" and r.get("evidence"))]
    if not learned:
        reasons.append("没有任何规则附可定位样文证据")
    pov = (profile.get("pov_analysis") or {}).get("pov") or "unknown"
    if pov == "unknown":
        reasons.append("叙述视角未通过语义核对")
    return ("AUTHOR_STYLE_LEARNED" if not reasons else "unlearned"), reasons


def _normalize_rule(raw: dict[str, Any], idx: int, stats: dict[str, Any],
                    chunks_by_id: dict[str, Any] | None = None) -> dict[str, Any]:
    """逐条核对证据：source_count 不能自动证明某条规则已被多来源支持。

    模型给出 supports(source_revision_id/chunk_id/quote) 时走 T06 逐规则定位；
    只有旧式 evidence 跨段时才沿用原偏移校验。
    """
    dims = {"pov", "distance", "rhythm", "dialogue", "inner", "rhetoric", "diction", "avoid"}
    dim_aliases = {"视角": "pov", "叙述视角": "pov", "距离": "distance", "叙述距离": "distance",
                   "节奏": "rhythm", "句段节奏": "rhythm", "对白": "dialogue", "对话": "dialogue",
                   "心理": "inner", "内心": "inner", "修辞": "rhetoric", "用词": "diction",
                   "措辞": "diction", "避免": "avoid", "禁忌": "avoid"}
    raw_dim = str(raw.get("dimension") or "").strip()
    canonical = dim_aliases.get(raw_dim, raw_dim if raw_dim in dims else "")
    if raw.get("supports") and chunks_by_id:
        source_map = {
            str(chunk["chunk_id"]): {
                "text": chunk["text"],
                "source_revision_id": chunk["source_revision_id"],
                "text_sha256": chunk["text_sha256"],
                "status": "active" if int(chunk["retrieval_eligible"]) else "revoked",
            }
            for chunk in chunks_by_id.values()
        }
        candidate = dict(raw)
        candidate.setdefault("rule_id", f"r-{idx + 1}")
        if canonical:
            candidate["dimension"] = canonical
        return ground_rule(candidate, source_map).to_dict()
    dimension = canonical or "rhythm"
    spans = _valid_spans(raw.get("evidence"))
    sources: set[str] = set()
    if chunks_by_id:
        kept = []
        for span in spans:
            chunk = chunks_by_id.get(str(span.get("artifact_id") or ""))
            if chunk is None or str(span.get("artifact_hash") or "") != str(chunk["text_sha256"]):
                continue
            if not (0 <= int(span.get("start", -1)) < int(span.get("end", 0)) <= len(chunk["text"])):
                continue
            kept.append(span)
            sources.add(str(chunk["source_revision_id"]))
        spans = kept
    if spans and len(sources) >= 2:
        status = "supported"
    elif spans:
        status = "single_source"
    else:
        status = "unlearned"
    return {
        "rule_id": str(raw.get("rule_id") or f"r-{idx + 1}"),
        "dimension": dimension,
        "instruction": str(raw.get("instruction") or "按已确认底色表达"),
        "applies_when": str(raw.get("applies_when") or "全章"),
        "allowed_variation": str(raw.get("allowed_variation") or "情绪高点可适度放宽"),
        "confidence": _coerce_confidence(raw.get("confidence")),
        "evidence": spans,
        "counterevidence": _valid_spans(raw.get("counterevidence")),
        "evidence_status": status,
        "origin": raw.get("origin") if raw.get("origin") in
        ("sample_inference", "explicit_user_feedback", "repeated_feedback") else "sample_inference",
        "degradation_reason": "" if status != "unlearned" else "模型规则未附可定位样文证据",
        "kind":str(raw.get("kind") or "general_support") if raw.get("kind") in ("general_support","author_pattern","substyle") else "general_support",
        "pattern":str(raw.get("pattern") or raw.get("instruction") or ""),
        "technique_steps":[s for s in raw.get("technique_steps",[]) if isinstance(s,str)] if isinstance(raw.get("technique_steps"),list) else [],
        "avoid_overgeneralization":[s for s in raw.get("avoid_overgeneralization",[]) if isinstance(s,str)] if isinstance(raw.get("avoid_overgeneralization"),list) else [],
        "counterevidence_search":str(raw.get("counterevidence_search") or "not_run"),
        "semantic_support":"not_run",
    }


def _make_request(stage: str, payload: dict[str, Any], provider: Any) -> Any:
    from ..providers.base import GenerateRequest
    from ..prompts import PROMPT_VERSIONS, build_messages

    cfg = getattr(provider, "config", {}) or {}
    temps = cfg.get("temperature") or {}
    temperature = temps.get("check", 0.1) if stage in ("check", "extract") else temps.get("plan", 0.3)
    if stage in ("draft", "trial", "effect_fragment"):
        temperature = temps.get("draft", 0.7)
    raw_excerpt = any(payload.get(key) for key in
                      ("sample_chunks", "style_references", "excerpts", "raw_text",
                       "sample_text", "sources"))
    from ..providers.request_resolver import resolve_stage_request
    response_mode = "json" if stage in ("brief", "plan", "check", "revise", "extract",
        "style_profile", "trial", "effect_fragment", "corpus_analyze", "rule_review", "style_review") else "text"
    resolved = resolve_stage_request(stage, payload, cfg, response_mode=response_mode,
                                     temperature=float(temperature))
    return GenerateRequest(
        stage=stage,
        messages=resolved.messages,
        payload=payload,
        response_mode=resolved.response_mode,
        temperature=float(temperature),
        max_output_tokens=resolved.max_output_tokens,
        data_categories=["style_text"] if stage in ("style_profile", "trial", "effect_fragment",
                                                    "corpus_analyze")
        else ["novel_memory"],
        allow_raw_excerpt=raw_excerpt,
        job_id=payload.get("job_id", ""),
        book_id=str(payload.get("book_id") or ""),
        request_id=str(payload.get("request_id") or ""),
    )


def _normalized_with_map(text: str) -> tuple[str, list[int]]:
    """与 normalize_for_fingerprint 同规则的规范化，并保留到原文的偏移映射。"""
    normalized = unicodedata.normalize("NFC", text or "")
    chars: list[str] = []
    offsets: list[int] = []
    for i, ch in enumerate(normalized):
        if ch.isspace():
            continue
        if ch.isalnum() or "\u4e00" <= ch <= "\u9fff":
            chars.append(ch.lower())
            offsets.append(i)
    return "".join(chars), offsets


def _longest_common_substring(a: str, b: str, min_len: int = 18) -> dict[str, int] | None:
    """全窗口公共子串检测：18 字窗口建索引，命中后向两侧扩展；不做跳跃采样。"""
    if len(a) < min_len or len(b) < min_len:
        return None
    window = 18
    seen: dict[str, int] = {}
    for i in range(0, len(b) - window + 1):
        seen[b[i:i + window]] = i
    best = None
    i = 0
    while i <= len(a) - window:
        piece = a[i:i + window]
        pos = seen.get(piece)
        if pos is None:
            i += 1
            continue
        length = window
        while i + length < len(a) and pos + length < len(b) and a[i + length] == b[pos + length]:
            length += 1
        if best is None or length > best["length"]:
            best = {"a_start": i, "a_end": i + length, "b_start": pos, "b_end": pos + length, "length": length}
        i += length
    if best and best["length"] >= min_len:
        return best
    return None
