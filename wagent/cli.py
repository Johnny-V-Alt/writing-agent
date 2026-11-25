from __future__ import annotations

import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.markdown import Markdown
from rich.table import Table

from . import skills as skill_mod
from .agent import ask as ask_agent, distill_book, ingest_pdf, save_draft, write as write_agent
from .config import get_settings
from .index.pdf import list_docs
from .index.store import Store
from .llm import LLMError

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

app = typer.Typer(add_completion=False, help="wagent：本地知识内化 + 写作智能体")
skill_app = typer.Typer(help="Skill：手册 + 风格来源 + 文风画像")
app.add_typer(skill_app, name="skill")
con = Console()


def _store() -> Store:
    return Store(get_settings())


def _books_opt(value: Optional[str]) -> list[str] | None:
    return [x.strip() for x in value.split(",") if x.strip()] if value else None


@contextmanager
def _llm_guard():
    try:
        yield
    except LLMError as e:
        con.print(f"[red]{e}[/red]")
        raise typer.Exit(1) from None


@app.command()
def init():
    """初始化目录与 .env。"""
    s = get_settings()
    s.ensure_dirs()
    env = s.home / ".env"
    if not env.exists() and (s.home / ".env.example").exists():
        env.write_text((s.home / ".env.example").read_text(encoding="utf-8"), encoding="utf-8")
        con.print(f"已生成 {env}，去填 API key")
    _store().close()
    con.print(f"就绪：{s.home}")


@app.command()
def ui(
    port: int = typer.Option(8765, "--port"),
    no_browser: bool = typer.Option(False, "--no-browser", help="只起服务，不开窗口"),
):
    """打开图形界面（本地网页，独立窗口）。"""
    from .web import serve

    con.print(f"界面地址 http://127.0.0.1:{port}/ ，关掉这个窗口即停止服务")
    serve(open_browser=not no_browser, port=port)


@app.command()
def add(
    paths: list[Path] = typer.Argument(..., help="pdf/txt/md/docx 路径，可多个"),
    title: Optional[str] = typer.Option(None, "--title", help="覆盖书名"),
    force: bool = typer.Option(False, "--force", help="已存在则重建"),
    kind: str = typer.Option("fact", "--kind", help="fact=事实库 I1，style=文风库"),
):
    """导入资料：史料进事实库，自己的文章进文风库（--kind style）。"""
    store = _store()
    for p in paths:
        files = list_docs(p) if p.is_dir() else [p]
        if p.is_dir() and not files:
            con.print(f"[red]目录里没有可导入文件（支持 pdf/txt/md/docx）：{p}[/red]")
            continue
        for f in files:
            con.rule(f.name)
            with con.status("处理中…") as st:
                res = ingest_pdf(store, f, title=title, force=force, progress=lambda m: st.update(m), kind=kind)
            if res.get("error"):
                con.print(f"[red]失败：{res['error']}[/red]")
            elif res.get("skipped"):
                con.print(f"已存在，跳过（--force 重建）：{res['book_id']}")
            else:
                toc = "有目录" if res["has_toc"] else "无目录（按页分组）"
                con.print(f"[green]{res['title']}[/green] · {res['pages']} 页 · {res['chunks']} 块 · {toc}")
    store.close()


@app.command()
def books():
    """列出已导入的书。"""
    store = _store()
    t = Table("id", "书名", "页", "块", "已内化", "导入时间")
    for b in store.books():
        n = store.db.execute("SELECT COUNT(*) FROM notes WHERE book_id=?", (b["id"],)).fetchone()[0]
        t.add_row(b["id"], b["title"], str(b["pages"]), str(b["n_chunks"]), str(n), b["added_at"])
    con.print(t)
    store.close()


@app.command()
def remove(book: str):
    """删除一本书及其索引。"""
    store = _store()
    ids = store.resolve_books([book])
    for bid in ids or []:
        store.drop_book(bid)
        con.print(f"已删除 {bid}")
    store.rebuild_vector_cache()
    store.close()


@app.command()
def reindex():
    """重建向量缓存（换嵌入模型后需重新 add）。"""
    store = _store()
    con.print(f"缓存向量 {store.rebuild_vector_cache()} 条")
    store.close()


@app.command()
def distill(
    book: str = typer.Argument(..., help="书名关键词或 id"),
    level: int = typer.Option(2, "--level", help="按目录第几级分组"),
    limit: Optional[int] = typer.Option(None, "--limit", help="只处理前 N 组，先试水"),
):
    """把书内化成知识卡片（调用 API，按章节逐段总结）。"""
    store = _store()
    ids = store.resolve_books([book]) or []
    if not ids or ids == ["__none__"]:
        con.print("[red]没找到这本书[/red]")
        raise typer.Exit(1)
    with _llm_guard():
        for bid in ids:
            con.rule(bid)
            with con.status("内化中…") as st:
                n = distill_book(store, bid, level=level, limit=limit, progress=lambda m: st.update(m))
            con.print(f"[green]生成 {n} 张知识卡片[/green]")
    store.close()


