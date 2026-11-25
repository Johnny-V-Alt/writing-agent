"""完整命题语义核查：主体、谓词、对象、否定/模态作用域与认知层级。

只做正文可证伪的词句归属判断；无法确认时返回 unknown，不把词汇缺失当作事实。
"""
from __future__ import annotations

import re
from typing import Any

from .polarity import MODAL_RE, NEGATION_RE, SUBJECTIVE_EPISTEMICS

DEATH_TERMS = ("死亡", "死去", "死了", "去世", "牺牲", "遇害", "被杀", "丧命", "毙命", "断气",
               "身亡", "没命", "阵亡", "溺亡", "杀死", "杀掉", "杀害", "刺死", "砍死", "毒死",
               "勒死", "烧死", "炸死", "打死", "枪杀")
ALIVE_TERMS = ("活着", "还活着", "仍然活着", "未死", "没死", "不死", "幸存", "逃出生天", "逃生",
               "醒来", "正在敲门", "敲门", "走出", "走出仓库", "站着", "坐着", "开口", "说话",
               "呼吸", "心跳", "睁开眼睛")
LOCATION_CUES = ("位于", "留在", "住进", "搬进", "走进", "赶到", "抵达", "来到", "回到",
                 "前往", "赶往", "来到", "去往", "飞往", "驶向", "在", "到", "去", "来", "往")
BELIEF_CUES = ("梦见", "梦到", "做梦", "梦里", "幻想", "想象", "设想", "以为", "本以为",
               "原以为", "相信", "不相信", "认为", "觉得", "怀疑", "担心", "害怕", "希望",
               "听说", "据说", "传言", "传闻", "传说", "似乎", "好像", "可能", "也许",
               "大概", "恐怕", "打算", "准备", "计划", "想要", "想去", "要去")
AUTHORITATIVE_AGE_CUES = ("其实", "实际", "真实", "事实", "证件", "身份证", "档案", "登记",
                          "户口", "出生", "核实", "确认")
POSSESSION_VERBS = ("收进", "放进", "装进", "收起", "接过", "拿着", "拿走", "取出", "掏出",
                    "拿出", "攥", "揣", "握", "带", "藏", "留", "持有", "保管", "偷", "抢", "夺")
ABSENCE_TERMS = ("没有", "空", "不见", "丢了", "失去", "不在", "找不到", "未带", "忘带")
EVENT_ACTIONS = tuple(sorted({
    "杀死", "杀", "死亡", "牺牲", "去世", "摧毁", "毁掉", "烧", "炸", "攻击", "袭击", "救",
    "救下", "逃", "逃跑", "逃出", "离开", "走进", "进入", "进", "到", "抵达", "前往", "去",
    "来", "找", "打听", "询问", "问", "交给", "递给", "送", "收进", "接过", "拿", "取回",
    "取",
    "放下", "打开", "关上", "锁", "藏", "偷", "抢", "夺", "揭穿", "揭晓", "指出", "公开",
    "说出", "告诉", "发现", "追", "躲", "等", "回", "买", "卖", "喝", "吃", "写", "修",
    "查", "确认", "拒绝", "答应", "威胁", "道歉", "争吵", "背叛", "反目", "决裂", "绑",
    "放", "放走", "搜", "翻", "报警", "调查", "上班", "下班", "搬家", "崩溃", "坦白", "承认",
}, key=len, reverse=True))
CLAUSE_BREAKS = "，,；;：:、"
SENTENCE_BREAKS = "。！？!?\n"
QUOTE_OPEN = {"“": "”", "「": "」", "『": "』", "‘": "’"}
PRONOUN_STARTS = ("他", "她", "它", "他们", "她们", "我", "我们", "你", "咱们", "对方", "有人",
                  "两人", "众人", "大家", "自己")
CARRY_PREFIXES = ("随后", "然后", "接着", "这时", "此时", "当时", "后来", "醒来时", "里面",
                  "门外", "屋里", "桌上", "楼下", "门外", "窗外", "走廊", "外面", "里面", "床头")


