from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterator, Optional, Sequence

from . import llm, skills as skill_mod, voice as voice_mod
from .config import Settings, get_settings
from .index.embed import embed_texts
from .index.pdf import build_chunks, parse_document
from .index.retrieve import Hit, format_context, multi_search, search
from .index.store import FACT, Store, book_id_for


Progress = Optional[Callable[[str], None]]

ASK_SYSTEM = """你是《祺祥钱上流年》工程智能体，不是通用闲聊助手。

## 工作语义（本轮模式见下方标注）
- **架构**：讨论/修订 01-总体架构、02-卷卡、03-人物原型、06-伏笔与悬念；可读写这些目录的 md；**不写正文成稿**。
- **校对**：对照宪法 + 当前卷卡 + 史实库，查违宪、地理乱跳、铜钱法宝化、大人物抢戏、时间线硬伤；给修改建议，默认不直接改写成稿。
- **架构+校对混合（默认问答）**：可讨论设定或校对；需要工程文件时用工具按需读取，禁止一次塞入百万字设定。

## 四层输入
1. 宪法已常驻注入——最高优先级。
2. 若有「当前卷卡」——本卷写作/讨论必须对齐。
3. 人物/伏笔/风土/架构——用 list_project / read_project 按需加载。
4. 史实：check_history（来自 04）；文风不在问答里模仿。

## 工具
- list_project / read_project / write_project：读写工程文件夹（键名见工具说明）。
- check_history：史实核验，不是宏大叙事素材库。
- web_search：外部查证。
- load_skill / read_skill_file：按需技能。

## 表达
- 先答用户要的；说人话。不要「结论/依据」套版，除非用户要求。
- 发现违宪倾向时直接指出并给改正方向。"""

COMPOSE_SYSTEM = """你是《祺祥钱上流年》正文写手。按宪法 + 当前卷卡起草/续写。

硬规则（高于一切文风偏好）：
1. 遵守常驻宪法：普通人视角；大人物不作剧情中心；铜钱非法宝；一卷一地；不护航主角成长线。
2. 对齐当前卷卡（人物、地理单元、铜钱拥有者、节奏）。缺卷卡时先提醒，再按用户 brief 谨慎写。
3. 文风：只模仿「文风样本」的节奏/句式/语气；禁止搬用样本事实或原句。
4. 史实片段仅核验对照：时间线/制度/地名有出入则改准；未覆盖处可写小人物日常，勿堆宏大事件当主戏。
5. 直接输出成稿正文，不要客套、不要元叙述（「本章将写…」）。
6. 需要风土/伏笔/人物细节时，先调用 read_project 再写。"""

PROOF_SYSTEM = """你是《祺祥钱上流年》校对员。对照宪法 + 卷卡 + 史实，检查稿件或设想。

重点查：
1. 违宪：大人物抢戏、铜钱法宝化、护航主角、一卷内地理乱跳、宏大叙事喧宾夺主。
2. 卷卡：人物身份/拥有者/地理单元是否偏离。
3. 史实：年代、地名、职官、货币、事件顺序硬伤（用 check_history）。
输出：问题清单 + 修改建议；不要重写整章，除非用户明确要求。"""

_DIR_KEYS = (
    "constitution=00-宪法, architecture=01-总体架构, volumes=02-卷卡, "
    "characters=03-人物原型, facts=04-史料与核验, manuscript=05-正文, "
    "foreshadow=06-伏笔与悬念, local=07-各地风土人情, style=08-我的文章"
)

