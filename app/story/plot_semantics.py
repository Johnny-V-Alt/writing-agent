"""剧情约束语义核查：主体、受体、动作、地点与发生/未发生。"""
from __future__ import annotations

import re
from typing import Any

from .polarity import NEGATION_RE
from .semantics import (  # noqa: F401  (同包内复用)
    EVENT_ACTIONS,
    SENTENCE_BREAKS,
    _clause_at,
    _clause_polarity,
    _quote_spans,
    _span_at,
    _verdict,
)

__all__ = ["parse_plot", "evaluate_plot", "evaluate_forbidden_plot"]

MOVE_ACTIONS = ("去", "到", "抵达", "前往", "来到", "回到", "赶往", "进", "进入")
SPEECH_ACTS = ("要求", "请求", "请", "告诉", "答应", "拒绝", "询问", "问", "提醒", "劝",
               "商量", "说")
SEARCH_ACTIONS = ("找", "打听", "询问", "问", "查找", "寻找")
REVEAL_ACTIONS = ("揭穿", "揭露", "揭晓", "指出", "公开", "摊牌", "说出秘密", "说出真相")
REVEAL_HINTS = ("指出", "揭露", "揭晓", "公开", "当众", "真相大白", "知道秘密", "说出秘密",
                "说出真相", "承认", "坦白")
STOP_MARKERS = ("停章", "就停", "停在", "留在门外", "还没进", "没有进")
# 只是“提到/商量/回忆”该动作，不等于本章实际发生
MENTION_CUES = ("说起", "提到", "谈起", "商量", "讨论", "回忆", "描述", "写道", "写在",
                "听说", "据说", "传闻")
NEGATOR_PREFIX_RE = re.compile(r"^(?:请|帮我|帮忙|先)?(?:本章|这章)?"
                               r"(?:不要|不能|不准|不许|禁止|避免|不得|不允许|别|勿)")


def _strip_scope(text: str) -> str:
    return re.sub(r"^(?:本章|这章|请|帮我|帮忙|先)+", "", text.strip())


def _strip_negator(text: str) -> str:
    text = NEGATOR_PREFIX_RE.sub("", text).strip()
    return re.sub(r"^(?:让|叫|使|令)", "", text).strip()


def _first_name(text: str, cues: tuple[str, ...]) -> str:
    pattern = r"^([\u4e00-\u9fff]{2,3})(?:" + "|".join(re.escape(c) for c in cues) + ")"
    match = re.match(pattern, text)
    if not match:
        return ""
    name = match.group(1)
    # “去码头”“抵达码头”是动作/地点，不是人物名
    if any(name.startswith(word) for word in MOVE_ACTIONS + SEARCH_ACTIONS + REVEAL_ACTIONS):
        return ""
    return name


def _after_action(text: str, actions: tuple[str, ...]) -> str:
    """提取动作受体；优先搜索类动作，避免把“去码头找”截成“码头找”。"""
    ordered = sorted(actions, key=lambda a: (0 if a in SEARCH_ACTIONS else 1, -len(a), a))
    noisy = tuple(EVENT_ACTIONS) + MOVE_ACTIONS + SEARCH_ACTIONS
    for action in ordered:
        for match in re.finditer(re.escape(action) + r"([\u4e00-\u9fff]{2,4})", text):
            candidate = re.sub(r"^(?:的|了|着|过|在)", "", match.group(1))
            if not candidate or any(word in candidate for word in noisy):
                continue
            return candidate
    return ""


def _place_after(text: str) -> str:
    match = re.search(r"(?:去|抵达|前往|来到|回到|赶往|进入|到|进)([\u4e00-\u9fff]{2,3}?)"
                      r"(?=找|打听|询问|问|查找|寻找|就|停|，|。|、|$)", text)
    return match.group(1) if match else ""


_QUANTIFIER_RE = re.compile(
    r"^(?:[一二三四五六七八九十百千万0-9]+)(?:处|个|件|台|条|种|项|点|位|名|只|张|本|把|块|间|家|份|批|群|串|段|页|封|声)")


def _refine_object(text: str, obj: str) -> str:
    """“发现一处不一致”里的“一处”是数量词，真正的受体是后面的名词。"""
    match = _QUANTIFIER_RE.match(obj)
    if not match:
        return obj
    pos = text.find(match.group(0))
    if pos < 0:
        return ""
    after = text[pos + len(match.group(0)):]
    noun = re.match(r"([\u4e00-\u9fff]{1,3})", after)
    return noun.group(1) if noun else ""


