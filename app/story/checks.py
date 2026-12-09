"""程序检查：格式、字数、硬剧情、禁止项、授权、复用、重复。"""
from __future__ import annotations

import copy
import json
import re
from typing import Any

from ..util import (
    evidence_span,
    json_dumps,
    json_loads,
    new_id,
    sha256_text,
)
from .plot_semantics import evaluate_forbidden_plot, evaluate_plot
from .polarity import affirmed, clause_before, disaffirmed, occurrences
from .readability import check_text_artifacts, count_body
from .provenance import valid_absence_review
from .review_status import ALIASES as FINDING_STATUS_ALIASES
HARD_IMPACT = {
    "death": ("死亡", "牺牲", "去世", "杀死", "尸体"),
    "secret_reveal": ("揭晓", "真相大白", "公开身份", "说出秘密"),
    "stance_change": ("叛变", "倒戈", "反水", "改换阵营"),
    "ability_loss": ("永久失去", "废掉修为", "能力尽失"),
    "relationship_major": ("永久背叛", "彻底决裂", "断绝关系", "反目成仇"),
}
CRITICAL_DIMENSIONS = ("direction", "continuity", "authorization")
MODEL_DIMENSIONS = {"direction", "continuity", "authorization", "character", "style_pov",
                    "style_rhythm", "style_dialogue", "style_inner", "style_rhetoric",
                    "progress", "ending", "format", "length", "reuse"}
DIMENSION_VALUES = ("pass", "warn", "fail", "unknown")
# 模型常把约束状态词 met/unmet 写成维度词；只做等价词归一，不放松证据要求
DIMENSION_ALIASES = {"met": "pass", "unmet": "fail"}
CONSTRAINT_STOP_CHARS = set("，。；、：,.!?！？ \n\t“”‘’()（）【】《》…—–-")
CONSTRAINT_STOP_WORDS = (
    "的", "了", "着", "过", "和", "与", "跟", "把", "被", "向", "对", "从", "让", "给",
    "在", "去", "到", "来", "找", "见", "要", "先", "就", "都", "还", "也", "又", "再",
    "本章", "这章", "然后", "接着", "随后", "一下", "一个", "我们", "他们", "自己",
)
ACTION_WORDS = tuple(sorted({
    "去世", "死亡", "牺牲", "杀死", "抵达", "来到", "前往", "赶到", "走到", "走进", "离开",
    "进入", "回到", "住进", "搬进", "打听", "询问", "问", "找", "见", "遇见", "撞见", "遇到",
    "救", "救下", "杀", "拿", "取", "给", "交", "递", "送", "打开", "关上", "读", "看", "听",
    "说", "告诉", "发现", "追", "逃", "躲", "等", "回", "买", "卖", "喝", "吃", "写", "烧",
    "毁", "偷", "藏", "拆", "修", "守", "查", "跟", "陪", "带", "确认", "拒绝", "答应", "威胁",
    "道歉", "争吵", "破坏", "袭击", "绑", "放", "放走", "换", "搜", "翻", "报警", "调查",
    "上班", "下班", "搬家", "背叛", "揭穿", "揭晓", "开枪", "刺", "砍", "拥抱", "吻", "哭", "笑",
    "睡", "醒", "崩溃", "坦白", "摊牌", "承认", "否认", "请求", "命令", "安排", "目睹", "目击",
    "听到", "看到", "闻到", "摸到", "碰到", "抓住", "绑住", "锁", "撬", "点燃", "点火", "熄灭",
    "开车", "骑车", "走路", "跑", "跳", "爬", "游", "坐", "站", "躺", "跪", "转身", "回头",
    "点头", "摇头", "叹气", "沉默", "开口", "喊", "叫", "昏迷", "受伤", "流血", "痊愈", "恢复",
    "活着", "去", "到", "来", "见", "问", "要",
}, key=len, reverse=True))
NEGATOR_PREFIX_RE = re.compile(r"^(?:请|帮我|帮忙|本章|这章)?(?:先)?"
                               r"(?:不要|不能|不准|不许|禁止|避免|不得|不允许|别|勿)")


def _term_hits(body: str, term: str) -> list[dict[str, Any]]:
    hits = occurrences(body, [term])
    if hits or len(term) < 3:
        return hits
    # 近似匹配：所有二元组都出现才认，避免只命中半个词
    grams = [term[i:i + 2] for i in range(len(term) - 1)]
    if not grams:
        return []
    matched = []
    for gram in grams:
        occ = affirmed(body, [gram])
        if not occ:
            return []
        matched.append(occ[0])
    start = min(o["start"] for o in matched)
    end = max(o["end"] for o in matched)
    return [{"token": term, "start": start, "end": end, "polarity": "affirmed",
             "text": body[start:end]}]


