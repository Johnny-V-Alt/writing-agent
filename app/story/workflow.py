"""B 章节状态机：指引→记忆→授权→规划→文风→初稿→检查→最多两轮修订→事实抽取→原子提交→交付。"""
from __future__ import annotations

import os
import re
import threading
import time
from typing import Any

from ..errors import AppError
from ..providers import get_generation
from ..providers.base import GenerateRequest, count_message_tokens
from ..providers.request_resolver import BudgetExceeded, resolve_stage_request
from ..prompts import PROMPT_VERSIONS, build_messages
from ..style.service import StyleService, is_development_root, resolve_scene_style
from ..util import (
    count_han,
    count_unicode_nonspace,
    evidence_span,
    json_dumps,
    json_loads,
    new_id,
    now_iso,
    sha256_text,
)
from .checks import (
    build_report_payload,
    issues_for_revision,
    key_phrase,
    merge_model_report,
    needs_revision,
    normalize_model_report,
    program_checks,
    report_regressed,
    sanitize_model_report,
    validate_model_report,
)
from .verification import (consume_receipts, record_receipts, review_quality, verify_claims,
                           verify_impact, verify_plot)
from .memory import ACTIVE_JOB_STATES, CONDITIONALS, NEGATORS, QUESTION_MARKERS, StoryMemory
from .policy import detect_pov, resolve_pov
from .scene_ledger import (LEDGER_VERSION, apply_scene_result, plan_to_ledger,
                           restore_ledger, serialize_ledger)

_GENERATION_LOCK = threading.Lock()


def _fault_point(name: str) -> None:
    """测试用崩溃注入：仅在显式设置环境变量时立即退出进程，模拟提交窗口断电。"""
    if os.environ.get("NOVEL_AGENT_FAULT_POINT") == name:
        os._exit(17)

PROGRESS = {
    "RECEIVED": "正在整理指引",
    "BRIEFED": "正在整理指引",
    "CONTEXT_READY": "正在检索小说记忆",
    "PLANNED": "正在安排本章场景",
    "DRAFTED": "正在写作",
    "CHECKED": "正在检查",
    "REVISING": "正在修订",
    "FINAL_VALIDATED": "正在复核授权与文风快照",
    "MEMORY_PREPARED": "正在保存本章",
    "COMMITTED": "正在保存本章",
    "DELIVERED": "已完成，等待下一条指引",
    "NEEDS_CLARIFICATION": "需要你确认一个问题",
    "PAUSED_RESOURCE": "模型资源不足，已暂停",
    "NEEDS_RECOVERY": "存在必须处理的问题，已保存待处理稿",
    "CANCELLED": "已取消，保留断点",
}