def _segments(text: str, breaks: str) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    start = 0
    for i, ch in enumerate(text):
        if ch in breaks:
            if i > start:
                out.append((start, i))
            start = i + 1
    if start < len(text):
        out.append((start, len(text)))
    return out


def _span_at(text: str, pos: int, breaks: str) -> tuple[int, int]:
    start = 0
    for i in range(pos - 1, -1, -1):
        if text[i] in breaks:
            start = i + 1
            break
    end = len(text)
    for i in range(pos, len(text)):
        if text[i] in breaks:
            end = i
            break
    return start, end


def _clause_at(text: str, pos: int) -> tuple[int, int]:
    return _span_at(text, pos, CLAUSE_BREAKS + SENTENCE_BREAKS)


def _quote_spans(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch in QUOTE_OPEN:
            close = text.find(QUOTE_OPEN[ch], i + 1)
            end = len(text) if close < 0 else close + 1
            spans.append((i, end))
            i = end
            continue
        if ch == '"':
            close = text.find('"', i + 1)
            end = len(text) if close < 0 else close + 1
            spans.append((i, end))
            i = end
            continue
        i += 1
    return spans


def _in_spans(pos: int, spans: list[tuple[int, int]]) -> bool:
    return any(a <= pos < b for a, b in spans)


def _clause_polarity(text: str, pos: int, quotes: list[tuple[int, int]]) -> str:
    """affirmed / negated / modal；引号内言语一律不作为客观事实。"""
    if _in_spans(pos, quotes):
        return "modal"
    start, _ = _clause_at(text, pos)
    prefix = text[start:pos]
    # 否定紧邻作用域
    if re.search(r"(?:并没有|没有|并未|尚未|不曾|从未|从没|不是|并非|毫无|没|未|非|不)"
                 r"(?:再|曾|要|会|能|肯|敢|准|许|去|到|在|往|来|回|成|过|着|及)?$", prefix):
        return "negated"
    if any(cue in prefix for cue in BELIEF_CUES):
        return "modal"
    sentence_start, sentence_end = _span_at(text, pos, SENTENCE_BREAKS)
    sentence = text[sentence_start:sentence_end]
    if any(cue in sentence for cue in BELIEF_CUES[:8]):  # 梦境/以为等句级模态
        return "modal"
    return "affirmed"


def _name_span(clause: str, name: str) -> int:
    return clause.find(name) if name else -1


def _bound_subject(text: str, pos: int, subject: str, names: list[str]) -> tuple[bool, bool]:
    """返回 (claimed subject 是否为该分句主语, 分句是否有其他人物作主语)。"""
    start, end = _clause_at(text, pos)
    clause = text[start:end]
    if not subject:
        return True, False
    if subject not in clause:
        # 代词/承前省略：分句无其他姓名时沿用前文主语；
        # 但分句若以人物名开头，则死亡/动作属于该未注册人物，不能算到当前主体。
        others = [n for n in names if n and n != subject and n in clause]
        if others:
            return False, True
        start, _end = _clause_at(text, pos)
        prefix = text[start:pos].strip("，,。；;：:、…— ")
        if not prefix:
            return True, False
        if prefix.startswith(PRONOUN_STARTS) or prefix.startswith(CARRY_PREFIXES):
            return True, False
        return False, True
    name_pos = clause.find(subject)
    token_pos = pos - start
    # 姓名出现在谓词之后且前面另有姓名，视为宾语
    before = clause[:name_pos]
    other_before = [n for n in names if n and n != subject and n in before]
    if name_pos >= token_pos and other_before:
        return False, True
    return True, bool([n for n in names if n and n != subject and n in clause])


_KILL_ROOTS = ("杀", "毒", "刺", "砍", "捅", "勒", "烧", "炸", "溺", "枪", "打", "害", "掐")


def _death_binding(body: str, pos: int, term: str, subject: str,
                   names: list[str]) -> tuple[bool, bool]:
    """死亡归属：'X杀死了Y' 里死亡属于宾语 Y，施害者 X 不能据此判死；被动句仍归受害者。"""
    if not subject:
        return True, False
    start, end = _clause_at(body, pos)
    clause = body[start:end]
    token_pos = pos - start
    before = clause[:token_pos]
    after = clause[token_pos + len(term):]
    tail = before.rstrip()
    passive = "被" in before[-2:] or tail.endswith(("被", "遭到", "遭受", "遇"))
    killing = not passive and (str(term)[:1] in _KILL_ROOTS or
                               any(tail.endswith(root) for root in _KILL_ROOTS))
    if killing:
        if subject in after:
            return True, True
        if subject in before:
            return False, True
        return False, True
    if passive and subject in before:
        return True, True
    return _bound_subject(body, pos, subject, names)


def _evidence(text: str, pos: int, length: int = 0) -> list[dict[str, Any]]:
    start, end = _clause_at(text, pos + max(0, length - 1))
    return [{"text": text[start:end], "start": start, "end": end}]


def _verdict(status: str, reason: str, text: str = "", pos: int = 0,
             length: int = 0) -> dict[str, Any]:
    return {"status": status, "reason": reason,
            "evidence": _evidence(text, pos, length) if text else []}


def _is_death_claim(predicate: str, value: Any) -> bool:
    if predicate in ("dead",):
        return True
    if predicate in ("condition", "status", "health", "alive"):
        text = str(value)
        return any(t in text for t in DEATH_TERMS) or (predicate == "alive" and text in ("死亡", "死"))
    return any(t in str(value) for t in DEATH_TERMS) and predicate not in ("location",)


def _death_verdict(body: str, subject: str, value: Any, names: list[str],
                   quotes: list[tuple[int, int]]) -> dict[str, Any]:
    wants_alive = value is False or str(value) in ("活着", "存活", "alive", "未死")
    death_hits = []
    for term in DEATH_TERMS:
        for occ in re.finditer(re.escape(term), body):
            pos = occ.start()
            bound, other = _death_binding(body, pos, term, subject, names)
            if bound:
                death_hits.append((pos, term, _clause_polarity(body, pos, quotes), other))
    alive_pos = -1
    for term in ALIVE_TERMS:
        for occ in re.finditer(re.escape(term), body):
            pos = occ.start()
            bound, _other = _bound_subject(body, pos, subject, names)
            if bound:
                alive_pos = pos
                break
        if alive_pos >= 0:
            break
    supportive = [h for h in death_hits if h[2] == "affirmed"]
    negated = [h for h in death_hits if h[2] == "negated"]
    modal = [h for h in death_hits if h[2] == "modal"]
    if wants_alive:
        if alive_pos >= 0:
            return _verdict("supported", "正文有主体存活的肯定表述", body, alive_pos, 2)
        if supportive:
            return _verdict("contradicted", "正文确认该主体已死亡", body, supportive[0][0],
                            len(supportive[0][1]))
        return _verdict("unknown", "正文没有该主体存活或死亡的明确表述")
    if supportive:
        return _verdict("supported", "正文有该主体死亡的肯定表述", body, supportive[0][0],
                        len(supportive[0][1]))
    if negated:
        return _verdict("contradicted", "正文明确否定该主体死亡", body, negated[0][0],
                        len(negated[0][1]))
    if alive_pos >= 0:
        return _verdict("contradicted", "正文显示该主体仍然存活", body, alive_pos, 2)
    if modal:
        return _verdict("unknown", "死亡只出现在梦境/模态/传闻等非现实层级", body, modal[0][0],
                        len(modal[0][1]))
    for term in DEATH_TERMS:
        for occ in re.finditer(re.escape(term), body):
            if _clause_polarity(body, occ.start(), quotes) == "modal":
                return _verdict("unknown", "正文的死亡表述只出现在梦境/模态/计划层级",
                                body, occ.start(), len(term))
    return _verdict("unknown", "正文没有该主体死亡的客观表述")


def _place_core(value: str) -> str:
    core = value.strip()
    for prefix in ("前往", "抵达", "来到", "回到", "赶往", "走到", "赶到", "走进", "住进",
                   "搬进", "留在", "位于", "去往", "飞往", "驶向", "在", "于", "到", "去", "来"):
        if core.startswith(prefix) and len(core) > len(prefix):
            core = core[len(prefix):]
            break
    return core.strip()


def _other_places(body: str, subject: str, names: list[str], exclude: str) -> int:
    for match in re.finditer(r"(?:位于|留在|住进|搬进|走进|赶到|抵达|来到|回到|前往|赶往|"
                             r"去往|飞往|驶向|在|到|去)([\u4e00-\u9fff]{2,4})", body):
        place = match.group(1)
        if place == exclude or place.startswith(exclude) or exclude.startswith(place):
            continue
        pos = match.start(1)
        clause_start, clause_end = _clause_at(body, pos)
        clause = body[clause_start:clause_end]
        if subject and subject not in clause:
            continue
        if _clause_polarity(body, pos, _quote_spans(body)) != "affirmed":
            continue
        return pos
    return -1


def _location_verdict(body: str, subject: str, value: Any, names: list[str]) -> dict[str, Any]:
    place = _place_core(str(value))
    if not place:
        return _verdict("unknown", "地点断言为空")
    quotes = _quote_spans(body)
    hits: list[tuple[int, str]] = []
    for occ in re.finditer(re.escape(place), body):
        pos = occ.start()
        bound, _other = _bound_subject(body, pos, subject, names)
        if bound:
            hits.append((pos, _clause_polarity(body, pos, quotes)))
    affirmed = [h for h in hits if h[1] == "affirmed"]
    negated = [h for h in hits if h[1] == "negated"]
    modal = [h for h in hits if h[1] == "modal"]
    if affirmed:
        return _verdict("supported", "正文有该主体抵达/位于该地点的肯定表述", body, affirmed[0][0],
                        len(place))
    if negated:
        return _verdict("contradicted", "正文明确否定该主体前往该地点", body, negated[0][0],
                        len(place))
    if modal:
        return _verdict("unknown", "该地点只出现在计划/愿望/梦境等非现实层级", body, modal[0][0],
                        len(place))
    other = _other_places(body, subject, names, place)
    if other >= 0:
        return _verdict("contradicted", "正文显示该主体位于另一地点", body, other, 2)
    return _verdict("unknown", "正文没有该主体位于该地点的明确表述")


def _cn_number(text: str) -> int | None:
    if text.isdigit():
        return int(text)
    digits = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6,
              "七": 7, "八": 8, "九": 9}
    units = {"十": 10, "百": 100}
    total = 0
    current = 0
    for ch in text:
        if ch in digits:
            current = digits[ch]
        elif ch in units:
            total += (current or 1) * units[ch]
            current = 0
        else:
            return None
    return total + current


