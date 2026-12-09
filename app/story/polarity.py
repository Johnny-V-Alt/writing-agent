"""肯定证据识别：否定、模态、未遂、反事实、传闻/梦境的措辞不得支持客观事实。"""
from __future__ import annotations

import re

CLAUSE_BREAKS = "。！？；\n，、：,:"
SENTENCE_BREAKS = "。！？；\n"

# 只匹配紧邻被断言词的否定作用域（前面不能再有分句标点）。
# 允许否定词与动词/助词之间夹少量修饰，避免“不知不觉”“不仅”“不得不”误伤。
NEGATION_RE = re.compile(
    r"(?:并没有|没有|并未|尚未|不曾|从未|从没|不是|并非|毫无|没|未|非|别|勿|不)"
    r"(?:再|曾|要|会|能|肯|敢|准|许|去|到|在|往|来|回|成|过|着|及|来得及|"
    r"真正|确实|当场|已经|最后|终于|直接|就|也|都|还|又|一直)*$"
)

MODAL_RE = re.compile(
    r"(?:梦见|梦到|做梦|梦里|梦|想象|幻想|设想|假如|如果|要是|假设|万一|倘若|"
    r"以为|本以为|原以为|差点|险些|几乎|将要|即将|打算|准备|计划|希望|害怕|担心|"
    r"听说|据说|传闻|传说|回忆|想起|记得|仿佛|似乎|好像|可能|也许|大概|恐怕|"
    r"说起|提到|提及|谈起|谈到|声称|宣称|据称|所谓|转述|口口相传|"
    r"想去|要去|要去找|要去见|要去问|要杀|要救|要拿|要交|要离开|要回)"
)

SUBJECTIVE_EPISTEMICS = {"dream", "plan", "negation", "counterfactual", "hypothetical", "unknown", "imagination", "belief", "hearsay", "reported",
                         "subjective", "rumor", "lie", "suspicion"}


def _segment_start(text: str, pos: int, breaks: str) -> int:
    start = 0
    for i in range(pos - 1, -1, -1):
        if text[i] in breaks:
            start = i + 1
            break
    return start


def clause_before(text: str, pos: int) -> str:
    return text[_segment_start(text, pos, CLAUSE_BREAKS):pos]


def sentence_before(text: str, pos: int) -> str:
    return text[_segment_start(text, pos, SENTENCE_BREAKS):pos]


def occurrence_polarity(text: str, pos: int) -> str:
    """返回 affirmed / negated / modal / counterfactual。"""
    sentence = sentence_before(text, pos)
    if MODAL_RE.search(sentence):
        return "modal"
    if NEGATION_RE.search(clause_before(text, pos)):
        return "negated"
    return "affirmed"


def occurrences(text: str, tokens: list[str] | tuple[str, ...]) -> list[dict]:
    """按 token 长度降序查找所有出现位置，并标注作用域。"""
    found: list[dict] = []
    occupied: list[tuple[int, int]] = []
    for token in sorted({t for t in tokens if t}, key=len, reverse=True):
        start = 0
        while True:
            pos = text.find(token, start)
            if pos < 0:
                break
            end = pos + len(token)
            if not any(a <= pos < b or a < end <= b or (pos <= a and b <= end) for a, b in occupied):
                found.append({"token": token, "start": pos, "end": end,
                              "polarity": occurrence_polarity(text, pos),
                              "text": text[pos:end]})
                occupied.append((pos, end))
            start = pos + 1
    return sorted(found, key=lambda x: x["start"])


def affirmed(text: str, tokens: list[str] | tuple[str, ...]) -> list[dict]:
    return [o for o in occurrences(text, tokens) if o["polarity"] == "affirmed"]


def disaffirmed(text: str, tokens: list[str] | tuple[str, ...]) -> list[dict]:
    return [o for o in occurrences(text, tokens) if o["polarity"] != "affirmed"]
