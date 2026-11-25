"""祺祥钱上流年工程：路径、宪法、卷卡、安全读写。

四层输入：
1. 常驻：00-宪法/宪法.md
2. 当前卷：02-卷卡/<卷>/
3. 按需：01 / 03 / 06 / 07
4. 核验/文风：04 史实 · 08 文风（走 RAG，不整库塞上下文）
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

from .config import Settings, get_settings

# 工程子目录（相对 novel_root）
DIR = {
    "constitution": "00-宪法",
    "architecture": "01-总体架构",
    "volumes": "02-卷卡",
    "characters": "03-人物原型",
    "facts": "04-史料与核验",
    "manuscript": "05-正文",
    "foreshadow": "06-伏笔与悬念",
    "local": "07-各地风土人情",
    "style": "08-我的文章",
}

# 智能体可读
READABLE = frozenset(DIR.keys())
# 智能体可写（宪法只读；史料/文风走导入，不手写二进制）
WRITABLE = frozenset({"architecture", "volumes", "characters", "manuscript", "foreshadow", "local"})

TEXT_SUFFIXES = {".md", ".txt", ".markdown", ".json", ".yml", ".yaml", ".csv"}
CONSTITUTION_FILE = "宪法.md"
MAX_READ_CHARS = 40000
HARD_BANS = """## 宪法硬禁令（第10节，冲突时以宪法全文为准）
- 写任何章节前须符合宪法；冲突时以宪法为准。
- 不得把历史大人物写成剧情中心。
- 不得把铜钱写成可解释的规则型法宝。
- 不得为保主角成长线而强行护航。
- 不得在一卷内无故大跨度换地理单元。
- 生成正文时：宪法常驻；卷卡/风土/伏笔按需；文风学「08-我的文章」；史实仅核验，不作宏大叙事素材堆砌。"""


def novel_root(settings: Optional[Settings] = None) -> Path:
    s = settings or get_settings()
    return Path(s.novel_root)


def subdir(key: str, settings: Optional[Settings] = None) -> Path:
    if key not in DIR:
        raise ValueError(f"未知工程目录：{key}。可选：{', '.join(DIR)}")
    return novel_root(settings) / DIR[key]


def constitution_path(settings: Optional[Settings] = None) -> Path:
    return subdir("constitution", settings) / CONSTITUTION_FILE


def load_constitution(settings: Optional[Settings] = None, max_chars: int = 24000) -> str:
    """加载宪法全文；过长则保留硬禁令 + 前部摘要。"""
    path = constitution_path(settings)
    if not path.exists():
        return (
            "## 小说宪法（未找到文件）\n"
            f"期望路径：{path}\n请确认 WAGENT_NOVEL_ROOT 与 `00-宪法/宪法.md`。\n\n"
            + HARD_BANS
        )
    text = path.read_text(encoding="utf-8").strip()
    if len(text) <= max_chars:
        return text
    # 全文过长：前部 + 硬禁令（从原文截取第10节若存在）
    head = text[: max_chars - 800]
    m = re.search(r"##\s*10[\.．].*", text, re.S)
    section10 = (m.group(0)[:2000] if m else HARD_BANS)
    return (
        head
        + "\n\n……（宪法过长，中间省略；以下硬禁令必须保留）……\n\n"
        + section10
    )


def constitution_prompt(settings: Optional[Settings] = None) -> str:
    body = load_constitution(settings)
    return (
        "## 小说宪法（常驻约束，等同 Rules；冲突时以宪法为准）\n"
        "你只服务《祺祥钱上流年》工程。不要当通用闲聊助手，也不要写与本工程无关的题材。\n\n"
        + body
        + "\n\n按原话执行；不要复述本段，也不要自行加码成用户没写的限制。"
    )


def list_volumes(settings: Optional[Settings] = None) -> list[dict]:
    root = subdir("volumes", settings)
    if not root.exists():
        return []
    out: list[dict] = []
    for p in sorted(root.iterdir()):
        if not p.is_dir() or p.name.startswith("."):
            continue
        files = [
            str(f.relative_to(root)).replace("\\", "/")
            for f in sorted(p.rglob("*"))
            if f.is_file() and f.suffix.lower() in TEXT_SUFFIXES
        ]
        out.append({"id": p.name, "name": p.name, "path": str(p), "files": files})
    # 也允许 02-卷卡 下的直接 .md 作为「卷」
    for f in sorted(root.glob("*.md")):
        out.append({"id": f.stem, "name": f.stem, "path": str(f), "files": [f.name], "single_file": True})
    return out


def load_volume_card(volume: str, settings: Optional[Settings] = None, max_chars: int = 12000) -> str:
    """加载当前卷卡正文（目录下全部文本拼在一起，或单文件）。"""
    vol = (volume or "").strip()
    if not vol:
        return ""
    root = subdir("volumes", settings)
    # 单文件
    single = root / f"{vol}.md"
    if single.exists():
        return _read_text(single, max_chars)
    folder = root / vol
    if not folder.is_dir():
        # 模糊：前缀匹配
        matches = [p for p in root.iterdir() if p.name.startswith(vol)]
        if not matches:
            return f"（未找到卷卡：{vol}）"
        folder = matches[0] if matches[0].is_dir() else matches[0]
        if folder.is_file():
            return _read_text(folder, max_chars)
    parts: list[str] = []
    used = 0
    for f in sorted(folder.rglob("*")):
        if not f.is_file() or f.suffix.lower() not in TEXT_SUFFIXES:
            continue
        chunk = _read_text(f, max_chars - used)
        if not chunk:
            continue
        rel = f.relative_to(folder).as_posix()
        block = f"### {rel}\n{chunk}"
        if used + len(block) > max_chars:
            remain = max_chars - used
            if remain > 200:
                parts.append(block[:remain] + "\n……")
            break
        parts.append(block)
        used += len(block)
    if not parts:
        return f"（卷卡目录为空：{folder}）"
    return f"## 当前卷卡：{folder.name}\n\n" + "\n\n".join(parts)


def volume_prompt(volume: str, settings: Optional[Settings] = None) -> str:
    body = load_volume_card(volume, settings)
    if not body or body.startswith("（未找到"):
        return body
    return body + "\n\n以上为当前卷设定，写作/讨论须与之对齐；细节冲突时先指出再改。"


def ensure_project_dirs(settings: Optional[Settings] = None) -> Path:
    root = novel_root(settings)
    root.mkdir(parents=True, exist_ok=True)
    for name in DIR.values():
        (root / name).mkdir(parents=True, exist_ok=True)
    return root


def project_status(settings: Optional[Settings] = None) -> dict:
    s = settings or get_settings()
    root = novel_root(s)
    const = constitution_path(s)
    vols = list_volumes(s)
    folders = {}
    for key, name in DIR.items():
        p = root / name
        n_files = 0
        if p.exists():
            n_files = sum(1 for f in p.rglob("*") if f.is_file())
        folders[key] = {"name": name, "path": str(p), "exists": p.exists(), "files": n_files}
    return {
        "novel_root": str(root),
        "exists": root.exists(),
        "constitution": {
            "path": str(const),
            "loaded": const.exists(),
            "chars": len(const.read_text(encoding="utf-8")) if const.exists() else 0,
        },
        "volumes": vols,
        "folders": folders,
        "defaults": {
            "facts_dir": str(subdir("facts", s)),
            "style_dir": str(subdir("style", s)),
            "manuscript_dir": str(subdir("manuscript", s)),
        },
    }


def _safe_resolve(key: str, rel: str, settings: Optional[Settings] = None) -> Path:
    """解析相对路径，禁止逃出子目录。"""
    base = subdir(key, settings).resolve()
    rel = (rel or "").replace("\\", "/").lstrip("/")
    if not rel or ".." in Path(rel).parts:
        raise ValueError("非法相对路径")
    target = (base / rel).resolve()
    if base != target and base not in target.parents:
        raise ValueError("路径越界")
    return target


def list_dir(key: str, rel: str = "", settings: Optional[Settings] = None) -> list[dict]:
    if key not in READABLE:
        raise ValueError(f"不可读目录：{key}")
    base = subdir(key, settings)
    target = base if not rel else _safe_resolve(key, rel, settings)
    if not target.exists():
        return []
    if target.is_file():
        return [{"name": target.name, "type": "file", "path": target.name, "chars": target.stat().st_size}]
    out = []
    for p in sorted(target.iterdir()):
        if p.name.startswith("."):
            continue
        item = {
            "name": p.name,
            "type": "dir" if p.is_dir() else "file",
            "path": p.relative_to(base).as_posix(),
        }
        if p.is_file():
            item["chars"] = p.stat().st_size
        out.append(item)
    return out


def read_file(key: str, rel: str, settings: Optional[Settings] = None, max_chars: int = MAX_READ_CHARS) -> str:
    if key not in READABLE:
        raise ValueError(f"不可读目录：{key}")
    path = _safe_resolve(key, rel, settings)
    if not path.exists():
        raise FileNotFoundError(f"文件不存在：{rel}")
    if path.is_dir():
        raise IsADirectoryError(f"是目录不是文件：{rel}")
    if path.suffix.lower() not in TEXT_SUFFIXES:
        raise ValueError(f"仅支持文本：{', '.join(sorted(TEXT_SUFFIXES))}")
    return _read_text(path, max_chars)


def write_file(key: str, rel: str, content: str, settings: Optional[Settings] = None) -> Path:
    if key not in WRITABLE:
        raise ValueError(f"不可写目录：{key}（宪法只读；史料/文风请用导入）")
    path = _safe_resolve(key, rel, settings)
    if path.suffix.lower() not in TEXT_SUFFIXES:
        raise ValueError("只允许写入文本文件（.md/.txt 等）")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content if content.endswith("\n") else content + "\n", encoding="utf-8")
    return path


def save_manuscript(
    text: str,
    *,
    volume: str = "",
    filename: str = "",
    settings: Optional[Settings] = None,
) -> Path:
    """成稿落盘到 05-正文。"""
    body = (text or "").strip()
    if not body:
        raise ValueError("正文为空，未保存")
    root = subdir("manuscript", settings)
    root.mkdir(parents=True, exist_ok=True)
    name = (filename or "").strip()
    if not name:
        stamp = __import__("datetime").datetime.now().strftime("%Y%m%d-%H%M")
        vol = re.sub(r"[\\/:*?\"<>|\s]+", "-", (volume or "未分卷"))[:20] or "未分卷"
        name = f"{stamp}-{vol}.md"
    if not name.endswith(".md"):
        name += ".md"
    name = Path(name).name  # 防路径穿越
    # 若指定了卷，优先放到 05-正文/<卷>/
    if volume and not filename:
        folder = root / re.sub(r"[\\/:*?\"<>|]+", "-", volume.strip())[:40]
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / name
    else:
        path = root / name
    path.write_text(body + ("\n" if not body.endswith("\n") else ""), encoding="utf-8")
    return path


def _read_text(path: Path, max_chars: int) -> str:
    raw = path.read_text(encoding="utf-8", errors="replace").strip()
    if len(raw) <= max_chars:
        return raw
    return raw[:max_chars] + f"\n\n……（已截断，原文 {len(raw)} 字）"


def tool_help() -> str:
    keys = "、".join(f"{k}={v}" for k, v in DIR.items())
    return (
        f"工程目录键：{keys}\n"
        f"可读：{', '.join(sorted(READABLE))}；可写：{', '.join(sorted(WRITABLE))}。"
    )
