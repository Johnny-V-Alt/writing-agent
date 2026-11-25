"""章内 SceneLedger：场景目标、承接状态与可恢复进度。

只做章内 2–4 场的规划落地与状态承接，不生成整书大纲；重大变化仍由授权层判定。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..errors import AppError

LEDGER_VERSION = "scene-ledger-v3"
DEFAULT_TARGETS = {2: [1250, 1250], 3: [800, 900, 800], 4: [650, 600, 650, 600]}
EVENT_ALIASES = {
    "first_visit": "first_visit", "初次到访": "first_visit", "首次到访": "first_visit",
    "visit": "visit", "到访": "visit", "进店": "visit",
    "leave": "leave", "离开": "leave", "离店": "leave",
}
# 计划阶段遇到停止点时一律不得提前落地的高影响变化；已授权事件类型除外
HIGH_IMPACT_MARKERS = {
    "death": ("死亡", "杀死", "牺牲", "去世", "遇害", "被杀"),
    "secret_reveal": ("真相", "揭穿", "揭晓", "摊牌", "说出秘密", "公开身份"),
    "relationship_major": ("永久", "绝交", "分手", "反目", "决裂", "断绝关系"),
    "stance_change": ("叛变", "倒戈", "反水"),
}
NEGATIONS = ("不", "没", "未", "别", "勿", "免", "无需", "不必")
STOP_MARKERS = ("之前", "先别", "暂不", "停在", "核对")


@dataclass
class SceneLedgerV3:
    scene_id: str
    index: int
    target_chars: int
    goal: str = ""
    obstacle: str = ""
    status: str = "pending"  # pending|active|done
    pov: str = "unknown"
    completed_events: list[dict[str, Any]] = field(default_factory=list)
    required_beats: list[str] = field(default_factory=list)
    knowledge_changes: list[str] = field(default_factory=list)
    boundaries: list[str] = field(default_factory=list)
    carries: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "scene_id": self.scene_id, "index": self.index, "target_chars": self.target_chars,
            "goal": self.goal, "obstacle": self.obstacle, "status": self.status, "pov": self.pov,
            "completed_events": self.completed_events, "required_beats": self.required_beats,
            "knowledge_changes": self.knowledge_changes, "boundaries": self.boundaries,
            "carries": self.carries,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SceneLedgerV3":
        return cls(
            scene_id=str(data.get("scene_id") or ""), index=int(data.get("index") or 0),
            target_chars=int(data.get("target_chars") or 0), goal=str(data.get("goal") or ""),
            obstacle=str(data.get("obstacle") or ""), status=str(data.get("status") or "pending"),
            pov=str(data.get("pov") or "unknown"),
            completed_events=[e for e in data.get("completed_events") or [] if isinstance(e, dict)],
            required_beats=[str(b) for b in data.get("required_beats") or []],
            knowledge_changes=[str(k) for k in data.get("knowledge_changes") or []],
            boundaries=[str(b) for b in data.get("boundaries") or []],
            carries=[str(c) for c in data.get("carries") or []],
        )


def _scene_text(scene: dict[str, Any]) -> str:
    parts = [str(scene.get(k) or "") for k in ("target", "goal", "obstacle", "change",
                                               "info_boundary", "scene_summary")]
    return " ".join(p for p in parts if p)


def _is_negated(text: str, pos: int) -> bool:
    window = text[max(0, pos - 6):pos]
    return any(neg in window for neg in NEGATIONS)


def _authorized_types(brief: dict[str, Any]) -> set[str]:
    out = set()
    for item in brief.get("authorizations") or []:
        if isinstance(item, dict) and item.get("event_type") and item.get("active", True):
            out.add(str(item["event_type"]))
    return out


def _has_stop_condition(brief: dict[str, Any], book_state: dict[str, Any]) -> bool:
    texts: list[str] = []
    for item in brief.get("must_not_happen") or []:
        texts.append(str(item.get("description") if isinstance(item, dict) else item))
    texts.extend(str(b) for b in book_state.get("boundaries") or [])
    return any(marker in text for text in texts for marker in STOP_MARKERS)


def _forbidden_markers(brief: dict[str, Any], book_state: dict[str, Any]
                       ) -> dict[str, tuple[str, str]]:
    """返回 marker -> (规则文本, 事件类型)；有停止点时高影响变化一律不得提前落地。"""
    texts: list[str] = []
    for item in brief.get("must_not_happen") or []:
        if isinstance(item, dict):
            texts.append(str(item.get("description") or item.get("instruction") or ""))
        else:
            texts.append(str(item))
    texts.extend(str(b) for b in book_state.get("boundaries") or [])
    texts.extend(str(f.get("instruction") or "") for f in (book_state.get("core_facts") or [])
                 if isinstance(f, dict) and f.get("predicate") in ("constraint", "boundary", "rule"))
    merged = "\n".join(texts)
    markers: dict[str, tuple[str, str]] = {}
    for event_type, words in HIGH_IMPACT_MARKERS.items():
        for word in words:
            if word in merged:
                markers[word] = (merged, event_type)
    if _has_stop_condition(brief, book_state):
        for event_type, words in HIGH_IMPACT_MARKERS.items():
            for word in words:
                markers.setdefault(word, ("计划必须停在核对/确认之前", event_type))
    allowed = _authorized_types(brief)
    return {marker: rule for marker, rule in markers.items() if rule[1] not in allowed}


def _boundary_texts(brief: dict[str, Any], book_state: dict[str, Any], scene: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for item in brief.get("must_not_happen") or []:
        text = item.get("description") if isinstance(item, dict) else item
        if text:
            out.append(str(text))
    out.extend(str(b) for b in book_state.get("boundaries") or [])
    if scene.get("info_boundary"):
        out.append(str(scene["info_boundary"]))
    return out


def _check_plan_boundaries(scenes: list[dict[str, Any]], brief: dict[str, Any],
                           book_state: dict[str, Any]) -> None:
    markers = _forbidden_markers(brief, book_state)
    if not markers:
        return
    for scene in scenes:
        text = _scene_text(scene)
        for marker, (rule, event_type) in markers.items():
            pos = text.find(marker)
            while pos >= 0:
                if not _is_negated(text, pos):
                    raise AppError(
                        "MODEL_SCHEMA_INVALID", stage="plan_ledger",
                        message=f"计划在停止点之前提前发生“{marker}”，与必须保留的未知项冲突。",
                        detail={"scene_id": scene.get("scene_id"), "marker": marker,
                                "event_type": event_type, "rule": rule,
                                "recovery": "保持停止点，删去该场提前揭晓的写法后重排"},
                    )
                pos = text.find(marker, pos + len(marker))


def plan_to_ledger(plan: dict[str, Any], book_state: dict[str, Any],
                   brief: dict[str, Any]) -> list[SceneLedgerV3]:
    """把本章计划固化为 SceneLedger；默认 3 场，允许 2–4 场。"""
    scenes = [s for s in (plan.get("scenes") or []) if isinstance(s, dict)]
    if not scenes:
        raise AppError("MODEL_SCHEMA_INVALID", stage="plan_ledger", message="场景规划为空")
    if len(scenes) > 4:
        raise AppError("MODEL_SCHEMA_INVALID", stage="plan_ledger",
                       message="章内场景超过 4 场，拒绝把整章拆成多章。",
                       detail={"scene_count": len(scenes), "recovery": "合并为 2–4 场后重排"})
    _check_plan_boundaries(scenes, brief, book_state)
    targets = DEFAULT_TARGETS.get(len(scenes), [800] * len(scenes))
    pending_beats = [str(b.get("description") if isinstance(b, dict) else b)
                     for b in brief.get("must_happen") or [] if b]
    carry_beats = list(pending_beats)
    character_state = {str(c.get("name") or c.get("character_id") or ""): str(c.get("state") or {})
                       for c in book_state.get("characters") or [] if isinstance(c, dict)}
    ledger: list[SceneLedgerV3] = []
    carried: list[str] = []
    for i, scene in enumerate(scenes):
        beats = carry_beats[:1] if carry_beats else []
        ledger.append(SceneLedgerV3(
            scene_id=str(scene.get("scene_id") or f"sc-{i + 1:02d}"), index=i + 1,
            target_chars=int(scene.get("target_chars") or targets[i]),
            goal=str(scene.get("target") or scene.get("goal") or ""),
            obstacle=str(scene.get("obstacle") or ""),
            pov=str(scene.get("pov") or "unknown"),
            required_beats=beats,
            knowledge_changes=[str(scene["change"])] if scene.get("change") else [],
            boundaries=_boundary_texts(brief, book_state, scene),
            carries=carried,
        ))
        carry_beats = carry_beats[1:]
        carried = list(beats) + [f"{k}:{v}" for k, v in character_state.items() if v]
    return ledger


def serialize_ledger(ledger: list[SceneLedgerV3], current_scene_id: str = "") -> dict[str, Any]:
    scenes = [s.to_dict() for s in ledger]
    current = current_scene_id or next((s.scene_id for s in ledger if s.status != "done"), "")
    return {"version": LEDGER_VERSION, "scenes": scenes, "current_scene_id": current,
            "completed_scene_ids": [s.scene_id for s in ledger if s.status == "done"]}


def restore_ledger(data: Any) -> list[SceneLedgerV3]:
    if not isinstance(data, dict) or data.get("version") != LEDGER_VERSION:
        raise AppError("MODEL_SCHEMA_INVALID", stage="ledger_restore",
                       message="SceneLedger 版本不符，拒绝复用旧进度。",
                       detail={"expected": LEDGER_VERSION,
                               "recovery": "从本章计划重新生成 ledger，不复用不完整进度"})
    scenes = [SceneLedgerV3.from_dict(s) for s in data.get("scenes") or [] if isinstance(s, dict)]
    if not scenes:
        raise AppError("MODEL_SCHEMA_INVALID", stage="ledger_restore",
                       message="SceneLedger 没有任何场景。")
    return scenes


def _normalize_event(event: dict[str, Any], scene_id: str) -> dict[str, Any]:
    raw_type = str(event.get("event_type") or event.get("type") or "")
    return {
        "event_type": EVENT_ALIASES.get(raw_type, raw_type),
        "subject_id": str(event.get("subject_id") or event.get("subject") or ""),
        "value": event.get("value"),
        "evidence": event.get("evidence") or [],
        "scene_id": str(event.get("scene_id") or scene_id),
    }


def _detect_resets(history: list[dict[str, Any]], observed: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """同一主体无离开记录再次以初次到访出现即为 reset；离开后返回不算。"""
    inside: dict[str, bool] = {}
    resets: list[dict[str, Any]] = []
    for event in history + observed:
        kind, subject = event.get("event_type"), event.get("subject_id")
        if not subject:
            continue
        if kind in ("first_visit", "visit"):
            if inside.get(subject) and kind == "first_visit":
                resets.append({"subject_id": subject, "event_type": kind,
                               "scene_id": event.get("scene_id"),
                               "reason": "该主体已有到访记录且无离开记录，不能再次当作初次到访",
                               "recovery": "沿用既有到访记录，改写为继续/返回，不重演初次到访"})
                continue
            inside[subject] = True
        elif kind == "leave":
            inside[subject] = False
    return resets


def apply_scene_result(ledger: list[SceneLedgerV3], observed_result: dict[str, Any]) -> dict[str, Any]:
    """把一场实际结果并入 ledger，返回显式承接后的下一场状态。"""
    if not ledger:
        raise AppError("MODEL_SCHEMA_INVALID", stage="scene_result", message="ledger 为空")
    current = next((s for s in ledger if s.status != "done"), None)
    scene_id = str(observed_result.get("scene_id") or (current.scene_id if current else ""))
    target = next((s for s in ledger if s.scene_id == scene_id), current)
    if target is None:
        raise AppError("MODEL_SCHEMA_INVALID", stage="scene_result",
                       message=f"结果指向未知场景 {scene_id}")
    history = [e for s in ledger for e in s.completed_events]
    observed = [_normalize_event(e, scene_id) for e in observed_result.get("events") or []
                if isinstance(e, dict)]
    resets = _detect_resets(history, observed)
    known = {(e.get("event_type"), e.get("subject_id"), str(e.get("value"))) for e in history}
    for event in observed:
        key = (event["event_type"], event["subject_id"], str(event.get("value")))
        if key in known:
            continue
        known.add(key)
        target.completed_events.append(event)
    target.status = "done" if observed_result.get("done") else "active"
    remaining_beats = list(target.required_beats)
    next_scene = next((s for s in ledger if s.status != "done" and s.scene_id != target.scene_id), None)
    if next_scene is not None and remaining_beats:
        next_scene.required_beats = remaining_beats + next_scene.required_beats
        next_scene.carries = target.carries + [
            f"{e['event_type']}:{e['subject_id']}" for e in target.completed_events][-4:]
    return {
        "version": LEDGER_VERSION,
        "scene_id": target.scene_id,
        "scene_status": target.status,
        "next_scene_id": next_scene.scene_id if next_scene else "",
        "next_index": next_scene.index if next_scene else 0,
        "carried_beats": next_scene.required_beats if next_scene else [],
        "completed_scene_ids": [s.scene_id for s in ledger if s.status == "done"],
        "reset_detected": bool(resets),
        "resets": resets,
        "chapter_done": next_scene is None,
        "position": {"scene_id": (next_scene.scene_id if next_scene else target.scene_id),
                     "index": (next_scene.index if next_scene else target.index),
                     "status": "in_progress" if next_scene else "chapter_done"},
        "ledger": serialize_ledger(ledger, next_scene.scene_id if next_scene else ""),
    }
