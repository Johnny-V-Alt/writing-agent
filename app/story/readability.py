"""正文可读性基础检查：正文污染检测与固定字数口径。

T11 只做确定性的“正文外内容”检查：编辑标签、Markdown 场幕提纲、自评、
明确占位符、完全重复段/标题。语义重开、人物漂移、无推进由 T12 负责。
"""
from __future__ import annotations

import re
from typing import Any

from ..errors import AppError
from ..util import count_han, count_unicode_nonspace, json_dumps, sha256_text

# 字数唯一口径：NFC 后按 Unicode code point 统计，排除全部空白。
COUNT_POLICY = "unicode_nonspace_v1"
COUNT_POLICY_NOTE = ("字数按 unicode_nonspace_v1 固定统计；历史草稿的 2829 字只是观测记录，"
                     "不作为算法口径、阈值或通过依据。")

PARAGRAPH_MIN_REPEAT_CHARS = 12

# 括号内明确写给编辑/作者看的指令，而非角色对白或叙事动作。
META_PAREN_WORDS = (
    "补充细节", "增加细节", "补充情节", "增加情节", "展开描写", "此处展开",
    "此处省略", "删去此句", "删除此句", "可删", "待补充", "待补", "待填写",
    "待定稿", "润色", "扩写", "改写此段", "插入此处", "加细节", "补细节",
    "TODO", "TBD", "FIXME", "XXX",
)
META_PAREN_EXACT = ("略", "待续", "此处省略")
_META_PAREN_RE = re.compile(r"[（(【\[]([^）)】\]]{1,24})[）)】\]]")

# 行级提纲/结构泄漏。
_SCENE_LINE_RE = re.compile(
    r"^(?:第[〇零一二三四五六七八九十百千0-9]+[场幕节]|场景[〇零一二三四五六七八九十0-9两]+"
    r"|场次[〇零一二三四五六七八九十0-9两]+|【(?:场景|镜头|场次)】?)"
    r"(?:[：:、.]|\s|$)")
_MD_HEADING_RE = re.compile(r"^\s*#{1,6}\s+")
_MD_BOLD_ONLY_RE = re.compile(r"^\s*\*\*[^*\n]{1,30}\*\*\s*$")
_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+([\u4e00-\u9fff][^\n]{0,40})$")
_BULLET_HINT_WORDS = ("场景", "情节", "铺垫", "转折", "高潮", "冲突", "伏笔", "开头",
                      "结尾", "人物", "目标", "障碍", "变化", "场次")
_STRUCT_LINE_RE = re.compile(r"^(?:分析|提纲|审校意见|修改说明|字数|段落设计|幕纲)[：:]\s*")
_JSON_LINE_RE = re.compile(r"^\s*(?:[{[]\s*\"|]}|\"[A-Za-z_]+\"\s*:)")
_CHAPTER_HEADING_RE = re.compile(r"^(?:第[〇零一二三四五六七八九十百千0-9]+章|Chapter\s+\d+)")

# 句级自评/作者口吻。
_SELF_COMMENTARY_RES = (
    re.compile(r"(?:这段文字|这段话|本段|此段)(?:展现|表现|描写|说明|旨在|为[^，。]{0,8}"
               r"(?:铺垫|埋下伏笔))"),
    re.compile(r"为(?:后续|后文|下文)(?:情节|剧情|故事)?(?:埋下伏笔|做铺垫|作铺垫)"),
    re.compile(r"(?:综上|总而言之)[，,]?\s*(?:可见|可以看出|说明)?"),
    re.compile(r"(?:可见|可以看出)(?:作者|人物|情节)"),
    re.compile(r"(?:作者|笔者)(?:想|希望|试图|旨在)"),
)
# 明确占位符（独立记号，不是叙事词）。
_PLACEHOLDER_RES = (
    re.compile(r"(?:TODO|TBD|FIXME|XXX+|待补充|待填写|待定稿|未完待续)"),
    re.compile(r"【[^】\n]{0,12}(?:待补|待填|待完善|此处省略)[^】\n]{0,12}】"),
)

