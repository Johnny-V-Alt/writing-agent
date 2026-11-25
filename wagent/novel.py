from __future__ import annotations

from typing import Callable, Optional, Sequence

from . import llm, skills as skill_mod
from .index.retrieve import Hit, format_context, multi_search, search
from .index.store import Store

Progress = Optional[Callable[[str], None]]

OUTLINE_SYSTEM = """你是历史小说的结构编剧。依据给定史料写章节大纲，只输出 JSON：

{"title": "书名或本卷名",
 "logline": "一句话故事内核",
 "span": "故事覆盖的时间与地域范围",
 "characters": [{"name": "人物", "real": true, "note": "身份、立场、与史实的关系"}],
 "chapters": [{"n": 1, "title": "章名", "time": "具体年月", "place": "地点",
               "cast": ["出场人物"], "beats": ["情节推进点"],
               "anchors": ["本章必须扣住的史实，写清是什么"],
               "conflict": "本章的核心矛盾"}]}

铁律：
1. 时间线、职官、地名、事件顺序、制度细节，只能来自「史料」；史料没写的，就不要写成确定事实。
2. 虚构人物允许存在，但必须标 real=false，且不得改变真实事件的走向。
3. anchors 必须能在史料里找到对应，写具体（人名、年月、事件），不要写「符合史实」这种空话。"""

DRAFT_SYSTEM = """你是小说家，现在写一章正文。

事实规则（最高优先级）：
1. 凡涉及真实人物、时间、地点、职官、制度、战事、政令，只能依据「史料片段」；史料没提供的细节，用不确定的写法（人物的猜测、传闻、视角局限）来处理，不要凭空断言。
2. 不得让真实事件的结果偏离史料。
3. 正文里不要出现书名号引注、页码、脚注标记这类学术痕迹。

输出格式：
先写正文；正文之后空一行，写一行 `---`，再写「史实锚点」小节，逐条列出本章用到的史料及页码（格式：- 事实 —（《书名》p.页码））。

文风规则见下方「文风要求」，它只决定怎么写，不能用来推翻事实规则。"""

CHECK_SYSTEM = """你是史料校对。给你若干「待核查陈述」和为每条检索到的「史料证据」，逐条判定。只输出 JSON：

{"items": [{"claim": "原陈述", "verdict": "一致|存疑|矛盾|资料未覆盖",
            "reason": "依据证据说明，20-60 字", "cite": "《书名》p.页码，没有就留空"}]}

判定标准：证据直接支持=一致；证据与之冲突=矛盾；证据相关但不足以确认=存疑；检索不到相关证据=资料未覆盖。不要用常识补证据。"""

CLAIM_SYSTEM = """从小说正文里挑出需要核对史料的事实性陈述（真实人物的行动与职务、时间、地点、机构、政令、战事、数字）。
纯虚构人物的内心活动、景物描写、对白语气不要挑。只输出 JSON：
{"claims": [{"claim": "陈述原文或压缩", "query": "用于检索史料的关键词短句"}]}
最多 12 条，按重要性排。"""


def _fact_pack(store: Store, queries: Sequence[str], books: Optional[Sequence[str]], k: int = 6, max_chars: int = 9000) -> tuple[str, list[Hit]]:
    hits = multi_search(store, [q for q in queries if q], k=k, books=books, kind="fact")[:12]
    return format_context(hits, max_chars=max_chars), hits


def outline(
    store: Store,
    premise: str,
    chapters: int = 8,
    books: Optional[Sequence[str]] = None,
    progress: Progress = None,
) -> dict:
    if progress:
        progress("检索史料…")
    seed = search(store, premise, k=10, books=books, kind="fact")
    context, _ = _fact_pack(store, [premise] + [h.chapter for h in seed[:4]], books, k=6)
    if not context:
        raise ValueError("事实库 I1 里没有检索到相关史料，先按「事实库」导入《剑桥民国史》这类史料")
    if progress:
        progress("拟章节大纲…")
    data = llm.chat_json(
        f"故事设定：{premise}\n目标章数：{chapters}\n\n史料：\n{context}",
        OUTLINE_SYSTEM,
        temperature=0.5,
        settings=store.s,
    )
    data["markdown"] = outline_markdown(data)
    data["sources"] = sorted({h.source for h in seed})
    return data


