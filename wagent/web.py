from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from fastapi import FastAPI, File, Form, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse

from . import llm, project as project_mod, registry, rules as rules_mod, skills as skill_mod, voice as voice_mod
from .agent import ask as ask_agent, compose as compose_agent, distill_book, ingest_pdf, save_draft, write as write_agent
from .config import get_settings
from .index.pdf import DOC_SUFFIXES, list_docs
from .index.retrieve import search as do_search
from .index.store import FACT, STYLE, Store

STATIC = Path(__file__).parent / "static"
app = FastAPI(title="祺祥钱上流年 · wagent")

HEARTBEAT_TIMEOUT = 15.0
_last_ping = 0.0


@app.post("/api/ping")
def api_ping() -> dict:
    """页面每 5 秒报一次到；断了 15 秒就认为窗口已关。"""
    global _last_ping
    _last_ping = time.time()
    return {"ok": True}


@app.post("/api/bye")
def api_bye() -> dict:
    """关窗时提前一步，让退出快一点；刷新或跳转会马上恢复心跳，不会误杀。"""
    global _last_ping
    _last_ping = time.time() - (HEARTBEAT_TIMEOUT - 3)
    return {"ok": True}


def _heartbeat_watchdog() -> None:
    while True:
        time.sleep(3)
        if _last_ping and time.time() - _last_ping > HEARTBEAT_TIMEOUT:
            os._exit(0)


def _store() -> Store:
    return Store(get_settings())


def _line(obj: dict) -> str:
    return json.dumps(obj, ensure_ascii=False) + "\n"


def _ndjson(gen: Iterator[str]) -> StreamingResponse:
    return StreamingResponse(gen, media_type="application/x-ndjson")


def _job(target: Callable[[Callable[[str], None]], Any], done: Callable[[Any], dict]) -> StreamingResponse:
    """把带 progress 回调的阻塞任务变成流式进度输出。"""

    def gen() -> Iterator[str]:
        q: queue.Queue = queue.Queue()
        box: dict[str, Any] = {}

        def progress(msg: str) -> None:
            q.put({"type": "progress", "msg": str(msg)})

        def run() -> None:
            try:
                box["value"] = target(progress)
            except Exception as e:  # noqa: BLE001 - 统一回传前端
                box["error"] = str(e)
            q.put(None)

        threading.Thread(target=run, daemon=True).start()
        while True:
            item = q.get()
            if item is None:
                break
            yield _line(item)
        if "error" in box:
            yield _line({"type": "error", "msg": box["error"]})
        else:
            yield _line(done(box.get("value")))

    return _ndjson(gen())


# --- 页面 --------------------------------------------------------------

@app.get("/")
def index() -> HTMLResponse:
    return HTMLResponse((STATIC / "index.html").read_text(encoding="utf-8"))


@app.get("/favicon.ico")
def favicon():
    icon = STATIC / "favicon.svg"
    return FileResponse(icon) if icon.exists() else JSONResponse({}, status_code=404)


# --- 状态 --------------------------------------------------------------

def _skill_brief(sk: skill_mod.Skill) -> dict:
    return {
        "slug": sk.slug,
        "name": sk.name,
        "description": sk.description,
        "updated_at": sk.updated_at,
        "files": skill_mod.bundled_files(sk),
    }


@app.get("/api/state")
def state() -> dict:
    s = get_settings()
    store = _store()
    try:
        books = []
        for b in store.books():
            n_notes = store.db.execute("SELECT COUNT(*) FROM notes WHERE book_id=?", (b["id"],)).fetchone()[0]
            books.append(
                {
                    "id": b["id"],
                    "title": b["title"],
                    "pages": b["pages"],
                    "chunks": b["n_chunks"],
                    "notes": n_notes,
                    "added_at": b["added_at"],
                    "kind": b["kind"] or FACT,
                }
            )
    finally:
        store.close()
    drafts = sorted(s.out_dir.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)[:30]
    style_n = sum(1 for b in books if b["kind"] == STYLE)
    proj = project_mod.project_status(s)
    return {
        "books": books,
        "style_count": style_n,
        "registry": registry.all_skills(),
        "skills": [_skill_brief(sk) for sk in skill_mod.list_skills(s)],
        "n_rules": 1 if proj["constitution"]["loaded"] else 0,
        "drafts": [{"name": p.name, "title": p.stem} for p in drafts],
        "model": s.model,
        "writer_model": s.writer_model,
        "embed_model": s.embed_model,
        "base_url": s.base_url,
        "has_key": bool(s.api_key) and not s.api_key.startswith("sk-xxxx"),
        "home": str(s.home),
        "novel": proj,
    }