_SENTENCE_RE = re.compile(r"[^。！？!?\n]+[。！？!?]?")

# ---- T12 语义推进/人物漂移/章尾复核 ----
ARRIVAL_RE = re.compile(r"(?:推门进来|推门进来|走进店里|走进来|进店|上门|来到店里|到店里|"
                        r"来到柜台|走近柜台|回到店里|回到了店里|门被推开)")
LEAVE_RE = re.compile(r"(?:离开|离店|走出|出了店|送走|回去|回家)")
RECALL_MARKERS = ("想起", "回忆", "记得", "说起", "提到", "当年", "上次", "从前")
ROLE_WORDS = ("学徒", "学生", "服务员", "店员", "伙计", "老板", "掌柜", "经理", "师傅",
              "爷爷", "奶奶", "父亲", "母亲", "爸爸", "妈妈", "儿子", "女儿", "哥哥",
              "姐姐", "弟弟", "妹妹", "叔叔", "舅舅")
RELATION_WORDS = ("父亲", "母亲", "爷爷", "奶奶", "儿子", "女儿", "哥哥", "姐姐",
                  "弟弟", "妹妹", "叔叔", "舅舅", "妻子", "丈夫")
RELATION_CLAIM_RE = re.compile(
    r"(?:称|叫|说)([^，。！？]{1,8})为([^，。！？]{1,12})?(?:" + "|".join(RELATION_WORDS) + r")")
RELATION_BE_RE = re.compile(
    r"([^，。！？]{1,8})是([^，。！？]{1,12})的(?:" + "|".join(RELATION_WORDS) + r")")
NO_PROGRESS_MIN_CHARS = 50
TEXT_PROGRESS_MARKERS = ("对上", "找到", "发现", "确认", "知道", "写下", "记下", "告诉",
                         "问出", "交给", "拿到", "收到", "打开", "取出", "返回", "明白",
                         "决定", "答应", "拒绝", "翻到", "查出", "丢失")
MODEL_REVIEW_CATEGORIES = ("continuity", "character", "progress", "ending", "format")
MODEL_REVIEW_SEVERITIES = ("hard", "major", "minor")
READABILITY_PROMPT_VERSION = "prompt.readability_review.v1"


def count_body(body: str) -> dict[str, Any]:
    """固定字数口径；不参考任何历史草稿的具体字数。"""
    text = str(body or "")
    return {
        "count_policy": COUNT_POLICY,
        "body_char_count": count_unicode_nonspace(text),
        "han_char_count": count_han(text),
    }


def _span(text: str, start: int, end: int) -> dict[str, Any]:
    return {"text": text[start:end], "start": start, "end": end}


class _Collector:
    def __init__(self, body: str) -> None:
        self.body = body
        self.findings: list[dict[str, Any]] = []

    def add(self, artifact_type: str, severity: str, start: int, end: int,
            explanation: str, fix: str, category: str = "format") -> None:
        if end <= start:
            return
        self.findings.append({
            "finding_id": f"ta-{len(self.findings) + 1:02d}",
            "checker": "program",
            "category": category,
            "artifact_type": artifact_type,
            "severity": severity,
            "status": "open",
            "evidence": [_span(self.body, start, end)],
            "constraint_or_memory_ids": [],
            "explanation": explanation,
            "suggested_minimal_fix": fix,
            "resolution_evidence": [],
        })


def _check_meta_brackets(c: _Collector) -> None:
    for match in _META_PAREN_RE.finditer(c.body):
        inner = match.group(1).strip()
        if inner not in META_PAREN_EXACT and not any(word in inner for word in META_PAREN_WORDS):
            continue
        c.add("editorial_meta", "hard", match.start(), match.end(),
              f"正文混入写给编辑的指令：{match.group(0)}",
              "按该位置的实际动作或细节重写这句，恢复成小说正文；只删括号会丢失内容，不算修复")


