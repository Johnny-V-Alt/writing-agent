"""Skill：TRAE 式技能——索引常驻，正文按需加载。

- 索引（名称 + 描述）每轮都给模型看，用来判断该不该加载
- 正文只在相关或被点名时通过 load_skill 载入
- 常驻偏好写在 rules.py，不在这里
- 文风模仿由 voice.py 的文风库负责，与技能无关
"""

from __future__ import annotations

import json
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

import yaml

from . import llm
from .config import Settings, get_settings

Progress = Optional[Callable[[str], None]]
FRONTMATTER = re.compile(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", re.S)

AUTHOR_SYSTEM = """用户给一句意图。整理成 TRAE 式 Skill（极短），不要写成操作手册。
只输出 Markdown，不要开场白：

---
slug: 短横线分隔的英文小写标识
name: 中文名称（贴近用户原话）
description: 一句话何时用
---

正文：几乎原样保留用户原意，1–3 行即可。

硬性限制：
- 禁止扩写成「适用场景 / 执行流程 / 质量自检」长手册。
- 禁止擅自加「不超过 N 字」「1-3 句」「禁止修辞」等用户没说过的硬约束。
- 「轻量 / 实用 / 简洁 / 说清楚」= 直接给可用答案、少套话；不是强制极短字数，也绝不是「必须长篇分点 / 结论依据模板」。"""

LEGACY_BUNDLED = {"structured-longform", "book-based-essay", "skill-authoring", "my-voice", "novel-history"}


# --- 数据模型 ----------------------------------------------------------

@dataclass
class Skill:
    slug: str
    name: str
    description: str
    body: str
    dir: Path
    updated_at: str = ""

    @property
    def path(self) -> Path:
        return self.dir / "SKILL.md"

    def meta(self) -> dict:
        return {
            "slug": self.slug,
            "name": self.name,
            "description": self.description,
            "body": self.body,
            "updated_at": self.updated_at,
        }


# --- 读写 --------------------------------------------------------------

def _skills_dir(settings: Optional[Settings] = None) -> Path:
    s = settings or get_settings()
    s.skills_dir.mkdir(parents=True, exist_ok=True)
    return s.skills_dir


def ensure_defaults(settings: Optional[Settings] = None) -> None:
    """清理以前内置的示例 skill；不主动写入任何预置内容。"""
    root = _skills_dir(settings)
    for slug in LEGACY_BUNDLED:
        legacy = root / slug
        if legacy.exists() and not (legacy / "style").exists():
            shutil.rmtree(legacy, ignore_errors=True)


BLANK_TEMPLATE = """---
slug: {slug}
name: {name}
description: {description}
---

{body}
"""


def create_blank(
    name: str,
    description: str = "",
    slug: Optional[str] = None,
    settings: Optional[Settings] = None,
    instructions: str = "",
) -> Skill:
    """手动新建技能：名称 + 描述（决定何时加载）+ 指令正文。不塞占位模板。"""
    s = settings or get_settings()
    name = (name or "").strip() or "未命名技能"
    desc = (description or "").strip()
    body_in = (instructions or "").strip()
    final = slug or _fallback_slug(name)
    final = re.sub(r"[^a-z0-9-]+", "-", final.lower()).strip("-") or f"skill-{abs(hash(name)) % 10**6}"
    root = _skills_dir(s)
    path = root / final / "SKILL.md"
    if path.exists():
        raise ValueError(f"已有同名 skill：{final}")
    path.parent.mkdir(parents=True, exist_ok=True)
    body = body_in or desc or ""
    path.write_text(
        BLANK_TEMPLATE.format(slug=final, name=name, description=desc or name, body=body).rstrip() + "\n",
        encoding="utf-8",
    )
    return get_skill(final, s)  # type: ignore[return-value]


def _load(dir_: Path) -> Skill | None:
    md = dir_ / "SKILL.md"
    if not md.exists():
        return None
    raw = md.read_text(encoding="utf-8")
    m = FRONTMATTER.match(raw)
    meta: dict = {}
    body = raw
    if m:
        try:
            meta = yaml.safe_load(m.group(1)) or {}
        except yaml.YAMLError:
            meta = {}
        body = m.group(2)
    updated = ""
    side = dir_ / "skill.json"
    if side.exists():
        try:
            updated = str(json.loads(side.read_text(encoding="utf-8")).get("updated_at") or "")
        except json.JSONDecodeError:
            updated = ""
    slug = str(meta.get("slug") or dir_.name)
    return Skill(
        slug=slug,
        name=str(meta.get("name") or slug),
        description=str(meta.get("description") or ""),
        body=body.strip(),
        dir=dir_,
        updated_at=updated,
    )


def list_skills(settings: Optional[Settings] = None) -> list[Skill]:
    root = _skills_dir(settings)
    ensure_defaults(settings)
    out = []
    for d in sorted(root.iterdir()):
        if d.is_dir():
            sk = _load(d)
            if sk:
                out.append(sk)
    return out


def get_skill(key: str, settings: Optional[Settings] = None) -> Skill | None:
    if not key:
        return None
    k = key.strip().lower()
    items = list_skills(settings)
    for sk in items:
        if k in (sk.slug.lower(), sk.name.lower()):
            return sk
    for sk in items:
        if k in sk.slug.lower() or k in sk.name.lower():
            return sk
    return None


def save_body(
    slug: str,
    body: str,
    settings: Optional[Settings] = None,
    name: Optional[str] = None,
    description: Optional[str] = None,
) -> Skill:
    """保存指令正文；name / description 传入时一并更新 frontmatter。"""
    sk = get_skill(slug, settings)
    if not sk:
        raise ValueError(f"没有这个 skill：{slug}")
    text = body.strip()
    new_name = (name or sk.name).strip() or sk.slug
    new_desc = (description if description is not None else sk.description).strip()
    if FRONTMATTER.match(text) and name is None and description is None:
        sk.path.write_text(text.rstrip() + "\n", encoding="utf-8")
    else:
        m = FRONTMATTER.match(text)
        if m:
            text = m.group(2).strip()
        head = f"---\nslug: {sk.slug}\nname: {new_name}\ndescription: {new_desc}\n---\n\n"
        sk.path.write_text((head + text).rstrip() + "\n", encoding="utf-8")
    return get_skill(slug, settings)  # type: ignore[return-value]


def author_skill(request: str, slug: Optional[str] = None, settings: Optional[Settings] = None) -> Path:
    s = settings or get_settings()
    md = llm.chat(f"为这类写作任务写一份 skill：{request}", AUTHOR_SYSTEM, temperature=0.4, settings=s).strip()
    if md.startswith("```"):
        md = re.sub(r"^```[a-z]*\s*|\s*```$", "", md, flags=re.S).strip()
    m = FRONTMATTER.match(md)
    meta = {}
    if m:
        try:
            meta = yaml.safe_load(m.group(1)) or {}
        except yaml.YAMLError:
            meta = {}
    final = slug or str(meta.get("slug") or "").strip() or _fallback_slug(request)
    final = re.sub(r"[^a-z0-9-]+", "-", final.lower()).strip("-") or "custom-skill"
    if not m:
        md = f"---\nslug: {final}\nname: {request[:20]}\ndescription: {request}\n---\n\n{md}"
    path = _skills_dir(s) / final / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(md.rstrip() + "\n", encoding="utf-8")
    return path


def import_skill(src: Path, settings: Optional[Settings] = None) -> Skill:
    """导入外部技能：单个 SKILL.md、含 SKILL.md 的目录，或 .zip / .skill 压缩包。"""
    s = settings or get_settings()
    src = Path(src)
    if not src.exists():
        raise ValueError(f"路径不存在：{src}")
    root = _skills_dir(s)

    def _place(folder: Path, fallback_name: str) -> Skill:
        md = folder / "SKILL.md"
        if not md.exists():
            found = next(iter(folder.rglob("SKILL.md")), None)
            if found is None:
                raise ValueError("压缩包/目录里没有 SKILL.md")
            folder = found.parent
        sk = _load(folder)
        slug = re.sub(r"[^a-z0-9-]+", "-", (sk.slug if sk else fallback_name).lower()).strip("-") or "imported-skill"
        dest = root / slug
        n = 2
        while dest.exists():
            dest = root / f"{slug}-{n}"
            n += 1
        shutil.copytree(folder, dest)
        loaded = _load(dest)
        if not loaded:
            raise ValueError("导入失败：SKILL.md 无法解析")
        return loaded

    if src.is_dir():
        return _place(src, src.name)
    if src.suffix.lower() in {".zip", ".skill"}:
        import tempfile
        import zipfile

        with tempfile.TemporaryDirectory() as tmp:
            with zipfile.ZipFile(src) as zf:
                zf.extractall(tmp)
            return _place(Path(tmp), src.stem)
    if src.name.lower() != "skill.md":
        raise ValueError("只支持 SKILL.md、含 SKILL.md 的目录，或 zip / .skill 包")
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp) / "skill"
        folder.mkdir()
        shutil.copy2(src, folder / "SKILL.md")
        return _place(folder, src.parent.name)


