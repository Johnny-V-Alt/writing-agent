"""联网搜索（问答工具）。优先 ddgs；失败则返回空结果让模型靠自身知识继续。"""

from __future__ import annotations


def web_search(query: str, max_results: int = 6) -> str:
    q = (query or "").strip()
    if not q:
        return "（空查询）"
    try:
        from ddgs import DDGS
    except ImportError:
        try:
            from duckduckgo_search import DDGS  # type: ignore
        except ImportError:
            return (
                "未安装联网搜索依赖。在项目目录执行：pip install ddgs\n"
                "本次先不依赖网页结果，请用已有知识作答，并说明未联网。"
            )
    lines: list[str] = []
    try:
        with DDGS() as ddgs:
            rows = list(ddgs.text(q, max_results=max_results))
        for i, r in enumerate(rows, 1):
            title = (r.get("title") or "").strip()
            body = (r.get("body") or r.get("snippet") or "").strip()
            href = (r.get("href") or r.get("link") or "").strip()
            lines.append(f"[{i}] {title}\n{body}\n{href}")
    except Exception as e:  # noqa: BLE001
        return f"联网搜索失败：{e}。请用已有知识作答，并说明未查到网页。"
    return "\n\n".join(lines) if lines else "没有搜到相关网页结果。"