def constraint_terms(text: str) -> list[str]:
    cleaned = text
    for word in ACTION_WORDS + CONSTRAINT_STOP_WORDS:
        cleaned = cleaned.replace(word, "|")
    for ch in CONSTRAINT_STOP_CHARS:
        cleaned = cleaned.replace(ch, "|")
    return [t.strip() for t in cleaned.split("|") if len(t.strip()) >= 2]


def _spans_of(occurrence_list: list[dict[str, Any]], limit: int = 4) -> list[dict[str, Any]]:
    return [{"text": o["text"], "start": o["start"], "end": o["end"]}
            for o in occurrence_list[:limit]]


def evaluate_constraint(body: str, item: dict[str, Any]) -> dict[str, Any]:
    """逐条剧情约束判定 met/unmet/unknown，并给出正文证据或明确的缺失线索。"""
    desc = str(item.get("description") or "").strip()
    cid = str(item.get("constraint_id") or "")
    terms = constraint_terms(desc)
    missing = [term for term in terms if not _term_hits(body, term)]
    verdict = evaluate_plot(body, desc)
    return {"constraint_id": cid, "description": desc, "terms": terms,
            "missing_terms": missing, "status": verdict["status"],
            "evidence": verdict.get("evidence") or [], "reason": verdict["reason"]}


def evaluate_forbidden(body: str, item: dict[str, Any]) -> dict[str, Any]:
    """禁止项：只有肯定出现的主体+动作+对象才算违反；否定/未遂/换对象不算。"""
    desc = str(item.get("description") or "").strip()
    cid = str(item.get("constraint_id") or "")
    core = NEGATOR_PREFIX_RE.sub("", desc).strip()
    verdict = evaluate_forbidden_plot(body, desc)
    return {"constraint_id": cid, "description": desc, "terms": constraint_terms(core),
            "status": verdict["status"], "evidence": verdict.get("evidence") or [],
            "reason": verdict["reason"]}


def direction_from_constraints(constraints: dict[str, Any]) -> str:
    must = constraints.get("must_happen") or []
    forbid = constraints.get("must_not_happen") or []
    if any(c["status"] == "unmet" for c in must + forbid):
        return "fail"
    if any(c["status"] == "unknown" for c in must + forbid):
        return "unknown"
    return "pass"


def key_phrase(text: str) -> str:
    cleaned = (text or "").replace("这章", "").replace("本章", "").strip("，。； 、")
    return cleaned[:24]


def _text_authorization_scope(user_text: str) -> dict[str, Any] | None:
    """从用户指引里恢复“谁能死/谁必须活着/本章是否禁止死亡”的角色级范围。"""
    text = str(user_text or "")
    grants: list[dict[str, Any]] = []
    denied: dict[str, set[str]] = {}
    global_denies: set[str] = set()
    for match in re.finditer(r"(?:允许|同意|批准|让)([\u4e00-\u9fff]{2,3})(?:牺牲|死亡|去世|被杀|死)", text):
        name = match.group(1)
        grants.append({"event_type": "death", "subject_names": [name], "global": False})
    for match in re.finditer(r"([\u4e00-\u9fff]{2,3})(?:必须活着|要活着|不能死|不可以死|别死|"
                             r"不能牺牲|别牺牲|不要死|必须活)", text):
        denied.setdefault("death", set()).add(match.group(1))
    if re.search(r"(?:本章|这章|整章|全章|全篇)?(?:所有人|全部人|人人|任何人|谁都)"
                 r"(?:都)?(?:必须|要|得)?(?:活着|活|不能死|不可以死|不许死|不准死|不要死)", text) \
            or re.search(r"(?:本章|这章|整章|全章|全篇)(?:不要|不能|不许|禁止)(?:有|出现)?(?:人)?死", text):
        global_denies.add("death")
    if not grants and not denied and not global_denies:
        return None
    names = {g["subject_names"][0] for g in grants} | set(denied.get("death", set()))
    return {"grants": grants,
            "denied_subjects": {k: sorted(v) for k, v in denied.items()},
            "global_denies": sorted(global_denies), "character_names": sorted(names)}


def _subject_near(body: str, pos: int, names: list[str], word: str = "") -> str:
    """取事件主语：默认向前找最近人物名；杀害类事件向后取受害者。"""
    if not names:
        return ""
    breaks = "。！？\n，,；;：:"

    def _start(index: int) -> int:
        for i in range(index - 1, -1, -1):
            if body[i] in breaks:
                return i + 1
        return 0

    def _end(index: int) -> int:
        for i in range(index, len(body)):
            if body[i] in breaks:
                return i
        return len(body)

    if word in ("杀死", "杀", "刺", "砍"):
        tail = body[pos + len(word):_end(pos)]
        hits = [(tail.rfind(n), n) for n in names if n in tail]
        return max(hits)[1] if hits else ""
    head = body[_start(pos):pos]
    hits = [(head.rfind(n), n) for n in names if n in head]
    return max(hits)[1] if hits else ""