def delete_skill(slug: str, settings: Optional[Settings] = None) -> None:
    sk = get_skill(slug, settings)
    if sk:
        shutil.rmtree(sk.dir, ignore_errors=True)


def _fallback_slug(request: str) -> str:
    words = re.findall(r"[a-zA-Z0-9]+", request)
    return "-".join(w.lower() for w in words[:3]) if words else f"skill-{abs(hash(request)) % 10**6}"


# --- TRAE 协议：索引 + 按需加载 ----------------------------------------

RESERVED_FILES = {"SKILL.md", "skill.json"}


def bundled_files(sk: Skill) -> list[str]:
    """技能目录里可供参考的附带文件（脚本、模板、风格指南等）。"""
    out: list[str] = []
    for p in sorted(sk.dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(sk.dir).as_posix()
        if p.name in RESERVED_FILES:
            continue
        out.append(rel)
    return out


def index_prompt(settings: Optional[Settings] = None) -> str:
    """只列名称与描述；正文按需加载。对应 TRAE 的技能索引。"""
    items = list_skills(settings)
    if not items:
        return ""
    lines = [
        "## 可用技能（Skills）",
        "以下只是索引。判断当前任务与某个技能高度相关时，调用 load_skill 载入它的完整正文再执行；",
        "用户显式点名某技能时必须加载。与任务无关就不要加载。",
    ]
    for sk in items:
        desc = (sk.description or "").strip() or "（无描述）"
        lines.append(f"- {sk.slug}（{sk.name}）：{desc}")
    return "\n".join(lines)


def loaded_prompt(sk: Skill, max_chars: int = 8000) -> str:
    """技能被判定相关后注入的完整内容。"""
    body = sk.body.strip()[:max_chars] or "（正文为空）"
    out = [f"# 技能：{sk.name}（{sk.slug}）", f"描述：{sk.description or '（无）'}", "", body]
    files = bundled_files(sk)
    if files:
        out += [
            "",
            "附带文件（需要时用 read_skill_file 读取）：",
            *(f"- {f}" for f in files),
        ]
    return "\n".join(out)


def read_bundled_file(slug: str, file: str, settings: Optional[Settings] = None, max_chars: int = 8000) -> str:
    sk = get_skill(slug, settings)
    if not sk:
        return f"没有这个技能：{slug}"
    rel = (file or "").strip().replace("\\", "/").lstrip("/")
    target = (sk.dir / rel).resolve()
    try:
        target.relative_to(sk.dir.resolve())
    except ValueError:
        return "只能读取该技能目录内的文件"
    if not target.is_file():
        return f"技能「{sk.name}」里没有这个文件：{rel}"
    try:
        return target.read_text(encoding="utf-8")[:max_chars]
    except UnicodeDecodeError:
        return f"{rel} 不是文本文件"