def outline_markdown(data: dict) -> str:
    lines = [f"# {data.get('title') or '未命名'}", ""]
    if data.get("logline"):
        lines += [f"> {data['logline']}", ""]
    if data.get("span"):
        lines += [f"时空范围：{data['span']}", ""]
    cast = data.get("characters") or []
    if cast:
        lines += ["## 人物", ""]
        for c in cast:
            mark = "史实" if c.get("real") else "虚构"
            lines.append(f"- {c.get('name','')}（{mark}）：{c.get('note','')}")
        lines.append("")
    lines += ["## 章节", ""]
    for ch in data.get("chapters") or []:
        lines.append(f"### 第{ch.get('n','')}章　{ch.get('title','')}")
        meta = "　".join(x for x in [ch.get("time", ""), ch.get("place", "")] if x)
        if meta:
            lines.append(f"时间地点：{meta}")
        if ch.get("cast"):
            lines.append("出场：" + "、".join(ch["cast"]))
        if ch.get("conflict"):
            lines.append(f"矛盾：{ch['conflict']}")
        for b in ch.get("beats") or []:
            lines.append(f"- {b}")
        for a in ch.get("anchors") or []:
            lines.append(f"- 史实锚点：{a}")
        lines.append("")
    return "\n".join(lines)


def draft_chapter(
    store: Store,
    brief: str,
    words: int = 2500,
    books: Optional[Sequence[str]] = None,
    context_text: str = "",
    skill: Optional[str] = None,
    progress: Progress = None,
) -> dict:
    """写一章正文：史实来自 I1，写法来自显式指定的技能，两者分开注入。"""
    if progress:
        progress("检索史料…")
    queries = [brief] + [ln.strip("-· ").strip() for ln in brief.splitlines() if ln.strip()][:4]
    facts, hits = _fact_pack(store, queries, books, k=6)
    if not facts:
        raise ValueError("这一章在事实库 I1 里检索不到支撑史料，换个说法或先补史料")

    sk = skill_mod.get_skill(skill, store.s) if skill else None
    style = skill_mod.loaded_prompt(sk) if sk else ""
    if progress:
        progress("写正文…" + (f"（按技能：{sk.name}）" if sk else "（没指定技能，用中性文风）"))

    prev = context_text.strip()
    if len(prev) > 1500:
        prev = "……\n" + prev[-1500:]
    user = (
        f"本章要求：\n{brief}\n\n目标字数：约 {words} 字\n\n"
        + (f"前文结尾（保持连贯，不要重复）：\n{prev}\n\n" if prev else "")
        + f"史料片段：\n{facts}\n\n{style}"
    )
    text = llm.chat(user, DRAFT_SYSTEM, temperature=0.85, model=store.s.writer_model, settings=store.s)
    return {"markdown": text, "sources": sorted({h.source for h in hits}), "skill": sk.name if sk else ""}


def fact_check(
    store: Store,
    text: str,
    books: Optional[Sequence[str]] = None,
    progress: Progress = None,
) -> dict:
    if not text.strip():
        raise ValueError("编辑区是空的，没有可核对的正文")
    if progress:
        progress("提取待核查陈述…")
    body = text if len(text) <= 12000 else text[:12000]
    claims = (llm.chat_json(body, CLAIM_SYSTEM, temperature=0.1, settings=store.s) or {}).get("claims") or []
    if not claims:
        return {"markdown": "没有找到需要核对史料的事实性陈述。", "items": []}

    blocks = []
    for i, c in enumerate(claims, 1):
        if progress:
            progress(f"检索证据 {i}/{len(claims)}")
        hits = search(store, str(c.get("query") or c.get("claim", "")), k=4, books=books, kind="fact")
        ev = format_context(hits, max_chars=2200) or "（检索不到相关史料）"
        blocks.append(f"待核查 {i}：{c.get('claim','')}\n证据：\n{ev}")

    if progress:
        progress("逐条判定…")
    data = llm.chat_json("\n\n".join(blocks), CHECK_SYSTEM, temperature=0.1, settings=store.s)
    items = data.get("items") if isinstance(data, dict) else []
    return {"markdown": check_markdown(items or []), "items": items or []}


def check_markdown(items: list[dict]) -> str:
    order = {"矛盾": 0, "存疑": 1, "资料未覆盖": 2, "一致": 3}
    mark = {"矛盾": "✗", "存疑": "?", "资料未覆盖": "—", "一致": "✓"}
    items = sorted(items, key=lambda x: order.get(str(x.get("verdict")), 9))
    n_bad = sum(1 for x in items if x.get("verdict") in ("矛盾", "存疑"))
    lines = [f"## 史料核对：{len(items)} 条，{n_bad} 条需要处理", ""]
    for it in items:
        v = str(it.get("verdict", ""))
        lines.append(f"- {mark.get(v, '·')} **{v}**　{it.get('claim','')}")
        reason = it.get("reason", "")
        cite = it.get("cite", "")
        lines.append(f"    - {reason}{('　' + cite) if cite else ''}")
    return "\n".join(lines)