def _age_binds(body: str, pos: int, subject: str, names: list[str]) -> bool:
    """年龄必须落在同一分句且主语明确，不能把别人的年龄算到当前人物。"""
    if not subject:
        return True
    start, end = _clause_at(body, pos)
    clause = body[start:end]
    if subject in clause:
        return _bound_subject(body, pos, subject, names)[0]
    # 引语/短分句里省略主语：仅当同一句内出现该主体、且本分句没有其他人物时才归属。
    if any(n != subject and n in clause for n in names if n):
        return False
    sentence_start, sentence_end = _span_at(body, pos, SENTENCE_BREAKS)
    if subject in body[sentence_start:sentence_end]:
        return True
    # 权威来源句常紧接前句（“其实证件上……”），且本句没有其他人物时允许承前。
    if any(cue in clause for cue in AUTHORITATIVE_AGE_CUES):
        prev_start = 0
        for i in range(sentence_start - 2, -1, -1):
            if body[i] in SENTENCE_BREAKS:
                prev_start = i + 1
                break
        return subject in body[prev_start:sentence_start]
    return False


def _age_mentions(body: str) -> list[tuple[int, int, int, bool, bool]]:
    """返回 (start, end, 数值, 是否引号内, 是否权威来源)。"""
    quotes = _quote_spans(body)
    out = []
    pattern = re.compile(r"(?:满|刚满)?([0-9]+|[一二三四五六七八九十百零两]+)\s*(?:岁|周岁)|"
                         r"(?:满|刚满)([0-9]+|[一二三四五六七八九十百零两]+)")
    for match in pattern.finditer(body):
        raw = match.group(1) or match.group(2)
        number = _cn_number(raw)
        if number is None:
            continue
        start, end = _clause_at(body, match.start())
        clause = body[start:end]
        authoritative = any(cue in clause for cue in AUTHORITATIVE_AGE_CUES)
        out.append((match.start(), match.end(), number, _in_spans(match.start(), quotes),
                    authoritative))
    return out