# --- 资料库 ------------------------------------------------------------

@app.post("/api/add")
def api_add(payload: dict) -> StreamingResponse:
    raw = str(payload.get("path", "")).strip().strip('"')
    force = bool(payload.get("force"))
    title = (payload.get("title") or None) or None
    kind = STYLE if str(payload.get("kind") or "") == STYLE else FACT

    def target(progress):
        path = Path(raw)
        store = _store()
        try:
            files = list_docs(path)
            if path.is_dir() and not files:
                found = [f.suffix.lower() or "(无后缀)" for f in path.iterdir() if f.is_file()]
                raise ValueError(
                    f"目录里没有可导入的文件（支持 pdf / txt / md / docx）。"
                    + (f"现有：{', '.join(sorted(set(found)))}" if found else "目录是空的。")
                )
            out = []
            for i, f in enumerate(files, 1):
                progress(f"处理 {f.name}（{i}/{len(files)}）")
                out.append(ingest_pdf(store, f, title=title, force=force, progress=progress, kind=kind))
            return out
        finally:
            store.close()

    return _job(target, lambda v: {"type": "done", "results": v})


@app.post("/api/upload")
async def api_upload(file: UploadFile = File(...), note: str = Form("")) -> dict:
    s = get_settings()
    inbox = s.data_dir / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    target = inbox / (file.filename or f"upload-{int(time.time())}.pdf")
    with target.open("wb") as fh:
        shutil.copyfileobj(file.file, fh)
    return {"path": str(target)}


@app.post("/api/parse")
async def api_parse(file: UploadFile = File(...)) -> dict:
    """上传文本/文档，解析出正文，供问答/写作对话框当附件。"""
    from .index.pdf import parse_document

    s = get_settings()
    inbox = s.data_dir / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    name = file.filename or f"upload-{int(time.time())}.txt"
    target = inbox / name
    with target.open("wb") as fh:
        shutil.copyfileobj(file.file, fh)
    try:
        parsed = parse_document(target, s)
    except Exception as e:  # noqa: BLE001
        return {"error": f"解析失败：{e}"}
    text = "\n\n".join(p for p in parsed.pages if (p or "").strip()).strip()
    if not text:
        return {"error": "文件里没有可解析的文字"}
    # 对话框上下文上限：过长时截断并标明
    limit = 50000
    truncated = len(text) > limit
    if truncated:
        text = text[:limit] + "\n\n……（已截断，原文过长）"
    return {
        "ok": True,
        "name": name,
        "path": str(target),
        "chars": len(text),
        "pages": len(parsed.pages),
        "truncated": truncated,
        "text": text,
    }


@app.post("/api/remove")
def api_remove(payload: dict) -> dict:
    store = _store()
    try:
        ids = store.resolve_books([str(payload.get("book", ""))])
        for bid in ids:
            store.drop_book(bid)
        store.rebuild_vector_cache()
        return {"removed": ids}
    finally:
        store.close()


@app.get("/api/book/{bid}/inside")
def api_book_inside(bid: str, limit: int = 200) -> dict:
    """看 AI 到底内化了什么：史料给知识卡片，文风库给入库切块。"""
    store = _store()
    try:
        b = store.get_book(bid)
        if b is None:
            return {"error": "没找到这本资料"}
        notes = [
            {
                "kind": n["kind"] or "",
                "chapter": n["chapter"] or "",
                "pages": n["pages"] or "",
                "text": n["text"] or "",
                "created_at": n["created_at"] or "",
            }
            for n in store.notes([bid], limit=limit)
        ]
        chunks = [
            {
                "ord": r["ord"],
                "chapter": r["chapter"] or "",
                "pages": f"{r['page_start']}-{r['page_end']}" if r["page_start"] else "",
                "text": r["text"] or "",
            }
            for r in store.chunks_of(bid)[:limit]
        ]
        return {
            "kind": b["kind"] or FACT,
            "title": b["title"],
            "notes": notes,
            "chunks": chunks,
            "n_chunks": b["n_chunks"],
        }
    finally:
        store.close()


@app.post("/api/distill")
def api_distill(payload: dict) -> StreamingResponse:
    book = str(payload.get("book", ""))
    level = int(payload.get("level") or 2)
    limit = payload.get("limit")
    limit = int(limit) if limit else None

    def target(progress):
        store = _store()
        try:
            ids = store.resolve_books([book])
            if not ids:
                raise ValueError("没找到这本书")
            total = 0
            for bid in ids:
                total += distill_book(store, bid, level=level, limit=limit, progress=progress)
            return total
        finally:
            store.close()

    return _job(target, lambda v: {"type": "done", "notes": v})