def _check_lines(c: _Collector) -> None:
    for match in re.finditer(r"[^\n]+", c.body):
        line = match.group(0)
        if not line.strip():
            continue
        start = match.start()
        art = _line_artifact(line)
        if art:
            artifact_type, explanation, fix = art
            c.add(artifact_type, "hard", start, match.end(), explanation, fix)


def _line_artifact(line: str) -> tuple[str, str, str] | None:
    if _MD_HEADING_RE.match(line):
        return ("outline_markup", "正文出现 Markdown 标题行，属于场幕提纲而非小说正文",
                "删除标题行并把该场内容写成连贯叙述")
    if _MD_BOLD_ONLY_RE.match(line):
        return ("outline_markup", "正文出现加粗独占行，属于提纲/标签",
                "把该行内容改写成人物动作或环境叙述")
    if _SCENE_LINE_RE.match(line):
        return ("outline_markup", "正文出现“场景/第N幕”式提纲行",
                "按该场目标重写为连续叙事，不保留提纲行")
    bullet = _BULLET_RE.match(line)
    if bullet and any(word in bullet.group(1) for word in _BULLET_HINT_WORDS):
        return ("outline_markup", "正文出现项目符号式情节提纲",
                "把该条提纲展开为正文事件，不留条目符号")
    if _STRUCT_LINE_RE.match(line):
        return ("editorial_meta", "正文出现分析/提纲/审校意见等编辑段",
                "删除编辑段，并把信息改写进正文情节")
    if _JSON_LINE_RE.match(line):
        return ("editorial_meta", "正文混入 JSON 结构或键值行",
                "删除结构行，恢复自然段小说正文")
    if _CHAPTER_HEADING_RE.match(line.lstrip("# ").strip()):
        return ("chapter_heading", "正文包含章标题行；章标题应在标题字段而不是正文",
                "把该行移出正文，或用正文内容承接该处")
    return None


def _check_sentences(c: _Collector) -> None:
    for match in _SENTENCE_RE.finditer(c.body):
        sentence = match.group(0)
        if not sentence.strip():
            continue
        for pattern in _SELF_COMMENTARY_RES:
            if pattern.search(sentence):
                c.add("self_commentary", "hard", match.start(), match.end(),
                      f"正文出现作者自评/总结句：{sentence.strip()[:36]}",
                      "删除自评句，把判断落实为可观察的动作、对话或细节")
                break


def _check_placeholders(c: _Collector) -> None:
    seen: set[tuple[int, int]] = set()
    for pattern in _PLACEHOLDER_RES:
        for match in pattern.finditer(c.body):
            key = (match.start(), match.end())
            if key in seen:
                continue
            seen.add(key)
            c.add("placeholder", "hard", match.start(), match.end(),
                  f"正文存在明确占位符：{match.group(0)}",
                  "补写该处实际内容；只删除占位符而缺少内容不算修复")


def _check_duplicate_paragraphs(c: _Collector) -> None:
    seen: dict[str, dict[str, Any]] = {}
    for match in re.finditer(r"[^\n]+(?:\n(?!\n)[^\n]+)*", c.body):
        text = match.group(0)
        norm = re.sub(r"[\s\u3000]", "", text)
        if len(norm) < PARAGRAPH_MIN_REPEAT_CHARS:
            continue
        if norm in seen:
            first = seen[norm]
            c.add("duplicate_paragraph", "major", match.start(), match.end(),
                  f"整段文字与前面的段落完全重复（首次在第 {first['start']} 字处）",
                  "合并重复段落，保留一次；如需强调，用新的动作或信息推进",
                  category="progress")
        else:
            seen[norm] = {"start": match.start(), "end": match.end()}