def _present_actions(text: str) -> list[str]:
    """提取文本实际出现的动作；长动作优先，被长动作覆盖的单字动作丢弃。

    避免把“取回”拆成“取”“回”后，再在“回答/回来”等无关词里误命中。
    """
    spans: list[tuple[int, int]] = []
    found: list[str] = []
    for action in sorted(EVENT_ACTIONS + SEARCH_ACTIONS + REVEAL_ACTIONS + MOVE_ACTIONS,
                         key=len, reverse=True):
        for match in re.finditer(re.escape(action), text):
            if any(start <= match.start() and match.end() <= end for start, end in spans):
                continue
            spans.append((match.start(), match.end()))
            found.append(action)
    return list(dict.fromkeys(found))


def parse_plot(description: str) -> dict[str, Any]:
    raw = str(description or "").strip()
    core = _strip_scope(raw)
    stop_mode = ("停章" in core or "就停" in core) and ("还没" in core or "没有" in core)
    core_eval = re.sub(r"还没|没有|就停章|就停|停章", "", core)
    item = ""
    obj = ""
    match = re.search(r"把([\u4e00-\u9fff]{1,3})(?:交给|递给|给|送|收进|放进)", core_eval)
    if match:
        item = match.group(1)
        obj = _after_action(core_eval, ("交给", "递给", "给", "送"))
    if not obj:
        obj = _after_action(core_eval, tuple(EVENT_ACTIONS) + SEARCH_ACTIONS + REVEAL_ACTIONS)
    if "的秘密" in core_eval:
        item = item or "秘密"
        obj = obj or _after_action(core_eval, ("揭穿", "揭露", "指出"))
    obj = _refine_object(core_eval, obj)
    subject = _first_name(_strip_negator(core_eval),
                          tuple(EVENT_ACTIONS) + SEARCH_ACTIONS + REVEAL_ACTIONS +
                          MOVE_ACTIONS + ("把", "将"))
    place = _place_after(core_eval)
    actions = _present_actions(core_eval)

    return {
        "description": raw,
        "core": core_eval,

        "subject": subject,
        "object": obj,
        "item": item,
        "place": place,
        "actions": actions,
        "stop_mode": stop_mode,
        "forbidden": bool(NEGATOR_PREFIX_RE.match(raw)),
    }






def _actor_ok(body: str, pos: int, subject: str, obj: str) -> tuple[bool, bool]:
    """返回 (主体是否执行, 是否主客反转)。"""
    start, end = _clause_at(body, pos)
    clause = body[start:end]
    if not subject:
        return True, False
    token_pos = pos - start
    if subject in clause and obj and obj in clause:
        s_pos = clause.find(subject)
        o_pos = clause.find(obj)
        if o_pos < token_pos < s_pos:
            return False, True  # 对象作施事、主体作受事：主客反转
        return s_pos < token_pos, False
    if subject in clause:
        return True, False
    if obj and obj in clause:
        # 主体承前省略：对象在动作后才是自己的目标；对象在动作前是别人在行动
        return clause.find(obj) > token_pos, False
    return body[:pos].rfind(subject) >= 0, False