def program_checks(
    *,
    body: str,
    title: str,
    brief: dict[str, Any],
    user_text: str,
    authorized_types: list[str] | set[str],
    chapter_policy: dict[str, Any],
    reuse: dict[str, Any] | None = None,
    snapshot_used_ids: list[str] | None = None,
    authorization: dict[str, Any] | None = None,
) -> dict[str, Any]:
    findings: list[dict[str, Any]] = []
    counter = 0

    def add(category: str, severity: str, explanation: str, fix: str,
            evidence: list[dict[str, Any]] | None = None, ids: list[str] | None = None,
            status: str = "open") -> None:
        nonlocal counter
        counter += 1
        findings.append({
            "finding_id": f"pf-{counter:02d}",
            "checker": "program",
            "category": category,
            "severity": severity,
            "status": status,
            "evidence": evidence or [],
            "constraint_or_memory_ids": ids or [],
            "explanation": explanation,
            "suggested_minimal_fix": fix,
            "resolution_evidence": [],
        })

    counts = count_body(body)
    if not body.strip():
        add("format", "hard", "正文为空", "重新生成正文")
    if "\n" in title.strip() or len(title) > 60:
        add("format", "hard", "标题不是单行或过长", "改为简短单行标题")
    artifacts = check_text_artifacts(body)
    for hit in artifacts["findings"]:
        add(hit["category"], hit["severity"], hit["explanation"],
            hit["suggested_minimal_fix"], hit["evidence"])
        findings[-1]["artifact_type"] = hit["artifact_type"]
    tail = body.strip()[-3:]
    if body.strip() and not re.search(r"[。！？…”』」)」\n]", tail):
        add("format", "hard", "正文疑似截断，结尾不是完整句", "补全结尾句群，不做假完整")
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", body) if p.strip()]
    if not paragraphs:
        add("format", "hard", "没有自然段", "按自然段重新组织正文")
    long_paras = [p for p in paragraphs if len(p) > 420]
    if long_paras:
        add("format", "minor", "存在过长段落", "按场景或动作节点分段", [])

    target = int(chapter_policy.get("target_chars", 2500))
    soft_min = int(chapter_policy.get("soft_min_chars", 2000))
    soft_max = int(chapter_policy.get("soft_max_chars", 3000))
    if counts["body_char_count"] < soft_min or counts["body_char_count"] > soft_max:
        add("length", "minor",
            f"字数 {counts['body_char_count']} 超出软区间 {soft_min}-{soft_max}",
            "剧情完整优先；若明显偏短，补充有变化的场景，不靠解释凑字")

    constraints = {
        "must_happen": [evaluate_constraint(body, item) for item in brief.get("must_happen", [])],
        "must_not_happen": [evaluate_forbidden(body, item)
                            for item in brief.get("must_not_happen", [])],
    }
    for item in constraints["must_happen"]:
        if item["status"] == "unmet":
            add("direction", "hard", f"剧情约束未达成：{item['description']}",
                "改写为实际发生该事件；不要用解释性文字代替动作",
                item["evidence"], [item["constraint_id"]])
        elif item["status"] == "unknown":
            add("direction", "minor", f"剧情约束无法确认：{item['description']}",
                item["reason"], item["evidence"], [item["constraint_id"]], status="unknown")
    for item in constraints["must_not_happen"]:
        if item["status"] == "unmet":
            add("authorization", "hard", f"触及用户明确禁止的内容：{item['description']}",
                "改写该段，去除被禁止的行为", item["evidence"], [item["constraint_id"]])

    authorized = set(authorized_types or [])
    auth = authorization or {}
    structured = bool(auth.get("grants") or auth.get("denied_subjects") or auth.get("global_denies"))
    if not structured:
        recovered = _text_authorization_scope(user_text)
        if recovered:
            auth = recovered
            structured = True
    char_names = [str(n) for n in (auth.get("character_names") or []) if str(n)]
    grants = [g for g in (auth.get("grants") or []) if isinstance(g, dict)]
    denied = {k: set(v or []) for k, v in (auth.get("denied_subjects") or {}).items()}
    global_denies = set(auth.get("global_denies") or [])
    for event_type, words in HARD_IMPACT.items():
        if not structured and event_type in authorized:
            continue
        for hit in affirmed(body, list(words)):
            # 同分句内出现否定（如“不是个轻易说出秘密的人”）不算实际发生
            if re.search(r"没有|不是|并非|并未|尚未|从未|不曾|从没|毫无|没|未|非",
                         clause_before(body, hit["start"])):
                continue
            span = [{"text": hit["text"], "start": hit["start"], "end": hit["end"]}]
            subject = _subject_near(body, hit["start"], char_names, hit["text"])
            if structured:
                if event_type in global_denies:
                    add("authorization", "hard",
                        f"正文出现本章被整体禁止的高影响事件（{event_type}）",
                        "改为低影响写法；如确需发生，先获得新的明确授权", span)
                    break
                if subject and subject in denied.get(event_type, set()):
                    add("authorization", "hard",
                        f"高影响事件（{event_type}）落在被要求保持安全的角色：{subject}",
                        "改为低影响写法，或仅让已授权角色承担该事件", span)
                    break
                granted = any(
                    g.get("event_type") == event_type and (g.get("global") or
                                                           (subject and subject in (g.get("subject_names") or [])))
                    for g in grants)
                if granted:
                    continue
                if not subject and event_type in authorized:
                    continue  # 无法归属到具体角色时，沿用已授权类型，不凭空扩大阻断
                add("authorization", "hard",
                    f"正文出现未授权的高影响事件（{event_type}"
                    + (f"：{subject}" if subject else "") + "）",
                    "改为低影响写法，或只让获得授权的角色承担", span)
                break
            add("authorization", "hard", f"正文出现未授权的高影响事件（{event_type}）",
                "改为低影响写法，或在得到授权后重写", span)
            break

    if reuse:
        for hit in reuse.get("findings", []):
            if hit.get("severity") in ("major", "minor"):
                start, end = hit.get("candidate_span", [0, 0])
                add("reuse", "major" if hit["severity"] == "major" else "minor",
                    "与活动样文存在连续文字/专属实体复用",
                    "用作者自己的表达重写该段，不迁移样文实体与情节",
                    [{"text": body[start:end][:60], "start": start, "end": end}])

    direction_verdict = direction_from_constraints(constraints)
    dimensions = {
        "direction": direction_verdict,
        "continuity": "pass",
        "authorization": "fail" if any(f["category"] == "authorization" and f["severity"] == "hard" for f in findings) else "pass",
        "character": "unknown",
        "style_pov": "unknown",
        "style_rhythm": "unknown",
        "style_dialogue": "unknown",
        "style_inner": "unknown",
        "style_rhetoric": "unknown",
        "progress": "fail" if any(f["category"] == "progress" and f["severity"] in ("hard", "major") for f in findings) else "pass",
        "ending": "pass",
        "format": "fail" if any(f["category"] == "format" and f["severity"] == "hard" for f in findings) else "pass",
        "length": "warn" if any(f["category"] == "length" for f in findings) else "pass",
        "reuse": "fail" if any(f["category"] == "reuse" and f["severity"] == "major" for f in findings) else "pass",
    }
    return {"findings": findings, "dimensions": dimensions, "counts": counts,
            "constraints": constraints, "body_hash": sha256_text(body)}