def _age_verdict(body: str, subject: str, value: Any, names: list[str]) -> dict[str, Any]:
    try:
        claim_number = int(value)
    except (TypeError, ValueError):
        return _verdict("unknown", "年龄断言不是整数")
    mentions = [m for m in _age_mentions(body) if _age_binds(body, m[0], subject, names)]
    authoritative = [m for m in mentions if m[4]]
    if authoritative:
        if any(m[2] == claim_number for m in authoritative):
            m = next(m for m in authoritative if m[2] == claim_number)
            return _verdict("supported", "正文有客观权威来源的年龄表述", body, m[0], m[1] - m[0])
        m = authoritative[0]
        return _verdict("contradicted", "正文的客观年龄与该断言不一致", body, m[0], m[1] - m[0])
    objective = [m for m in mentions if not m[3]]
    if any(m[2] == claim_number for m in objective):
        m = next(m for m in objective if m[2] == claim_number)
        return _verdict("supported", "正文有该年龄的客观表述", body, m[0], m[1] - m[0])
    quiet = [m for m in mentions if m[3]]
    if quiet:
        return _verdict("unknown", "年龄只出现在引语/自述中，不能作为客观事实")
    return _verdict("unknown", "正文没有该年龄的明确表述")


def _possession_object(predicate: str, value: Any) -> str:
    if predicate in ("has_key", "key") or str(value).lower() in ("true", "false"):
        return "钥匙"
    text = str(value)
    return text