def _action_spans(body: str, actions: tuple[str, ...], subject: str, obj: str,
                  place: str = "", require_object: bool = True) -> dict[str, Any]:
    quotes = _quote_spans(body)
    affirmed = []
    negated = []
    modal = []
    reversed_pos = -1
    for action in sorted(set(actions), key=len, reverse=True):
        for match in re.finditer(re.escape(action), body):
            pos = match.start()
            # “见到/听到/想到”里的“到”不是位移动作
            if action == "到" and pos > 0 and body[pos - 1] in "见听看想遇收感得等提说觉察":
                continue
            clause_start, clause_end = _clause_at(body, pos)
            clause = body[clause_start:clause_end]
            polarity = _clause_polarity(body, pos, quotes)
            if polarity == "affirmed" and any(cue in body[clause_start:pos]
                                              for cue in MENTION_CUES):
                polarity = "modal"  # 说起/打算/梦见等只是提及或计划，不是实际发生
            actor_ok, flipped = _actor_ok(body, pos, subject, obj)
            if obj and not flipped and require_object:
                # 同句内逗号后的受体也算（“他发现，记录上的日期不一致”）
                sent_start, sent_end = _span_at(body, pos, SENTENCE_BREAKS)
                window_start, window_end = sent_start, sent_end
                enclosing = next(((a, b) for a, b in quotes if a <= pos < b), None)
                if enclosing:
                    window_start, window_end = enclosing  # 同一引语内
                if subject:
                    object_pos = body[window_start:window_end].find(obj)
                    # 对象必须出现在动作之后；之前出现说明它是施事者而非目标
                    if object_pos < 0 or object_pos < pos - window_start:
                        actor_ok = False
                elif obj not in body[window_start:window_end]:
                    # 无主体时只核对受体是否在同一句/同一引语内出现
                    actor_ok = False
            if flipped:
                reversed_pos = reversed_pos if reversed_pos >= 0 else pos
                continue
            if place:
                window = body[max(0, clause_start - 40):clause_end + 8]
                if place not in window:
                    continue
            span = {"text": clause if place else body[pos:pos + len(action)],
                    "start": clause_start if place else pos,
                    "end": clause_end if place else pos + len(action)}
            if polarity == "affirmed" and actor_ok:
                affirmed.append(span)
            elif polarity == "negated" and actor_ok:
                negated.append(span)
            elif polarity == "modal" and actor_ok:
                modal.append(span)
    return {"affirmed": affirmed, "negated": negated, "modal": modal,
            "reversed": reversed_pos}


def evaluate_plot(body: str, description: str) -> dict[str, Any]:
    spec = parse_plot(description)
    subject, obj, item, place = spec["subject"], spec["object"], spec["item"], spec["place"]
    if spec["stop_mode"]:
        # “还没进仓库就停章”= 必须停在门外，不得完成进入；主体未注册时对事不对名
        actor = subject or obj
        if actor and actor not in body:
            actor = ""
        enter = _action_spans(body, ("进", "进入", "走进"), actor, "", place)
        if enter["affirmed"]:
            return {"status": "unmet", "evidence": enter["affirmed"][:2],
                    "reason": "正文已经完成进入动作，未停在门外"}
        if place and place in body:
            return {"status": "met", "evidence": [],
                    "reason": "正文停在目标地点之外，未完成进入"}
        return {"status": "unknown", "evidence": [], "reason": "正文没有可核对的停章边界"}
    if not spec["actions"] and not spec["place"]:
        return {"status": "unknown", "evidence": [],
                "reason": "约束没有可核对的动作或地点（未出现）"}
    move_actions = tuple(a for a in spec["actions"] if a in MOVE_ACTIONS)
    search_actions = tuple(a for a in spec["actions"] if a in SEARCH_ACTIONS)
    other_actions = tuple(a for a in spec["actions"] if a not in MOVE_ACTIONS and
                          a not in SEARCH_ACTIONS)
    # 同组同义动作等价：约束写“去/找”，正文可用“抵达/打听”落实
    move = _action_spans(body, MOVE_ACTIONS if move_actions or place else (), subject, obj,
                         place, require_object=False)
    search = _action_spans(body, SEARCH_ACTIONS if search_actions else (), subject, obj)
    other = _action_spans(body, other_actions, subject, obj)
    if any(cue in spec["core"] for cue in SPEECH_ACTS):
        # 约束本身就是“要求/告诉/请”等言语行为时，引语里的肯定说法就是该行为发生；
        # 引语内的否定句仍不算（避免“我不会取回”被当成请求）。
        for part in (move, search, other):
            keep = [span for span in part["modal"]
                    if not NEGATION_RE.search(body[slice(*_clause_at(body, span["start"]))])]
            if keep:
                part["affirmed"] = part["affirmed"] + keep
                part["modal"] = [span for span in part["modal"] if span not in keep]
    # 明确反证：主体被否定执行，或主客体反转
    for part in (move, search, other):
        if part["reversed"] >= 0:
            pos = part["reversed"]
            start, end = _clause_at(body, pos)
            return {"status": "unmet",
                    "evidence": [{"text": body[start:end], "start": start, "end": end}],
                    "reason": "正文把主体与受体写反，约束未按指定对象发生"}
    if (move["negated"] or (search and search["negated"])) and not move["affirmed"] and \
            not (search and search["affirmed"]):
        return {"status": "unmet", "evidence": (move["negated"] or search["negated"])[:2],
                "reason": "正文明确否定该动作发生"}
    # 本章约束被推迟到明天/以后
    if "本章" in spec["description"] and move["modal"]:
        span = move["modal"][0]
        clause = body[span["start"]:span["end"]]
        if any(k in clause for k in ("明天", "以后", "下次", "改天", "今夜留", "留在家里")):
            return {"status": "unmet", "evidence": [span],
                    "reason": "正文把该动作推迟到本章之外，且本章未完成"}
    if not move["affirmed"] and move["modal"]:
        return {"status": "unmet", "evidence": move["modal"][:2],
                "reason": "正文只把该行程写成计划/梦境/提及，本章未实际发生"}
    if place:
        if not move["affirmed"]:
            return {"status": "unknown", "evidence": (move["modal"] + move["negated"])[:2],
                    "reason": "正文没有主体抵达该地点的肯定表述；未出现：" + place}
        if search_actions and not search["affirmed"]:
            return {"status": "unknown", "evidence": move["affirmed"][:2],
                    "reason": "正文抵达地点但没有完成指定寻找动作；未出现：" +
                              "、".join(search_actions)}
    if other_actions and other["negated"] and not other["affirmed"]:
        return {"status": "unmet", "evidence": other["negated"][:2],
                "reason": "正文明确否定约束动作发生"}
    if other_actions and not other["affirmed"]:
        return {"status": "unknown", "evidence": (move["affirmed"] + search["affirmed"])[:2],
                "reason": "正文缺少约束动作；未出现：" + "、".join(other_actions)}
    evidence = (move["affirmed"] + search["affirmed"] + other["affirmed"])[:3]
    if not evidence and not spec["actions"] and place and place in body:
        pos = body.find(place)
        start, end = _clause_at(body, pos)
        evidence = [{"text": body[start:end], "start": start, "end": end}]
    if evidence:
        return {"status": "met", "evidence": evidence,
                "reason": "正文出现约束的主体、动作与对象/地点，证据可定位"}
    return {"status": "unknown", "evidence": [],
            "reason": "正文无对应线索；未出现：" + "、".join(spec["actions"] or [place] or ["（无可核对词）"])}