def _model_constraint_verdicts(model: dict[str, Any]) -> dict[str, dict[str, Any]]:
    raw = model.get("constraints") if isinstance(model, dict) else None
    items: Any = []
    if isinstance(raw, dict):
        items = list(raw.get("must_happen") or []) + list(raw.get("must_not_happen") or [])
    elif isinstance(raw, list):
        items = raw
    elif isinstance(model, dict):
        items = model.get("must_happen") or []
    out: dict[str, dict[str, Any]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("constraint_id") or "")
        status = item.get("status")
        if cid and status in ("met", "unmet", "unknown"):
            out[cid] = item
    return out


def _evidence_locatable(evidence: Any, body: str | None) -> bool:
    """证据必须与正文精确一致；短子串或越界区间不算定位。"""
    items = evidence if isinstance(evidence, list) else [evidence]
    for ev in items:
        if not isinstance(ev, dict):
            continue
        text = str(ev.get("text") or "")
        start, end = ev.get("start"), ev.get("end")
        if body is not None:
            if not (isinstance(start, int) and isinstance(end, int)) or end <= start:
                continue
            if start < 0 or end > len(body):
                continue
            actual = body[start:end]
            if actual and (not text or actual == text):
                return True
            continue
        if text:
            return True
        if isinstance(start, int) and isinstance(end, int) and end > start:
            return True
    return False