def check_text_artifacts(body: str) -> dict[str, Any]:
    """固定接口：检测正文外编辑痕迹并保留精确 span；无问题时 findings 为空。"""
    text = str(body or "")
    collector = _Collector(text)
    _check_meta_brackets(collector)
    _check_lines(collector)
    _check_sentences(collector)
    _check_placeholders(collector)
    _check_duplicate_paragraphs(collector)
    hard = sum(1 for f in collector.findings if f["severity"] == "hard")
    major = sum(1 for f in collector.findings if f["severity"] == "major")
    return {
        "findings": collector.findings,
        "counts": count_body(text),
        "hard": hard,
        "major": major,
        "ok": not collector.findings,
    }


# ---------------- T12：章级语义复核 ----------------


def _normalize_scenes(scenes: Any) -> list[dict[str, Any]]:
    if isinstance(scenes, dict):
        scenes = [scenes]
    out: list[dict[str, Any]] = []
    for index, scene in enumerate(scenes if isinstance(scenes, list) else []):
        if not isinstance(scene, dict):
            continue
        body = str(scene.get("body") or scene.get("text") or "")
        out.append({**scene, "scene_id": str(scene.get("scene_id") or f"sc-{index + 1:02d}"),
                    "body": body})
    if not out:
        raise AppError("VALIDATION_ERROR", stage="quality_review",
                       message="没有可复核的场景正文")
    return out


def _normalize_ledger(ledger: Any) -> list[dict[str, Any]]:
    raw = ledger.get("scenes") if isinstance(ledger, dict) else ledger
    out: list[dict[str, Any]] = []
    for scene in raw if isinstance(raw, list) else []:
        if hasattr(scene, "to_dict"):
            scene = scene.to_dict()
        if not isinstance(scene, dict):
            continue
        out.append({
            "scene_id": str(scene.get("scene_id") or ""),
            "status": str(scene.get("status") or "pending"),
            "completed_events": [e for e in scene.get("completed_events") or [] if isinstance(e, dict)],
            "knowledge_changes": [str(k) for k in scene.get("knowledge_changes") or []],
            "required_beats": [str(b) for b in scene.get("required_beats") or []],
            "goal": str(scene.get("goal") or ""),
        })
    return out


def _known_characters(memory: Any) -> tuple[set[str], set[str]]:
    names: set[str] = set()
    if isinstance(memory, dict):
        for item in memory.get("characters") or []:
            if not isinstance(item, dict):
                continue
            names.add(str(item.get("name") or ""))
            names.add(str(item.get("character_id") or ""))
            for alias in item.get("aliases") or []:
                names.add(str(alias))
    names.discard("")
    roles = {word for word in ROLE_WORDS if any(word == name or word in name for name in names)}
    return names, roles


def _sentence_subject(sentence: str, names: set[str]) -> str:
    hits = [(sentence.rfind(name), name) for name in names if name and name in sentence]
    if hits:
        return max(hits)[1]
    for word in ("顾客", "客人", "年轻人", "女人", "男人"):
        if word in sentence:
            return word
    return "他"


class _ReviewCollector:
    def __init__(self, scenes: list[dict[str, Any]]) -> None:
        self.scenes = scenes
        self.findings: list[dict[str, Any]] = []

    def add(self, category: str, severity: str, scene_id: str, start: int, end: int,
            check_kind: str, explanation: str, fix: str, ids: list[str] | None = None,
            status: str = "open", checker: str = "program") -> None:
        body = next((s["body"] for s in self.scenes if s["scene_id"] == scene_id), "")
        if end <= start:
            return
        self.findings.append({
            "finding_id": f"rv-{len(self.findings) + 1:02d}",
            "checker": checker,
            "category": category,
            "check_kind": check_kind,
            "severity": severity,
            "status": status,
            "evidence": [{"text": body[start:end], "start": start, "end": end,
                          "scene_id": scene_id}],
            "constraint_or_memory_ids": ids or [],
            "explanation": explanation,
            "suggested_minimal_fix": fix,
            "resolution_evidence": [],
        })