def evaluate_forbidden_plot(body: str, description: str) -> dict[str, Any]:
    spec = parse_plot(description)
    subject, obj, item, place = spec["subject"], spec["object"], spec["item"], spec["place"]
    actions = tuple(spec["actions"])
    reveal = any(a in actions for a in REVEAL_ACTIONS) or "揭穿" in spec["core"]
    if reveal:
        quotes = _quote_spans(body)
        reveal_actions = tuple(a for a in REVEAL_ACTIONS + ("揭穿",) if a in body) or ("揭穿",)
        spans = _action_spans(body, reveal_actions, subject, obj)
        violated = list(spans["affirmed"])
        for hint in REVEAL_HINTS:
            for match in re.finditer(re.escape(hint), body):
                pos = match.start()
                if _clause_polarity(body, pos, quotes) != "affirmed":
                    continue
                start, end = _clause_at(body, pos)
                clause = body[start:end]
                if (obj and obj in clause) or "秘密" in clause:
                    violated.append({"text": clause, "start": start, "end": end})
        if violated:
            return {"status": "unmet", "evidence": violated[:2],
                    "reason": "正文实际揭穿了被禁止的秘密"}
        return {"status": "met", "evidence": [], "reason": "正文没有实际揭穿该秘密"}
    if not actions and not place:
        if spec["core"] and spec["core"] in body:
            pos = body.find(spec["core"])
            return {"status": "unmet",
                    "evidence": [{"text": spec["core"], "start": pos, "end": pos + len(spec["core"])}],
                    "reason": "正文出现被禁止的原文表述"}
        return {"status": "met", "evidence": [], "reason": "正文未出现该禁止项"}
    only_move = all(a in MOVE_ACTIONS for a in actions)
    spans = _action_spans(body, actions, subject, obj, place, require_object=not only_move)
    violated = list(spans["affirmed"])
    if violated:
        return {"status": "unmet", "evidence": violated[:2],
                "reason": "正文肯定出现了被禁止的主体、动作与对象"}
    return {"status": "met", "evidence": [], "reason": "正文没有该禁止动作的肯定出现"}