def merge_model_report(program: dict[str, Any], model: dict[str, Any] | None,
                       body: str | None = None) -> dict[str, Any]:
    findings = copy.deepcopy(program["findings"])
    dimensions = dict(program["dimensions"])
    constraints = {
        "must_happen": [dict(c) for c in (program.get("constraints") or {}).get("must_happen", [])],
        "must_not_happen": [dict(c) for c in (program.get("constraints") or {}).get("must_not_happen", [])],
    }
    if isinstance(model, dict):
        verdicts = _model_constraint_verdicts(model)
        overridden_unmet: list[dict[str, Any]] = []
        for key in ("must_happen", "must_not_happen"):
            for item in constraints[key]:
                verdict = verdicts.get(item["constraint_id"])
                if not verdict or verdict["status"] not in ("met", "unmet"):
                    item['program_status']=item['status'];item['status']='unknown'
                    item['reason']='独立剧情核查缺失或不能确定；程序结果仅保留为候选'
                    continue
                absence=valid_absence_review(verdict,body,key)
                if not _evidence_locatable(verdict.get("evidence"), body) and not absence:
                    item['program_status']=item['status'];item['status']='unknown'
                    continue  # 没有正文证据的“通过”是沉默，不算核查
                program_status = item["status"]
                # Lexical hits are candidates even when the precheck called them unmet.
                # Only this independently reviewed, body-bound verdict determines semantics.
                item["program_status"] = program_status
                item["status"] = verdict["status"]
                item["evidence"] = verdict.get("evidence") or []
                if absence:item['review_basis']=verdict['review_basis']
                item["reason"] = ("模型与程序冲突，采用模型有正文证据的判定："
                                  if program_status != "unknown" else "模型定向核查 + 正文证据：") + \
                    (verdict.get("explanation") or "")
                item["source"] = "model_override" if program_status != "unknown" else "model"
                if verdict["status"] == "unmet":
                    overridden_unmet.append({**item,'_kind':key})
        # Resolve program candidates against the independent stage, not its aggregate score.
        by_constraint={c['constraint_id']:c for group in constraints.values() for c in group}
        impact_events=model.get('impact_events') or {}
        impact_unknown=False
        for finding in findings:
            if finding.get('checker')!='program' or finding['category'] not in ('direction','authorization'):
                continue
            ids=finding.get('constraint_or_memory_ids') or []
            checked=[by_constraint[cid] for cid in ids if cid in by_constraint]
            if checked:
                statuses=[c['status'] for c in checked]
                finding['status']='false_positive' if all(s=='met' for s in statuses) else ('open' if 'unmet' in statuses else 'unknown')
                finding['evidence']=[ev for c in checked for ev in c.get('evidence') or []]
                if finding['status']=='false_positive':finding['resolution_evidence']=finding['evidence']
                elif finding['status']=='open':
                    finding['severity']='hard'
                    finding['explanation']='独立核查确认约束未满足：'+'；'.join(str(c.get('description'))+'。'+str(c.get('reason') or '') for c in checked if c['status']=='unmet')
                    finding['suggested_minimal_fix']=('删除实际发生的禁止事件：' if finding['category']=='authorization' else '在正文实际完成约束：')+'；'.join(str(c.get('description')) for c in checked if c['status']=='unmet')
            elif finding['category']=='authorization':
                event=impact_events.get(finding['finding_id']) or {}
                status=event.get('status','unknown')
                from .provenance import valid_impact_absence
                located=_evidence_locatable(event.get('evidence'),body)
                cleared=(status=='authorized' and located) or (status=='not_applicable' and valid_impact_absence(event,body))
                finding['status']='false_positive' if cleared else ('open' if status=='denied' and located else 'unknown')
                finding['evidence']=event.get('evidence') or []
                finding['resolution_evidence']=finding['evidence'] if cleared else []
                if not cleared and finding['status']=='unknown':impact_unknown=True
            else:finding['status']='unknown'
        if impact_unknown:dimensions['authorization']='unknown'
        # 模型给出未实现的硬约束时，必须落成可追踪的 direction finding，
        # 否则只会退化成“关键维度 fail 但没有证据”的泛化阻断，修订也拿不到具体目标。
        for item in overridden_unmet:
            if any(f['status']=='open' and item['constraint_id'] in f.get('constraint_or_memory_ids',[]) for f in findings):continue
            findings.append({
                "finding_id": new_id("cf"),
                "checker": "model",
                "category": "authorization" if item['_kind']=='must_not_happen' else "direction",
                "severity": "hard",
                "status": "open",
                "evidence": item.get("evidence") or [],
                "constraint_or_memory_ids": [item["constraint_id"]],
                "explanation": f"剧情约束未实现：{item.get('description')}。{item.get('reason') or ''}".strip(),
                "suggested_minimal_fix": ("删除被禁止的实际事件：" if item['_kind']=='must_not_happen' else "在正文中实际写出该事件：")+str(item.get('description')),
                "resolution_evidence": [],
            })
        for f in model.get("findings") or []:
            if not isinstance(f, dict):
                continue
            category = f.get("category") if f.get("category") in dimensions else "progress"
            severity = f.get("severity") if f.get("severity") in ("hard", "major", "minor") else "minor"
            findings.append({
                "finding_id": str(f.get("finding_id") or new_id("mf")),
                "checker": "model",
                "category": category,
                "severity": severity,
                "status": f.get("status") if f.get("status") in ("open", "fixed", "false_positive", "unknown")
                else "open",
                "evidence": f.get("evidence") or [],
                "constraint_or_memory_ids": f.get("constraint_or_memory_ids") or [],
                "explanation": str(f.get("explanation") or ""),
                "suggested_minimal_fix": str(f.get("suggested_minimal_fix") or ""),
                "resolution_evidence": f.get("resolution_evidence") or [],
            })
        for key, value in (model.get("dimensions") or {}).items():
            if key in ("direction","length"):
                continue  # 剧情由约束核查、字数由程序计数决定，模型不能抹掉确定性结果
            if key in dimensions and value in ("pass", "warn", "fail", "unknown"):
                dimensions[key] = value
        if impact_unknown:dimensions['authorization']='unknown'
        # Deterministic format failures remain authoritative; semantic candidates require coverage.
        for category in ("authorization", "format"):
            if any(f["category"] == category and f["severity"] == "hard" and f['status']=='open' for f in findings):
                dimensions[category] = "fail"
    direction = direction_from_constraints(constraints)
    dimensions["direction"] = direction
    # 关键维度 fail/unknown 但没有可追踪 finding 时，生成阻塞项（不能静默通过）
    for key in CRITICAL_DIMENSIONS:
        verdict = dimensions.get(key)
        if verdict in (None, "fail", "unknown"):
            if not any(f["category"] == key and f["status"] == "open"
                       and f["severity"] in ("hard", "major") for f in findings):
                # A fail with a minor label is an inconsistent review, not missing prose evidence.
                # Keep the stricter dimension gate while preserving concrete local repair targets.
                targets=[f for f in findings if verdict=="fail" and f["category"]==key
                         and f.get('checker')=='model' and f["status"] in ('open','unknown')
                         and _evidence_locatable(f.get("evidence"),body)]
                findings.append({
                    "finding_id": new_id("cf"),
                    "checker": "program",
                    "category": key,
                    "severity": "hard" if verdict == "fail" else "major",
                    "status": "open",
                    "evidence": [ev for f in targets for ev in f["evidence"]],
                    "constraint_or_memory_ids": [f["finding_id"] for f in targets],
                    "explanation": (f"关键维度 {key} 判定为 {verdict or '缺失'}；"+
                        ("原问题严重性标签不一致，保留其定位证据并复检："+"；".join(f["explanation"] for f in targets)
                         if targets else "缺少可追踪问题证据，需要定向核查或补充证据，不能直接交付")),
                    "suggested_minimal_fix": ("；".join(f.get("suggested_minimal_fix","") for f in targets)
                                              if targets else "补齐该维度的核查证据并重新复核；无法确定时进入恢复态"),
                    "resolution_evidence": [],
                })
    hard = [f for f in findings if f["severity"] == "hard" and f["status"] == "open"]
    major = [f for f in findings if f["severity"] == "major" and f["status"] == "open"]
    return {"findings": findings, "dimensions": dimensions, "hard": len(hard), "major": len(major),
            "body_hash": program["body_hash"], "counts": program["counts"]}