@app.command()
def search(query: str, k: Optional[int] = typer.Option(None, "--k", help="截断条数；默认不截"), book: Optional[str] = typer.Option(None, "--book")):
    """只检索不调用大模型，用来验证索引质量。"""
    from .index.retrieve import search as do_search

    store = _store()
    for i, h in enumerate(do_search(store, query, k=k, books=_books_opt(book)), 1):
        con.print(f"[cyan]{i}. 《{h.book_title}》 {h.chapter} {h.cite}[/cyan]  {h.score:.4f}")
        con.print(h.text[:300].replace("\n", " ") + "…\n")
    store.close()


@app.command()
def ask(question: str, k: Optional[int] = typer.Option(None, "--k", help="截断条数；默认不截"), book: Optional[str] = typer.Option(None, "--book")):
    """通用对话：可联网、深度思考、Skill；史实库仅核验。"""
    store = _store()
    with _llm_guard():
        for ev in ask_agent(store, question, k=k, books=_books_opt(book)):
            if not isinstance(ev, dict):
                con.print(ev, end="")
                continue
            t = ev.get("type")
            if t == "delta":
                con.print(ev.get("text") or "", end="")
            elif t == "reasoning":
                con.print(f"[dim]思考：{(ev.get('text') or '')[:400]}[/dim]")
            elif t == "tool":
                label = ev.get("label") or ev.get("name")
                detail = ev.get("detail") or ""
                mark = "✓" if ev.get("done") else "…"
                con.print(f"[dim]{mark} {label}{' 「' + detail[:60] + '」' if detail else ''}[/dim]")
            elif t == "status":
                con.print(f"[dim]{ev.get('msg')}[/dim]")
            elif t == "error":
                con.print(f"[red]{ev.get('msg')}[/red]")
        con.print()
    store.close()


@app.command()
def write(
    topic: str,
    brief: str = typer.Option("结构化长文", "--brief", help="体裁与要求"),
    words: int = typer.Option(2000, "--words"),
    book: Optional[str] = typer.Option(None, "--book", help="限定参考书，逗号分隔"),
    skill: Optional[str] = typer.Option(None, "--skill", help="指定 skill，逗号分隔；默认自动选"),
    show: bool = typer.Option(False, "--show", help="写完在终端渲染"),
):
    """写文章：检索 → 大纲 → 分节成文 → 标注出处。"""
    store = _store()
    with _llm_guard(), con.status("写作中…") as st:
        draft = write_agent(
            store, topic, brief=brief, words=words,
            books=_books_opt(book), skill_keys=_books_opt(skill),
            progress=lambda m: st.update(m),
        )
    path = save_draft(draft)
    con.print(f"[green]已写入[/green] {path}")
    if show:
        con.print(Markdown(draft.to_markdown()))
    store.close()


@skill_app.command("list")
def skill_list():
    """列出所有 skill（索引：名称 + 何时加载）。"""
    t = Table("slug", "名称", "何时使用", "附带文件")
    for s in skill_mod.list_skills():
        t.add_row(s.slug, s.name, s.description, str(len(skill_mod.bundled_files(s))))
    con.print(t)


@skill_app.command("show")
def skill_show(key: str):
    s = skill_mod.get_skill(key)
    if not s:
        con.print("[red]没有这个 skill[/red]")
        raise typer.Exit(1)
    con.print(Markdown(s.body))
    files = skill_mod.bundled_files(s)
    if files:
        con.print("附带文件：" + "、".join(files))


@skill_app.command("new")
def skill_new(
    name: str = typer.Argument(..., help="技能中文名"),
    description: str = typer.Option("", "--desc", help="何时使用"),
    slug: Optional[str] = typer.Option(None, "--slug"),
    author: bool = typer.Option(False, "--author", help="让模型起草（默认空白，自己写）"),
):
    """新建 skill：默认空白留给你写；加 --author 才让模型起草。"""
    if author:
        with _llm_guard(), con.status("撰写 skill…"):
            path = skill_mod.author_skill(description or name, slug=slug)
        con.print(f"[green]已生成[/green] {path}")
        con.print(Markdown(path.read_text(encoding="utf-8")))
    else:
        sk = skill_mod.create_blank(name, description=description, slug=slug)
        con.print(f"[green]已创建空白 skill[/green] {sk.path}")
        con.print("打开这个文件自己写，或在界面里编辑。")


if __name__ == "__main__":
    app()