def _scan_arrivals(c: _ReviewCollector, names: set[str], brief: dict[str, Any],
                   ledger_entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    resets: list[dict[str, Any]] = []
    inside: dict[str, bool] = {}
    for entry in ledger_entries:
        for event in entry["completed_events"]:
            kind = str(event.get("event_type") or "")
            subject = str(event.get("subject_id") or "")
            if not subject:
                continue
            if kind in ("first_visit", "visit"):
                if inside.get(subject) and kind == "first_visit":
                    resets.append({"subject_id": subject, "scene_id": str(event.get("scene_id") or ""),
                                   "reason": "ledger 中同一主体无离开记录再次被记为初次到访"})
                inside[subject] = True
            elif kind == "leave":
                inside[subject] = False
    for scene in c.scenes:
        body = scene["body"]
        last_subject = "顾客" if "顾客" in body else "他"
        for match in _SENTENCE_RE.finditer(body):
            sentence = match.group(0)
            if not sentence.strip():
                continue
            if any(marker in sentence for marker in RECALL_MARKERS):
                continue  # 明确回忆不当作再次初次到访
            leave_match = LEAVE_RE.search(sentence)
            arrival = ARRIVAL_RE.search(sentence)
            subject = _sentence_subject(sentence, names)
            if subject in ("他", "她") and last_subject:
                subject = last_subject
            last_subject = subject
            if leave_match and (not arrival or leave_match.start() < arrival.start()):
                inside[subject] = False
            if not arrival:
                continue
            if inside.get(subject):
                start = match.start() + arrival.start()
                c.add("continuity", "hard", scene["scene_id"], start,
                      match.start() + arrival.end(), "event_reset",
                      f"{subject} 已在场且没有离开记录，又被写成再次到访/初次到访。",
                      "沿用已有的到访状态改写为场内动作或合理返回；合理返回必须先写离开",
                      _constraint_ids(brief, ("到访", "进店", "上门", "来到", "到店")))
                resets.append({"subject_id": subject, "scene_id": scene["scene_id"],
                               "reason": "正文再次写到达访但无离开记录"})
            inside[subject] = True
    return resets


def _constraint_ids(brief: Any, terms: tuple[str, ...]) -> list[str]:
    out = []
    if isinstance(brief, dict):
        for key in ("must_happen", "must_not_happen"):
            for item in brief.get(key) or []:
                if isinstance(item, dict) and any(
                        term in str(item.get("description") or "") for term in terms):
                    out.append(str(item.get("constraint_id") or ""))
    return [x for x in out if x]


def _scan_character_drift(c: _ReviewCollector, memory: Any, names: set[str],
                          roles: set[str]) -> list[dict[str, Any]]:
    drift: list[dict[str, Any]] = []
    unknown_counts: dict[str, int] = {}
    for scene in c.scenes:
        body = scene["body"]
        for word in ROLE_WORDS:
            if word in roles or word not in body:
                continue
            count = body.count(word)
            if not count:
                continue
            unknown_counts[word] = unknown_counts.get(word, 0) + count
            if count >= 2 or len(unknown_counts) >= 2:
                pos = body.find(word)
                if not any(f.get("check_kind") == "character_drift" for f in c.findings):
                    c.add("character", "hard", scene["scene_id"], pos, pos + len(word),
                          "character_drift",
                          f"正文使用未登记身份“{word}”，与已登记人物/角色不一致。",
                          "统一为已登记角色，或在记忆中先建立该人物再使用",
                          [scene["scene_id"]])
                    drift.append({"role": word, "scene_id": scene["scene_id"]})
        for pattern in (RELATION_CLAIM_RE, RELATION_BE_RE):
            for match in pattern.finditer(body):
                relation = match.group(0)
                if _relation_known(relation, memory, names):
                    continue
                c.add("character", "hard", scene["scene_id"], match.start(), match.end(),
                      "relationship_drift",
                      f"正文临时建立未确认的亲属/身份关系：{relation}",
                      "删除或改为已确认关系；如确需新增关系，先在记忆中获得授权",
                      [scene["scene_id"]])
                drift.append({"relation": relation, "scene_id": scene["scene_id"]})
    return drift


def _relation_known(claim: str, memory: Any, names: set[str]) -> bool:
    text = json_dumps(memory) if isinstance(memory, (dict, list)) else str(memory or "")
    if claim and claim in text:
        return True
    relation = next((w for w in RELATION_WORDS if w in claim), "")
    if not relation:
        return False
    people = [name for name in names if name in claim]
    return bool(people) and relation in text and all(name in text for name in people)


def _change_count(scenes: list[dict[str, Any]], ledger_entries: list[dict[str, Any]]) -> int:
    count = 0
    for entry in ledger_entries:
        count += len(entry["completed_events"]) + len(entry["knowledge_changes"])
        if entry["status"] == "done":
            count += 1
    for scene in scenes:
        observed = scene.get("observed_end_state") if isinstance(scene, dict) else None
        if isinstance(observed, dict):
            count += len(observed.get("events") or []) + len(observed.get("knowledge_changes") or [])
        count += sum(1 for r in scene.get("beat_results") or []
                     if isinstance(r, dict) and r.get("status") == "met")
    return count


def _check_progress(c: _ReviewCollector, scenes: list[dict[str, Any]],
                    ledger_entries: list[dict[str, Any]]) -> tuple[int, str]:
    total = sum(count_unicode_nonspace(s["body"]) for s in scenes)
    changes = _change_count(scenes, ledger_entries)
    text_changes = sum(
        len(ARRIVAL_RE.findall(s["body"])) + len(LEAVE_RE.findall(s["body"]))
        + sum(s["body"].count(marker) for marker in TEXT_PROGRESS_MARKERS)
        for s in scenes)
    changes = max(changes, text_changes)
    if changes:
        if total < NO_PROGRESS_MIN_CHARS:
            return changes, f"正文仅 {total} 字，但存在 {changes} 处事件/知识/状态变化，按理由通过。"
        return changes, ""
    if total >= NO_PROGRESS_MIN_CHARS:
        last = scenes[-1]
        body = last["body"]
        start = max(0, len(body) - 60)
        c.add("progress", "hard", last["scene_id"], start, len(body), "no_progress",
              f"正文 {total} 字却没有事件、知识或状态变化，只有气氛/重复描述。",
              "加入能改变信息、位置或关系的行动，不以气氛句凑字数",
              [s["scene_id"] for s in scenes])
        return 0, f"正文 {total} 字无推进"
    return 0, f"正文仅 {total} 字且无变化，推进无法确认"


def _check_ending(c: _ReviewCollector, ledger_entries: list[dict[str, Any]]) -> None:
    if not ledger_entries:
        return
    last = ledger_entries[-1]
    if last["status"] != "done":
        scene = next((s for s in c.scenes if s["scene_id"] == last["scene_id"]), c.scenes[-1])
        body = scene["body"]
        c.add("ending", "major", scene["scene_id"], max(0, len(body) - 60), len(body),
              "chapter_ending_unfinished",
              f"章末场景 {last['scene_id']} 仍为 {last['status']}，章尾未收束。",
              "把最后一场写完并落在本章可停处，不提前写下一章",
              [last["scene_id"]])


def _scan_artifacts(c: _ReviewCollector) -> None:
    for scene in c.scenes:
        for hit in check_text_artifacts(scene["body"])["findings"]:
            ev = hit["evidence"][0]
            c.add("format", hit["severity"], scene["scene_id"], ev["start"], ev["end"],
                  str(hit.get("artifact_type") or "editorial_meta"),
                  hit["explanation"], hit["suggested_minimal_fix"],
                  [scene["scene_id"]])


def _validate_model_review(raw: Any) -> list[dict[str, Any]] | None:
    if not isinstance(raw, dict):
        return None
    findings = raw.get("findings")
    if findings is None:
        findings = []
    if not isinstance(findings, list):
        return None
    out = []
    for item in findings:
        if not isinstance(item, dict):
            return None
        category = str(item.get("category") or "")
        severity = str(item.get("severity") or "")
        if category not in MODEL_REVIEW_CATEGORIES or severity not in MODEL_REVIEW_SEVERITIES:
            return None
        evidence = item.get("evidence") or []
        if isinstance(evidence, dict):
            evidence = [evidence]
        if not isinstance(evidence, list):
            return None
        out.append({**item, "evidence": evidence})
    return out


def _locate_in_scenes(scenes: list[dict[str, Any]], text: str) -> tuple[str, int, int] | None:
    quote = str(text or "")
    if len("".join(quote.split())) < 4:
        return None
    for scene in scenes:
        pos = scene["body"].find(quote)
        if pos >= 0:
            return scene["scene_id"], pos, pos + len(quote)
    return None


def _apply_model_review(c: _ReviewCollector, raw_findings: list[dict[str, Any]],
                        dimensions: dict[str, str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in raw_findings:
        category = str(item["category"])
        severity = str(item["severity"])
        explanation = str(item.get("explanation") or "")
        fix = str(item.get("suggested_minimal_fix") or "")
        located = None
        for ev in item.get("evidence") or []:
            text = ev.get("text") if isinstance(ev, dict) else ev
            located = _locate_in_scenes(c.scenes, str(text or ""))
            if located:
                break
        if located:
            scene_id, start, end = located
            status = "open"
            c.add(category, severity, scene_id, start, end, "model_review",
                  explanation, fix or "按证据改写该处，不删除证据所在的情节",
                  checker="model")
            if severity in ("hard", "major") and category in dimensions:
                dimensions[category] = "fail"
        else:
            status = "unknown" if severity in ("hard", "major") else "open"
            if category in dimensions and dimensions.get(category) == "pass" \
                    and status == "unknown":
                dimensions[category] = "unknown"
            c.findings.append({
                "finding_id": f"rv-{len(c.findings) + 1:02d}", "checker": "model",
                "category": category, "check_kind": "model_review", "severity": severity,
                "status": status, "evidence": [], "constraint_or_memory_ids": [],
                "explanation": (explanation + "（模型未给出可定位正文证据，按 unknown 处理）").strip(),
                "suggested_minimal_fix": fix, "resolution_evidence": [],
            })
        out.append({"category": category, "severity": severity,
                    "status": "located" if located else "unknown"})
    return out


def _run_model_review(model_review: Any, scenes: list[dict[str, Any]],
                      ledger_entries: list[dict[str, Any]], brief: dict[str, Any],
                      memory: Any, program_findings: list[dict[str, Any]],
                      collector: _ReviewCollector,
                      dimensions: dict[str, str]) -> dict[str, Any]:
    batches = [scenes[i:i + 3] for i in range(0, len(scenes), 3)]
    calls = 0
    repairs = 0
    responses: list[dict[str, Any]] = []
    for batch in batches:
        base = {
            "prompt_version": READABILITY_PROMPT_VERSION,
            "scenes": [{"scene_id": s["scene_id"], "body": s["body"]} for s in batch],
            "ledger": [{"scene_id": e["scene_id"], "status": e["status"],
                        "completed_events": e["completed_events"],
                        "knowledge_changes": e["knowledge_changes"]} for e in ledger_entries],
            "brief": brief, "memory": memory,
            "program_findings": program_findings,
        }
        raw = model_review(dict(base))
        calls += 1
        parsed = _validate_model_review(raw)
        if parsed is None:
            repairs += 1
            raw = model_review({**base, "schema_correction": {
                "message": "只返回 {findings:[{category,severity,evidence:[{text}],explanation,"
                           "suggested_minimal_fix}]}；category 取 continuity/character/progress/"
                           "ending/format，severity 取 hard/major/minor；evidence.text 原样取自正文。"}})
            calls += 1
            parsed = _validate_model_review(raw)
            if parsed is None:
                raise AppError("MODEL_SCHEMA_INVALID", stage="quality_review",
                               message="可读性复核报告格式不合法，最多修复一次后仍失败。",
                               detail={"prompt_version": READABILITY_PROMPT_VERSION,
                                       "format_repairs": repairs,
                                       "recovery": "按 schema_correction 只修格式后重试一次"})
        applied = _apply_model_review(collector, parsed, dimensions)
        responses.append({"scene_ids": [s["scene_id"] for s in batch],
                          "findings": len(parsed), "applied": applied,
                          "repair_used": repairs > 0})
    return {"used": True, "model_id": str((memory or {}).get("model_id")
                                          if isinstance(memory, dict) else "") or "unspecified",
            "prompt_version": READABILITY_PROMPT_VERSION, "batches": len(batches),
            "calls": calls, "format_repairs": repairs, "responses": responses}


def review_chapter(scenes: Any, ledger: Any, brief: dict[str, Any], memory: Any,
                   *, model_review: Any = None) -> dict[str, Any]:
    """固定接口：章级可读性复核；程序证据决定硬问题，模型不能覆盖。

    model_review 为可选注入点（payload->dict），仅补充有正文证据的问题；
    不提供时只做程序语义检查，并在报告里明确 model.used=false。
    """
    scene_items = _normalize_scenes(scenes)
    ledger_entries = _normalize_ledger(ledger)
    names, roles = _known_characters(memory)
    collector = _ReviewCollector(scene_items)
    resets = _scan_arrivals(collector, names, brief, ledger_entries)
    drift = _scan_character_drift(collector, memory, names, roles)
    _scan_artifacts(collector)
    dimensions = {"continuity": "fail" if resets else "pass",
                  "character": "fail" if drift else "pass",
                  "progress": "pass", "ending": "pass", "format": "pass"}
    changes, progress_note = _check_progress(collector, scene_items, ledger_entries)
    if any(f["check_kind"] == "no_progress" for f in collector.findings):
        dimensions["progress"] = "fail"
    elif not changes and not progress_note.endswith("按理由通过。") and "无法确认" in progress_note:
        dimensions["progress"] = "unknown"
    _check_ending(collector, ledger_entries)
    if any(f["check_kind"] == "chapter_ending_unfinished" for f in collector.findings):
        dimensions["ending"] = "fail"
    if any(f["category"] == "format" for f in collector.findings):
        dimensions["format"] = "fail"
    model_info: dict[str, Any] = {"used": False, "model_id": "", "prompt_version": "",
                                  "batches": 0, "calls": 0, "format_repairs": 0, "responses": []}
    if callable(model_review):
        model_info.update(_run_model_review(model_review, scene_items, ledger_entries, brief,
                                            memory, collector.findings, collector, dimensions))
    notes = [progress_note] if progress_note else []
    hard = sum(1 for f in collector.findings if f["severity"] == "hard" and f["status"] == "open")
    major = sum(1 for f in collector.findings if f["severity"] == "major" and f["status"] == "open")
    passed = (not hard and not major and all(value not in ("fail", "unknown")
                                             for value in dimensions.values()))
    body_hash = sha256_text("\n\n".join(s["body"] for s in scene_items))
    return {
        "report_id": f"rr-{body_hash[:12]}",
        "findings": collector.findings,
        "dimensions": dimensions,
        "scenes_checked": [s["scene_id"] for s in scene_items],
        "counts": count_body("\n\n".join(s["body"] for s in scene_items)),
        "changes": changes,
        "model": model_info,
        "notes": notes,
        "hard": hard, "major": major, "passed": passed,
        "body_hash": body_hash,
    }