def normalize_model_report(model: Any, body: str | None = None) -> Any:
    """把 met/unmet 归一为 pass/fail；其他非法枚举保持非法，仍由校验拒绝。"""
    if not isinstance(model, dict) or not isinstance(model.get("dimensions"), dict):
        return model
    normalized = dict(model)
    normalized["dimensions"] = {
        key: DIMENSION_ALIASES.get(value, value) if isinstance(value, str) else value
        for key, value in model["dimensions"].items()
    }
    normalized["findings"] = [
        dict(item, status=FINDING_STATUS_ALIASES.get(item.get("status"), item.get("status")))
        if isinstance(item, dict) else item
        for item in (model.get("findings") or [])
    ] if isinstance(model.get("findings"), list) else model.get("findings")
    if body:
        for item in normalized.get("findings") or []:
            if not isinstance(item, dict):
                continue
            for field in ("evidence", "resolution_evidence"):
                if isinstance(item.get(field), dict):
                    item[field] = [item[field]]
                for ev in item.get(field) or []:
                    _snap_unique_offsets(ev, body)
        raw = normalized.get("constraints")
        items = []
        if isinstance(raw, list):
            items = raw
        elif isinstance(raw, dict):
            items = list(raw.get("must_happen") or []) + list(raw.get("must_not_happen") or [])
        for item in items:
            if not isinstance(item, dict):
                continue
            evidence = item.get("evidence")
            for ev in (evidence if isinstance(evidence, list) else [evidence]):
                _snap_unique_offsets(ev, body)
    return normalized


def _snap_unique_offsets(ev: Any, body: str) -> None:
    """偏移写错但引文在正文中唯一出现时，按引文校正；多处出现或查无此句不擅自替换。"""
    if not isinstance(ev, dict):
        return
    text = str(ev.get("text") or "")
    if not text:
        return
    start, end = ev.get("start"), ev.get("end")
    if isinstance(start, int) and isinstance(end, int) and 0 <= start < end <= len(body) \
            and body[start:end] == text:
        return
    first = body.find(text)
    if first < 0 or body.find(text, first + 1) >= 0:
        first = _quote_insensitive_find(body, text)
    if first < 0:
        return
    if body.find(text, first + 1) >= 0:
        return
    ev["start"], ev["end"] = first, first + len(text)
    if body[first:first + len(text)] != text:
        ev["text"] = body[first:first + len(text)]