def style_map_for_prompt(maps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """固定接口：把 SceneStyleMap 转成可执行规则文本；只带可执行字段，控制窗口占用。"""
    out = []
    for item in maps:
        # 底色规则由 STYLE_RULES 统一给出，SceneStyleMap 只带本场景局部规则
        rules = [{k: rule.get(k) for k in
                  ("rule_id", "dimension", "instruction", "applies_when",
                   "evidence_status", "origin")}
                 for rule in item.get("rules") or [] if rule.get("source") != "core"]
        out.append({
            "scene_id": item.get("scene_id"),
            "effective_pov": item.get("effective_pov"),
            "substyle_ids": item.get("substyle_ids"),
            "active_rule_ids": [r.get("rule_id") for r in rules],
            "rules_hash": sha256_text(json_dumps(
                [f"{r.get('rule_id')}:{r.get('instruction')}" for r in rules])),
            "rules": rules,
        })
    return out


_CHAPTER_HEADING_RE = re.compile(r"^(?:#+\s*)?第[0-9一二三四五六七八九十百千零〇两]+章")
_VISIT_MARKERS = ("进店", "到访", "来访", "进门", "走进", "进来", "返回", "回来")
_LEAVE_MARKERS = ("离开", "离店", "走出", "送走", "出去")
_FIRST_VISIT_MARKERS = ("第一次", "初次", "头一回", "头一次", "新客", "首次")
_SUBJECT_NOUNS = ("顾客", "客人", "老板", "线人", "店员", "房东", "司机", "医生", "警察",
                  "老人", "女人", "男人")


def _split_heading(text: str) -> tuple[str, str]:
    """拆掉首行的章标题；正文继续保留原自然段结构。"""
    lines = str(text or "").strip().splitlines()
    if not lines:
        return "", ""
    first = lines[0].strip()
    if _CHAPTER_HEADING_RE.match(first.lstrip("# ").strip()):
        return first.lstrip("# ").strip(), "\n".join(lines[1:]).strip()
    return "", str(text or "").strip()


def _inner_heading(text: str) -> str:
    """正文中再次出现的章标题行；新开场/重写标题的显式证据。"""
    for line in str(text or "").splitlines():
        stripped = line.strip().lstrip("# ").strip()
        if stripped and _CHAPTER_HEADING_RE.match(stripped):
            return stripped
    return ""


def _first_paragraph(text: str) -> str:
    for para in str(text or "").split("\n\n"):
        if para.strip():
            return para.strip()
    return ""


def _scene_events(body: str, scene: dict[str, Any], start_state: dict[str, Any]
                  ) -> list[dict[str, Any]]:
    """程序侧提取场景事件：不要求模型在正文里写提纲，也不新增模型调用。"""
    text = str(body or "")
    subjects: list[str] = []
    for item in (start_state or {}).get("characters") or []:
        if isinstance(item, dict):
            name = str(item.get("name") or item.get("character_id") or "")
            if name:
                subjects.append(name)
    subjects.extend(_SUBJECT_NOUNS)
    out: list[dict[str, Any]] = []
    for subject in dict.fromkeys(subjects):
        if subject not in text:
            continue
        for sentence in re.split(r"[。！？\n]", text):
            if subject not in sentence:
                continue
            kind = ""
            if any(marker in sentence for marker in _LEAVE_MARKERS):
                kind = "leave"
            elif any(marker in sentence for marker in _VISIT_MARKERS):
                kind = ("first_visit" if any(marker in sentence for marker in _FIRST_VISIT_MARKERS)
                        else "visit")
            if not kind:
                continue
            out.append({"event_type": kind, "subject_id": subject,
                        "value": sentence.strip()[:40],
                        "scene_id": str(scene.get("scene_id") or "")})
    deduped: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for event in out:
        key = (event["event_type"], event["subject_id"])
        if key in seen:
            continue
        seen.add(key)
        deduped.append(event)
    return deduped


def _beat_results(body: str, beats: list[str]) -> list[dict[str, Any]]:
    out = []
    for beat in beats:
        key = str(beat or "").strip().rstrip("。")[:24]
        pos = body.find(key) if key else -1
        out.append({"beat": str(beat), "status": "met" if pos >= 0 else "unmet",
                    "evidence": key if pos >= 0 else ""})
    return out


def _dedupe_exact_paragraphs(body: str) -> str:
    """合并时只删除完全相同的段落；不做改写、不补字。

    逐场生成时各场都会写章末收束句，跨场完全相同的短段（≥12 字）保留第一次，
    避免整章出现重复的收束/环境段；更短的重复可能是刻意重复，不在此处理。
    """
    kept: list[str] = []
    seen: set[str] = set()
    for para in str(body or "").split("\n\n"):
        norm = para.replace(" ", "").replace("\u3000", "")
        if len(norm) >= 12 and norm in seen:
            continue
        seen.add(norm)
        kept.append(para)
    return "\n\n".join(kept)


def assemble_chapter(ordered_scenes: list[dict[str, Any]]) -> dict[str, Any]:
    """固定接口：按场序合并 SceneDraft；只保留一次章标题并检查状态衔接。"""
    if not ordered_scenes:
        raise AppError("MODEL_SCHEMA_INVALID", stage="draft_assembly", message="没有可合并的场次")
    title = ""
    pieces: list[str] = []
    seen_ids: set[str] = set()
    prev_end_hash = ""
    identities: dict[str, str] = {}
    for index, scene in enumerate(ordered_scenes):
        if not isinstance(scene, dict):
            raise AppError("MODEL_SCHEMA_INVALID", stage="draft_assembly",
                           message="SceneDraft 不是对象")
        scene_id = str(scene.get("scene_id") or "")
        if not scene_id or scene_id in seen_ids:
            raise AppError("MODEL_SCHEMA_INVALID", stage="draft_assembly",
                           message="场景缺少 scene_id 或重复", detail={"scene_id": scene_id})
        seen_ids.add(scene_id)
        body = str(scene.get("body") or "").strip()
        if not body:
            raise AppError("MODEL_SCHEMA_INVALID", stage="draft_assembly",
                           message="场景正文为空", detail={"scene_id": scene_id})
        heading, rest = _split_heading(body)
        if heading:
            if index == 0:
                title = heading
                body = rest
            else:
                raise AppError(
                    "MODEL_SCHEMA_INVALID", stage="draft_assembly",
                    message="后续场景重新写了章标题，疑似在新的开场重复整章，不能拼成合格章。",
                    detail={"scene_id": scene_id, "heading": heading,
                            "recovery": "只写当前场景的承接内容，不重写章标题"})
        inner = _inner_heading(body)
        if inner:
            raise AppError(
                "MODEL_SCHEMA_INVALID", stage="draft_assembly",
                message="场景正文中混入新的章标题，不能拼成合格章。",
                detail={"scene_id": scene_id, "heading": inner})
        if scene.get("restart_suspected"):
            raise AppError(
                "MODEL_SCHEMA_INVALID", stage="draft_assembly",
                message="场景输出重新开场，不能拼成合格章。",
                detail={"scene_id": scene_id, "reason": scene.get("restart_reason")})
        base_hash = str(scene.get("base_state_hash") or "")
        if index > 0 and prev_end_hash and base_hash and base_hash != prev_end_hash:
            raise AppError(
                "MODEL_SCHEMA_INVALID", stage="draft_assembly",
                message="场景状态未承接上一场结束状态。",
                detail={"scene_id": scene_id, "expected_base": prev_end_hash[:12],
                        "actual_base": base_hash[:12],
                        "recovery": "用上一场 observed_end_state 作为本场 start_state 重新生成"})
        observed = scene.get("observed_end_state") or {}
        for item in observed.get("characters") or []:
            if not isinstance(item, dict):
                continue
            cid = str(item.get("character_id") or item.get("name") or "")
            name = str(item.get("name") or "")
            if cid and name:
                if cid in identities and identities[cid] != name:
                    raise AppError(
                        "MODEL_SCHEMA_INVALID", stage="draft_assembly",
                        message="同一人物在不同场景身份不一致。",
                        detail={"character_id": cid, "before": identities[cid], "after": name})
                identities[cid] = name
        prev_end_hash = sha256_text(json_dumps(observed))
        pieces.append(body)
    text = _dedupe_exact_paragraphs("\n\n".join(pieces))
    if not title:
        title = str(ordered_scenes[0].get("title_hint") or "").strip()
    if not title:
        raise AppError("MODEL_SCHEMA_INVALID", stage="draft_assembly", message="缺少章标题")
    counts = {"body_char_count": count_unicode_nonspace(text), "han_char_count": count_han(text)}
    return {"title": title, "body": text, "scenes": list(ordered_scenes),
            "counts": counts, "body_hash": sha256_text(text)}


# ---------------- T13：定向修订与最终提交统一门 ----------------


def _scene_text(scene: dict[str, Any]) -> str:
    """去掉场景首行章标题后的正文；定位与比较都用这段实际正文。"""
    body = str(scene.get("body") or "").strip()
    _heading, rest = _split_heading(body)
    return rest or body


def _open_findings(issues: Any) -> list[dict[str, Any]]:
    out = []
    for item in issues if isinstance(issues, list) else []:
        if isinstance(item, dict) and str(item.get("status") or "open") == "open":
            out.append(item)
    return out


def _map_findings_to_scenes(issues: list[dict[str, Any]],
                            scenes: list[dict[str, Any]]
                            ) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    bodies = {str(s.get("scene_id")): _scene_text(s) for s in scenes}
    per_scene: dict[str, list[dict[str, Any]]] = {sid: [] for sid in bodies}
    unlocated: list[dict[str, Any]] = []
    for finding in issues:
        hit: set[str] = set()
        for ev in finding.get("evidence") or []:
            if not isinstance(ev, dict):
                continue
            scene_id = str(ev.get("scene_id") or "")
            if scene_id in bodies:
                hit.add(scene_id)
                continue
            text = str(ev.get("text") or "").strip()
            if text:
                for sid, body in bodies.items():
                    if text in body:
                        hit.add(sid)
        if hit:
            for sid in hit:
                per_scene[sid].append(finding)
        else:
            unlocated.append(finding)
    return per_scene, unlocated


def _revision_result(best_draft: dict[str, Any], rounds: int, *, reverted: bool, status: str,
                     reasons: list[str], affected: list[str],
                     report: dict[str, Any] | None = None,
                     scenes: list[dict[str, Any]] | None = None,
                     body: str | None = None, title: str | None = None) -> dict[str, Any]:
    return {
        "title": title if title is not None else str(best_draft.get("title") or ""),
        "body": body if body is not None else str(best_draft.get("body") or ""),
        "scene_drafts": scenes if scenes is not None else list(best_draft.get("scene_drafts") or []),
        "rounds_used": rounds,
        "reverted": reverted,
        "status": status,
        "reason": reasons,
        "affected_scene_ids": affected,
        "report": report if report is not None else (best_draft.get("report") or {}),
    }


def revise_affected_scenes(issues: Any, best_draft: dict[str, Any], *,
                           revise_scene: Any = None, recheck: Any = None,
                           max_rounds: int = 2) -> dict[str, Any]:
    """固定接口：只改受影响场，最多 max_rounds 轮；失败回最佳稿且不重置轮数。

    revise_scene(scene_draft, findings) -> 新正文；recheck(scene_drafts) -> 整章报告。
    两者必须由调用方注入（通常是模型调用）；本函数不生成正文。
    """
    if not isinstance(best_draft, dict):
        raise AppError("VALIDATION_ERROR", stage="revise", message="定向修订缺少最佳稿")
    if not callable(revise_scene) or not callable(recheck):
        raise AppError("VALIDATION_ERROR", stage="revise",
                       message="定向修订必须注入逐场修订与整章复检，不能用本地规则冒充修订")
    scenes = [dict(s) for s in best_draft.get("scene_drafts") or []
              if isinstance(s, dict) and s.get("scene_id")]
    if not scenes:
        raise AppError("VALIDATION_ERROR", stage="revise", message="最佳稿没有可定位的场景正文")
    rounds = int(best_draft.get("rounds_used") or 0)
    if rounds >= max_rounds:
        return _revision_result(best_draft, rounds, reverted=True, status="budget_exhausted",
                                reasons=[f"修订轮数已用尽（{rounds}/{max_rounds}）"], affected=[])
    per_scene, unlocated = _map_findings_to_scenes(_open_findings(issues), scenes)
    affected = [sid for sid in per_scene if per_scene[sid]]
    if not affected:
        reasons = ([f"{len(unlocated)} 个开放问题没有可定位到场景的正文证据"] if unlocated
                   else ["没有需要修订的开放问题"])
        # 无法定位同样是消耗一次修订预算：否则调用方会以为轮数在前进而无限重试
        return _revision_result(best_draft, rounds + 1, reverted=True,
                                status="unlocated" if unlocated else "no_affected",
                                reasons=reasons, affected=[])
    updated: list[dict[str, Any]] = []
    changed: list[str] = []
    failures: list[str] = []
    for scene in scenes:
        scene_id = str(scene.get("scene_id"))
        if scene_id not in affected:
            updated.append(dict(scene))
            continue
        new_body = str(revise_scene(dict(scene), list(per_scene[scene_id])) or "").strip()
        if not new_body:
            failures.append(f"{scene_id} 修订返回空正文")
            updated.append(dict(scene))
            continue
        _heading, rest = _split_heading(new_body)
        new_body = rest or new_body
        if new_body != _scene_text(scene):
            changed.append(scene_id)
        updated.append({**scene, "body": new_body, "body_hash": sha256_text(new_body)})
    if failures or not changed:
        reasons = failures or ["修订未改变任何受影响场正文"]
        return _revision_result(best_draft, rounds + 1, reverted=True, status="reverted",
                                reasons=reasons, affected=affected)
    try:
        merged = assemble_chapter(updated)
    except AppError as exc:
        return _revision_result(best_draft, rounds + 1, reverted=True, status="reverted",
                                reasons=[f"修订后无法合并：{exc.code} {exc.user_message}"],
                                affected=affected)
    after = recheck(updated)
    before = best_draft.get("report") or {}
    reasons = []
    if report_regressed(before, after):
        reasons.append("修订后出现新的 hard；数量相同但身份不同也不接受")
    # Delivery permits minor warnings. Do not roll back a repaired fact because
    # a subjective style rating fluctuates; unknown remains visible, not promoted.
    lost = [dim for dim, value in (before.get("dimensions") or {}).items()
            if value == "pass" and ((after.get("dimensions") or {}).get(dim)=="fail"
                or (dim in ("direction","continuity","authorization","style_pov")
                    and (after.get("dimensions") or {}).get(dim) in (None,"unknown")))]
    if lost:
        reasons.append("修订丢失已满足维度：" + ",".join(sorted(lost)))
    if reasons:
        rejected=_revision_result(best_draft, rounds + 1, reverted=True, status="reverted",
                                  reasons=reasons, affected=affected, report=after)
        rejected['rejected_candidate']={**merged,'scene_drafts':updated,'report':after}
        return rejected
    return _revision_result(best_draft, rounds + 1, reverted=False, status="accepted",
                            reasons=[], affected=affected, report=after,
                            scenes=updated, body=merged["body"], title=merged["title"])


def _delta_in_body(delta: Any, body: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """只保留证据仍能在最终正文定位的记忆操作；修订删掉的交接不得进入记忆。"""
    if not isinstance(delta, dict):
        return {}, []
    operations = delta.get("operations")
    if not isinstance(operations, list):
        return dict(delta), []
    kept: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    for op in operations:
        if not isinstance(op, dict):
            dropped.append({"operation": op, "reason": "操作不是对象"})
            continue
        missing: list[str] = []
        for ev in op.get("evidence") or []:
            if not isinstance(ev, dict):
                continue
            text = str(ev.get("text") or "")
            if text and text not in body:
                missing.append(text)
        if missing:
            dropped.append({"operation": op, "reason": "证据不在最终正文",
                            "missing_quotes": missing[:3]})
            continue
        kept.append(op)
    return {**delta, "operations": kept}, dropped


def finalize_chapter(candidate: dict[str, Any], receipts: list[str],
                     pinned_deps: dict[str, Any], *, memory: Any,
                     snapshot_check: Any = None, delta: dict[str, Any] | None = None,
                     continuity: dict[str, Any] | None = None,
                     counts: dict[str, Any] | None = None,
                     check_report_id: str = "",
                     claim_hashes: dict[str, Any] | None = None,
                     delivery_hook: Any = None) -> dict[str, Any]:
    """固定接口：统一提交门。版本/撤回/授权/回执全部通过才写正文与 outbox。

    已提交的同一作业只重放原正文，不重新生成、不续章；展示失败时 outbox 保持 pending，
    再次调用返回同一 delivery。delta 中证据已不在最终正文的操作会被丢弃。
    """
    body = str((candidate or {}).get("body") or "").strip()
    if not body:
        raise AppError("VALIDATION_ERROR", stage="commit", message="定稿正文为空")
    pin = pinned_deps if isinstance(pinned_deps, dict) else {}
    for key in ("job_id", "request_id", "book_id", "expected_memory_version", "revocation_epoch"):
        if key not in pin:
            raise AppError("VALIDATION_ERROR", stage="commit", message=f"提交缺少固定依赖：{key}")
    title = str(candidate.get("title") or "")
    body_hash = sha256_text(body)
    if snapshot_check is not None:
        snapshot = snapshot_check(pin) or {}
        if not snapshot.get("valid", False):
            raise AppError("SNAPSHOT_INVALID", stage="commit",
                           message=f"提交前文风快照已失效：{snapshot.get('reason')}")
    db = memory.db
    existing = db.q1("SELECT delivery_id,payload_json,status FROM delivery_outbox WHERE job_id=?",
                     (pin["job_id"],))
    if existing is not None:
        previous = json_loads(existing["payload_json"], {})
        if str(previous.get("body_hash")) != body_hash:
            raise AppError("IDEMPOTENCY_CONFLICT", stage="commit",
                           message="同一作业已提交过不同正文，拒绝覆盖已交付章节。")
    prepared_delta, dropped = _delta_in_body(delta or {}, body)
    if receipts:
        gate = consume_receipts(db, receipts, context={
            "body_hash": body_hash, "job_id": pin["job_id"], "request_id": pin["request_id"],
            "book_id": pin["book_id"],
            "claim_hashes": {str(k): str(v) for k, v in (claim_hashes or {}).items()},
            "prompt_version": PROMPT_VERSIONS["memory_verify"],
            "dependencies": pin.get("dependencies") or {},
        })
        if not gate["valid"]:
            raise AppError("VERIFICATION_RECEIPT_INVALID", stage="commit",
                           message="记忆核查回执缺失或正文已变化，不能按已验证提交。",
                           detail=gate)
    book_now = db.q1("SELECT memory_version FROM books WHERE book_id=?", (pin["book_id"],))
    if book_now is None:
        raise AppError("NOT_FOUND", stage="commit")
    if int(book_now["memory_version"]) != int(pin["expected_memory_version"]):
        raise AppError("VERSION_STALE", stage="commit",
                       message="写作期间记忆版本发生变化（可能来自用户修正）；本章未提交，请用新指引重试。")
    payload = memory.commit_chapter(
        book_id=pin["book_id"],
        expected_memory_version=int(pin["expected_memory_version"]),
        title=title, body=body, continuity=continuity or {}, delta=prepared_delta,
        style_snapshot_id=str(pin.get("style_snapshot_id") or ""),
        check_report_id=check_report_id,
        counts=counts or {"body_char_count": count_unicode_nonspace(body),
                          "han_char_count": count_han(body)},
        request_id=str(pin["request_id"]), job_id=str(pin["job_id"]),
        pinned_deps=pin,
    )
    if callable(delivery_hook):
        delivery_hook(payload)
    memory.mark_delivered(payload["delivery_id"], str(pin["job_id"]))
    return {**payload, "replayed": existing is not None, "dropped_operations": dropped}


class ChapterWorkflow:
    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx
        self.db = ctx.db
        self.memory = StoryMemory(ctx)
        self.style = StyleService(ctx)
        self._mutex = threading.Lock()
        self._running: set[str] = set()
        self.replay_outbox()

    def replay_outbox(self) -> int:
        """启动时重放已提交但未标记交付的 outbox（断电恢复）。"""
        rows = self.db.q("SELECT delivery_id,job_id FROM delivery_outbox WHERE status='pending'")
        for row in rows:
            self.memory.mark_delivered(row["delivery_id"], row["job_id"])
        return len(rows)

    # ---------- 提交 ----------
    def _assert_verifier_routes(self, stage: str = "submit", provider: Any = None) -> None:
        """Real writing must never consume fabricated Mock verifier receipts."""
        from ..providers.runtime import config_for_stage
        writing = ("brief", "plan", "draft", "revise", "extract", "draft_scene", "revise_scene")
        verification = ("check", "quality_review", "memory_verify", "plot_verify", "impact_verify")
        adapters = {name: str(config_for_stage(self.db, name).get("adapter") or "mock")
                    for name in writing + verification}
        if provider is not None and stage in adapters:
            actual_config = getattr(provider, "config", {}) or {}
            actual_adapter = actual_config.get("adapter")
            if actual_adapter:
                adapters[stage] = str(actual_adapter)
            elif getattr(provider, "provider_id", "") == "mock":
                adapters[stage] = "mock"
        if any(adapters[name] != "mock" for name in writing):
            mocked = [name for name in verification if adapters[name] == "mock"]
            if mocked:
                raise AppError("MODEL_ROLE_UNAVAILABLE", stage=stage,
                    message="真实写作不能使用模拟核查结果；请为关键核查配置真实模型。全模拟只用于工程验证。",
                    detail={"mock_verifier_stages": mocked})

    def submit(self, book_id: str, request_id: str, user_text: str,
               expected_memory_version: int | None = None,
               style_snapshot_id: str | None = None) -> dict[str, Any]:
        """提交一章。style_snapshot_id 只在 development_test 数据根用于显式指定模拟快照，
        不写 books.style_snapshot_id，也不改变正式环境“作者确认后才可写章”的契约。"""
        book = self.db.q1("SELECT * FROM books WHERE book_id=?", (book_id,))
        if book is None:
            raise AppError("NOT_FOUND", stage="submit")
        if not (user_text or "").strip():
            raise AppError("VALIDATION_ERROR", stage="submit", message="请输入本章剧情指引。")
        input_hash = sha256_text(json_dumps({"book": book_id, "text": user_text}))
        existing = self.db.q1("SELECT * FROM jobs WHERE book_id=? AND request_id=?", (book_id, request_id))
        if existing:
            if existing["input_hash"] != input_hash:
                raise AppError("IDEMPOTENCY_CONFLICT", stage="submit",
                               message="同一 request_id 对应了不同剧情指引；请使用新的 request_id。")
            if expected_memory_version is not None and int(expected_memory_version) != int(
                    existing["base_memory_version"]):
                raise AppError("VERSION_STALE", stage="submit",
                               message="同一 request_id 首次提交时使用了另一个记忆版本；请刷新后重试。")
            return {"job": self.job_dict(existing), "idempotent": True}
        self._assert_verifier_routes()
        from ..providers.registry import require_qualification
        require_qualification(self.db, "memory_verify")
        dev_snapshot = (style_snapshot_id or "").strip()
        if dev_snapshot:
            if not is_development_root(self.ctx.data_root):
                raise AppError("VALIDATION_ERROR", stage="submit",
                               message="显式指定模拟快照只允许 development_test 数据根。")
            dev_row = self.db.q1("SELECT * FROM style_snapshots WHERE snapshot_id=? AND book_id=?",
                                 (dev_snapshot, book_id))
            if dev_row is None or dev_row["status"] != "development_test":
                raise AppError("SNAPSHOT_INVALID", stage="submit",
                               message="模拟快照不存在或不是 development_test 确认。")
            snap_id = dev_snapshot
        else:
            if not book["style_snapshot_id"]:
                raise AppError("STYLE_NOT_CONFIRMED", stage="submit",
                               message="请先完成样文导入与一次文风确认。")
            snap = self.style.validate_snapshot(book["style_snapshot_id"], 0, [])
            if not snap["valid"]:
                raise AppError("SNAPSHOT_INVALID", stage="submit",
                               message=f"文风快照已失效：{snap.get('reason')}")
            snap_id = book["style_snapshot_id"]
        expected = book["memory_version"] if expected_memory_version is None else expected_memory_version
        if int(expected) != int(book["memory_version"]):
            raise AppError("VERSION_STALE", stage="submit",
                           message=f"记忆版本已变为 {book['memory_version']}，请刷新后重试。")
        # 章号仅为展示；真正章号在提交事务内分配，避免并发跳号
        last = self.db.q1("SELECT MAX(chapter_no) AS n FROM chapters WHERE book_id=?", (book_id,))
        chapter_no = int(last["n"] or 0) + 1
        job_id = new_id("job")
        epoch_row = self.db.q1("SELECT MAX(epoch) AS e FROM revocations WHERE book_id=?", (book_id,))
        checkpoint = {"user_text": user_text, "resume_state": None}
        with self.db.transaction() as conn:
            active = conn.execute(
                "SELECT * FROM jobs WHERE book_id=? AND state IN (%s)" %
                ",".join("?" * len(ACTIVE_JOB_STATES)), (book_id, *ACTIVE_JOB_STATES)).fetchone()
            if active:
                raise AppError("JOB_BUSY", stage="submit",
                               message=f"本书已有写作任务在运行（{active['job_id']}）。",
                               detail={"job_id": active["job_id"]})
            # 事务内重读版本，避免并发越过 CAS
            current = conn.execute("SELECT memory_version FROM books WHERE book_id=?",
                                   (book_id,)).fetchone()
            if int(current["memory_version"]) != int(expected):
                raise AppError("VERSION_STALE", stage="submit",
                               message=f"记忆版本已变为 {current['memory_version']}，请刷新后重试。")
            conn.execute(
                "INSERT INTO jobs(job_id,request_id,book_id,chapter_no,input_hash,state,base_memory_version,"
                "style_snapshot_id,revocation_epoch,prompt_versions_json,provider_fingerprints_json,"
                "authorization_ids_json,generation_calls_used,generation_calls_limit,revision_rounds_used,"
                "artifact_refs_json,resume_token,checkpoint_json,error_json,question_json,cancel_requested,"
                "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (job_id, request_id, book_id, chapter_no, input_hash, "RECEIVED",
                 int(book["memory_version"]), snap_id, int(epoch_row["e"] or 0),
                 json_dumps(PROMPT_VERSIONS), "[]", "[]", 0, int(self.ctx.config_chapter.get("max_calls", 18)),
                 0, "[]", new_id("rt"), json_dumps(checkpoint), None, None, 0, now_iso(), now_iso()),
            )
        self._start(job_id)
        job = self.db.q1("SELECT * FROM jobs WHERE job_id=?", (job_id,))
        return {"job": self.job_dict(job), "idempotent": False}

    def _start(self, job_id: str) -> None:
        with self._mutex:
            if job_id in self._running:
                return
            self._running.add(job_id)
        thread = threading.Thread(target=self._thread_main, args=(job_id,), daemon=True)
        thread.start()

    def _thread_main(self, job_id: str) -> None:
        try:
            self.execute(job_id)
        except AppError as exc:
            self._fail(job_id, exc)
        except Exception as exc:  # 不可解释的内部错误：不假完成
            self._fail(job_id, AppError("COMMIT_FAILED", stage="internal", message=f"内部错误：{exc}"))
        finally:
            with self._mutex:
                self._running.discard(job_id)

    # ---------- 状态机主体 ----------
    def execute(self, job_id: str) -> None:
        job = self._load(job_id)
        if job["state"] not in ("COMMITTED", "DELIVERED"):
            self._assert_verifier_routes("execute")
        book = self.db.q1("SELECT * FROM books WHERE book_id=?", (job["book_id"],))
        if book is None:
            raise AppError("NOT_FOUND", stage="execute")
        cp = json_loads(job["checkpoint_json"], {})
        state = job["state"]

        def save(new_state: str, extra: dict[str, Any] | None = None) -> None:
            nonlocal state
            cp.update(extra or {})
            if new_state in ACTIVE_JOB_STATES:
                cp['resume_state'] = new_state
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE jobs SET state=?, checkpoint_json=?, updated_at=? WHERE job_id=?",
                    (new_state, json_dumps(cp), now_iso(), job_id),
                )
            state = new_state

        def check_cancel() -> None:
            row = self.db.q1("SELECT cancel_requested FROM jobs WHERE job_id=?", (job_id,))
            if row and row["cancel_requested"]:
                cp["resume_state"] = state
                save("CANCELLED")
                raise AppError("CANCELLED", stage="cancel")

        if state in ("PAUSED_RESOURCE", "NEEDS_RECOVERY", "CANCELLED"):
            resume = cp.get("resume_state")
            if not resume:
                return
            state = resume
            save(state)
        if state == "REVISING":
            # 修订断点从 DRAFTED 检查入口继续，轮数来自持久计数
            state = "DRAFTED"
            save(state)

        # 1. BRIEF
        if state == "RECEIVED":
            check_cancel()
            user_text = cp.get("user_text") or ""
            answer = cp.get("answer_text")
            if answer:
                user_text = user_text + "\n补充说明：" + answer
                cp["user_text"] = user_text
                cp.pop("answer_text", None)
            brief = self._make_brief(book, user_text, job)
            cp["brief"] = brief
            # 本章视角只在本文明确说明时生效，且只记在本次作业检查点；下一章自然回落到书籍视角。
            if "pov_request" not in cp:
                chapter_pov = detect_pov(user_text)
                if chapter_pov != "unknown":
                    cp["pov_request"] = {"pov": chapter_pov, "scope": "chapter",
                                         "chapter_no": int(job["chapter_no"])}
            cp["user_text_hash"] = sha256_text(user_text)
            save("BRIEFED")

        # 2. MEMORY + AUTHORIZATION
        if state == "BRIEFED":
            check_cancel()
            bundle = self.memory.retrieve_bundle(book, cp["brief"], cp.get("user_text", ""))
            auth = self.memory.authorization_check(book, cp.get("user_text", ""), {"scenes": []}, cp["brief"])
            if auth.get("decision") == "clarify":
                question = auth["question"]
                with self.db.transaction() as conn:
                    conn.execute("UPDATE jobs SET state='NEEDS_CLARIFICATION', question_json=?,"
                                 " checkpoint_json=?, updated_at=? WHERE job_id=?",
                                 (json_dumps(question), json_dumps({**cp, "bundle": bundle, "auth": auth}),
                                  now_iso(), job_id))
                return
            cp["bundle"] = bundle
            cp["auth"] = auth
            self.memory.sync_pending_beats(book["book_id"], cp["brief"], int(job["chapter_no"]),
                                           cp.get("user_text", ""))
            cp["authorization_ids"] = [f"auth-{book['book_id']}-{t}" for t in auth.get("authorized", [])]
            with self.db.transaction() as conn:
                conn.execute("UPDATE jobs SET authorization_ids_json=? WHERE job_id=?",
                             (json_dumps(cp["authorization_ids"]), job_id))
            save("CONTEXT_READY")

        # 3. PLAN
        if state == "CONTEXT_READY":
            check_cancel()
            plan = self._make_plan(book, cp, job)
            auth = self.memory.authorization_check(book, cp.get("user_text", ""), plan, cp["brief"])
            if auth.get("decision") == "clarify":
                with self.db.transaction() as conn:
                    conn.execute("UPDATE jobs SET state='NEEDS_CLARIFICATION', question_json=?,"
                                 " checkpoint_json=?, updated_at=? WHERE job_id=?",
                                 (json_dumps(auth["question"]), json_dumps(cp), now_iso(), job_id))
                return
            if auth.get("decision") == "downgrade":
                plan = json_loads(auth["plan_text"], plan)
                cp["minor_assumptions"] = auth.get("assumptions", [])
            cp["plan"] = plan
            # 章内 ledger 只在首次进入 PLANNED 时建立；重启恢复沿用 checkpoint 里的进度
            if not self._ledger_current(cp.get("scene_ledger")):
                cp["scene_ledger"] = serialize_ledger(
                    plan_to_ledger(plan, cp.get("bundle") or {}, cp.get("brief") or {}))
            save("PLANNED")

        # 4. STYLE + DRAFT
        if state == "PLANNED":
            check_cancel()
            pack = self._retrieve_style(book, cp, job)
            cp["style_pack"] = pack
            snapshot = self.style.validate_snapshot(
                job["style_snapshot_id"], int(job["revocation_epoch"]),
                [r["source_revision_id"] for r in pack.get("references", [])])
            if not snapshot["valid"]:
                raise AppError("SNAPSHOT_INVALID", stage="style", message=snapshot.get("reason", ""))
            draft = self._make_draft(book, cp, job)
            cp["draft"] = draft
            save("DRAFTED")

        # 5. CHECK + BOUNDED REVISION
        if state in ("DRAFTED",):
            check_cancel()
            body = cp["draft"]["body"]
            title = cp["draft"]["title"]
            from .context_trace import repair_heading
            corrected_title=repair_heading(title,int(job["chapter_no"]))
            if corrected_title != title:
                self.db.audit("chapter_heading_repaired",{"job_id":job_id,"before":title,"after":corrected_title,"body_hash":sha256_text(body)},job["book_id"])
                title=corrected_title
                cp["draft"]["title"]=title
                if cp.get("scene_drafts"):cp["scene_drafts"][0]["title_hint"]=title
                self._persist_checkpoint(cp,job)
            rounds = int(job["revision_rounds_used"] or 0)
            while True:
                if rounds > 0:
                    # 进入修订即持久化轮数，崩溃后不得把已用轮数重置为 0
                    with self.db.transaction() as conn:
                        conn.execute("UPDATE jobs SET state='REVISING', revision_rounds_used=?, checkpoint_json=?,"
                                     " updated_at=? WHERE job_id=?",
                                     (rounds, json_dumps(cp), now_iso(), job_id))
                    state = "REVISING"
                    _fault_point("revising")
                report = self._run_checks(book, cp, body, title, job)
                remaining = 2 - rounds
                payload = build_report_payload(job["request_id"], report["body_hash"], rounds, report, remaining)
                with self.db.transaction() as conn:
                    conn.execute(
                        "INSERT INTO check_reports(report_id,job_id,request_id,body_hash,revision_round,payload_json,"
                        "created_at) VALUES(?,?,?,?,?,?,?)",
                        (payload["report_id"], job_id, job["request_id"], report["body_hash"], rounds,
                         json_dumps(payload), now_iso()),
                    )
                    conn.execute("UPDATE jobs SET revision_rounds_used=?, updated_at=? WHERE job_id=?",
                                 (rounds, now_iso(), job_id))
                cp["last_report"] = payload
                if not needs_revision(report):
                    save("FINAL_VALIDATED", {"final_title": title, "final_body": body,
                                             "final_counts": report["counts"],
                                             "final_report_id": payload["report_id"]})
                    break
                unknown=[key for key in ('direction','continuity','authorization')
                         if report.get('dimensions',{}).get(key)=='unknown']
                if unknown:
                    cp['resume_state']='DRAFTED';self._persist_checkpoint(cp,job)
                    raise AppError('CRITICAL_UNKNOWN',stage='check',
                        message='关键语义核查仍无法确定，已暂停核查并保留候选；未将未知当成正文冲突修改。',
                        detail={'dimensions':unknown,'report':payload})
                if rounds >= 2:
                    cp["resume_state"] = "DRAFTED"
                    raise AppError("QA_BUDGET_EXHAUSTED", stage="check",
                                   message="两轮修订后仍有必须修复的问题，已保存最佳稿；正文未交付、未写入正史。",
                                   detail={"report": payload})
                if cp.get("scene_drafts"):
                    # 定向修订：只改被定位到证据的场；回退与轮数由 revise_affected_scenes 统一判定
                    revised = self._revise_scenes(book, cp, job, report, rounds)
                    rounds = int(revised.get("rounds_used", rounds))
                    cp["last_revision"] = revised
                    if revised.get("reverted"):
                        cp["reverted_revision"] = True
                        if revised.get("status") in ("unlocated","no_affected"):
                            cp["resume_state"]="DRAFTED"
                            raise AppError("EVIDENCE_INVALID",stage="check",message="审校问题缺少可定位的修订目标；已保留候选，未盲改正文或更新正史。",
                                           detail={"reasons":revised.get("reason"),"report":payload})
                        continue
                    body = revised["body"]
                    title = revised["title"]
                    cp["draft"] = {**cp["draft"], "body": body, "title": title,
                                   "scene_drafts": revised["scene_drafts"]}
                    cp["scene_drafts"] = revised["scene_drafts"]
                    continue
                revised = self._revise(book, cp, body, title, report, job)
                candidate = self._extend_to_soft_min(book, cp, job, revised["body"])
                candidate_report = self._run_checks(book, cp, candidate, title, job, reuse_only=False)
                worse = (report_regressed(report, candidate_report) or
                         candidate_report["counts"]["body_char_count"] < int(
                             self.ctx.config_chapter.get("soft_min_chars", 2000) * 0.6))
                if worse:
                    cp["reverted_revision"] = True
                    rounds += 1
                    save("REVISING")
                    continue
                body = candidate
                cp["draft"] = {**cp["draft"], "body": body, "title": title}
                rounds += 1
            state = "FINAL_VALIDATED"

        # 6. FINAL VALIDATION + EXTRACTION
        if state == "FINAL_VALIDATED":
            check_cancel()
            body = cp["final_body"]
            title = cp["final_title"]
            snapshot = self.style.validate_snapshot(job["style_snapshot_id"], int(job["revocation_epoch"]), [])
            if not snapshot["valid"]:
                cp["resume_state"] = "PLANNED"
                self._persist_checkpoint(cp,job)
                raise AppError("SNAPSHOT_INVALID", stage="final",
                               message=f"提交前文风快照失效：{snapshot.get('reason')}")
            reuse = self.style.check_style_reuse(book["book_id"], body)
            major_reuse = [f for f in reuse["findings"] if f["severity"] == "major"]
            if major_reuse:
                cp["resume_state"] = "DRAFTED"
                self._persist_checkpoint(cp,job)
                raise AppError("QA_BUDGET_EXHAUSTED", stage="final",
                               message="定稿仍与样文存在显著复用，已保存待处理稿。",
                               detail={"reuse": major_reuse[:5]})
            delta = self._extract(book, cp, body, job)
            verifier = self._delta_verifier(body, job, book["book_id"])
            validated = self.memory.validate_delta(body, delta, verifier=verifier)
            if validated["rejected"]:
                repair = self._extract(book, cp, body, job, repair=validated["rejected"][:5])
                validated2 = self.memory.validate_delta(body, repair, verifier=verifier)
                if validated2["rejected"]:
                    critical = [item for item in validated2["rejected"]
                                if str((item.get("op") or {}).get("entity_type"))
                                in ("character_state", "canon_fact")]
                    if critical or (not validated2["operations"]
                                    and not (delta.get("operations") or [])):
                        cp["resume_state"] = "FINAL_VALIDATED"
                        self._persist_checkpoint(cp,job)
                        raise AppError("MEMORY_EVIDENCE_INVALID", stage="extract",
                                       message="记忆证据无法对应当前正文；正文未交付。",
                                       detail={"rejected": validated2["rejected"][:5]})
                    # 事件/摘要/伏笔无法核对时只丢弃，不写入记忆，也不阻断正文交付
                    self.db.audit("extraction_ops_dropped", {
                        "book_id": book["book_id"], "body_hash": sha256_text(body),
                        "count": len(validated2["rejected"]),
                        "reasons": [str(item.get("reason")) for item in validated2["rejected"][:5]],
                    }, book["book_id"])
                validated = {"operations": self._merge_repaired_ops(validated["operations"],
                                                                    validated2["operations"]),
                             "rejected": validated2["rejected"],
                             "claim_hashes": {**(validated.get("claim_hashes") or {}),
                                              **(validated2.get("claim_hashes") or {})},
                             "critical_unknowns": (validated2.get("critical_unknowns")
                                                   or validated.get("critical_unknowns") or [])}
            if validated.get("critical_unknowns"):
                # 定向核查一次：未知项逐 ID 交回模型，必须逐条 resolved 才能提交
                targeted = self._extract(book, cp, body, job, unknowns=validated["critical_unknowns"])
                revalidated = self.memory.validate_delta(
                    body, targeted, verifier=verifier,
                    required_unknowns=validated["critical_unknowns"])
                if revalidated["operations"]:
                    # 定向核查只补充未知项，不能冲掉已通过验证的操作
                    revalidated = {**revalidated, "operations": self._merge_repaired_ops(
                        validated["operations"], revalidated["operations"]),
                        "claim_hashes": {**(validated.get("claim_hashes") or {}),
                                         **(revalidated.get("claim_hashes") or {})}}
                validated = revalidated
                if validated.get("critical_unknowns"):
                    cp["resume_state"] = "FINAL_VALIDATED"
                    self._persist_checkpoint(cp,job)
                    raise AppError("CRITICAL_UNKNOWN", stage="extract",
                                   message="定向核查后仍有关键未知项，正文未交付、未写入正史。",
                                   detail={"critical_unknowns": validated["critical_unknowns"][:5]})
            ops = validated["operations"]
            if not ops:
                if not (delta.get("operations") or []):
                    cp["resume_state"] = "FINAL_VALIDATED"
                    self._persist_checkpoint(cp,job)
                    raise AppError("MEMORY_EVIDENCE_INVALID", stage="extract",
                                   message="未能从最终正文抽取任何可验证事实；正文未交付。")
                # 抽取有结果但全部无法核对：不写未验证记忆，正文照常交付。
                self.db.audit("chapter_delivered_without_verified_memory", {
                    "book_id": book["book_id"], "body_hash": sha256_text(body),
                    "extracted": len(delta.get("operations") or []),
                    "rejected": len(validated.get("rejected") or []),
                }, book["book_id"])
            continuity = self._build_continuity(delta, ops, body)
            cp["delta"] = {"operations": ops}
            cp["claim_receipts"] = [r for op in ops for r in (op.get("claim_receipts") or []) if r]
            cp["claim_hashes"] = dict(validated.get("claim_hashes") or {})
            cp["continuity"] = continuity
            save("MEMORY_PREPARED")

        # 7. COMMIT + DELIVER
        if state == "MEMORY_PREPARED":
            check_cancel()
            _fault_point("memory_prepared")
            pin = {
                "job_id": job_id,
                "request_id": job["request_id"],
                "book_id": book["book_id"],
                "expected_memory_version": int(job["base_memory_version"]),
                "revocation_epoch": int(job["revocation_epoch"]),
                "style_snapshot_id": job["style_snapshot_id"],
                "authorization_ids": list(cp.get("authorization_ids") or []),
                "dependencies": self._receipt_dependencies(job),
            }

            def delivery_hook(_payload: dict[str, Any]) -> None:
                # 提交已落盘、尚未标记交付：这里断电只能重放原正文，不能重新生成
                _fault_point("after_commit")

            try:
                payload = finalize_chapter(
                    {"title": cp["final_title"], "body": cp["final_body"]},
                    list(cp.get("claim_receipts") or []), pin,
                    memory=self.memory,
                    snapshot_check=lambda _pin: self.style.validate_snapshot(
                        job["style_snapshot_id"], int(job["revocation_epoch"]), []),
                    delta=cp["delta"], continuity=cp["continuity"],
                    counts=cp["final_counts"],
                    check_report_id=cp.get("final_report_id", ""),
                    claim_hashes=cp.get("claim_hashes") or {},
                    delivery_hook=delivery_hook,
                )
            except AppError as exc:
                if exc.code in ("SNAPSHOT_INVALID", "VERIFICATION_RECEIPT_INVALID"):
                    cp["resume_state"] = "FINAL_VALIDATED"
                elif exc.code == "VERSION_STALE":
                    cp["resume_state"] = None
                self._persist_checkpoint(cp,job)
                raise
            if payload.get("dropped_operations"):
                self.db.audit("extraction_ops_dropped", {
                    "book_id": book["book_id"], "job_id": job_id,
                    "count": len(payload["dropped_operations"]),
                    "reasons": [str(item.get("reason")) for item in payload["dropped_operations"][:5]],
                }, book["book_id"])
            save("DELIVERED", {"delivery_id": payload["delivery_id"]})
            self.db.audit("chapter_delivered",
                          {"job_id": job_id, "delivery_id": payload["delivery_id"],
                           "chapter_no": payload["chapter_no"]}, book["book_id"])

    # ---------- 阶段实现 ----------
    def _make_brief(self, book: Any, user_text: str, job: Any) -> dict[str, Any]:
        settings = self.memory.get_book(book["book_id"])
        payload = {"user_text": user_text, "settings": settings,
                   "boundaries": settings.get("boundaries", []), "job_id": job["job_id"],
                   "request_id": job["request_id"]}
        user_hash = sha256_text(user_text)
        try:
            parsed = self._call_json("brief", payload, job)
            must_happen = self._normalize_constraints(
                parsed.get("must_happen"), user_text, job["request_id"], user_hash)
            must_not_happen = self._normalize_constraints(
                parsed.get("must_not_happen"), user_text, job["request_id"], user_hash)
            must_happen, moved = self._split_prohibition_tail(
                must_happen, user_text, job["request_id"], user_hash)
            brief = {
                "schema_version": "1.0",
                "request_id": job["request_id"],
                "book_id": book["book_id"],
                "user_text_hash": user_hash,
                "must_happen": must_happen,
                "must_not_happen": must_not_happen + moved,
                "pending_user_beats": self._normalize_constraints(
                    parsed.get("pending_user_beats"), user_text, job["request_id"], user_hash),
                "autonomous_scope": parsed.get("autonomous_scope") or [],
                "authorizations": self._normalize_authorizations(
                    parsed.get("authorizations"), user_text, job["request_id"], user_hash,
                    book["book_id"]),
                "minor_assumptions": parsed.get("minor_assumptions") or [],
                "must_ask": parsed.get("must_ask") or [],
                "expected_memory_version": int(job["base_memory_version"]),
            }
            if not brief["must_happen"] and not brief["must_not_happen"]:
                raise AppError("MODEL_SCHEMA_INVALID", stage="brief",
                               message="指引结构化结果为空，无法确认本章硬要求。")
            return brief
        except AppError as exc:
            if exc.code in ("MODEL_UNAVAILABLE", "MODEL_OOM", "EGRESS_DENIED", "CONSENT_REQUIRED"):
                raise
            if exc.code == "MODEL_SCHEMA_INVALID":
                # 保守退化：保留完整原话，不截断；否定句进入禁止项，不能丢禁令
                must, must_not = self._fallback_constraints(user_text, job["request_id"], user_hash)
                return {
                    "schema_version": "1.0", "request_id": job["request_id"], "book_id": book["book_id"],
                    "user_text_hash": user_hash,
                    "must_happen": must, "must_not_happen": must_not, "pending_user_beats": [],
                    "autonomous_scope": ["日常动作", "对白"],
                    "authorizations": [], "minor_assumptions": ["指引结构化失败，按原话保守执行"],
                    "must_ask": [], "expected_memory_version": int(job["base_memory_version"]),
                }
            raise
        return {"schema_version": "1.0", "request_id": job["request_id"], "book_id": book["book_id"],
                "user_text_hash": user_hash, "must_happen": [], "must_not_happen": [],
                "pending_user_beats": [], "autonomous_scope": [], "authorizations": [],
                "minor_assumptions": [], "must_ask": [], "expected_memory_version": int(job["base_memory_version"])}

    @staticmethod
    def _fallback_constraints(user_text: str, request_id: str,
                              user_hash: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """结构化失败时的保守拆分：完整原话、逐句保留，禁止句单独入 must_not_happen。"""
        negators = ("不要", "不能", "不准", "不许", "禁止", "避免", "别", "勿", "不得")
        must: list[dict[str, Any]] = []
        must_not: list[dict[str, Any]] = []
        for i, clause in enumerate(re.split(r"[。！？；;]+", user_text or "")):
            text = clause.strip()
            if not text:
                continue
            pos = user_text.find(text)
            evidence = evidence_span("user_message", request_id, user_hash,
                                     max(0, pos), max(0, pos) + len(text))
            item = {"constraint_id": f"c-{i + 1}", "description": text, "user_evidence": evidence}
            (must_not if any(k in text for k in negators) else must).append(item)
        if not must and not must_not and (user_text or "").strip():
            text = user_text.strip()
            must.append({"constraint_id": "c-1", "description": text,
                         "user_evidence": evidence_span("user_message", request_id, user_hash,
                                                        0, len(text))})
        return must, must_not

    @staticmethod
    def _normalize_constraints(items: Any, user_text: str, request_id: str,
                               user_hash: str) -> list[dict[str, Any]]:
        out = []
        for i, item in enumerate(items or []):
            if isinstance(item, str):
                item = {"description": item}
            if not isinstance(item, dict):
                continue
            desc = str(item.get("description") or "").strip()
            if not desc:
                continue
            ev_text = str((item.get("user_evidence") or {}).get("text") or desc[:80])
            pos = user_text.find(ev_text)
            start = pos if pos >= 0 else 0
            end = start + len(ev_text) if pos >= 0 else max(1, min(len(ev_text), len(user_text) or 1))
            out.append({"constraint_id": str(item.get("constraint_id") or f"c-{i + 1}"),
                        "description": desc,
                        "user_evidence": evidence_span("user_message", request_id, user_hash, start, end)})
        return out

    _PROHIBITION_TAIL_RE = re.compile(
        r"^(.{4,}?)(?:[，,])?(?:但|却|可是|不过|而|并且|同时)"
        r"((?:不|别|勿|没|未)(?!(?:断|少|久|停|同|仅|但|论|管|妨))"
        r"(?:要|能|准|许|得|会|再)?[^。！？；;]*)$")

    @classmethod
    def _split_prohibition_tail(cls, items: list[dict[str, Any]], user_text: str,
                                request_id: str, user_hash: str) \
            -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """把“做A但不做B”里的禁止尾句拆到 must_not_happen。

        否则禁令会被当成必须发生的动作，正文没有违规也判 unknown，卡死交付。
        """
        must: list[dict[str, Any]] = []
        moved: list[dict[str, Any]] = []
        for item in items:
            desc = str(item.get("description") or "")
            match = cls._PROHIBITION_TAIL_RE.match(desc.strip().rstrip("。"))
            if not match:
                must.append(item)
                continue
            must.append({**item, "description": match.group(1).strip("，, ")})
            negative = match.group(2).strip()
            pos = user_text.find(negative)
            start = pos if pos >= 0 else int((item.get("user_evidence") or {}).get("start") or 0)
            end = start + len(negative) if pos >= 0 else int(
                (item.get("user_evidence") or {}).get("end") or len(negative))
            moved.append({
                "constraint_id": f"{item['constraint_id']}-nf",
                "description": negative,
                "user_evidence": evidence_span("user_message", request_id, user_hash, start, end),
            })
        return must, moved

    def _normalize_authorizations(self, items: Any, user_text: str, request_id: str,
                                  user_hash: str, book_id: str | None = None) -> list[dict[str, Any]]:
        """授权必须回链到用户原话；原文不存在或原文是否定/条件时拒绝，不能伪造 0 起点证据。"""
        out: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        for i, item in enumerate(items or []):
            if not isinstance(item, dict):
                continue
            event_type = str(item.get("event_type") or "").strip()
            if not event_type:
                continue
            auth_id = str(item.get("authorization_id") or f"auth-{i + 1}")
            ev_text = str((item.get("user_evidence") or {}).get("text") or "").strip()
            pos = user_text.find(ev_text) if ev_text else -1
            if pos < 0:
                rejected.append({"authorization_id": auth_id, "event_type": event_type,
                                 "reason": "用户原话中找不到授权证据"})
                continue
            clause = self._clause_at(user_text, pos, len(ev_text))
            if self._clause_is_question(user_text, pos, len(ev_text)):
                rejected.append({"authorization_id": auth_id, "event_type": event_type,
                                 "reason": "授权证据落在问句内，询问不等于许可"})
                continue
            if any(k in clause for k in NEGATORS + CONDITIONALS):
                rejected.append({"authorization_id": auth_id, "event_type": event_type,
                                 "reason": "授权证据落在否定/条件/传述句内，不能作为许可"})
                continue
            targets = [str(t) for t in (item.get("target_ids") or []) if str(t).strip()] or ["book"]
            bounds = str(item.get("bounds") or "仅限本章")
            out.append({
                "authorization_id": auth_id,
                "request_id": request_id,
                "event_type": event_type,
                "target_ids": targets,
                "bounds": bounds,
                "user_evidence": evidence_span("user_message", request_id, user_hash,
                                               pos, pos + len(ev_text)),
                "active": bool(item.get("active", True)),
            })
        if rejected:
            self.db.audit("authorization_grants_rejected",
                          {"request_id": request_id, "count": len(rejected),
                           "rejected": rejected[:5]}, book_id)
        return out

    @staticmethod
    def _clause_at(text: str, pos: int, length: int) -> str:
        delimiters = "，,。；;！？!?\n"
        head = max((text.rfind(ch, 0, pos + 1) for ch in delimiters), default=-1) + 1
        tail = pos + max(1, length)
        ends = [text.find(ch, tail) for ch in delimiters]
        ends = [e for e in ends if e >= 0]
        return text[head:min(ends) if ends else len(text)]

    def _clause_is_question(self, text: str, pos: int, length: int) -> bool:
        clause = self._clause_at(text, pos, length)
        if any(k in clause for k in QUESTION_MARKERS):
            return True
        cursor = pos + max(1, length)
        while cursor < len(text) and text[cursor] not in "，,。；;！？!?\n":
            cursor += 1
        return cursor < len(text) and text[cursor] in "？?"

    def _effective_pov(self, book: Any, cp: dict[str, Any]) -> str:
        """本章实际视角：用户本章明确 > 已确认书籍 > 风格默认 > 第三限知；模型计划不覆盖。"""
        resolved = resolve_pov(cp.get("pov_request"), book["pov_policy"],
                               self.ctx.config_chapter.get("pov_default", "unknown"))
        cp["effective_pov"] = resolved.to_dict()
        return resolved.pov

    def _make_plan(self, book: Any, cp: dict[str, Any], job: Any) -> dict[str, Any]:
        pov = self._effective_pov(book, cp)
        payload = {"brief": cp["brief"], "memory": self._memory_digest(cp["bundle"]),
                   "core_rules": [], "settings": self.memory.get_book(book["book_id"]),
                   "job_id": job["job_id"], "request_id": job["request_id"]}
        parsed = self._call_json("plan", payload, job)
        scenes = parsed.get("scenes") or []
        if not isinstance(scenes, list) or not scenes:
            raise AppError("MODEL_SCHEMA_INVALID", stage="plan", message="场景规划为空")
        scenes = scenes[:4]
        for i, scene in enumerate(scenes):
            scene.setdefault("scene_id", f"sc-{i + 1:02d}")
            scene["functions"] = [f for f in scene.get("functions", []) if f in
                                  ("dialogue", "action", "inner", "environment", "transition", "exposition", "reaction")] or ["transition"]
            # 视角来自确定的优先级，不采用模型计划自报的人称。
            scene["pov"] = pov if pov in ("first", "third_limited", "third_omniscient", "mixed") else "third_limited"
            scene["tone"] = [str(t) for t in (scene.get("tone") or ["克制"])]
        queries = parsed.get("style_queries")
        if not isinstance(queries, list) or not queries:
            queries = [{
                "scene_id": s["scene_id"], "functions": s["functions"], "pov": s["pov"],
                "tone": s["tone"], "register": "日常口语",
                "genre_hint": (json_loads(book["genre_json"], []) or ["unknown"])[0],
                "expression_need": "用可见动作承接短对白，不越界解释他人内心",
            } for s in scenes]
        return {"scenes": scenes, "must_preserve_unknowns": parsed.get("must_preserve_unknowns", []),
                "chapter_ending": parsed.get("chapter_ending", ""), "style_queries": queries[:5]}

    def _retrieve_style(self, book: Any, cp: dict[str, Any], job: Any) -> dict[str, Any]:
        pov = self._effective_pov(book, cp)
        targets = []
        for q in cp["plan"].get("style_queries", []):
            targets.append({
                "scene_id": q.get("scene_id", new_id("sc")),
                "functions": q.get("functions") or ["transition"],
                "pov": pov,
                "tone": q.get("tone") or ["克制"],
                "register": q.get("register") or "日常口语",
                "genre_hint": q.get("genre_hint") or "unknown",
                "expression_need": q.get("expression_need") or "用可见动作承接短对白",
            })
        cfg = self.ctx.config_generation
        query = {
            "contract_version": "1.0",
            "request_id": f"{job['request_id']}-style",
            "book_id": book["book_id"],
            "style_snapshot_id": job["style_snapshot_id"],
            "tokenizer_id": cfg.get("tokenizer_id") or "provider-selected-tokenizer",
            "max_reference_tokens": 1600,
            "scene_targets": targets,
            "chapter_no": int(job["chapter_no"]),
        }
        return self.style.retrieve_style(query)

    def _scene_style_maps(self, book: Any, cp: dict[str, Any], job: Any) -> list[dict[str, Any]]:
        """本章 SceneStyleMap 一次生成并冻结在 checkpoint；修订不因全局偏好漂移。"""
        cached = cp.get("scene_style_map")
        if isinstance(cached, list):
            return cached
        scenes = (cp.get("plan") or {}).get("scenes") or []
        snapshot_id = str(job["style_snapshot_id"] or "")
        if not scenes or not snapshot_id:
            cp["scene_style_map"] = []
            return []
        profile = self.style.profile_for_snapshot(book["book_id"], snapshot_id)
        refs = (cp.get("style_pack") or {}).get("references") or []
        # 已解析的本章视角（用户本章 > 书籍 > 默认）作为书籍策略传入，样文/计划不得越权
        policy_book = {"pov_policy": self._effective_pov(book, cp)}
        maps = [resolve_scene_style(scene, policy_book, profile, refs)
                for scene in scenes]
        cp["scene_style_map"] = maps
        return maps

    @staticmethod
    def _ledger_current(data: Any) -> bool:
        return (isinstance(data, dict) and data.get("version") == LEDGER_VERSION
                and bool(data.get("scenes")))

    def _ledger_for_prompt(self, cp: dict[str, Any]) -> dict[str, Any]:
        """只给模型可执行的场次承接信息：顺序、当前位置、未完成 beat 与边界。"""
        data = cp.get("scene_ledger")
        if not self._ledger_current(data):
            return {"version": LEDGER_VERSION, "current_scene_id": "", "scenes": []}
        try:
            ledger = restore_ledger(data)
        except AppError:
            return {"version": LEDGER_VERSION, "current_scene_id": "", "scenes": []}
        return {
            "version": LEDGER_VERSION,
            "current_scene_id": data.get("current_scene_id") or "",
            "scenes": [{"scene_id": s.scene_id, "index": s.index, "status": s.status,
                        "target_chars": s.target_chars, "goal": s.goal, "obstacle": s.obstacle,
                        "required_beats": s.required_beats, "carries": s.carries,
                        "boundaries": s.boundaries, "pov": s.pov} for s in ledger],
        }

    @staticmethod
    def _rules_for_prompt(rules: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """底色规则同样只带可执行字段，证据跨度留在本地库，避免挤爆模型窗口。"""
        return [{k: rule.get(k) for k in
                 ("rule_id", "dimension", "instruction", "applies_when",
                  "evidence_status", "origin")}
                for rule in rules or [] if isinstance(rule, dict)]

    @staticmethod
    def _style_map_for_prompt(maps: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """请求只带可执行字段，不回传整段证据跨度，避免挤占模型窗口。"""
        return style_map_for_prompt(maps)

    def _draft_payload(self, book: Any, cp: dict[str, Any], job: Any) -> dict[str, Any]:
        chapter_cfg = self.ctx.config_chapter
        maps = self._scene_style_maps(book, cp, job)
        # 只有被判定为 excerpt 的参考才进请求；视角不兼容的已降级为技巧规则
        excerpt_ids = {str(m.get("chunk_id")) for item in maps
                       for m in item.get("reference_modes") or [] if m.get("mode") == "excerpt"}
        references = [r for r in cp["style_pack"].get("references", []) if r.get("excerpt")]
        if maps:
            references = [r for r in references if str(r.get("chunk_id")) in excerpt_ids]
        return {
            "user_text": cp.get("user_text", ""),
            "brief": cp["brief"],
            "memory": self._memory_digest(cp["bundle"]),
            "plan": cp["plan"],
            "scene_ledger": self._ledger_for_prompt(cp),
            "style_rules": self._rules_for_prompt(cp["style_pack"].get("core_rules", [])),
            "scene_style_map": self._style_map_for_prompt(maps),
            "style_references": references,
            "target_chars": chapter_cfg.get("target_chars", 2500),
            "soft_min_chars": chapter_cfg.get("soft_min_chars", 2000),
            "soft_max_chars": chapter_cfg.get("soft_max_chars", 3000),
            "character_name": (cp["bundle"].get("characters") or [{}])[0].get("name", "他"),
            "chapter_no": job["chapter_no"],
            "request_id": job["request_id"],
            "job_id": job["job_id"],
            "settings": self.memory.get_book(book["book_id"]),
        }

    # ---------- 逐场生成 ----------
    @staticmethod
    def _scene_dict(scene: Any) -> dict[str, Any]:
        if hasattr(scene, "to_dict"):
            data = dict(scene.to_dict())
        elif isinstance(scene, dict):
            data = dict(scene)
        else:
            raise AppError("VALIDATION_ERROR", stage="draft", message="场景不是对象")
        data.setdefault("goal", data.get("target") or "")
        data.setdefault("obstacle", "")
        data.setdefault("required_beats", [])
        data.setdefault("boundaries", [])
        data.setdefault("carries", [])
        data.setdefault("knowledge_changes", [])
        data.setdefault("pov", "unknown")
        data.setdefault("index", 0)
        data.setdefault("target_chars", 800)
        return data

    def _make_draft(self, book: Any, cp: dict[str, Any], job: Any) -> dict[str, Any]:
        """按 SceneLedger 逐场生成；每场只看自己的目标、承接状态和适配风格。"""
        ledger = self._chapter_ledger(cp)
        maps = self._scene_style_maps(book, cp, job)
        maps_by_scene = {str(m.get("scene_id")): m for m in maps}
        drafts = {str(d.get("scene_id")): d for d in cp.get("scene_drafts") or []
                  if isinstance(d, dict) and d.get("scene_id")}
        progress = restore_ledger(serialize_ledger(ledger))
        prev_state: dict[str, Any] | None = None
        self._active_draft_context = (book, cp, job)
        try:
            for scene in ledger:
                scene_dict = self._scene_dict(scene)
                existing = drafts.get(scene.scene_id)
                if existing is not None:
                    self._apply_progress(progress, existing, cp, job)
                    prev_state = existing.get("observed_end_state") or {}
                    continue
                start_state = prev_state if prev_state is not None else self._initial_scene_state(cp)
                draft = self.generate_scene(scene_dict, start_state,
                                            maps_by_scene.get(scene.scene_id, {}),
                                            book=book, cp=cp, job=job)
                expected = sha256_text(json_dumps(start_state))
                if draft.get("base_state_hash") != expected:
                    raise AppError("MODEL_SCHEMA_INVALID", stage="draft",
                                   message="场景起始状态与上一场结束状态不一致。",
                                   detail={"scene_id": scene.scene_id})
                drafts[scene.scene_id] = draft
                self._apply_progress(progress, draft, cp, job)
                cp["scene_drafts"] = [drafts[s.scene_id] for s in ledger
                                      if s.scene_id in drafts]
                self._persist_checkpoint(cp, job)
                prev_state = draft.get("observed_end_state") or {}
        finally:
            self._active_draft_context = None
        ordered = [drafts[s.scene_id] for s in ledger if s.scene_id in drafts]
        if len(ordered) != len(ledger):
            raise AppError("MODEL_SCHEMA_INVALID", stage="draft",
                           message="场景正文不完整，拒绝合并整章。")
        draft = assemble_chapter(ordered)
        cp["scene_merge"] = {"scene_ids": [s.scene_id for s in ledger],
                             "counts": draft["counts"], "body_hash": draft["body_hash"]}
        return draft

    def generate_scene(self, scene: Any, start_state: dict[str, Any],
                       style_map: dict[str, Any], *, book: Any = None,
                       cp: dict[str, Any] | None = None, job: Any = None) -> dict[str, Any]:
        """固定接口：只为当前场景生成正文，返回 SceneDraft。"""
        book, cp, job = self._draft_context(book, cp, job)
        scene_dict = self._scene_dict(scene)
        scene_dict["target_chars"] = self._effective_scene_target(cp, scene_dict)
        prompt_map, excerpt_ids = self._prompt_scene_style(style_map)
        beats = [str(b) for b in scene_dict.get("required_beats") or []]
        payload = self._scene_payload(book, cp, job, scene_dict, start_state,
                                      prompt_map, excerpt_ids)
        self._budget_draft(payload, job)
        result = self._call("draft", payload, job, response_mode="text", temperature="draft")
        title, body = _split_heading(result.text)
        if not title and int(scene_dict.get("index") or 0)<=1 and not payload.get("continuation"):
            # The previous contract allowed an unnumbered, standalone title.
            # Accept it only on the first scene, with no sentence/dialogue punctuation.
            lines=result.text.strip().splitlines()
            first=lines[0].strip() if lines else ""
            if 0<len(first)<=30 and len(lines)>1 and not lines[1].strip() and not re.search(r"[。！？!?：:“”\"，,]",first):
                title=f"第{job['chapter_no']}章 {first}"
                body="\n".join(lines[1:]).strip()
        if not body:
            raise AppError("MODEL_SCHEMA_INVALID", stage="draft", message="场景正文为空")
        target = int(scene_dict.get("target_chars") or 800)
        # Scene proportions are planning hints, not a reason to pad a complete scene.
        # Chapter-level counts and semantic checks remain the final delivery gate.
        scene_min = max(1, int(target * 0.60))
        if result.finish_reason == "length":
            # 只有截断才允许同场一次续补；带已完成 beats 与状态，不生成下一场。
            completed = [r["beat"] for r in _beat_results(body, beats) if r["status"] == "met"]
            cont = dict(payload)
            cont.update({
                "continuation": True,
                "same_scene_continuation": True,
                "tail": body[-300:],
                "written_chars": count_unicode_nonspace(body),
                "remaining_chars": max(0, scene_min - count_unicode_nonspace(body)),
                "completed_beats": completed,
                "observed_state": {"scene_id": scene_dict.get("scene_id"),
                                   "events": _scene_events(body, scene_dict, start_state)},
            })
            more = self._call("draft", cont, job, response_mode="text", temperature="draft")
            more_title, more_body = _split_heading(more.text)
            title = title or more_title
            body = self._merge_scene_continuation(body, more_body)
            if more.finish_reason == "length":
                raise AppError("QA_BUDGET_EXHAUSTED", stage="draft",
                               message="同一场景续补后仍被截断，未交付、未写入正史。")
        if count_unicode_nonspace(body) < scene_min:
            # 普通停止但偏短：进入有界修订，不再请求整章续写。
            body = self._revise_scene(scene_dict, body, prompt_map, beats, start_state, job)
        beat_results = _beat_results(body, beats)
        events = _scene_events(body, scene_dict, start_state)
        observed = {
            "scene_id": str(scene_dict.get("scene_id") or ""),
            "index": int(scene_dict.get("index") or 0),
            "location": str((start_state or {}).get("location") or ""),
            "characters": [{"character_id": str(c.get("character_id") or c.get("name") or ""),
                            "name": str(c.get("name") or "")}
                           for c in (start_state or {}).get("characters") or []
                           if isinstance(c, dict)],
            "events": events,
            "completed_beats": [r["beat"] for r in beat_results if r["status"] == "met"],
            "knowledge_changes": [str(k) for k in scene_dict.get("knowledge_changes") or []],
            "open_threads": [],
        }
        return {
            "scene_id": str(scene_dict.get("scene_id") or ""),
            "body": body,
            "base_state_hash": sha256_text(json_dumps(start_state or {})),
            "observed_end_state": observed,
            "beat_results": beat_results,
            "style_map_hash": str((prompt_map or {}).get("rules_hash") or ""),
            "body_hash": sha256_text(body),
            "title_hint": title,
        }

    def _revise_scene(self, scene: dict[str, Any], body: str,
                      prompt_map: dict[str, Any], beats: list[str],
                      start_state: dict[str, Any], job: Any,
                      findings: list[dict[str, Any]] | None = None,chapter_context: str = "") -> str:
        """有界修订：只补本场未完成的变化，不请求整章继续。

        findings 由整章复检定位到本场时注入；未注入才用本场 beat/长度兜底。
        """
        constraint_texts = {f"beat-{index}": beat for index, beat in enumerate(beats)}
        issues: list[dict[str, Any]] = []
        if findings:
            issues = [dict(f) for f in findings if isinstance(f, dict)]
        else:
            for index, beat in enumerate(beats):
                key = f"beat-{index}"
                issues.append({
                    "finding_id": f"scene-{scene.get('scene_id')}-{index}",
                    "category": "direction", "severity": "major", "status": "open",
                    "evidence": [], "constraint_or_memory_ids": [key],
                    "explanation": f"本场未完成：{beat}",
                    "suggested_minimal_fix": f"补写“{beat}”的实际动作，保持已有内容",
                })
            if not issues:
                issues.append({
                    "finding_id": f"length-{scene.get('scene_id')}",
                    "category": "length", "severity": "major", "status": "open",
                    "evidence": [], "constraint_or_memory_ids": [],
                    "explanation": "本场偏短，缺少有变化的动作推进",
                    "suggested_minimal_fix": "在不重复已完成事件的前提下补充一个动作节点",
                })
        payload = {
            "body": body,
            "context_body": chapter_context,"scene_id":scene.get('scene_id'),"scene_only":True,
            "issues": issues,
            "constraint_texts": constraint_texts,
            "must_keep": [r for r in _beat_results(body, beats) if r["status"] == "met"],
            "style_rules": [], "scene_style_map": [prompt_map] if prompt_map else [],
            "original_chars": count_unicode_nonspace(body),
            "target_chars": int(scene.get("target_chars") or 800),
            "soft_min_chars": max(1, int(int(scene.get("target_chars") or 800) * 0.85)),
            "soft_max_chars": int(int(scene.get("target_chars") or 800) * 1.2),
            "character_name": self._character_name({"bundle": {"characters": [
                c for c in (start_state or {}).get("characters") or [] if isinstance(c, dict)]}}),
            "job_id": job["job_id"], "request_id": job["request_id"],
        }
        parsed = self._call_json("revise", payload, job)
        new_body = str(parsed.get("body") or "").strip()
        if not new_body:
            raise AppError("MODEL_SCHEMA_INVALID", stage="revise", message="场景修订结果为空")
        _, rest = _split_heading(new_body)
        return rest or new_body

    def _revise_scenes(self, book: Any, cp: dict[str, Any], job: Any,
                       report: dict[str, Any], rounds: int) -> dict[str, Any]:
        """整章复检后只改受影响场；复检与回退由 revise_affected_scenes 统一判定。"""
        scenes = [dict(s) for s in cp.get("scene_drafts") or []
                  if isinstance(s, dict) and s.get("scene_id")]
        if not scenes:
            raise AppError("VALIDATION_ERROR", stage="revise", message="本章没有可定位的场景正文")
        ledger = self._chapter_ledger(cp)
        meta = {str(self._scene_dict(s).get("scene_id")): self._scene_dict(s) for s in ledger}
        beats_by_scene = {sid: [str(b) for b in (scene.get("required_beats") or [])]
                          for sid, scene in meta.items()}
        maps = {str(m.get("scene_id")): m for m in self._scene_style_maps(book, cp, job)}
        start_states: dict[str, dict[str, Any]] = {}
        state = self._initial_scene_state(cp)
        for draft in scenes:
            start_states[str(draft.get("scene_id"))] = state
            state = draft.get("observed_end_state") or {}

        def revise_scene(draft: dict[str, Any], findings: list[dict[str, Any]]) -> str:
            scene_id = str(draft.get("scene_id"))
            scene = dict(meta.get(scene_id) or {"scene_id": scene_id})
            scene["target_chars"] = self._effective_scene_target(cp, scene)
            prompt_map, _ = self._prompt_scene_style(maps.get(scene_id) or {})
            beats = [str(b) for b in scene.get("required_beats") or []]
            return self._revise_scene(scene, _scene_text(draft), prompt_map, beats,
                                      start_states.get(scene_id) or {},
                                      job, findings=findings,chapter_context=str((cp.get('draft') or {}).get('body') or ''))

        def recheck(updated: list[dict[str, Any]]) -> dict[str, Any]:
            merged = assemble_chapter(updated)
            return self._run_checks(book, cp, merged["body"], merged["title"], job)

        issues = self._attach_scene_hints(issues_for_revision(report), beats_by_scene)
        best = {**dict(cp.get("draft") or {}), "scene_drafts": scenes,
                "rounds_used": rounds, "report": report}
        return revise_affected_scenes(issues, best, revise_scene=revise_scene, recheck=recheck)

    @staticmethod
    def _attach_scene_hints(issues: list[dict[str, Any]],
                            beats_by_scene: dict[str, list[str]]) -> list[dict[str, Any]]:
        """无引文证据的约束问题按 ledger 的 required_beats 归到负责场，避免整章盲改。"""
        out: list[dict[str, Any]] = []
        for finding in issues:
            item = dict(finding)
            evidence = [dict(ev) for ev in (item.get("evidence") or []) if isinstance(ev, dict)]
            if not any(ev.get("scene_id") for ev in evidence):
                haystack = " ".join(str(item.get(key) or "")
                                    for key in ("explanation", "suggested_minimal_fix"))
                for scene_id, beats in beats_by_scene.items():
                    if any(beat and beat in haystack for beat in beats):
                        evidence.append({"scene_id": scene_id})
                        break
            item["evidence"] = evidence
            out.append(item)
        return out

    def _effective_scene_target(self, cp: dict[str, Any], scene: dict[str, Any]) -> int:
        """按本章目标字数缩放场次目标；生产配置 2500 时与 ledger 默认分配一致。"""
        raw = int(scene.get("target_chars") or 800)
        chapter_target = int(self.ctx.config_chapter.get("target_chars", 2500))
        total = 0
        try:
            total = sum(max(1, int(s.target_chars)) for s in self._chapter_ledger(cp))
        except AppError:
            total = 0
        if not total:
            total = raw
        return max(120, int(round(chapter_target * raw / total)))

    def _scene_payload(self, book: Any, cp: dict[str, Any], job: Any,
                       scene: dict[str, Any], start_state: dict[str, Any],
                       prompt_map: dict[str, Any], excerpt_ids: set[str]) -> dict[str, Any]:
        chapter_cfg = self.ctx.config_chapter
        references = [r for r in (cp.get("style_pack") or {}).get("references", [])
                      if r.get("excerpt") and (not excerpt_ids or str(r.get("chunk_id")) in excerpt_ids)]
        target = int(scene.get("target_chars") or 800)
        return {
            "user_text": cp.get("user_text", ""),
            "brief": cp.get("brief") or {},
            "memory": self._memory_digest(cp.get("bundle") or {}),
            "plan": {"scenes": [scene]},
            "scene_ledger": {
                "version": LEDGER_VERSION,
                "current_scene_id": str(scene.get("scene_id") or ""),
                "scenes": [{
                    "scene_id": scene.get("scene_id"), "index": scene.get("index"),
                    "status": "active", "target_chars": target,
                    "goal": scene.get("goal"), "obstacle": scene.get("obstacle"),
                    "required_beats": scene.get("required_beats") or [],
                    "carries": scene.get("carries") or [],
                    "boundaries": scene.get("boundaries") or [],
                    "pov": scene.get("pov"),
                    "planned_knowledge_changes": scene.get("knowledge_changes") or [],
                    "start_state": start_state,
                }],
            },
            "style_rules": self._rules_for_prompt((cp.get("style_pack") or {}).get("core_rules", [])),
            "scene_style_map": [prompt_map] if prompt_map else [],
            "style_references": references,
            "target_chars": target,
            "soft_min_chars": max(1, int(target * 0.85)),
            "soft_max_chars": int(target * 1.2),
            "character_name": self._character_name(cp),
            "chapter_no": job["chapter_no"],
            "request_id": f"{job['request_id']}#{scene.get('scene_id')}",
            "job_id": job["job_id"],
            "settings": self.memory.get_book(book["book_id"]) if book else {},
            "scene_only": True,
            "scene_target": str(scene.get("goal") or scene.get("target") or ""),
            "scene_index": int(scene.get("index") or 0),
            "start_state": start_state,
            "previous_body": "\n\n".join(str(s.get('body') or '') for s in cp.get('scene_drafts',[])),
            "completed_beats": [],
        }

    @staticmethod
    def _character_name(cp: dict[str, Any]) -> str:
        chars = (cp.get("bundle") or {}).get("characters") or [{}]
        first = chars[0] if isinstance(chars[0], dict) else {}
        return str(first.get("name") or "他")

    @staticmethod
    def _prompt_scene_style(style_map: dict[str, Any] | None
                            ) -> tuple[dict[str, Any], set[str]]:
        if not style_map:
            return {}, set()
        if "reference_modes" in style_map:
            prompt_map = style_map_for_prompt([style_map])[0]
            excerpt_ids = {str(m.get("chunk_id")) for m in style_map.get("reference_modes") or []
                           if m.get("mode") == "excerpt"}
            return prompt_map, excerpt_ids
        return dict(style_map), set()

    def _chapter_ledger(self, cp: dict[str, Any]) -> list[Any]:
        data = cp.get("scene_ledger")
        if self._ledger_current(data):
            try:
                return restore_ledger(data)
            except AppError:
                pass
        ledger = plan_to_ledger(cp.get("plan") or {}, cp.get("bundle") or {},
                                cp.get("brief") or {})
        cp["scene_ledger"] = serialize_ledger(ledger)
        return ledger

    @staticmethod
    def _initial_scene_state(cp: dict[str, Any]) -> dict[str, Any]:
        characters = [{"character_id": str(c.get("character_id") or c.get("name") or ""),
                       "name": str(c.get("name") or ""), "state": c.get("state") or {}}
                      for c in (cp.get("bundle") or {}).get("characters") or []
                      if isinstance(c, dict)]
        return {"characters": characters, "location": "", "open_threads": []}

    def _apply_progress(self, ledger: list[Any], draft: dict[str, Any],
                        cp: dict[str, Any], job: Any) -> None:
        result = apply_scene_result(ledger, {
            "scene_id": draft.get("scene_id"), "done": True,
            "events": (draft.get("observed_end_state") or {}).get("events") or []})
        if result.get("reset_detected"):
            raise AppError(
                "MODEL_SCHEMA_INVALID", stage="scene_result",
                message="同一人物没有离开记录又被写成初次到访，场景状态被重置。",
                detail={"resets": result.get("resets") or [],
                        "recovery": "补先离开再返回的状态链，或改写为继续/返回"})
        cp["scene_progress"] = result.get("ledger")
        cp["scene_revision_rounds"] = int(cp.get("scene_revision_rounds") or 0)

    def _persist_checkpoint(self, cp: dict[str, Any], job: Any) -> None:
        """逐场落盘进度与预算，崩溃恢复不重写已完成场景。"""
        self.db.execute(
            "UPDATE jobs SET checkpoint_json=?, updated_at=? WHERE job_id=?",
            (json_dumps(cp), now_iso(), job["job_id"]))

    def _draft_context(self, book: Any, cp: dict[str, Any] | None,
                       job: Any) -> tuple[Any, dict[str, Any], Any]:
        if cp is not None and job is not None:
            return book, cp, job
        active = getattr(self, "_active_draft_context", None)
        if not active:
            raise AppError("VALIDATION_ERROR", stage="draft",
                           message="逐场生成缺少书籍/断点/任务上下文")
        return active

    def _extend_to_soft_min(self, book: Any, cp: dict[str, Any], job: Any, body: str) -> str:
        """短稿已在逐场生成阶段进入有界修订；这里不再整章续写，也不机械补字。"""
        return self._dedupe_paragraphs(body)

    @staticmethod
    def _dedupe_paragraphs(body: str) -> str:
        """本地小模型长文续写会整段复读；完全相同的段落只保留第一次，不做改写。"""
        kept: list[str] = []
        seen: set[str] = set()
        for para in (body or "").split("\n\n"):
            norm = para.replace(" ", "").replace("\u3000", "")
            if len(norm) >= 30 and norm in seen:
                continue
            seen.add(norm)
            kept.append(para)
        return "\n\n".join(kept)

    @staticmethod
    def _merge_continuation(first: str, second: str) -> str:
        """续写结果去重整合：去掉重复标题行与和末尾重叠的开头。"""
        lines = [line for line in (second or "").strip().splitlines()]
        if lines and lines[0].lstrip("# ").startswith("第"):
            lines = lines[1:]
        addition = "\n".join(lines).strip()
        overlap = 0
        for size in range(min(120, len(first), len(addition)), 8, -1):
            if first[-size:] == addition[:size]:
                overlap = size
                break
        return first + addition[overlap:]

    @classmethod
    def _merge_scene_continuation(cls, existing: str, addition: str) -> str:
        """同一场景的截断续补：已写内容不再重复，尤其不重演已完成的到访/离开。"""
        _, rest = _split_heading(addition)
        add = rest or str(addition or "").strip()
        existing_norm = "".join(existing.split())
        add_norm = "".join(add.split())
        if existing_norm and add_norm.startswith(existing_norm):
            # 续补把整段已写正文又返回了一遍：只保留其后真正新增的部分
            matched = 0
            cut = len(add)
            for pos, char in enumerate(add):
                if not char.isspace():
                    matched += 1
                if matched >= len(existing_norm):
                    cut = pos + 1
                    break
            add = add[cut:].strip()
        known = {"".join(para.split()) for para in existing.split("\n\n") if para.strip()}
        kept = [para for para in add.split("\n\n")
                if para.strip() and "".join(para.split()) not in known]
        add = "\n\n".join(kept).strip()
        if not add:
            return existing
        return cls._merge_continuation(existing, add)

    @classmethod
    def _split_title_body(cls, text: str, chapter_no: int) -> dict[str, Any]:
        lines = [line.strip() for line in (text or "").strip().splitlines()]
        lines = [line for line in lines if line]
        if not lines:
            raise AppError("MODEL_SCHEMA_INVALID", stage="draft", message="模型未返回正文")
        title = lines[0].lstrip("# ").strip()
        if not title.startswith("第") and len(title) > 40:
            title = f"第{chapter_no}章 {title[:16]}"
            body = "\n\n".join(lines)
        else:
            body = "\n\n".join(lines[1:]).strip()
        if not body:
            raise AppError("MODEL_SCHEMA_INVALID", stage="draft", message="正文为空")
        return {"title": title, "body": cls._dedupe_paragraphs(body)}

    def _budget_draft(self, payload: dict[str, Any], job: Any) -> None:
        from ..providers.runtime import config_for_stage
        cfg = config_for_stage(self.db, "draft")
        tested = int(cfg.get("tested_context_tokens") or 8192)
        reserved = int(cfg.get("max_output_tokens") or 2048)
        margin = max(512, int(tested * 0.08))
        messages = build_messages("draft", payload)
        tokens = count_message_tokens(messages)
        reasons = []
        if tokens + reserved + margin > tested:
            payload["style_references"] = []
            reasons.append("文风样文参考超出预算，已改用已确认规则")
            messages = build_messages("draft", payload)
            tokens = count_message_tokens(messages)
        if tokens + reserved + margin > tested:
            bundle = payload.get("memory") or {}
            if isinstance(bundle, dict):
                bundle["recent_summaries"] = (bundle.get("recent_summaries") or [])[-1:]
                bundle["previous_chapter_tail"] = (bundle.get("previous_chapter_tail") or "")[-200:]
            reasons.append("历史摘要被压缩到最小必要")
            messages = build_messages("draft", payload)
            tokens = count_message_tokens(messages)
        if tokens + reserved + margin > tested:
            cp_note = "当前模型窗口无法容纳本章核心约束与剧情指引。"
            raise AppError("MODEL_CAPABILITY_INSUFFICIENT", stage="budget", message=cp_note)
        if reasons:
            job_row = self.db.q1("SELECT checkpoint_json FROM jobs WHERE job_id=?", (job["job_id"],))
            cp = json_loads(job_row["checkpoint_json"], {})
            cp["budget_degradation"] = reasons
            self.db.execute("UPDATE jobs SET checkpoint_json=? WHERE job_id=?", (json_dumps(cp), job["job_id"]))

    def _run_checks(self, book: Any, cp: dict[str, Any], body: str, title: str, job: Any,
                    reuse_only: bool = False) -> dict[str, Any]:
        reuse = self.style.check_style_reuse(book["book_id"], body)
        program = program_checks(
            body=body, title=title, brief=cp["brief"], user_text=cp.get("user_text", ""),
            authorized_types=cp.get("authorization_types", cp.get("auth", {}).get("authorized", [])),
            authorization=cp.get("auth") or {},
            chapter_policy=self.ctx.config_chapter, reuse=reuse,
        )
        from .context_trace import title_findings
        heading_errors=title_findings(title,int(job["chapter_no"]))
        if heading_errors:
            program["findings"].extend(heading_errors)
            program["dimensions"]["format"]="fail"
        if reuse_only:
            return program
        memory = self._memory_digest(cp["bundle"])
        call = lambda stage, payload: self._call_json(stage, payload, job, temperature="check")
        from ..providers.registry import dependency_fingerprint
        deps_hash = sha256_text(json_dumps({
            "book_id": book["book_id"],
            "brief": cp["brief"],
            "memory_version": int(job["base_memory_version"]),
            "style_snapshot_id": job["style_snapshot_id"],
            "authorized": cp.get("authorization_types", cp.get("auth", {}).get("authorized", [])),
            "prompts": [PROMPT_VERSIONS.get(k) for k in
                        ("plot_verify", "impact_verify", "quality_review")],
            "verification_fingerprint":dependency_fingerprint(self.db),
        }))
        cached = self._check_model_cache(book["book_id"], sha256_text(body), deps_hash)
        if cached is not None:
            combined = cached
        else:
            constraints: list[dict[str, Any]] = []
            plot_candidates: list[dict[str, Any]] = []
            for kind in ("must_happen", "must_not_happen"):
                for item in program["constraints"][kind]:
                    constraints.append({**item, "kind": kind})
                    plot_candidates.append({
                        "constraint_id": item["constraint_id"], "kind": kind,
                        "program_status": item["status"], "program_reason": item.get("reason"),
                        "program_evidence": item.get("evidence") or [],
                    })
            plot = verify_plot(call, body, constraints, memory, plot_candidates)
            impact_candidates = [{
                "event_id": f["finding_id"],
                "description": f["explanation"],
                "program_status": "denied" if f["severity"] == "hard" else "unknown",
                "evidence": f.get("evidence") or [],
            } for f in program["findings"] if f["category"] == "authorization"
                and not f.get('constraint_or_memory_ids')]  # forbidden constraints belong to plot_verify
            impact = verify_impact(call, body, cp.get("auth") or {}, memory, impact_candidates)
            quality = review_quality(call, body, {
                "brief": cp["brief"], "memory": self._quality_memory(memory),
                "style_rules": [{k: r.get(k) for k in
                                 ("rule_id", "dimension", "instruction", "evidence_status")}
                                for r in cp["style_pack"].get("core_rules", [])],
                "scene_style_map": self._style_map_for_prompt(
                    self._scene_style_maps(book, cp, job)),
                "program_findings": [f for f in program["findings"]
                                     if f["category"] not in ("direction", "authorization")],
            })
            combined = {
                "dimensions": {**program["dimensions"], **quality["dimensions"],
                               "authorization": impact["dimensions"]["authorization"]},
                "findings": list(quality["findings"]),
                "impact_events": impact['events'],
                "constraints": [{"constraint_id": cid, "status": item["status"],
                                 "kind":item.get('kind'),"review_basis":item.get('review_basis'),
                                 "evidence": item.get("evidence") or [],
                                 "explanation": item.get("reason") or ""}
                                for cid, item in plot["constraints"].items()],
            }
            for item in impact["events"].values():
                if item.get("status") in ("denied", "unknown"):
                    combined["findings"].append({
                        "finding_id": new_id("if"), "checker": "model",
                        "category": "authorization",
                        "severity": "hard" if item["status"] == "denied" else "major",
                        "status": "open", "evidence": item.get("evidence") or [],
                        "constraint_or_memory_ids": [str(item.get("event_id") or "")],
                        "explanation": (str(item.get("reason") or "") +
                                        f"（事件授权结论：{item['status']}）"),
                        "suggested_minimal_fix": "删除未授权的高影响事件，或获得用户明确授权后重写",
                        "resolution_evidence": [],
                    })
            self.db.audit("check_model_cache", {
                "book_id": book["book_id"], "body_hash": sha256_text(body),
                "deps_hash": deps_hash, "model_report": combined,
                "ledgers": {"plot": plot["ledger"], "impact": impact["ledger"]},
            }, book["book_id"])
        combined = normalize_model_report(combined, body)
        verdict = validate_model_report(combined, body)
        if not verdict["valid"]:
            raise AppError("MODEL_SCHEMA_INVALID", stage="check",
                           message="分阶段核查结果未能组装成合法报告，阶段已暂停。",
                           detail={"errors": verdict["errors"][:8]})
        report = merge_model_report(program, combined, body)
        return report

    def _check_model_cache(self, book_id: str, body_hash: str, deps_hash: str) -> dict[str, Any] | None:
        for row in self.db.q("SELECT payload_json FROM audit_events WHERE event_type='check_model_cache'"
                             " AND book_id=? ORDER BY rowid DESC LIMIT 30", (book_id,)):
            payload = json_loads(row["payload_json"], {})
            if payload.get("body_hash") == body_hash and payload.get("deps_hash") == deps_hash:
                report = payload.get("model_report")
                if isinstance(report, dict):
                    dimensions=report.get("dimensions") or {}
                    return report if all(dimensions.get(k) in ("pass","warn") for k in ("direction","continuity","authorization")) else None
        return None

    def _revise(self, book: Any, cp: dict[str, Any], body: str, title: str,
                report: dict[str, Any], job: Any) -> dict[str, Any]:
        issues = issues_for_revision(report)
        chapter_cfg = self.ctx.config_chapter
        payload = {
            "body": body, "issues": issues,
            "constraint_texts": {c["constraint_id"]: c["description"]
                                 for c in cp["brief"].get("must_happen", [])},
            "must_keep": [c["description"] for c in cp["brief"].get("must_happen", [])],
            "style_rules": self._rules_for_prompt(cp["style_pack"].get("core_rules", [])),
            "scene_style_map": self._style_map_for_prompt(
                self._scene_style_maps(book, cp, job)),
            "original_chars": len([c for c in body if not c.isspace()]),
            "target_chars": chapter_cfg.get("target_chars", 2500),
            "soft_min_chars": chapter_cfg.get("soft_min_chars", 2000),
            "soft_max_chars": chapter_cfg.get("soft_max_chars", 3000),
            "character_name": (cp["bundle"].get("characters") or [{}])[0].get("name", "他"),
            "job_id": job["job_id"], "request_id": job["request_id"],
        }
        parsed = self._call_json("revise", payload, job)
        new_body = str(parsed.get("body") or "").strip()
        if not new_body:
            raise AppError("MODEL_SCHEMA_INVALID", stage="revise", message="修订结果为空")
        return {"body": new_body, "changes": parsed.get("changes") or []}

    def _extract(self, book: Any, cp: dict[str, Any], body: str, job: Any,
                 repair: list[dict[str, Any]] | None = None,
                 unknowns: list[Any] | None = None) -> dict[str, Any]:
        payload = {
            "body": body, "chapter_no": job["chapter_no"],
            "participants": [c.get("name") for c in cp["bundle"].get("characters", [])],
            "entities": cp["bundle"].get("characters", []),
            "job_id": job["job_id"], "request_id": job["request_id"],
        }
        if repair:
            payload["repair_rejected_operations"] = repair
        if unknowns:
            payload["critical_unknowns_to_resolve"] = unknowns
        parsed = self._call_json("extract", payload, job, temperature="check")
        from .extraction_contract import proposal_errors
        self.db.audit('memory_extraction_proposal',{'job_id':job['job_id'],'body_hash':sha256_text(body),'proposal':parsed},book['book_id'])
        errors=proposal_errors(parsed,body,int(job['chapter_no']))
        if errors:
            if not repair:
                return self._extract(book,cp,body,job,repair=[{'reason':'；'.join(errors),'proposal':parsed}],unknowns=unknowns)
            raise AppError('MODEL_SCHEMA_INVALID',stage='extract',message='记忆抽取契约修复仍未通过；已保留提案，不猜测未知项类型。',detail={'errors':errors})
        parsed.update(book_id=book['book_id'],chapter_no=int(job['chapter_no']),
                      request_id=job['request_id'],base_memory_version=int(job['base_memory_version']),
                      final_body_hash=sha256_text(body))
        return parsed

    def _receipt_dependencies(self, job: Any) -> dict[str, Any]:
        """会因模型/样文/规则/代次变化而失效的依赖；提示版本单独记录。"""
        from ..providers.registry import dependency_fingerprint
        from ..providers.runtime import config_for_stage
        cfg = config_for_stage(self.db, "memory_verify")
        return {
            "qualification_fingerprint": dependency_fingerprint(self.db),
            "base_memory_version": int(job["base_memory_version"]),
            "verification_scope": {"body_scope": "final_chapter", "chapter_no": int(job["chapter_no"])},
            "model_digest": sha256_text(json_dumps(
                {k: cfg.get(k) for k in ("adapter", "endpoint", "model")})),
            "style_snapshot_id": str(job["style_snapshot_id"] or ""),
            "revision": int(job["revocation_epoch"] or 0),
        }

    def _verify_memory(self, body: str, requests: list[dict[str, Any]], job: Any,
                       book_id: str) -> dict[str, Any]:
        """独立记忆核查 stage；回执落本地审计，供提交前 gate 反查。"""
        if not requests:
            return {"claims": {}}
        result = verify_claims(
            lambda stage, payload: self._call_json(stage, payload, job, temperature="check"),
            body, requests, context={"dependencies": self._receipt_dependencies(job),
                                     "verification_scope": {"body_scope": "final_chapter",
                                                            "chapter_no": int(job["chapter_no"])}})
        record_receipts(self.db, result, job_id=job["job_id"], request_id=job["request_id"],
                        book_id=book_id)
        self.db.audit("memory_verification_ledger", {
            "job_id": job["job_id"], "body_hash": result["body_hash"],
            "ledger": result["ledger"],
        }, book_id)
        return result

    def _delta_verifier(self, body: str, job: Any, book_id: str):
        return lambda requests: self._verify_memory(body, requests, job, book_id)

    @staticmethod
    def _merge_repaired_ops(accepted: list[dict[str, Any]],
                            repaired: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """按 (类型, 操作, 目标) 合并；修复结果覆盖同键，其余已通过操作保留。"""
        merged: dict[tuple[str, str, str], dict[str, Any]] = {}
        for op in accepted:
            key = (str(op.get("entity_type")), str(op.get("op") or "update"),
                   str(op.get("target_id") or ""))
            merged[key] = op
        for op in repaired:
            key = (str(op.get("entity_type")), str(op.get("op") or "update"),
                   str(op.get("target_id") or ""))
            merged[key] = op
        return list(merged.values())

    @staticmethod
    def _build_continuity(delta: dict[str, Any], ops: list[dict[str, Any]], body: str = '') -> dict[str, Any]:
        from .extraction_contract import continuity_from_verified
        return continuity_from_verified(delta,ops,body)

    # ---------- 模型调用 ----------
    def _audit_style_consumption(self, stage: str, payload: dict[str, Any],
                                 messages: list[dict[str, Any]], job: Any) -> None:
        """Provider 边界核对：规则文本必须真的进了 messages，只传 ID 不算消费。"""
        maps = payload.get("scene_style_map") or []
        if not maps:
            return
        text = "\n".join(str(m.get("content") or "") for m in messages)
        missing: list[str] = []
        checked = 0
        per_scene = []
        for item in maps:
            rules = [r for r in item.get("rules") or [] if isinstance(r, dict)]
            expected = sha256_text(json_dumps(
                [f"{r.get('rule_id')}:{r.get('instruction')}" for r in rules]))
            if str(item.get("rules_hash") or "") != expected:
                raise AppError("STYLE_MAP_INVALID", stage=stage,
                               message="SceneStyleMap 的规则文本与 rules_hash 不一致。")
            for rule in rules:
                checked += 1
                if str(rule.get("instruction") or "") not in text:
                    missing.append(f"{item.get('scene_id')}:{rule.get('rule_id')}")
            per_scene.append({"scene_id": item.get("scene_id"),
                              "rules_hash": expected,
                              "active_rule_ids": item.get("active_rule_ids")})
        if missing:
            raise AppError("STYLE_RULES_NOT_CONSUMED", stage=stage,
                           message="文风规则文本未进入真实请求 messages，阶段已暂停。",
                           detail={"missing": missing[:8]})
        self.db.audit("style_consumption", {
            "job_id": job["job_id"], "stage": stage, "scenes": per_scene,
            "checked_rules": checked, "messages_hash": sha256_text(text),
        }, job["book_id"])

    def _call(self, stage: str, payload: dict[str, Any], job: Any, *,
              response_mode: str = "json", temperature: str = "plan") -> Any:
        provider = get_generation(self.db, stage=stage)
        self._assert_verifier_routes(stage, provider)
        cfg = getattr(provider, "config", {}) or {}
        from ..providers.registry import require_qualification
        require_qualification(self.db, stage, cfg)
        temps = cfg.get("temperature") or {}
        row = self.db.q1("SELECT generation_calls_used,generation_calls_limit FROM jobs WHERE job_id=?",
                         (job["job_id"],))
        used = int(row["generation_calls_used"])
        limit = int(row["generation_calls_limit"])
        if used >= limit:
            raise AppError("QA_BUDGET_EXHAUSTED", stage=stage, message="本章生成调用次数已达上限，已保存断点。")
        self.db.execute("UPDATE jobs SET generation_calls_used=generation_calls_used+1, updated_at=? WHERE job_id=?",
                        (now_iso(), job["job_id"]))
        self._fit_stage_budget(stage, payload, int(cfg.get("max_output_tokens") or 2048), config=cfg)
        try:
            resolved = resolve_stage_request(
                stage, payload, cfg, response_mode=response_mode,
                temperature=float(temps.get(temperature, 0.3)))
        except BudgetExceeded as exc:
            raise AppError("MODEL_CAPABILITY_INSUFFICIENT", stage="budget",
                           message="阶段请求无法容纳在当前模型窗口，已暂停。",
                           detail=exc.detail)
        self.db.audit("stage_budget", {"job_id": job["job_id"], "profile_id": cfg.get("profile_id"),
                                      "role": cfg.get("role"), "model": cfg.get("model"),
                                      **resolved.budget_record()},
                      job["book_id"])
        self._audit_style_consumption(stage, payload, resolved.messages, job)
        from .context_trace import record
        record(self.db,job,stage,resolved.payload,resolved)
        # 正文与记忆分开授权：携带整章 body 的阶段必须显式声明 novel_body；
        # 携带样文原文的请求必须声明 style_text 且显式要求原文许可。
        categories = ["novel_memory", "user_directive", "style_rules"]
        if str(resolved.payload.get("body") or "").strip():
            categories.append("novel_body")
        raw_excerpt = bool(resolved.payload.get("style_references")
                           or resolved.payload.get("sample_chunks")
                           or resolved.payload.get("excerpts"))
        if raw_excerpt:
            categories.append("style_text")
        req = GenerateRequest(
            stage=stage,
            messages=resolved.messages,
            payload=resolved.payload,
            response_mode=resolved.response_mode,
            temperature=resolved.temperature,
            max_output_tokens=resolved.max_output_tokens,
            data_categories=categories,
            allow_raw_excerpt=raw_excerpt,
            job_id=job["job_id"],
            book_id=job["book_id"],
            request_id=job["request_id"],
        )
        result=self._invoke_provider(provider,req,job)
        fp_row = self.db.q1("SELECT provider_fingerprints_json FROM jobs WHERE job_id=?", (job["job_id"],))
        fps = set(json_loads(fp_row["provider_fingerprints_json"], []))
        fps.add(result.fingerprint)
        self.db.execute("UPDATE jobs SET provider_fingerprints_json=? WHERE job_id=?",
                        (json_dumps(sorted(f for f in fps if f)), job["job_id"]))
        if response_mode == "json" and (result.parsed is None or not result.schema_valid):
            repaired = self._repair_structure(provider, req, job)
            if repaired is None:
                raise AppError("MODEL_SCHEMA_INVALID", stage=stage,
                               message="模型返回结构不合法，阶段已暂停。")
            from .context_trace import candidate
            candidate(self.db,job,stage,repaired,resolved.payload)
            return repaired
        from .context_trace import candidate
        candidate(self.db,job,stage,result,resolved.payload)
        return result

    def _invoke_provider(self,provider,request,job):
        from .context_trace import provider_result
        started=time.monotonic();result=None
        try:
            if self.ctx.config_generation.get("allow_parallel_calls"):
                result=provider.generate(request)
            else:
                with _GENERATION_LOCK:result=provider.generate(request)
            if request.stage in ("memory_verify","plot_verify","impact_verify") and provider.provider_id!="mock":
                from ..providers.registry import assert_response_identity
                assert_response_identity(self.db,result)
        except Exception as exc:
            error=exc if isinstance(exc,AppError) else AppError("MODEL_UNAVAILABLE",stage=request.stage,detail=str(exc))
            provider_result(self.db,job,request,result=result,error=error,wall_ms=int((time.monotonic()-started)*1000))
            raise error
        provider_result(self.db,job,request,result=result,wall_ms=int((time.monotonic()-started)*1000))
        return result

    def _fit_stage_budget(self, stage: str, payload: dict[str, Any], reserve: int,
                          config: dict[str, Any] | None = None) -> None:
        if stage == "draft":
            return  # 正文阶段由 _budget_draft 负责，保留硬约束
        cfg = config if config is not None else self.ctx.config_generation
        tested = int(cfg.get("tested_context_tokens") or 8192)
        margin = max(256, int(tested * 0.04))
        reasons: list[str] = []
        memory = payload.get("memory")
        for _ in range(8):
            tokens = count_message_tokens(build_messages(stage, payload))
            if tokens + reserve + margin <= tested:
                break
            if isinstance(payload.get("style_references"), list) and payload["style_references"]:
                payload["style_references"] = []
                reasons.append("文风参考已移出上下文")
            elif isinstance(memory, dict) and memory.get("story_events"):
                memory["story_events"] = []
                reasons.append("远期事件参考已压缩")
            elif isinstance(memory, dict) and memory.get("foreshadows"):
                memory["foreshadows"] = []
                reasons.append("伏笔参考已压缩")
            elif isinstance(memory, dict) and len(memory.get("relevant_facts") or []) > 10:
                memory["relevant_facts"] = memory["relevant_facts"][:10]
                memory["facts"] = memory.get("core_facts", []) + memory["relevant_facts"]
                reasons.append("相关事实压缩到核心项")
            elif isinstance(memory, dict) and len(memory.get("recent_summaries") or []) > 1:
                memory["recent_summaries"] = memory["recent_summaries"][-1:]
                reasons.append("近期摘要压缩到最小")
            else:
                break
        tokens = count_message_tokens(build_messages(stage, payload))
        if tokens + reserve + margin > tested:
            raise AppError("MODEL_CAPABILITY_INSUFFICIENT", stage="budget",
                           message="核心约束与本章正文无法容纳在当前模型窗口，已暂停。")
        if reasons:
            self.db.audit("stage_budget_degraded", {"stage": stage, "reasons": reasons}, None)

    def _repair_structure(self, provider: Any, original: Any, job: Any) -> dict[str, Any] | None:
        """每阶段最多一次结构修复；修复失败即失败，不猜关键字段。"""
        row = self.db.q1("SELECT generation_calls_used,generation_calls_limit FROM jobs WHERE job_id=?",
                         (job["job_id"],))
        if int(row["generation_calls_used"]) >= int(row["generation_calls_limit"]):
            return None
        self.db.execute("UPDATE jobs SET generation_calls_used=generation_calls_used+1 WHERE job_id=?",
                        (job["job_id"],))
        messages = list(original.messages)
        messages.append({
            "role": "user",
            "content": "上次输出不是合法 JSON。只输出符合约定结构的 JSON 对象，不要解释，不要代码块围栏。",
        })
        try:
            resolved = resolve_stage_request(
                original.stage, dict(original.payload or {}), getattr(provider, "config", self.ctx.config_generation),
                response_mode="json", temperature=0.1,
                max_output_tokens=original.max_output_tokens)
        except BudgetExceeded:
            return None
        resolved.messages = messages
        resolved.input_tokens = count_message_tokens(messages)
        if resolved.total_tokens > resolved.tested_context_tokens:
            return None
        req = GenerateRequest(
            stage=original.stage, messages=resolved.messages, payload=resolved.payload,
            response_mode="json", temperature=0.1,
            max_output_tokens=resolved.max_output_tokens, job_id=job["job_id"],
            data_categories=original.data_categories, book_id=job["book_id"],
            request_id=job["request_id"],
            allow_raw_excerpt=original.allow_raw_excerpt,
        )
        try:
            result = self._invoke_provider(provider,req,job)
        except AppError:
            raise  # preserve actual service/auth/privacy/identity error, not a fake JSON failure
        if result.parsed is not None and result.schema_valid:
            return result.parsed
        return None

    def _call_json(self, stage: str, payload: dict[str, Any], job: Any, temperature: str = "plan",
                   ) -> dict[str, Any]:
        result = self._call(stage, payload, job, response_mode="json", temperature=temperature)
        if isinstance(result, dict):
            return result
        parsed = getattr(result, "parsed", None)
        if isinstance(parsed, dict):
            return parsed
        raise AppError("MODEL_SCHEMA_INVALID", stage=stage, message="模型未返回 JSON 对象")

    # ---------- 作业接口 ----------
    def get_job(self, job_id: str) -> dict[str, Any]:
        job = self._load(job_id)
        out = self.job_dict(job)
        cp = json_loads(job["checkpoint_json"], {})
        out["progress_text"] = PROGRESS.get(job["state"], job["state"])
        out["question"] = json_loads(job["question_json"], None)
        out["error"] = json_loads(job["error_json"], None)
        out["revision_rounds_used"] = job["revision_rounds_used"]
        out["generation_calls"] = {"used": job["generation_calls_used"], "limit": job["generation_calls_limit"]}
        usage = [json_loads(r["payload_json"], {}) for r in self.db.q(
            "SELECT payload_json FROM audit_events WHERE event_type='stage_budget' AND book_id=?"
            " ORDER BY created_at DESC LIMIT 40", (job["book_id"],))]
        out["stage_usage"] = [u for u in usage if u.get("job_id") == job_id]
        manifests=[json_loads(r["payload_json"],{}) for r in self.db.q(
            "SELECT payload_json FROM audit_events WHERE event_type='context_manifest' AND book_id=? ORDER BY rowid DESC LIMIT 60",(job["book_id"],))]
        out["context_manifests"]=[m for m in manifests if m.get("job_id")==job_id]
        calls=[json_loads(r["payload_json"],{}) for r in self.db.q("SELECT payload_json FROM audit_events WHERE event_type='provider_call_result' AND book_id=? ORDER BY rowid DESC LIMIT 120",(job["book_id"],))]
        out["provider_calls"]=[r for r in calls if r.get("job_id")==job_id]
        out["candidate_versions"]=self.db.q1("SELECT COUNT(*) AS n FROM candidate_revisions WHERE job_id=?",(job_id,))["n"]
        if job["state"] in ("COMMITTED", "DELIVERED"):
            delivery_id = cp.get("delivery_id")
            if not delivery_id:
                # 不依赖提交后写入的 checkpoint；直接反查 outbox
                row = self.db.q1("SELECT delivery_id FROM delivery_outbox WHERE job_id=?"
                                 " ORDER BY created_at DESC LIMIT 1", (job_id,))
                delivery_id = row["delivery_id"] if row else None
            out["delivery"] = self.memory.get_delivery(delivery_id) if delivery_id else None
        else:
            out["delivery"] = None
            if cp.get("draft"):
                out["draft_preview"] = {"title": cp["draft"]["title"],
                                        "body": cp["draft"]["body"][:1200],
                                        "partial": job["state"] not in ("DELIVERED",)}
        return out

    def list_jobs(self, book_id: str) -> list[dict[str, Any]]:
        return [self.job_dict(r) for r in self.db.q(
            "SELECT * FROM jobs WHERE book_id=? ORDER BY created_at DESC LIMIT 20", (book_id,))]

    def cancel(self, job_id: str) -> dict[str, Any]:
        job = self._load(job_id)
        if job["state"] in ("COMMITTED", "DELIVERED"):
            return {"job": self.job_dict(job), "note": "已提交正史；取消只停止前端展示，不撤销故事事实。"}
        with self.db.transaction() as conn:
            conn.execute("UPDATE jobs SET cancel_requested=1, updated_at=? WHERE job_id=?", (now_iso(), job_id))
        if job["state"] in ("NEEDS_CLARIFICATION", "PAUSED_RESOURCE", "NEEDS_RECOVERY"):
            cp = json_loads(job["checkpoint_json"], {})
            cp["resume_state"] = cp.get("resume_state") or "BRIEFED"
            with self.db.transaction() as conn:
                conn.execute("UPDATE jobs SET state='CANCELLED', checkpoint_json=?, updated_at=?"
                             " WHERE job_id=?", (json_dumps(cp), now_iso(), job_id))
        return {"job": self.job_dict(self._load(job_id))}

    def resume(self, job_id: str) -> dict[str, Any]:
        job = self._load(job_id)
        if job["state"] in ("COMMITTED", "DELIVERED"):
            return {"job": self.job_dict(job), "note": "任务已提交，无需恢复。"}
        self._assert_verifier_routes("resume")
        if job["state"] in ACTIVE_JOB_STATES:
            if job_id in self._running:
                return {"job": self.job_dict(job), "note": "任务正在本进程运行，无需重复启动。"}
            # 持久状态不等于当前进程仍有线程：重新认领并启动
            self._start(job_id)
            self.db.audit("job_reclaimed", {"job_id": job_id, "state": job["state"]}, job["book_id"])
            return {"job": self.job_dict(self._load(job_id)), "note": "已重新接管中断的任务。"}
        cp = json_loads(job["checkpoint_json"], {})
        resume_state = cp.get("resume_state")
        if not resume_state:
            raise AppError("VALIDATION_ERROR", stage="resume",
                           message="该任务没有可恢复的断点，请输入新的剧情指引。")
        with self.db.transaction() as conn:
            conn.execute("UPDATE jobs SET state=?, cancel_requested=0, error_json=NULL, updated_at=?"
                         " WHERE job_id=?", (resume_state, now_iso(), job_id))
        self._start(job_id)
        return {"job": self.job_dict(self._load(job_id))}

    def answer(self, job_id: str, question_id: str, answer_text: str) -> dict[str, Any]:
        job = self._load(job_id)
        question = json_loads(job["question_json"], None)
        if job["state"] != "NEEDS_CLARIFICATION" or not question:
            raise AppError("VALIDATION_ERROR", stage="answer", message="该任务当前没有待回答问题。")
        if question.get("question_id") != question_id:
            raise AppError("VERSION_STALE", stage="answer", message="问题版本已变化，请刷新。")
        if not (answer_text or "").strip():
            raise AppError("VALIDATION_ERROR", stage="answer", message="请填写回答。")
        cp = json_loads(job["checkpoint_json"], {})
        cp["answer_text"] = answer_text.strip()
        cp["resume_state"] = "RECEIVED"
        with self.db.transaction() as conn:
            conn.execute("UPDATE jobs SET state='RECEIVED', question_json=NULL, checkpoint_json=?,"
                         " error_json=NULL, cancel_requested=0, updated_at=? WHERE job_id=?",
                         (json_dumps(cp), now_iso(), job_id))
        self._start(job_id)
        return {"job": self.job_dict(self._load(job_id))}

    def _fail(self, job_id: str, exc: AppError) -> None:
        try:
            job = self._load(job_id)
            cp = json_loads(job["checkpoint_json"], {})
            if job["state"] in ("COMMITTED", "DELIVERED"):
                return
            if exc.code == "CANCELLED":
                return
            state = "PAUSED_RESOURCE" if exc.code in ("MODEL_UNAVAILABLE", "MODEL_OOM") else "NEEDS_RECOVERY"
            if exc.code == 'VERSION_STALE':
                cp['resume_state'] = None  # A stale canon base needs a new directive, not silent replay.
            elif not cp.get("resume_state"):
                cp["resume_state"] = job["state"] if job["state"] in ACTIVE_JOB_STATES else "BRIEFED"
            with self.db.transaction() as conn:
                conn.execute("UPDATE jobs SET state=?, error_json=?, checkpoint_json=?, updated_at=? WHERE job_id=?",
                             (state, json_dumps(exc.to_dict()), json_dumps(cp), now_iso(), job_id))
        except Exception:
            pass

    def _load(self, job_id: str) -> Any:
        row = self.db.q1("SELECT * FROM jobs WHERE job_id=?", (job_id,))
        if row is None:
            raise AppError("NOT_FOUND", stage="job")
        return row

    @staticmethod
    def job_dict(row: Any) -> dict[str, Any]:
        return {
            "job_id": row["job_id"],
            "request_id": row["request_id"],
            "book_id": row["book_id"],
            "chapter_no": row["chapter_no"],
            "state": row["state"],
            "base_memory_version": row["base_memory_version"],
            "style_snapshot_id": row["style_snapshot_id"],
            "revocation_epoch": row["revocation_epoch"],
            "generation_calls": {"used": row["generation_calls_used"], "limit": row["generation_calls_limit"]},
            "revision_rounds_used": row["revision_rounds_used"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "cancel_requested": bool(row["cancel_requested"]),
            "progress_text": PROGRESS.get(row["state"], row["state"]),
        }

    @staticmethod
    def _quality_memory(memory: dict[str, Any]) -> dict[str, Any]:
        """质量复查只保留连续性所需的最小集合，避免与完整事实表重复挤占窗口。"""
        from .context_budget import compact_memory
        return compact_memory({
            "core_facts": list(memory.get("core_facts") or []),
            "relevant_facts": list(memory.get("relevant_facts") or [])[:8],
            "characters": list(memory.get("characters") or [])[:6],
            "recent_summaries": list(memory.get("recent_summaries") or [])[-2:],
            "previous_chapter_no": memory.get("previous_chapter_no", 0),
            "previous_chapter_tail": str(memory.get("previous_chapter_tail") or "")[-300:],
            "foreshadows": list(memory.get("foreshadows") or [])[:6],
            "provenance": memory.get("provenance",[]),
        })[0]

    @staticmethod
    def _memory_digest(bundle: dict[str, Any]) -> dict[str, Any]:
        from .context_budget import compact_memory
        return compact_memory({
            "boundaries": bundle.get("boundaries", []),
            "core_facts": bundle.get("core_facts", []),
            "relevant_facts": bundle.get("relevant_facts", []),
            "fallback_facts": bundle.get("fallback_facts", []),
            "facts": bundle.get("facts", []),
            "characters": bundle.get("characters", []),
            "story_events": bundle.get("story_events", []),
            "recent_summaries": bundle.get("recent_summaries", []),
            "previous_chapter_no": bundle.get("previous_chapter_no", 0),
            "previous_chapter_tail": bundle.get("previous_chapter_tail", ""),
            "foreshadows": bundle.get("foreshadows", []),
            "corrections": bundle.get("corrections", []),
            "recent_intents": bundle.get("recent_intents", []),
            "character_knowledge": bundle.get("character_knowledge", {}),
            "provenance": bundle.get("provenance", []),
        })[0]