# --- 检索 / 问答 / 写作 ------------------------------------------------

@app.post("/api/search")
def api_search(payload: dict) -> dict:
    store = _store()
    try:
        k = payload.get("k")
        hits = do_search(
            store,
            str(payload.get("query", "")),
            k=(int(k) if k is not None else None),
            books=payload.get("books") or None,
        )
        return {
            "hits": [
                {
                    "source": h.source,
                    "book": h.book_title,
                    "chapter": h.chapter,
                    "cite": h.cite,
                    "score": round(h.score, 4),
                    "text": h.text,
                }
                for h in hits
            ]
        }
    finally:
        store.close()


@app.post("/api/compose")
def api_compose(payload: dict) -> StreamingResponse:
    """写作：按宪法+卷卡成稿，文风库 RAG；可选落盘 05-正文。"""
    brief = str(payload.get("brief") or payload.get("topic") or "").strip()
    books = payload.get("books") or None
    volume = str(payload.get("volume") or "").strip()
    save = bool(payload.get("save", True))
    save_name = str(payload.get("filename") or "").strip()

    def gen() -> Iterator[str]:
        store = _store()
        try:
            style_prompt, style_hits = voice_mod.style_pack(store, brief, max_chars=8000)
            yield _line(
                {
                    "type": "style",
                    "items": [h.source for h in style_hits],
                    "n_books": len({h.book_id for h in style_hits}),
                }
            )
            if not style_prompt:
                yield _line({
                    "type": "error",
                    "msg": "文风库还是空的。请点「从 08 同步」或手动导入文章。",
                })
                yield _line({"type": "done"})
                return
            for ev in compose_agent(
                store, brief, books=books, style_prompt=style_prompt,
                volume=volume, save=save, save_name=save_name,
            ):
                yield _line(ev)
        except llm.LLMError as e:
            yield _line({"type": "error", "msg": str(e)})
        except Exception as e:  # noqa: BLE001
            yield _line({"type": "error", "msg": f"{type(e).__name__}: {e}"})
        finally:
            store.close()

    return _ndjson(gen())


@app.post("/api/ask")
def api_ask(payload: dict) -> StreamingResponse:
    question = str(payload.get("question", "")).strip()
    books = payload.get("books") or None
    k = payload.get("k")
    k = int(k) if k is not None else None
    history = payload.get("history") or []
    if not isinstance(history, list):
        history = []
    volume = str(payload.get("volume") or "").strip()
    mode = str(payload.get("mode") or "ask").strip()

    def gen() -> Iterator[str]:
        store = _store()
        try:
            for ev in ask_agent(
                store, question, k=k, books=books, history=history, volume=volume, mode=mode
            ):
                yield _line(ev)
        except llm.LLMError as e:
            yield _line({"type": "error", "msg": str(e)})
        except Exception as e:  # noqa: BLE001
            yield _line({"type": "error", "msg": f"{type(e).__name__}: {e}"})
        finally:
            store.close()

    return _ndjson(gen())


@app.post("/api/write")
def api_write(payload: dict) -> StreamingResponse:
    topic = str(payload.get("topic", ""))
    brief = str(payload.get("brief") or "结构化长文")
    words = int(payload.get("words") or 2000)
    books = payload.get("books") or None
    skill_keys = payload.get("skills") or None

    def target(progress):
        store = _store()
        try:
            draft = write_agent(
                store, topic, brief=brief, words=words, books=books, skill_keys=skill_keys, progress=progress
            )
            path = save_draft(draft, store.s)
            return {
                "title": draft.title,
                "markdown": draft.to_markdown(),
                "path": str(path),
                "name": path.name,
                "skills": draft.skills,
                "sources": draft.sources,
            }
        finally:
            store.close()

    return _job(target, lambda v: {"type": "done", "draft": v})


# --- 规则 / 宪法 -------------------------------------------------------

@app.get("/api/rules")
def api_rules_get() -> dict:
    """返回小说宪法（只读主约束）+ 可选本地补充规则。"""
    s = get_settings()
    const_path = project_mod.constitution_path(s)
    constitution = ""
    if const_path.exists():
        constitution = const_path.read_text(encoding="utf-8")
    return {
        "constitution": constitution,
        "constitution_path": str(const_path),
        "constitution_loaded": bool(constitution),
        "rules": rules_mod.list_rules(s),
        "dir": str(rules_mod.rules_dir(s)),
        "readonly_constitution": True,
    }


@app.post("/api/rules/new")
def api_rules_new(payload: dict) -> dict:
    try:
        return {"ok": True, "rule": rules_mod.add_rule(str(payload.get("text", "")))}
    except ValueError as e:
        return {"error": str(e)}