_QUOTE_MAP = str.maketrans({"\u2018": "\"", "\u2019": "\"", "\u201c": "\"", "\u201d": "\"",
                            "\u300c": "\"", "\u300d": "\"", "\u300e": "\"", "\u300f": "\""})


def _quote_insensitive_find(body: str, text: str) -> int:
    """仅当差异是引号字形（‘’“”「」『』）且长度不变时定位，避免误配其他内容。"""
    norm_body = body.translate(_QUOTE_MAP)
    norm_text = text.translate(_QUOTE_MAP)
    pos = norm_body.find(norm_text)
    if pos < 0 or norm_body.find(norm_text, pos + 1) >= 0:
        return -1
    return pos


def sanitize_model_report(model: Any, body: str) -> dict[str, Any]:
    """丢弃不可定位证据并把相关判定降为 unknown；非法枚举同样降级。

    这是“拒绝坏证据”而不是“放行”：任何被降级的判定都不再作为通过依据，
    剧情方向仍由程序证据决定。结构缺失（dimensions 等）不会被修复。
    """
    if not isinstance(model, dict):
        return {"invalid": True}
    out = copy.deepcopy(model)
    if isinstance(out.get("dims"), dict) and not isinstance(out.get("dimensions"), dict):
        out["dimensions"] = out.pop("dims")
    dimensions = out.get("dimensions")
    if isinstance(dimensions, dict):
        # 模型偶尔用缩写键（如 fmt/len）；换回规范名再判定，未知键仍由 validate 拒绝。
        for alias, canonical in (("fmt", "format"), ("len", "length")):
            if alias in dimensions:
                dimensions.setdefault(canonical, dimensions.pop(alias))
        for key, value in list(dimensions.items()):
            if value not in DIMENSION_VALUES:
                dimensions[key] = "unknown"
    findings = out.get("findings")
    if isinstance(findings, list):
        for item in findings:
            if not isinstance(item, dict):
                continue
            # 非法 category/severity 不猜原意、不改成 minor/progress；保留原值由 validate 拒绝。
            if item.get("status") not in ("open", "fixed", "false_positive", "unknown"):
                item["status"] = "unknown"
            for field in ("evidence", "resolution_evidence"):
                raw = item.get(field)
                spans = raw if isinstance(raw, list) else ([raw] if isinstance(raw, dict) else [])
                good = [ev for ev in spans if _validate_evidence(ev, body)]
                if spans and not good:
                    item["status"] = "unknown" if field == "evidence" else item["status"]
                    item["explanation"] = (str(item.get("explanation") or "")
                                           + "（引文无法定位，证据已丢弃）").strip()
                item[field] = good
    raw_constraints = out.get("constraints")
    items = (raw_constraints if isinstance(raw_constraints, list)
             else list((raw_constraints or {}).get("must_happen") or [])
             + list((raw_constraints or {}).get("must_not_happen") or [])
             if isinstance(raw_constraints, dict) else [])
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("status") not in ("met", "unmet", "unknown"):
            item["status"] = "unknown"
        if item.get("status") in ("met", "unmet") and not _evidence_locatable(item.get("evidence"), body) and not valid_absence_review(item,body):
            item["status"] = "unknown"
            item["evidence"] = []
            item["explanation"] = (str(item.get("explanation") or "")
                                  + "（原判证据无法定位，已降为 unknown）").strip()
    return out


def validate_model_report(model: Any, body: str | None = None) -> dict[str, Any]:
    """解析成功不等于报告有效：关键维度、枚举与证据边界都必须通过。"""
    errors: list[str] = []
    if not isinstance(model, dict):
        return {"valid": False, "errors": ["报告不是 JSON 对象"]}
    dimensions = model.get("dimensions")
    if not isinstance(dimensions, dict):
        errors.append("缺少 dimensions 对象")
        dimensions = {}
    for key in CRITICAL_DIMENSIONS:
        if key not in dimensions:
            errors.append(f"缺少关键维度 {key}")
    for key, value in dimensions.items():
        if key not in MODEL_DIMENSIONS:
            errors.append(f"未知维度 {key}")
        elif value not in DIMENSION_VALUES:
            errors.append(f"维度 {key} 取值非法：{value!r}")
    findings = model.get("findings", [])
    if not isinstance(findings, list):
        errors.append("findings 不是数组")
        findings = []
    for i, item in enumerate(findings):
        if not isinstance(item, dict):
            errors.append(f"findings[{i}] 不是对象")
            continue
        if item.get("category") not in MODEL_DIMENSIONS:
            errors.append(f"findings[{i}].category 非法：{item.get('category')!r}")
        if item.get("severity") not in ("hard", "major", "minor"):
            errors.append(f"findings[{i}].severity 非法：{item.get('severity')!r}")
        if item.get("status") not in ("open", "fixed", "false_positive", "unknown"):
            errors.append(f"findings[{i}].status 非法：{item.get('status')!r}")
        evidence = item.get("evidence") or []
        if not isinstance(evidence, list):
            errors.append(f"findings[{i}].evidence 不是数组")
            continue
        for ev in evidence:
            if not _validate_evidence(ev, body):
                errors.append(f"findings[{i}] 证据越界或与正文不一致")
                break
    raw_constraints = model.get("constraints")
    items: Any = []
    if isinstance(raw_constraints, dict):
        items = list(raw_constraints.get("must_happen") or []) + \
            list(raw_constraints.get("must_not_happen") or [])
    elif isinstance(raw_constraints, list):
        items = raw_constraints
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            errors.append(f"constraints[{i}] 不是对象")
            continue
        if item.get("status") not in ("met", "unmet", "unknown"):
            errors.append(f"constraints[{i}].status 非法：{item.get('status')!r}")
        if item.get("status") in ("met", "unmet"):
            evidence = item.get("evidence")
            if not _evidence_locatable(evidence, body) and not valid_absence_review(item,body):
                errors.append(f"constraints[{i}] 给出 {item.get('status')} 但没有可定位正文证据")
    return {"valid": not errors, "errors": errors}