def _possession_verdict(body: str, subject: str, predicate: str, value: Any,
                        names: list[str]) -> dict[str, Any]:
    wants_present = not (value is False or str(value).lower() == "false")
    obj = _possession_object(predicate, value)
    if not obj:
        return _verdict("unknown", "持有断言缺少对象")
    quotes = _quote_spans(body)
    present_pos = -1
    absent_pos = -1
    for occ in re.finditer(re.escape(obj), body):
        pos = occ.start()
        clause_start, clause_end = _clause_at(body, pos)
        clause = body[clause_start:clause_end]
        bound, _other = _bound_subject(body, pos, subject, names)
        has_absence = any(term in clause for term in ABSENCE_TERMS)
        has_verb = any(verb in clause for verb in POSSESSION_VERBS)
        if bound and has_absence and not has_verb:
            absent_pos = pos
            continue
        if _clause_polarity(body, pos, quotes) != "affirmed":
            continue
        if bound and has_verb:
            present_pos = pos
    if wants_present:
        if present_pos >= 0:
            return _verdict("supported", "正文有该主体持有该物的肯定动作", body, present_pos, len(obj))
        if absent_pos >= 0:
            return _verdict("contradicted", "正文明确显示该主体未持有该物", body, absent_pos,
                            len(obj))
        return _verdict("unknown", "正文没有该主体持有该物的明确表述")
    if absent_pos >= 0:
        return _verdict("supported", "正文显示该主体未持有该物", body, absent_pos, len(obj))
    if present_pos >= 0:
        return _verdict("contradicted", "正文显示该主体持有该物", body, present_pos, len(obj))
    return _verdict("unknown", "正文没有该主体持有状态的明确表述")


def _event_tokens(value: str, names: list[str]) -> list[str]:
    tokens = [n for n in names if n and n in value]
    for chunk in re.split(r"[并和、，,;；。:：]", value):
        cleaned = chunk.strip()
        if not cleaned:
            continue
        if any(action in cleaned for action in EVENT_ACTIONS):
            continue
        if any(name in cleaned for name in names):
            for name in names:
                cleaned = cleaned.replace(name, "")
        cleaned = re.sub(r"^(已经|将要|正在|把|将|被|对|向|给|让|请|了|着|过)+", "", cleaned)
        for stop in ("起来", "出来", "进去", "回来", "一下", "一个", "他的", "她的", "它的"):
            cleaned = cleaned.replace(stop, "")
        if len(cleaned) >= 2:
            tokens.append(cleaned)
    return tokens