@app.post("/api/rules/{rid}")
def api_rules_update(rid: str, payload: dict) -> dict:
    try:
        return {"ok": True, "rule": rules_mod.update_rule(rid, str(payload.get("text", "")))}
    except ValueError as e:
        return {"error": str(e)}


@app.post("/api/rules/{rid}/delete")
def api_rules_delete(rid: str) -> dict:
    rules_mod.delete_rule(rid)
    return {"ok": True}


# --- 小说工程 ----------------------------------------------------------

@app.get("/api/project")
def api_project() -> dict:
    return project_mod.project_status()


@app.get("/api/volumes")
def api_volumes() -> dict:
    return {"volumes": project_mod.list_volumes()}


@app.get("/api/constitution")
def api_constitution() -> dict:
    s = get_settings()
    path = project_mod.constitution_path(s)
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    return {"path": str(path), "loaded": bool(text), "text": text, "chars": len(text)}


@app.post("/api/sync")
def api_sync(payload: dict) -> StreamingResponse:
    """从工程 04 / 08 一键导入史实库或文风库（不删源文件）。"""
    kind_raw = str(payload.get("kind") or "fact").strip().lower()
    kind = STYLE if kind_raw in ("style", "文风") else FACT
    force = bool(payload.get("force"))
    src = project_mod.subdir("style" if kind == STYLE else "facts")

    def target(progress):
        store = _store()
        try:
            files = list_docs(src)
            if not files:
                raise ValueError(
                    f"目录无可导入文件：{src}（支持 pdf/txt/md/docx）"
                )
            out = []
            for i, f in enumerate(files, 1):
                progress(f"同步 {f.name}（{i}/{len(files)}）")
                out.append(ingest_pdf(store, f, force=force, progress=progress, kind=kind))
            return out
        finally:
            store.close()

    return _job(target, lambda v: {"type": "done", "results": v, "from": str(src), "kind": kind})


@app.post("/api/manuscript/save")
def api_manuscript_save(payload: dict) -> dict:
    try:
        path = project_mod.save_manuscript(
            str(payload.get("text") or ""),
            volume=str(payload.get("volume") or ""),
            filename=str(payload.get("filename") or ""),
        )
        return {"ok": True, "path": str(path), "name": path.name}
    except ValueError as e:
        return {"error": str(e)}


@app.post("/api/project/read")
def api_project_read(payload: dict) -> dict:
    try:
        text = project_mod.read_file(
            str(payload.get("dir") or ""),
            str(payload.get("path") or ""),
        )
        return {"ok": True, "text": text}
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)}


@app.post("/api/project/list")
def api_project_list(payload: dict) -> dict:
    try:
        items = project_mod.list_dir(
            str(payload.get("dir") or ""),
            str(payload.get("path") or ""),
        )
        return {"ok": True, "items": items}
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)}


# --- skill / 稿件 ------------------------------------------------------

@app.post("/api/skill/import")
def api_skill_import(payload: dict) -> dict:
    raw = str(payload.get("path", "")).strip().strip('"')
    if not raw:
        return {"error": "给一个 SKILL.md / 目录 / zip 路径"}
    try:
        sk = skill_mod.import_skill(Path(raw))
        return {"ok": True, "skill": _skill_brief(sk)}
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)}


@app.get("/api/skills")
def api_skills() -> dict:
    s = get_settings()
    return {"skills": [_skill_brief(sk) for sk in skill_mod.list_skills(s)]}


@app.get("/api/skill/{slug}")
def api_skill(slug: str) -> dict:
    sk = skill_mod.get_skill(slug)
    if not sk:
        return {"error": "没有这个 skill"}
    data = sk.meta()
    data["files"] = skill_mod.bundled_files(sk)
    return data


@app.post("/api/skill/{slug}/body")
def api_skill_save(slug: str, payload: dict) -> dict:
    try:
        sk = skill_mod.save_body(
            slug,
            str(payload.get("body", "")),
            name=(str(payload["name"]) if payload.get("name") is not None else None),
            description=(str(payload["description"]) if payload.get("description") is not None else None),
        )
        return {"ok": True, **_skill_brief(sk)}
    except ValueError as e:
        return {"error": str(e)}


@app.post("/api/skill/{slug}/delete")
def api_skill_delete(slug: str) -> dict:
    skill_mod.delete_skill(slug)
    return {"ok": True}