def _validate_evidence(ev: Any, body: str | None) -> bool:
    if not isinstance(ev, dict):
        return False
    text = str(ev.get("text") or "")
    start, end = ev.get("start"), ev.get("end")
    if body is None:
        return bool(text or (isinstance(start, int) and isinstance(end, int) and end > start))
    if not (isinstance(start, int) and isinstance(end, int)) or end <= start:
        return False
    if start < 0 or end > len(body):
        return False
    return body[start:end] == text if text else bool(body[start:end])


def _hard_identity(finding: dict[str, Any]) -> tuple[Any, ...]:
    ids = tuple(sorted(str(x) for x in (finding.get("constraint_or_memory_ids") or []) if str(x)))
    if ids:
        return (finding.get("category"), ids)
    return (finding.get("category"), str(finding.get("explanation") or "")[:50])


def report_regressed(before: dict[str, Any], after: dict[str, Any]) -> bool:
    """修订后出现新的硬错误即视为回退；数量相同不能成为采信理由。"""
    before_hard = [_hard_identity(f) for f in before.get("findings", [])
                   if f.get("severity") == "hard" and f.get("status") == "open"]
    after_hard = [_hard_identity(f) for f in after.get("findings", [])
                  if f.get("severity") == "hard" and f.get("status") == "open"]
    if len(after_hard) > len(before_hard):
        return True
    return bool(set(after_hard) - set(before_hard))


def needs_revision(report: dict[str, Any]) -> bool:
    if report.get("hard", 0) > 0 or report.get("major", 0) > 0:
        return True
    dimensions = report.get("dimensions") or {}
    for key in CRITICAL_DIMENSIONS:
        if dimensions.get(key) in (None, "fail", "unknown"):
            return True
    return False


def build_report_payload(request_id: str, body_hash: str, revision_round: int, report: dict[str, Any],
                         remaining: int) -> dict[str, Any]:
    decision = "revise" if needs_revision(report) and remaining > 0 else (
        "needs_recovery" if needs_revision(report) else "pass")
    artifact_id = f"draft-{body_hash[:12]}"
    findings = []
    for finding in report["findings"]:
        item = dict(finding)
        item["evidence"] = _spans(item.get("evidence"), artifact_id, body_hash)
        item["resolution_evidence"] = _spans(item.get("resolution_evidence"), artifact_id, body_hash)
        findings.append(item)
    return {
        "schema_version": "1.0",
        "report_id": new_id("rep"),
        "request_id": request_id,
        "body_hash": body_hash,
        "revision_round": revision_round,
        "findings": findings,
        "dimensions": report["dimensions"],
        "decision": decision,
        "remaining_revision_rounds": remaining,
    }


def _spans(items: Any, artifact_id: str, body_hash: str) -> list[dict[str, Any]]:
    out = []
    for raw in items or []:
        if not isinstance(raw, dict):
            continue
        start = int(raw.get("start") or 0)
        end = int(raw.get("end") or 0)
        if end <= start:
            text = str(raw.get("text") or "")
            end = start + (len(text) or 1)
        out.append(evidence_span("chapter", artifact_id, body_hash, start, end))
    return out


def issues_for_revision(report: dict[str, Any]) -> list[dict[str, Any]]:
    return [f for f in report["findings"] if f["severity"] in ("hard", "major") and f["status"] == "open"][:8]


def severity_counts(report: dict[str, Any]) -> tuple[int, int]:
    hard = sum(1 for f in report["findings"] if f["severity"] == "hard" and f["status"] == "open")
    major = sum(1 for f in report["findings"] if f["severity"] == "major" and f["status"] == "open")
    return hard, major