_COMMENTARY_PREFIXES = ("引起", "引发", "让", "使得", "导致", "揭示", "暗示", "表明", "说明",
                        "从而", "进一步", "促成", "令人")


def _event_verdict(body: str, subject: str, value: Any, names: list[str],
                   allow_generic: bool = False) -> dict[str, Any]:
    text = str(value).strip()
    if not text:
        return _verdict("supported", "空事件描述无需核查")
    normalized = text.rstrip("。！？!?；;，, ")
    if len(normalized) >= 6 and normalized in body \
            and not NEGATION_RE.search(normalized) and not MODAL_RE.search(normalized):
        pos = body.find(normalized)
        return _verdict("supported", "正文原样包含该事件描述", body, pos, len(normalized))
    quotes = _quote_spans(body)
    actions = [a for a in EVENT_ACTIONS if a in text]
    tokens = _event_tokens(text, names)
    named = any(n in text for n in names)
    strong = any(a in text for a in ("杀死", "杀", "死亡", "牺牲", "摧毁", "揭穿", "逃", "进入",
                                     "交给", "递给", "背叛", "决裂", "夺", "烧", "炸", "抵达",
                                     "打听", "离开", "收进"))
    # 有具体动作/实体才可核对；只有“发生了某事”这类概括描述一律 unknown。
    checkable = bool(actions or tokens or named or strong)
    if not checkable:
        # 概括性描述没有可核对实体/行为时只能是 unknown，不能当作已验证事实
        return _verdict("unknown", "描述没有可核对的实体或行为")
    segments = [seg.strip() for seg in re.split(r"[并和、，,;；。]", text) if seg.strip()]
    # “引起/揭示/让…变得”只是后果评论，不是可核对事件；只核对实际行为分句。
    # 若整段全是评论，则保留原文分句，避免空集自动通过。
    checkable_segments = [seg for seg in segments
                          if not seg.startswith(_COMMENTARY_PREFIXES)]
    if checkable_segments:
        segments = checkable_segments
    covered = 0
    contradicted_pos = -1
    for seg in segments:
        seg_actions = [a for a in actions if a in seg]
        seg_covered = False
        if seg_actions:
            for action in seg_actions:
                for occ in re.finditer(re.escape(action), body):
                    pos = occ.start()
                    polarity = _clause_polarity(body, pos, quotes)
                    bound, _other = _bound_subject(body, pos, subject, names)
                    if polarity == "affirmed" and bound:
                        seg_covered = True
                        break
                    if polarity == "negated" and bound:
                        contradicted_pos = pos
                if seg_covered:
                    break
        else:
            seg_tokens = [t for t in tokens if t in seg]
            if seg_tokens and all(t in body for t in seg_tokens):
                seg_covered = True
        if seg_covered:
            covered += 1
    ratio = covered / len(segments) if segments else 0
    if ratio >= 0.6:
        result = _verdict("supported", "正文覆盖事件描述的主要动作与实体")
    elif contradicted_pos >= 0:
        result = _verdict("contradicted", "正文明确否定该事件动作", body, contradicted_pos, 2)
    elif covered:
        result = _verdict("unknown", "正文只覆盖部分事件描述，不能确认该事件整体")
    else:
        result = _verdict("unknown", "正文没有该事件的动作与实体证据")
    result["coverage"] = round(ratio, 4)
    return result


