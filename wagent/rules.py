"""规则层：小说工程以「宪法」为常驻约束（取代泛用多条 Rules）。

仍保留 rules/ 目录读写 API，供兼容；注入时优先用 00-宪法/宪法.md。
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Optional

from .config import Settings, get_settings
from . import project as project_mod

LEGACY_FILE = "rules.md"


def rules_dir(settings: Optional[Settings] = None) -> Path:
    s = settings or get_settings()
    path = s.home / "rules"
    path.mkdir(parents=True, exist_ok=True)
    _migrate_legacy(s, path)
    return path


def _migrate_legacy(s: Settings, path: Path) -> None:
    """早期版本把所有规则塞在一个 rules.md 里，按行拆成独立规则。"""
    legacy = s.home / LEGACY_FILE
    if not legacy.exists():
        return
    text = legacy.read_text(encoding="utf-8").strip()
    if text and not any(path.glob("*.md")):
        for i, line in enumerate(l.strip(" -\t") for l in text.splitlines()):
            if line:
                (path / f"r{int(time.time())}{i}.md").write_text(line + "\n", encoding="utf-8")
    legacy.unlink(missing_ok=True)


def list_rules(settings: Optional[Settings] = None) -> list[dict]:
    """兼容旧 UI：若有本地 rules，列出；否则返回宪法摘要条目。"""
    out: list[dict] = []
    for p in sorted(rules_dir(settings).glob("*.md")):
        text = p.read_text(encoding="utf-8").strip()
        if text:
            out.append({"id": p.stem, "text": text})
    return out


def _path_for(rid: str, settings: Optional[Settings] = None) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_\-]+", "", rid or "")
    if not safe:
        raise ValueError("规则 id 不合法")
    return rules_dir(settings) / f"{safe}.md"


def add_rule(text: str, settings: Optional[Settings] = None) -> dict:
    body = (text or "").strip()
    if not body:
        raise ValueError("规则内容不能为空")
    rid = f"r{int(time.time() * 1000)}"
    _path_for(rid, settings).write_text(body + "\n", encoding="utf-8")
    return {"id": rid, "text": body}


def update_rule(rid: str, text: str, settings: Optional[Settings] = None) -> dict:
    path = _path_for(rid, settings)
    if not path.exists():
        raise ValueError("没有这条规则")
    body = (text or "").strip()
    if not body:
        raise ValueError("规则内容不能为空")
    path.write_text(body + "\n", encoding="utf-8")
    return {"id": rid, "text": body}


def delete_rule(rid: str, settings: Optional[Settings] = None) -> None:
    _path_for(rid, settings).unlink(missing_ok=True)


def rules_prompt(settings: Optional[Settings] = None) -> str:
    """每轮注入：小说宪法（主）+ 可选本地补充规则。"""
    s = settings or get_settings()
    parts = [project_mod.constitution_prompt(s)]
    extras = list_rules(s)
    if extras:
        lines = ["## 本地补充规则（次于宪法）"]
        lines += [f"- {r['text']}" for r in extras]
        parts.append("\n".join(lines))
    return "\n\n".join(parts)
