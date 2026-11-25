from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from . import novel, skills as skill_mod
from .agent import ingest_pdf
from .index.pdf import list_docs
from .index.store import FACT, Store

Progress = Optional[Callable[[str], None]]


@dataclass
class Field:
    key: str
    label: str
    type: str = "text"  # text | textarea | number | select | checkbox | skill
    default: Any = ""
    options: list[dict] = field(default_factory=list)
    placeholder: str = ""


@dataclass
class Skill:
    slug: str
    name: str
    description: str
    fields: list[Field]
    run: Callable[[Store, dict, Progress], dict]
    output: str = "replace"  # replace | append | report | none
    group: str = "写作"

    def meta(self) -> dict:
        return {
            "slug": self.slug,
            "name": self.name,
            "description": self.description,
            "group": self.group,
            "output": self.output,
            "fields": [f.__dict__ for f in self.fields],
        }


# --- pipeline ----------------------------------------------------------

def _index_pdf(store: Store, p: dict, progress: Progress) -> dict:
    raw = str(p.get("path", "")).strip().strip('"')
    if not raw:
        raise ValueError("填一个文件或文件夹路径")
    path = Path(raw)
    files = list_docs(path) if path.is_dir() or path.suffix.lower() else [path]
    if path.is_dir() and not files:
        raise ValueError("这个目录里没有可导入的文件（支持 pdf / txt / md / docx）")
    done = []
    for f in files:
        if progress:
            progress(f"处理 {f.name}")
        done.append(ingest_pdf(store, f, force=bool(p.get("force")), progress=progress, kind=FACT))
    lines = ["## 索引完成（事实库 I1）", ""]
    for r in done:
        if r.get("error"):
            lines.append(f"- 失败：{r['error']}")
        elif r.get("skipped"):
            lines.append(f"- 已存在，跳过：{r.get('title')}")
        else:
            lines.append(f"- {r['title']} · {r['pages']} 页 · {r['chunks']} 块")
    return {"markdown": "\n".join(lines), "results": done, "refresh": True}


def _outline(store: Store, p: dict, progress: Progress) -> dict:
    premise = str(p.get("premise", "")).strip()
    if not premise:
        raise ValueError("先写故事设定：写谁、什么年代、什么线索")
    data = novel.outline(
        store, premise, chapters=int(p.get("chapters") or 8), books=p.get("books") or None, progress=progress
    )
    return {"markdown": data["markdown"], "sources": data.get("sources", [])}


def _draft(store: Store, p: dict, progress: Progress) -> dict:
    brief = str(p.get("brief", "")).strip() or _last_chapter_brief(str(p.get("editor", "")))
    if not brief:
        raise ValueError("填本章要求，或先生成大纲")
    data = novel.draft_chapter(
        store,
        brief,
        words=int(p.get("words") or 2500),
        books=p.get("books") or None,
        context_text=str(p.get("editor", "")) if p.get("use_context") else "",
        skill=str(p.get("skill") or "") or None,
        progress=progress,
    )
    return {"markdown": data["markdown"], "sources": data.get("sources", [])}


def _last_chapter_brief(editor: str) -> str:
    blocks = editor.split("### ")
    return ("### " + blocks[-1]).strip() if len(blocks) > 1 else ""


def _check(store: Store, p: dict, progress: Progress) -> dict:
    data = novel.fact_check(store, str(p.get("editor", "")), books=p.get("books") or None, progress=progress)
    return {"markdown": data["markdown"], "items": data.get("items", [])}


def _author_skill(store: Store, p: dict, progress: Progress) -> dict:
    request = str(p.get("request", "")).strip()
    if not request:
        raise ValueError("描述一下这类任务")
    if progress:
        progress("撰写 skill…")
    path = skill_mod.author_skill(request, settings=store.s)
    return {"markdown": path.read_text(encoding="utf-8"), "refresh": True}


REGISTRY: list[Skill] = [
    Skill(
        slug="index-pdf",
        name="索引 PDF",
        description="把史料建成事实库 I1；只有它参与事实检索与核对",
        group="史料",
        output="report",
        fields=[
            Field("path", "文件或目录路径", placeholder="D:\\剑桥民国史.pdf"),
            Field("force", "已存在则重建", "checkbox", False),
        ],
        run=_index_pdf,
    ),
    Skill(
        slug="new-skill",
        name="新建 skill",
        description="让智能体自己写一份 SKILL.md，沉淀反复出现的写法",
        group="Skill",
        output="report",
        fields=[Field("request", "任务描述", "textarea", placeholder="写民国题材的群像场景，要有多线并置")],
        run=_author_skill,
    ),
    Skill(
        slug="outline",
        name="生成章节大纲",
        description="按史料拟定人物、时间线与章节锚点，输出到编辑区",
        group="写作",
        output="replace",
        fields=[
            Field("premise", "故事设定", "textarea", placeholder="1927 年的武汉，一个海关小职员卷进宁汉分裂"),
            Field("chapters", "章数", "number", 8),
        ],
        run=_outline,
    ),
    Skill(
        slug="draft",
        name="生成正文",
        description="史实取自 I1，文风取自当前 skill，文末附史实锚点",
        group="写作",
        output="append",
        fields=[
            Field("brief", "本章要求（留空则取编辑区最后一章大纲）", "textarea"),
            Field("skill", "用哪个 skill 的文风", "skill"),
            Field("words", "目标字数", "number", 2500),
            Field("use_context", "接着编辑区的前文写", "checkbox", True),
        ],
        run=_draft,
    ),
    Skill(
        slug="factcheck",
        name="基于史料核对",
        description="把编辑区正文里的事实性陈述逐条拿到 I1 里比对，标出矛盾与存疑",
        group="校对",
        output="report",
        fields=[],
        run=_check,
    ),
]


def all_skills() -> list[dict]:
    return [s.meta() for s in REGISTRY]


def get(slug: str) -> Skill | None:
    return next((s for s in REGISTRY if s.slug == slug), None)


def run(store: Store, slug: str, params: dict, progress: Progress = None) -> dict:
    sk = get(slug)
    if sk is None:
        raise ValueError(f"没有这个技能：{slug}")
    out = sk.run(store, params, progress)
    out.setdefault("output", sk.output)
    out.setdefault("skill", sk.name)
    return out