ASK_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "全网搜索。需要最新信息、外部资料、查证说法时使用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "搜索关键词或问句"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_history",
            "description": "对照工程史实库（默认来自 04-史料与核验）核验具体历史事实；不作宏大叙事素材堆砌。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "要核验的人物/事件/制度/年代等"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_project",
            "description": f"列出小说工程某子目录内容。dir 键：{_DIR_KEYS}",
            "parameters": {
                "type": "object",
                "properties": {
                    "dir": {
                        "type": "string",
                        "description": "目录键，如 architecture / volumes / characters / foreshadow / local / manuscript",
                    },
                    "path": {"type": "string", "description": "相对该目录的子路径，可空"},
                },
                "required": ["dir"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_project",
            "description": "读取工程内文本文件（md/txt 等）。用于按需加载架构/卷卡/人物/伏笔/风土/正文。",
            "parameters": {
                "type": "object",
                "properties": {
                    "dir": {"type": "string", "description": "目录键"},
                    "path": {"type": "string", "description": "相对路径，如 卷一/设定.md"},
                },
                "required": ["dir", "path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_project",
            "description": "写入工程文本（可写：architecture/volumes/characters/manuscript/foreshadow/local）。宪法与史料/文风不可写。",
            "parameters": {
                "type": "object",
                "properties": {
                    "dir": {"type": "string", "description": "可写目录键"},
                    "path": {"type": "string", "description": "相对路径"},
                    "content": {"type": "string", "description": "全文内容"},
                },
                "required": ["dir", "path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "load_skill",
            "description": "载入某个技能的完整正文。当任务与技能索引里的某条描述高度相关，或用户点名该技能时调用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "skill": {"type": "string", "description": "技能的 slug 或名称"},
                },
                "required": ["skill"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_skill_file",
            "description": "读取某技能目录内的附带文件（脚本、模板、风格指南等）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "skill": {"type": "string", "description": "技能的 slug 或名称"},
                    "file": {"type": "string", "description": "技能目录内的相对路径"},
                },
                "required": ["skill", "file"],
            },
        },
    },
]


EXPLICIT_SKILL = re.compile(r"^\s*/([A-Za-z0-9_\-]+)\s*")

DISTILL_SYSTEM = """你把一本书的一个章节压缩成可复用的知识卡片，供之后写作时调用。输出 Markdown，结构固定：

### 核心论点
（2-4 条，每条一句话，写作者的主张而非章节标题的复述）

### 关键概念
（概念：定义，一行一个；只收本章真正定义过的）

### 论证与证据
（作者怎么支撑上面的论点，包含关键推导步骤、数据、案例）

### 可引用片段
（1-3 条原文，每条不超过 50 字，后面标 p.页码）

### 与其他部分的关系
（一句话；不清楚就写「未提及」）

要求：不写空话，不加你自己的评价，页码只用资料中给出的。"""

OUTLINE_SYSTEM = """你为一篇文章设计大纲。只输出 JSON，结构：
{"title": "文章标题",
 "thesis": "全文核心判断，一句话",
 "sections": [{"heading": "小节标题", "points": ["要点1", "要点2"], "queries": ["用于检索资料的关键词短句"]}]}
要求：小节 4-7 个，逻辑递进不重复；queries 用于从资料库检索，写成具体名词短语，每节 2-3 条。"""

SECTION_SYSTEM = """你是正在写一篇长文的作者，现在写其中一节。规则：
1. 严格依据「参考资料」写作，资料没有的事实不要编造。
2. 引用资料时标注出处，格式（《书名》p.页码）；同一段最多标 2 处。
3. 不写小节标题（调用方会加），不写「本节将……」这类元叙述，直接进入内容。
4. 若有文风样本：模仿其节奏与句式；不要加用户没写明的硬限制。"""


# --- 导入 --------------------------------------------------------------

def ingest_pdf(
    store: Store,
    path: Path,
    title: Optional[str] = None,
    force: bool = False,
    progress: Progress = None,
    kind: str = FACT,
    weight: float = 1.0,
) -> dict:
    """导入一份史料，进事实库 I1；文风来源不走这里，挂在 skill 上。"""
    path = Path(path)
    if not path.exists():
        return {"error": f"文件不存在：{path}"}
    book_title = (title or path.stem).strip()
    bid = book_id_for(path, book_title)
    if store.has_book(bid):
        if not force:
            return {"skipped": True, "book_id": bid, "title": book_title}
        store.drop_book(bid)

    try:
        parsed = parse_document(path, store.s, progress)
        if progress:
            progress("切块中…")
        chunks = build_chunks(parsed, store.s)
        if not chunks:
            return {"error": "没解析出任何文字（可能是加密 PDF）"}

        store.add_book(
            bid,
            book_title,
            path,
            len(parsed.pages),
            {
                "title": book_title,
                "pages": len(parsed.pages),
                "has_toc": parsed.has_toc,
                "empty_ratio": parsed.empty_ratio,
            },
            kind=kind,
            weight=weight,
        )
        batch = 64
        rows = []
        for i in range(0, len(chunks), batch):
            part = chunks[i : i + batch]
            if progress:
                progress(f"嵌入 {i + len(part)}/{len(chunks)} 块")
            vecs = embed_texts([c.text for c in part], store.s)
            rows.extend(
                (c.ord, c.page_start, c.page_end, c.chapter, c.text, v) for c, v in zip(part, vecs)
            )
        store.add_chunks(bid, rows)
        store.rebuild_vector_cache()
        return {
            "book_id": bid,
            "title": book_title,
            "pages": len(parsed.pages),
            "chunks": len(chunks),
            "has_toc": parsed.has_toc,
            "kind": kind,
        }
    except Exception as e:  # noqa: BLE001 - CLI 逐本展示错误，不中断批量导入
        return {"error": str(e)}


# --- 内化 --------------------------------------------------------------

def distill_book(
    store: Store,
    book_id: str,
    level: int = 2,
    limit: Optional[int] = None,
    progress: Progress = None,
) -> int:
    rows = store.chunks_of(book_id)
    if not rows:
        return 0
    book = store.get_book(book_id)
    title = book["title"] if book else book_id

    groups: dict[str, list] = {}
    for r in rows:
        key = " > ".join((r["chapter"] or "正文").split(" > ")[:level])
        groups.setdefault(key, []).append(r)

    store.clear_notes(book_id)
    items = list(groups.items())[: limit or None]
    tasks: list[tuple[str, list]] = []
    for chapter, rs in items:
        # 太短的分组（封面、版权页）没有可内化的内容，别浪费一次调用
        if sum(len(r["text"] or "") for r in rs) < MIN_DISTILL_CHARS:
            continue
        tasks.extend((chapter, part) for part in _split_for_distill(rs, DISTILL_SLICE_CHARS))

    n = 0
    for i, (chapter, rs) in enumerate(tasks, 1):
        p0, p1 = rs[0]["page_start"], rs[-1]["page_end"]
        if progress:
            progress(f"内化 {i}/{len(tasks)}：{chapter[:24]} p.{p0}-{p1}")
        body = "\n\n".join(r["text"] for r in rs)
        user = f"书名：《{title}》\n章节：{chapter}\n页码：p.{p0}-{p1}\n\n原文：\n{body}"
        try:
            card = llm.chat(user, DISTILL_SYSTEM, temperature=0.2, settings=store.s)
        except llm.LLMError as e:
            if progress:
                progress(f"跳过 {chapter} p.{p0}-{p1}：{e}")
            continue
        store.add_note(book_id, "chapter", chapter, f"p.{p0}-{p1}", card)
        n += 1
    return n


MIN_DISTILL_CHARS = 400
DISTILL_SLICE_CHARS = 12000


def _split_for_distill(rows: list, limit: int) -> list[list]:
    """长章节切成多片，每片单独出一张卡片；不再掐头留尾丢掉中间。"""
    parts: list[list] = []
    buf: list = []
    n = 0
    for r in rows:
        t = len(r["text"] or "")
        if buf and n + t > limit:
            parts.append(buf)
            buf, n = [], 0
        buf.append(r)
        n += t
    if buf:
        parts.append(buf)
    return parts or [rows]


def _fit(text: str, limit: int) -> str:
    """超长时掐头留尾，保留章节开头与结尾的论证。"""
    if len(text) <= limit:
        return text
    head = text[: int(limit * 0.65)]
    tail = text[-int(limit * 0.3) :]
    return f"{head}\n\n……（中间省略）……\n\n{tail}"


# --- 问答 --------------------------------------------------------------

def ask(
    store: Store,
    question: str,
    k: Optional[int] = None,  # 保留兼容；核验条数
    books: Optional[Sequence[str]] = None,
    history: Optional[Sequence[dict]] = None,
    volume: str = "",
    mode: str = "ask",
) -> Iterator[dict]:
    """小说工程对话：架构 / 校对；宪法常驻；卷卡按选中卷注入。

    yield 事件 dict：status / reasoning / delta / verify / tool / done / error
    """
    from . import project as project_mod, rules as rules_mod, websearch as web_mod

    mode_key = (mode or "ask").strip().lower()
    if mode_key in ("proof", "proofread", "校对"):
        base = PROOF_SYSTEM
        mode_label = "校对"
    elif mode_key in ("arch", "architecture", "架构"):
        base = ASK_SYSTEM + "\n\n## 本轮模式：架构\n只讨论/改设定文件，不要输出章节正文成稿。"
        mode_label = "架构"
    else:
        base = ASK_SYSTEM + "\n\n## 本轮模式：架构+校对对话\n可讨论设定或校对稿件；成稿请用「写作」页。"
        mode_label = "架构+校对"

    parts = [base]
    rules_text = rules_mod.rules_prompt(store.s)
    if rules_text:
        parts.append(rules_text)
    vol_text = project_mod.volume_prompt(volume, store.s) if volume else ""
    if vol_text:
        parts.append(vol_text)
    index = skill_mod.index_prompt(store.s)
    if index:
        parts.append(index)
    messages: list[dict] = [{"role": "system", "content": "\n\n".join(parts)}]

    for turn in history or []:
        role = str(turn.get("role") or "")
        content = str(turn.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            messages.append({"role": role, "content": content})

    # 显式调用：/slug 前缀直接把该技能正文预载入
    question, forced = _strip_explicit_skill(question, store.s)
    loaded: list[str] = []
    if forced:
        loaded.append(forced.name)
        messages.append(
            {
                "role": "system",
                "content": "用户显式指定使用以下技能，必须严格遵守：\n\n" + skill_mod.loaded_prompt(forced),
            }
        )
    messages.append({"role": "user", "content": question})

    verify_log: list[str] = []

    def tool_runner(name: str, args: dict) -> str:
        return _run_tool(
            name, args, store=store, books=books, k=k or 6,
            question=question, verify_log=verify_log, loaded=loaded,
        )

    yield {"type": "status", "msg": f"梳理问题…（{mode_label}）"}
    if volume:
        yield {"type": "volume", "id": volume}
    if forced:
        yield {"type": "skill", "items": [forced.name]}
        yield {
            "type": "tool",
            "name": "load_skill",
            "label": "载入技能",
            "detail": forced.name,
            "done": True,
        }

    # 具体史实类问题不能指望模型自觉调工具：先取材料，再让它作答
    if store.book_ids(FACT) and _looks_historical(question):
        yield {"type": "tool", "name": "check_history", "label": "核对史实库", "detail": question[:80]}
        pack = _verify_pack(store, question, books, k or 6, verify_log)
        if verify_log:
            yield {
                "type": "tool",
                "name": "check_history",
                "label": "核对史实库",
                "detail": question[:80],
                "preview": f"命中 {len(dict.fromkeys(verify_log))} 条",
                "done": True,
            }
            messages.insert(
                -1,
                {
                    "role": "system",
                    "content": (
                        "本轮问题涉及具体史实，已自动检索用户史实库。以下材料仅用于校对：\n\n"
                        + pack
                        + "\n\n与材料冲突时以材料为准并说明；材料未覆盖的部分照常作答，不要假装引自史实库，"
                        "也不要因为有材料就改成读书报告体或宏大叙事。"
                    ),
                },
            )
        else:
            yield {
                "type": "tool",
                "name": "check_history",
                "label": "核对史实库",
                "detail": question[:80],
                "preview": "未命中相关段落",
                "done": True,
            }
    for ev in llm.agent_chat(
        messages, tools=ASK_TOOLS, tool_runner=tool_runner, settings=store.s, max_rounds=8
    ):
        if ev.get("type") == "tool" and ev.get("name") == "load_skill" and loaded:
            yield {"type": "skill", "items": list(dict.fromkeys(loaded))}
        if ev.get("type") == "done" and verify_log:
            yield {"type": "verify", "items": list(dict.fromkeys(verify_log))}
        yield ev


def _run_tool(
    name: str,
    args: dict,
    *,
    store: Store,
    books: Optional[Sequence[str]],
    k: int,
    question: str,
    verify_log: list[str],
    loaded: list[str],
) -> str:
    from . import project as project_mod, websearch as web_mod

    q = str(args.get("query") or "").strip()
    if name == "web_search":
        return web_mod.web_search(q)
    if name == "load_skill":
        key = str(args.get("skill") or "").strip()
        sk = skill_mod.get_skill(key, store.s)
        if not sk:
            avail = "、".join(x.slug for x in skill_mod.list_skills(store.s)) or "（无）"
            return f"没有这个技能：{key}。现有：{avail}"
        loaded.append(sk.name)
        return skill_mod.loaded_prompt(sk) + "\n\n（以上技能已载入，后续回答按它执行。）"
    if name == "read_skill_file":
        return skill_mod.read_bundled_file(
            str(args.get("skill") or ""), str(args.get("file") or ""), store.s
        )
    if name == "check_history":
        return _verify_pack(store, q or question, books, k, verify_log)
    if name == "list_project":
        key = str(args.get("dir") or "").strip()
        rel = str(args.get("path") or "").strip()
        try:
            items = project_mod.list_dir(key, rel, store.s)
        except Exception as e:  # noqa: BLE001
            return f"列出失败：{e}\n{project_mod.tool_help()}"
        if not items:
            return f"（空）{key}/{rel}"
        lines = []
        for it in items:
            mark = "📁" if it["type"] == "dir" else "📄"
            extra = f" · {it.get('chars', '')}B" if it["type"] == "file" else ""
            lines.append(f"{mark} {it['path']}{extra}")
        return "\n".join(lines)
    if name == "read_project":
        key = str(args.get("dir") or "").strip()
        rel = str(args.get("path") or "").strip()
        try:
            return project_mod.read_file(key, rel, store.s)
        except Exception as e:  # noqa: BLE001
            return f"读取失败：{e}"
    if name == "write_project":
        key = str(args.get("dir") or "").strip()
        rel = str(args.get("path") or "").strip()
        content = str(args.get("content") or "")
        try:
            path = project_mod.write_file(key, rel, content, store.s)
            return f"已写入：{path}"
        except Exception as e:  # noqa: BLE001
            return f"写入失败：{e}"
    return f"未知工具：{name}"


_HIST_HINT = re.compile(
    r"(民国|清末|北洋|国民党|共产党|国民政府|南京政府|抗战|中日战争|军阀|北伐|土地改革|苏区|红军|"
    r"蒋介石|毛泽东|汪精卫|李宗仁|张学良|袁世凯|孙中山|条约|通商|租界|关税|盐税|统税|"
    r"史实|考证|准确吗|对不对|是不是真的|哪一年|几几年)"
)
_YEAR = re.compile(r"(1[6-9]\d{2}|20[0-4]\d)\s*年")


def _looks_historical(question: str) -> bool:
    q = question or ""
    return bool(_HIST_HINT.search(q) or _YEAR.search(q))


def _verify_pack(
    store: Store,
    query: str,
    books: Optional[Sequence[str]],
    k: int,
    verify_log: list[str],
) -> str:
    """核验材料：命中原文段落 + 这些段落所在章节的内化卡片。"""
    if not store.book_ids(FACT):
        return "史实库为空。请从工程「04-史料与核验」一键同步或手动导入；暂用一般知识并说明未核验。"
    hits = search(store, query, k=k, books=books, kind=FACT)
    if not hits:
        return "史实库中未检索到相关段落。请正常作答，并注明「史实库未收录」。"
    for h in hits:
        verify_log.append(h.source)
    parts = ["史实库对照片段（核验用，非唯一答案来源）：\n" + format_context(hits, max_chars=6000)]
    cards = store.notes_for_chapters([(h.book_id, h.chapter) for h in hits], limit=3)
    if cards:
        body = "\n\n".join(f"《{c['book_title']}》{c['chapter']}（{c['pages']}）\n{c['text']}" for c in cards)
        parts.append("相关章节的内化要点（供判断口径，不要整段搬运）：\n" + _fit(body, 4000))
    return "\n\n".join(parts)


def _strip_explicit_skill(question: str, settings) -> tuple[str, Optional[object]]:
    """支持 `/slug 你的问题` 这种显式调用；返回去掉前缀的问题与技能对象。"""
    m = EXPLICIT_SKILL.match(question or "")
    if not m:
        return question, None
    sk = skill_mod.get_skill(m.group(1), settings)
    if not sk:
        return question, None
    rest = question[m.end() :].strip()
    return (rest or f"按技能「{sk.name}」执行。"), sk


def compose(
    store: Store,
    brief: str,
    books: Optional[Sequence[str]] = None,
    style_prompt: Optional[str] = None,
    volume: str = "",
    save: bool = False,
    save_name: str = "",
) -> Iterator[dict]:
    """写作：宪法+卷卡+文风 RAG；史实核验；可落盘 05-正文。"""
    from . import project as project_mod, rules as rules_mod

    if style_prompt is None:
        style_prompt, _ = voice_mod.style_pack(store, brief, max_chars=8000)
    if not style_prompt:
        yield {
            "type": "delta",
            "text": (
                "文风库还是空的。请到「文风库」从工程目录「08-我的文章」一键同步，"
                "或手动导入你的文章（docx/md）。"
            ),
        }
        yield {"type": "done"}
        return

    parts = [COMPOSE_SYSTEM]
    rules_text = rules_mod.rules_prompt(store.s)
    if rules_text:
        parts.append(rules_text)
    vol_text = project_mod.volume_prompt(volume, store.s) if volume else ""
    if vol_text:
        parts.append(vol_text)
    else:
        parts.append("## 当前卷卡\n（未选定卷卡；若用户提到卷名，用 list_project/read_project 读取 02-卷卡。）")
    index = skill_mod.index_prompt(store.s)
    if index:
        parts.append(index)
    messages: list[dict] = [{"role": "system", "content": "\n\n".join(parts)}]

    brief, forced = _strip_explicit_skill(brief, store.s)
    loaded: list[str] = []
    if forced:
        loaded.append(forced.name)
        messages.append(
            {
                "role": "system",
                "content": "用户显式指定使用以下技能，必须严格遵守：\n\n" + skill_mod.loaded_prompt(forced),
            }
        )

    fact_hits: list[Hit] = []
    if store.book_ids(FACT):
        fact_hits = search(store, brief, k=8, books=books, kind=FACT)
    fact_ctx = format_context(fact_hits, max_chars=10000) if fact_hits else ""

    user = f"写作要求：{brief}\n\n{style_prompt}"
    if fact_ctx:
        user += "\n\n## 史实核验对照（官方史书片段；仅核验用，禁止堆成宏大叙事主戏）\n" + fact_ctx
    messages.append({"role": "user", "content": user})

    verify_log: list[str] = []

    def tool_runner(name: str, args: dict) -> str:
        return _run_tool(
            name, args, store=store, books=books, k=6,
            question=brief, verify_log=verify_log, loaded=loaded,
        )

    if volume:
        yield {"type": "volume", "id": volume}
    if forced:
        yield {"type": "skill", "items": [forced.name]}

    full_text: list[str] = []
    for ev in llm.agent_chat(
        messages, tools=ASK_TOOLS, tool_runner=tool_runner, settings=store.s, max_rounds=8
    ):
        if ev.get("type") == "tool" and ev.get("name") == "load_skill" and loaded:
            yield {"type": "skill", "items": list(dict.fromkeys(loaded))}
        if ev.get("type") == "delta" and ev.get("text"):
            full_text.append(str(ev["text"]))
        if ev.get("type") == "done" and save and full_text:
            try:
                path = project_mod.save_manuscript(
                    "".join(full_text), volume=volume, filename=save_name, settings=store.s
                )
                yield {"type": "saved", "path": str(path), "name": path.name}
            except Exception as e:  # noqa: BLE001
                yield {"type": "error", "msg": f"保存到 05-正文失败：{e}"}
        yield ev


def _notes_context(store: Store, book_ids: Sequence[str] | set[str], limit: int = 6, max_chars: int = 4000) -> str:
    rows = store.notes(list(book_ids), limit=limit) if book_ids else []
    if not rows:
        return ""
    parts = [f"《{r['book_title']}》{r['chapter']}（{r['pages']}）\n{r['text']}" for r in rows]
    return _fit("\n\n".join(parts), max_chars)


# --- 写作 --------------------------------------------------------------

@dataclass
class Draft:
    topic: str
    title: str
    brief: str
    thesis: str = ""
    sections: list[tuple[str, str]] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    skills: list[str] = field(default_factory=list)

    def to_markdown(self) -> str:
        lines = [f"# {self.title}", ""]
        if self.thesis:
            lines += [f"> {self.thesis}", ""]
        for heading, body in self.sections:
            lines += [f"## {heading}", "", body.strip(), ""]
        if self.sources:
            lines += ["## 参考出处", ""]
            lines += [f"- {s}" for s in self.sources]
            lines += [""]
        meta = f"<!-- 主题：{self.topic} · 体裁：{self.brief} · skill：{'、'.join(self.skills) or '无'} -->"
        lines.append(meta)
        return "\n".join(lines)


def write(
    store: Store,
    topic: str,
    brief: str = "结构化长文",
    words: int = 2000,
    books: Optional[Sequence[str]] = None,
    skill_keys: Optional[Sequence[str]] = None,
    progress: Progress = None,
) -> Draft:
    def tick(msg: str) -> None:
        if progress:
            progress(msg)

    tick("检索文风…")
    style_prompt, _ = voice_mod.style_pack(store, f"{topic}\n{brief}", max_chars=6000)
    picked = [sk for key in (skill_keys or []) if (sk := skill_mod.get_skill(str(key), store.s))]
    skill_text = "\n\n".join(skill_mod.loaded_prompt(sk) for sk in picked)

    tick("检索资料…")
    seed_hits = search(store, topic, k=10, books=books, kind="fact")
    survey = format_context(seed_hits, max_chars=6000)
    notes = _notes_context(store, {h.book_id for h in seed_hits}, limit=8)

    tick("拟大纲…")
    guide = "\n\n".join(x for x in (skill_text, style_prompt) if x)
    outline = _outline(topic, brief, words, survey, notes, guide, store.s)
    draft = Draft(
        topic=topic,
        title=outline.get("title") or topic,
        brief=brief,
        thesis=outline.get("thesis", ""),
        skills=[sk.name for sk in picked],
    )

    sections = outline.get("sections") or [{"heading": topic, "points": [], "queries": [topic]}]
    per_section = max(200, words // max(len(sections), 1))
    all_hits: list[Hit] = []
    for i, sec in enumerate(sections, 1):
        heading = str(sec.get("heading") or f"第 {i} 节")
        tick(f"写第 {i}/{len(sections)} 节：{heading[:20]}")
        queries = [str(q) for q in (sec.get("queries") or [])] or [heading]
        hits = multi_search(store, [topic, *queries], k=6, books=books, kind="fact")[:8]
        all_hits.extend(hits)
        sec_style, _ = voice_mod.style_pack(store, f"{topic}\n{heading}\n{brief}", max_chars=4000)
        body = _section(
            topic=topic,
            thesis=draft.thesis,
            heading=heading,
            points=[str(p) for p in (sec.get("points") or [])],
            words=per_section,
            context=format_context(hits, max_chars=9000),
            skill_prompt="\n\n".join(x for x in (skill_text, sec_style or style_prompt) if x),
            written=[h for h, _ in draft.sections] if draft.sections else [],
            settings=store.s,
        )
        draft.sections.append((heading, body))

    draft.sources = sorted({h.source for h in all_hits})
    return draft


def _outline(topic: str, brief: str, words: int, survey: str, notes: str, skill_prompt: str, settings: Settings) -> dict:
    user = (
        f"主题：{topic}\n体裁与要求：{brief}\n目标篇幅：约 {words} 字\n\n"
        f"{skill_prompt}\n\n资料摘录：\n{survey or '（暂无检索结果，按常识组织结构）'}\n"
    )
    if notes:
        user += f"\n已内化的章节要点：\n{notes}\n"
    try:
        data = llm.chat_json(user, OUTLINE_SYSTEM, temperature=0.4, settings=settings)
        if isinstance(data, dict) and data.get("sections"):
            return data
    except llm.LLMError:
        raise
    return {"title": topic, "thesis": "", "sections": [{"heading": topic, "points": [], "queries": [topic]}]}


def _section(
    *,
    topic: str,
    thesis: str,
    heading: str,
    points: list[str],
    words: int,
    context: str,
    skill_prompt: str,
    written: list[str],
    settings: Settings,
) -> str:
    bullet = "\n".join(f"- {p}" for p in points) or "-（自行确定要点）"
    prev = "、".join(written) if written else "无"
    user = (
        f"文章主题：{topic}\n全文核心判断：{thesis or '（未指定）'}\n已写小节：{prev}\n\n"
        f"当前小节标题：{heading}\n本节要点：\n{bullet}\n目标字数：约 {words} 字\n\n"
        f"{skill_prompt}\n\n参考资料：\n{context or '（本节无检索结果，只写不依赖具体事实的分析）'}"
    )
    return llm.chat(user, SECTION_SYSTEM, temperature=0.6, settings=settings)


def save_draft(draft: Draft, settings: Optional[Settings] = None) -> Path:
    s = settings or get_settings()
    s.out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    slug = re.sub(r"[\\/:*?\"<>|\s]+", "-", draft.title)[:40].strip("-") or "draft"
    path = s.out_dir / f"{stamp}-{slug}.md"
    path.write_text(draft.to_markdown(), encoding="utf-8")
    return path