def _subjective_verdict(body: str, subject: str, claim: dict[str, Any],
                        names: list[str]) -> dict[str, Any]:
    epistemic = str(claim.get("epistemic") or "")
    holder = str(claim.get("knowledge_holder") or "")
    value = str(claim.get("value") or "")
    if _is_death_claim(str(claim.get("predicate") or ""), value):
        tokens = list(DEATH_TERMS)
    else:
        tokens = [t for t in DEATH_TERMS if t in value]
        if not tokens and value:
            tokens = [value]
    mentions = []
    quotes = _quote_spans(body)
    for token in tokens:
        for occ in re.finditer(re.escape(token), body):
            mentions.append((occ.start(), token, _clause_polarity(body, occ.start(), quotes)))
    if not mentions:
        return _verdict("unknown", "正文没有该认知内容")
    if holder:
        if holder not in body:
            return _verdict("unknown", "正文没有该认知持有者")
        for cue in ("相信", "认为", "觉得", "以为", "知道", "听说", "记得", "怀疑"):
            pos = body.find(cue)
            if pos >= 0 and holder in body[max(0, pos - 30):pos + 30]:
                return _verdict("supported", "正文有该持有者的认知表述", body, pos, len(cue))
        if holder in body:
            return _verdict("supported", "正文有该持有者及其认知内容")
    if epistemic in ("hearsay", "reported", "rumor") and any(m[2] == "modal" for m in mentions):
        return _verdict("supported", "正文有传闻/转述层级的表述", body, mentions[0][0],
                        len(mentions[0][1]))
    if any(m[2] == "modal" for m in mentions):
        return _verdict("unknown", "认知内容只出现在非客观层级")
    return _verdict("unknown", "正文没有该认知层级的明确表述")


def _generic_verdict(body: str, subject: str, value: Any, names: list[str]) -> dict[str, Any]:
    text = value if isinstance(value, str) else str(value)
    text = text.strip()
    if not text:
        return _verdict("supported", "空断言无需核查")
    quotes = _quote_spans(body)
    if text in body:
        pos = body.find(text)
        bound, _other = _bound_subject(body, pos, subject, names)
        polarity = _clause_polarity(body, pos, quotes)
        if polarity == "affirmed" and bound:
            return _verdict("supported", "正文有该断言的肯定表述", body, pos, len(text))
        if polarity == "negated" and bound:
            return _verdict("contradicted", "正文否定该断言", body, pos, len(text))
        if polarity == "modal":
            return _verdict("unknown", "断言只出现在非现实层级", body, pos, len(text))
        return _verdict("unknown", "断言出现在正文但不是该主体")
    tokens = [t for t in re.split(r"[，,。；;、\s]+", text) if len(t) >= 2]
    covered = 0
    for token in tokens:
        hits = [m.start() for m in re.finditer(re.escape(token), body)]
        if not hits:
            continue
        if any(_clause_polarity(body, h, quotes) == "affirmed" and
               _bound_subject(body, h, subject, names)[0] for h in hits):
            covered += 1
    if tokens and covered == len(tokens):
        return _verdict("supported", "正文有该断言的主要实体")
    if covered:
        return _verdict("unknown", "正文只覆盖部分断言")
    return _verdict("unknown", "正文没有该断言的核对线索")


def claim_verdict(body: str, claim: dict[str, Any], names: list[str] | None = None) -> dict[str, Any]:
    """核查一条完整命题，返回 supported/contradicted/unknown 与正文证据。"""
    names = [n for n in (names or []) if n]
    subject = str(claim.get("subject_name") or claim.get("subject") or "")
    predicate = str(claim.get("predicate") or "").lower()
    value = claim.get("value")
    epistemic = str(claim.get("epistemic") or "objective")
    if epistemic in SUBJECTIVE_EPISTEMICS:
        return _subjective_verdict(body, subject, claim, names)
    if _is_death_claim(predicate, value):
        return _death_verdict(body, subject, value, names, _quote_spans(body))
    if predicate in ("location", "place", "whereabouts"):
        return _location_verdict(body, subject, value, names)
    if predicate in ("age", "old"):
        return _age_verdict(body, subject, value, names)
    if predicate in ("has_key", "key", "possesses", "possession", "ownership", "inventory",
                     "carries", "holds"):
        return _possession_verdict(body, subject, predicate, value, names)
    if predicate in ("event", "summary", "fact", "state", "misc"):
        return _event_verdict(body, subject, value, names, allow_generic=True)
    if predicate in ("foreshadow", "hidden_identity"):
        return _event_verdict(body, subject, value, names, allow_generic=False)
    return _generic_verdict(body, subject, value, names)