@app.post("/api/skill/new", response_model=None)
def api_skill_new(payload: dict):
    """默认新建空白 skill；传 author=true 才让模型代写。"""
    name = str(payload.get("name") or payload.get("request") or "").strip()
    description = str(payload.get("description") or "").strip()
    slug = (payload.get("slug") or None) or None
    if payload.get("author"):
        request = name or description
        if not request:
            return {"error": "先写一句任务描述"}

        def target(progress):
            progress("撰写 skill…")
            path = skill_mod.author_skill(request, slug=slug)
            return {"path": str(path), "markdown": path.read_text(encoding="utf-8"), "slug": path.parent.name}

        return _job(target, lambda v: {"type": "done", "skill": v})
    try:
        sk = skill_mod.create_blank(
            name or "未命名技能",
            description=description,
            slug=slug,
            instructions=str(payload.get("instructions") or ""),
        )
        return {"ok": True, "skill": {"slug": sk.slug, "name": sk.name, "markdown": sk.path.read_text(encoding="utf-8")}}
    except ValueError as e:
        return {"error": str(e)}


# --- 技能注册表 --------------------------------------------------------

@app.get("/api/registry")
def api_registry() -> dict:
    return {"skills": registry.all_skills()}


@app.post("/api/run/{slug}")
def api_run(slug: str, payload: dict) -> StreamingResponse:
    def target(progress):
        store = _store()
        try:
            return registry.run(store, slug, payload or {}, progress)
        finally:
            store.close()

    return _job(target, lambda v: {"type": "done", "result": v})


@app.get("/api/editor")
def api_editor_load() -> dict:
    path = get_settings().out_dir / "novel.md"
    return {"text": path.read_text(encoding="utf-8") if path.exists() else ""}


@app.post("/api/editor")
def api_editor_save(payload: dict) -> dict:
    s = get_settings()
    s.out_dir.mkdir(parents=True, exist_ok=True)
    path = s.out_dir / "novel.md"
    path.write_text(str(payload.get("text", "")), encoding="utf-8")
    return {"ok": True, "path": str(path)}


@app.post("/api/reveal")
def api_reveal(payload: dict) -> dict:
    """用系统默认程序打开稿件（本地单机应用，仅限 out/ 与 data/ 目录）。"""
    s = get_settings()
    path = Path(str(payload.get("path", ""))).resolve()
    if not path.exists() or s.home.resolve() not in path.parents:
        return {"error": "路径不在项目内"}
    os.startfile(path)  # type: ignore[attr-defined]
    return {"ok": True}


@app.get("/api/draft/{name}")
def api_draft(name: str) -> dict:
    s = get_settings()
    path = s.out_dir / Path(name).name
    if not path.exists():
        return {"error": "稿件不存在"}
    return {"name": path.name, "markdown": path.read_text(encoding="utf-8"), "path": str(path)}


# --- 启动 --------------------------------------------------------------

def _port() -> int:
    try:
        return int(os.getenv("WAGENT_PORT", "8765"))
    except ValueError:
        return 8765


def _alive(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=1):
            return True
    except Exception:  # noqa: BLE001
        return False


def _open_window(url: str) -> None:
    """优先用 Edge/Chrome 的 app 模式开一个无地址栏的独立窗口，像桌面应用。"""
    candidates = [
        Path(os.getenv("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Microsoft/Edge/Application/msedge.exe",
        Path(os.getenv("PROGRAMFILES", r"C:\Program Files")) / "Microsoft/Edge/Application/msedge.exe",
        Path(os.getenv("PROGRAMFILES", r"C:\Program Files")) / "Google/Chrome/Application/chrome.exe",
        Path(os.getenv("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Google/Chrome/Application/chrome.exe",
        Path(os.getenv("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
    ]
    for exe in candidates:
        if exe.exists():
            subprocess.Popen(
                [str(exe), f"--app={url}", "--window-size=1280,860", "--disable-features=Translate"],
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return
    import webbrowser

    webbrowser.open(url)


def serve(open_browser: bool = True, port: Optional[int] = None) -> None:
    import uvicorn

    p = port or _port()
    url = f"http://127.0.0.1:{p}/"
    if _alive(p):
        if open_browser:
            _open_window(url)
        return
    if open_browser:
        threading.Thread(target=lambda: (time.sleep(1.2), _open_window(url)), daemon=True).start()
    threading.Thread(target=_heartbeat_watchdog, daemon=True).start()
    uvicorn.run(app, host="127.0.0.1", port=p, log_level="warning")


def main() -> None:
    s = get_settings()
    log = s.data_dir / "ui.log"
    try:
        serve()
    except Exception:  # noqa: BLE001 - pythonw 无控制台，错误落盘
        import traceback

        log.write_text(traceback.format_exc(), encoding="utf-8")
        raise


if __name__ == "__main__":
    main()
