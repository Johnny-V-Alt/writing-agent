"""HTTP JSON 接口层：所有业务能力经此暴露，不把数据库写权限交给界面或模型。"""
from __future__ import annotations

import os
import re
import sqlite3
from typing import Any

from .config import AppContext
from .db import default_config
from .errors import AppError
from .providers import probe_all
from .story.memory import ACTIVE_JOB_STATES, StoryMemory
from .story.workflow import ChapterWorkflow
from .style.service import StyleService
from .util import ensure_dir, json_dumps, json_loads, new_id, now_iso, safe_filename

ADAPTERS = {"mock", "ollama", "openai_compatible", "openai", "llamacpp"}
EMBED_ADAPTERS = {"none", "ollama", "openai_compatible", "openai", "llamacpp"}
LOCATIONS = {"local", "remote", "unknown"}
PRIVACY_MODES = {"local_only", "consented_cloud"}
DATA_CATEGORIES = {"user_directive", "novel_settings", "novel_memory", "novel_body",
                   "style_rules", "style_text", "derived_style_notes"}


class Api:
    def __init__(self, ctx: AppContext) -> None:
        self.ctx = ctx
        self.db = ctx.db
        self.memory = StoryMemory(ctx)
        self.style = StyleService(ctx)
        self.workflow = ChapterWorkflow(ctx)
        from .acceptance import AcceptanceService
        self.acceptance = AcceptanceService(ctx)

    # ---------- 入口 ----------
    def handle(self, method: str, path: str, query: dict[str, Any],
               body: dict[str, Any] | None, files: list[dict[str, Any]]) -> tuple[int, dict[str, Any]]:
        try:
            return self._route(method.upper(), path, query, body or {}, files)
        except AppError as exc:
            return _status_for(exc.code), {"error": exc.to_dict()}
        except sqlite3.Error as exc:
            return 500, {"error": {"code": "COMMIT_FAILED", "stage": "db", "retryable": True,
                                   "user_message": f"数据库错误：{exc}"}}

    def _route(self, method: str, path: str, query: dict[str, Any],
               body: dict[str, Any], files: list[dict[str, Any]]) -> tuple[int, dict[str, Any]]:
        if path.startswith("/api/v31/"):
            return self.acceptance.route(method, path, body)
        if path == "/api/health" and method == "GET":
            return 200, self._health()
        if path == "/api/bootstrap" and method == "GET":
            return 200, {"books": self.memory.list_books(), "config": self._settings_view(),
                         "mock": str(self.ctx.config_generation.get("adapter") or "mock") == "mock"}

        if path == "/api/books":
            if method == "GET":
                return 200, {"books": self.memory.list_books()}
            if method == "POST":
                out = self.memory.create_book(str(body.get("user_text") or ""), str(body.get("title") or ""))
                return 201, out

        m = re.fullmatch(r"/api/books/([A-Za-z0-9._:-]+)", path)
        if m and method == "GET":
            return 200, self._overview(m.group(1))

        m = re.fullmatch(r"/api/books/([A-Za-z0-9._:-]+)/samples", path)
        if m:
            book_id = m.group(1)
            if method == "GET":
                return 200, {"sources": self.style.list_sources(book_id)}
            if method == "POST":
                return 200, self._import_samples(book_id, body, files)

        m = re.fullmatch(r"/api/books/([A-Za-z0-9._:-]+)/samples/([A-Za-z0-9._:-]+)/revoke", path)
        if m and method == "POST":
            return 200, self.style.revoke_source(m.group(1), m.group(2), str(body.get("operation_id") or ""))

        m = re.fullmatch(r"/api/books/([A-Za-z0-9._:-]+)/samples/([A-Za-z0-9._:-]+)/replace", path)
        if m and method == "POST":
            if not files:
                raise AppError("VALIDATION_ERROR", stage="replace", message="请选择替换文件。")
            item = files[0]
            return 200, self.style.replace_source(m.group(1), m.group(2), item["filename"], item["data"])

        m = re.fullmatch(r"/api/books/([A-Za-z0-9._:-]+)/style", path)
        if m and method == "GET":
            return 200, self.style.status(m.group(1))

        m = re.fullmatch(r"/api/books/([A-Za-z0-9._:-]+)/style/snapshots", path)
        if m and method == "GET":
            rows = self.db.q("SELECT * FROM style_snapshots WHERE book_id=? ORDER BY created_at DESC",
                             (m.group(1),))
            return 200, {"snapshots": [{
                "snapshot_id": r["snapshot_id"], "profile_version": r["profile_version"],
                "status": r["status"], "index_generation_id": r["index_generation_id"],
                "source_revision_ids": json_loads(r["source_revision_ids_json"], []),
                "revocation_epoch": r["revocation_epoch"], "created_at": r["created_at"],
                "confirmed_at": r["confirmed_at"],
            } for r in rows]}

        m = re.fullmatch(r"/api/books/([A-Za-z0-9._:-]+)/style/rebuild", path)
        if m and method == "POST":
            return 200, self.style.rebuild_candidate(m.group(1))

        m = re.fullmatch(r"/api/books/([A-Za-z0-9._:-]+)/style/trial", path)
        if m and method == "POST":
            return 200, self.style.trial_write(m.group(1), body.get("profile_version"))

        m = re.fullmatch(r"/api/books/([A-Za-z0-9._:-]+)/fragments", path)
        if m and method == "POST":
            return 200, self.style.effect_fragments(m.group(1), body.get("profile_version"))

        m = re.fullmatch(r"/api/books/([A-Za-z0-9._:-]+)/style/confirm-candidate", path)
        if m and method == "POST":
            kind = str(body.get("confirmation_kind") or "")
            return 200, self.style.confirm_candidate(
                str(body.get("candidate_hash") or ""),
                str(body.get("operation_id") or new_id("op")),
                kind, book_id=m.group(1), profile_version=body.get("profile_version"),
                trial_id=body.get("trial_id"),
                confirmation_source="local_user_action" if kind == "author" else "internal")

        m = re.fullmatch(r"/api/books/([A-Za-z0-9._:-]+)/style/confirm", path)
        if m and method == "POST":
            snap = self.style.confirm(
                m.group(1), int(body.get("profile_version") or 0),
                body.get("trial_id"), str(body.get("operation_id") or new_id("op")),
                str(body.get("candidate_hash") or ""))
            return 200, snap

        m = re.fullmatch(r"/api/books/([A-Za-z0-9._:-]+)/style/rollback", path)
        if m and method == "POST":
            return 200, self.style.rollback(m.group(1), str(body.get("snapshot_id") or ""),
                                            str(body.get("operation_id") or ""))

        m = re.fullmatch(r"/api/books/([A-Za-z0-9._:-]+)/feedback", path)
        if m:
            book_id = m.group(1)
            if method == "GET":
                return 200, self.style.list_feedback(book_id)
            if method == "POST":
                return 200, self.style.record_feedback(
                    book_id, str(body.get("text") or body.get("user_text") or ""),
                    str(body.get("scope") or "current"), body.get("chapter_no"),
                    str(body.get("request_id") or ""))

        m = re.fullmatch(r"/api/books/([A-Za-z0-9._:-]+)/preferences/([A-Za-z0-9._:-]+)/revoke", path)
        if m and method == "POST":
            return 200, self.style.revoke_preference(
                m.group(1), m.group(2), str(body.get("reason") or ""))

        m = re.fullmatch(r"/api/books/([A-Za-z0-9._:-]+)/chapters", path)
        if m and method == "GET":
            return 200, {"chapters": self.memory.list_chapters(m.group(1))}

        m = re.fullmatch(r"/api/books/([A-Za-z0-9._:-]+)/chapters/(\d+)", path)
        if m and method == "GET":
            return 200, {"chapter": self.memory.get_chapter(m.group(1), int(m.group(2)))}

        m = re.fullmatch(r"/api/books/([A-Za-z0-9._:-]+)/chapters/(\d+)/export", path)
        if m and method == "POST":
            chapter = self.memory.get_chapter(m.group(1), int(m.group(2)))
            return 200, self.memory.export_chapter(chapter["chapter_id"], str(body.get("format") or "txt"))

        m = re.fullmatch(r"/api/books/([A-Za-z0-9._:-]+)/export", path)
        if m and method == "POST":
            return 200, self._export_book(m.group(1), str(body.get("format") or "txt"))

        m = re.fullmatch(r"/api/books/([A-Za-z0-9._:-]+)/corrections", path)
        if m and method == "POST":
            return 200, self.memory.correct_story(
                m.group(1), str(body.get("user_text") or ""),
                [str(x) for x in (body.get("supersede_fact_ids") or [])])

        m = re.fullmatch(r"/api/books/([A-Za-z0-9._:-]+)/jobs", path)
        if m:
            book_id = m.group(1)
            if method == "GET":
                return 200, {"jobs": self.workflow.list_jobs(book_id)}
            if method == "POST":
                out = self.workflow.submit(
                    book_id, str(body.get("request_id") or new_id("req")),
                    str(body.get("user_text") or ""), body.get("expected_memory_version"))
                return 201, out

        m = re.fullmatch(r"/api/jobs/([A-Za-z0-9._:-]+)", path)
        if m and method == "GET":
            return 200, {"job": self.workflow.get_job(m.group(1))}

        m = re.fullmatch(r"/api/jobs/([A-Za-z0-9._:-]+)/(cancel|resume|answer)", path)
        if m and method == "POST":
            job_id, action = m.group(1), m.group(2)
            if action == "cancel":
                return 200, self.workflow.cancel(job_id)
            if action == "resume":
                return 200, self.workflow.resume(job_id)
            return 200, self.workflow.answer(job_id, str(body.get("question_id") or ""),
                                             str(body.get("answer_text") or ""))

        m = re.fullmatch(r"/api/chapters/([A-Za-z0-9._:-]+)/revise", path)
        if m and method == "POST":
            return 200, self.memory.revise_chapter(
                m.group(1), str(body.get("feedback") or ""), body.get("body"), body.get("title"))

        if path == "/api/settings":
            if method == "GET":
                return 200, self._settings_view()
            if method == "PUT":
                return 200, self._update_settings(body)
        if path == "/api/settings/reset" and method == "POST":
            for key, value in default_config().items():
                self.db.set_config(key, value)
            return 200, {"config": self._settings_view(), "restart_required": True}

        if path == "/api/providers/probe" and method == "POST":
            return 200, probe_all(self.db)

        if path == "/api/providers/qualification" and method == "GET":
            from .providers.qualification import latest_qualifications
            return 200, {"records": latest_qualifications(self.db),
                         "api_real": "NOT_RUN"}

        if path == "/api/providers/qualification/evaluate" and method == "POST":
            return 200, self._evaluate_qualification(body)

        if path == "/api/consents":
            if method == "GET":
                rows = self.db.q("SELECT * FROM consents ORDER BY created_at DESC")
                return 200, {"consents": [_consent_dict(r) for r in rows]}
            if method == "POST":
                return 201, self._create_consent(body)
        m = re.fullmatch(r"/api/consents/([A-Za-z0-9._:-]+)/revoke", path)
        if m and method == "POST":
            self.db.execute("UPDATE consents SET revoked_at=? WHERE consent_id=? AND revoked_at IS NULL",
                            (now_iso(), m.group(1)))
            return 200, {"ok": True}

        if path == "/api/privacy/egress" and method == "GET":
            rows = self.db.q("SELECT * FROM egress_log ORDER BY created_at DESC LIMIT 50")
            return 200, {"events": [{"provider_id": r["provider_id"], "stage": r["stage"],
                                     "decision": r["decision"],
                                     "data_categories": json_loads(r["data_categories_json"], []),
                                     "payload_hash": r["payload_hash"], "created_at": r["created_at"]}
                                    for r in rows]}

        if path == "/api/backups":
            if method == "GET":
                return 200, {"backups": self._list_backups()}
            if method == "POST":
                return 200, self.db.backup(self.ctx.dirs["backups"])
        if path == "/api/backups/verify" and method == "POST":
            return 200, self._verify_backup(str(body.get("file") or ""))
        if path == "/api/backups/restore" and method == "POST":
            return 200, self._restore_backup(str(body.get("file") or ""))

        m = re.fullmatch(r"/api/exports/(.+)", path)
        if m and method == "GET":
            name = safe_filename(m.group(1))
            target = os.path.join(self.ctx.dirs["exports"], name)
            if not os.path.isfile(target):
                raise AppError("NOT_FOUND", stage="export")
            return 200, {"_file": target, "_filename": name}

        raise AppError("NOT_FOUND", stage="route", message=f"未知接口 {method} {path}")

    # ---------- 视图 ----------
    def _health(self) -> dict[str, Any]:
        gen = self.ctx.config_generation
        return {
            "ok": True,
            "app": "novel-agent",
            "schema_version": 1,
            "data_root": self.ctx.data_root,
            "privacy_mode": self.ctx.privacy_mode,
            "generation": {"adapter": gen.get("adapter"), "model": gen.get("model"),
                           "endpoint": gen.get("endpoint"),
                           "execution_location": gen.get("execution_location")},
            "mock": str(gen.get("adapter") or "mock") == "mock",
        }

    def _overview(self, book_id: str) -> dict[str, Any]:
        book = self.memory.get_book(book_id)
        style = self.style.status(book_id)
        chapters = self.memory.list_chapters(book_id)
        jobs = self.workflow.list_jobs(book_id)
        return {"book": book, "style": style, "chapters": chapters, "jobs": jobs,
                "feedback": self.style.list_feedback(book_id), "config": self.ctx.config_chapter}

    def _settings_view(self) -> dict[str, Any]:
        config = self.db.all_config()
        from .providers.secrets import redact
        out = redact({k: v for k, v in config.items() if k not in (
            "qualification_registry_v31", "acceptance_v31_state")})
        gen = out.get("generation") or {}
        if gen.get("secret_ref"):
            gen["api_key"] = "已设置"
        if gen.get("api_key"):
            gen["api_key"] = "已设置"
        emb = out.get("embedding") or {}
        if emb.get("api_key"):
            emb["api_key"] = "已设置"
        out["defaults"] = default_config()
        out["mock"] = str((config.get("generation") or {}).get("adapter") or "mock") == "mock"
        return {"config": out}

    def _update_settings(self, body: dict[str, Any]) -> dict[str, Any]:
        restart = False
        for key in ("generation", "embedding", "privacy", "chapter", "server"):
            if key not in body:
                continue
            incoming = body[key]
            if not isinstance(incoming, dict):
                raise AppError("VALIDATION_ERROR", stage="settings", message=f"{key} 必须是对象。")
            current = self.db.get_config(key, {}) or {}
            merged = {**current, **incoming}
            merged = _validate_section(key, merged)
            if key == "generation" and merged.get("api_key") == "已设置":
                merged["api_key"] = current.get("api_key", "")
            if key == "embedding" and merged.get("api_key") == "已设置":
                merged["api_key"] = current.get("api_key", "")
            if key in ("generation", "embedding"):
                from .providers.secrets import save_secret
                def secure(node: dict[str, Any], target: str) -> None:
                    value = node.pop("api_key", "")
                    if value and value != "已设置":
                        node["secret_ref"] = save_secret(str(value), "NovelAgent/"+target)
                    for profile_id, profile in (node.get("profiles") or {}).items():
                        if isinstance(profile, dict):
                            secure(profile, target+"-"+__import__("hashlib").sha256(profile_id.encode()).hexdigest()[:12])
                secure(merged, key+"-"+__import__("hashlib").sha256(self.ctx.data_root.encode()).hexdigest()[:12])
            if key == "server" and merged != current:
                restart = True
            self.db.set_config(key, merged)
        self.db.audit("settings_updated", {"keys": list(body.keys())})
        return {"config": self._settings_view(), "restart_required": restart}

    # ---------- 样文 ----------
    def _import_samples(self, book_id: str, body: dict[str, Any],
                        files: list[dict[str, Any]]) -> dict[str, Any]:
        if not files:
            raise AppError("VALIDATION_ERROR", stage="import", message="请选择 TXT/MD/DOCX 样文文件。")
        note = str(body.get("note") or "")
        results: list[dict[str, Any]] = []
        failures: list[dict[str, Any]] = []
        for item in files:
            try:
                out = self.style.import_source(book_id, item["filename"], item["data"], note)
                results.append({"file": item["filename"], **out})
            except AppError as exc:
                failures.append({"file": item["filename"], "error": exc.to_dict()})
        return {"imported": results, "failed": failures}

    # ---------- 导出 ----------
    def _export_book(self, book_id: str, fmt: str) -> dict[str, Any]:
        book = self.memory.get_book(book_id)
        chapters = self.memory.list_chapters(book_id)
        if not chapters:
            raise AppError("NOT_FOUND", stage="export", message="本书还没有已提交章节。")
        ext = "md" if fmt == "md" else "txt"
        parts = []
        for item in chapters:
            full = self.memory.get_chapter(book_id, item["chapter_no"])
            parts.append(f"{full['title']}\n\n{full['body']}")
        content = "\n\n".join(parts) + "\n"
        if ext == "md":
            content = content.replace("\n\n第", "\n\n# 第", 1)
        filename = safe_filename(f"{book['title_working']}-全文.{ext}")
        path = os.path.join(self.ctx.dirs["exports"], filename)
        from .util import atomic_write_text

        atomic_write_text(path, content)
        return {"path": path, "filename": filename, "format": ext, "chapter_count": len(chapters)}

    # ---------- 模型资格 ----------
    def _evaluate_qualification(self, body: dict[str, Any]) -> dict[str, Any]:
        from .providers import get_generation
        from .providers.qualification import (build_call_json, evaluate_semantics,
                                              record_qualification)

        fixed = body.get("fixed_cases")
        if not isinstance(fixed, (dict, list)):
            raise AppError("VALIDATION_ERROR", stage="qualification",
                           message="fixed_cases 必须是病例集对象或数组。")
        config = dict(self.ctx.config_generation or {})
        adapter = str(config.get("adapter") or "mock")
        provider = get_generation(self.db)
        caps = provider.capabilities() if hasattr(provider, "capabilities") else {}
        meta: list[dict[str, Any]] = []
        call_json = build_call_json(provider, config, meta)
        profile = {
            **{k: v for k, v in config.items() if k not in ("api_key",)},
            "profile_id": str(body.get("profile_id") or f"{adapter}:{config.get('model') or ''}"),
            "adapter": adapter, "model_digest": str((caps or {}).get("model_digest") or ""),
            "execution_location": str(config.get("execution_location") or "local"),
            "run_kind": "stub" if adapter == "mock" else "real",
            "call_json": call_json, "call_records": meta,
        }
        qualification = evaluate_semantics(profile, fixed)
        record = record_qualification(self.db, qualification, source="api")
        return {"qualification": record}

    # ---------- 授权 ----------
    def _create_consent(self, body: dict[str, Any]) -> dict[str, Any]:
        stages = [str(s) for s in (body.get("stages") or [])]
        categories = [str(c) for c in (body.get("data_categories") or [])]
        if not stages or not categories:
            raise AppError("VALIDATION_ERROR", stage="consent",
                           message="请明确授权阶段与数据类别。")
        unknown = [c for c in categories if c not in DATA_CATEGORIES]
        if unknown:
            raise AppError("VALIDATION_ERROR", stage="consent",
                           message=f"未知数据类别：{','.join(unknown)}；未知内容不会改名为派生笔记。")
        roles = [str(r) for r in (body.get("roles") or [])]
        bad_roles = [r for r in roles if r not in ("writer", "verifier", "style_analyzer", "*")]
        if bad_roles:
            raise AppError("VALIDATION_ERROR", stage="consent",
                           message=f"未知角色：{','.join(bad_roles)}")
        scope: Any = body.get("scope") or "book"
        if roles:
            if not isinstance(scope, dict):
                parsed_scope = json_loads(str(scope), {})
                scope = parsed_scope if isinstance(parsed_scope, dict) else {}
            scope = {**scope, "roles": roles}
        consent_id = new_id("cs")
        self.db.execute(
            "INSERT INTO consents(consent_id,provider_id,model_id,endpoint,stages_json,data_categories_json,"
            "scope,expiry,allow_raw_excerpt,text_volume_preview,revoked_at,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (consent_id, str(body.get("provider_id") or ""), str(body.get("model_id") or ""),
             str(body.get("endpoint") or ""), json_dumps(stages), json_dumps(categories),
             json_dumps(scope) if isinstance(scope, dict) else str(scope),
             body.get("expiry"), 1 if body.get("allow_raw_excerpt") else 0,
             str(body.get("text_volume_preview") or ""), None, now_iso()))
        self.db.audit("consent_created", {"consent_id": consent_id, "stages": stages,
                                          "data_categories": categories})
        row = self.db.q1("SELECT * FROM consents WHERE consent_id=?", (consent_id,))
        return {"consent": _consent_dict(row)}

    # ---------- 备份 ----------
    def _list_backups(self) -> list[dict[str, Any]]:
        folder = self.ctx.dirs["backups"]
        out = []
        for name in sorted(os.listdir(folder), reverse=True):
            if not name.endswith(".db"):
                continue
            path = os.path.join(folder, name)
            manifest = {}
            mp = path + ".manifest.json"
            if os.path.exists(mp):
                try:
                    with open(mp, "r", encoding="utf-8") as fh:
                        manifest = json_loads(fh.read(), {})
                except OSError:
                    manifest = {}
            out.append({"file": name, "size": os.path.getsize(path),
                        "created_at": manifest.get("created_at", ""),
                        "sha256": manifest.get("sha256", "")})
        return out

    def _backup_path(self, filename: str) -> str:
        name = safe_filename(filename)
        if not name.endswith(".db"):
            raise AppError("VALIDATION_ERROR", stage="backup", message="备份文件名不合法。")
        path = os.path.join(self.ctx.dirs["backups"], name)
        if not os.path.isfile(path):
            raise AppError("NOT_FOUND", stage="backup")
        return path

    def _verify_backup(self, filename: str) -> dict[str, Any]:
        return self.db.verify_backup(self._backup_path(filename))

    def _restore_backup(self, filename: str) -> dict[str, Any]:
        path = self._backup_path(filename)
        info = self.db.verify_backup(path)
        if not info["valid"]:
            raise AppError("VALIDATION_ERROR", stage="restore",
                           message="备份校验失败，未执行恢复。")
        active = self.db.q1(
            "SELECT job_id FROM jobs WHERE state IN (%s) LIMIT 1" % ",".join("?" * len(ACTIVE_JOB_STATES)),
            tuple(ACTIVE_JOB_STATES))
        if active:
            raise AppError("JOB_BUSY", stage="restore",
                           message="仍有写作任务在运行，请先取消或等待完成后恢复。")
        marker = os.path.join(self.ctx.data_root, "restore-pending.json")
        ensure_dir(self.ctx.data_root)
        with open(marker, "w", encoding="utf-8") as fh:
            fh.write(json_dumps({"source": os.path.abspath(path), "sha256": info["sha256"],
                                 "created_at": now_iso()}))
        self.db.audit("restore_scheduled", {"file": filename, "sha256": info["sha256"]})
        return {"pending": True, "restart_required": True,
                "message": "恢复已排入队列；重启服务后生效（当前进程不会写入半恢复状态）。"}


def _status_for(code: str) -> int:
    if code == "NOT_FOUND":
        return 404
    if code in ("MODEL_UNAVAILABLE", "MODEL_OOM"):
        return 503
    if code in ("IDEMPOTENCY_CONFLICT", "VERSION_STALE", "JOB_BUSY", "SNAPSHOT_INVALID",
                "EGRESS_DENIED", "CONSENT_REQUIRED", "QA_BUDGET_EXHAUSTED", "CRITICAL_UNKNOWN"):
        return 409
    return 400


def _consent_dict(row: Any) -> dict[str, Any]:
    return {
        "consent_id": row["consent_id"], "provider_id": row["provider_id"],
        "model_id": row["model_id"], "endpoint": row["endpoint"],
        "stages": json_loads(row["stages_json"], []),
        "data_categories": json_loads(row["data_categories_json"], []),
        "scope": row["scope"], "expiry": row["expiry"],
        "allow_raw_excerpt": bool(row["allow_raw_excerpt"]),
        "text_volume_preview": row["text_volume_preview"],
        "revoked_at": row["revoked_at"], "created_at": row["created_at"],
    }


def _validate_section(key: str, section: dict[str, Any]) -> dict[str, Any]:
    if key == "generation":
        adapter = str(section.get("adapter") or "mock")
        if adapter not in ADAPTERS:
            raise AppError("VALIDATION_ERROR", stage="settings", message=f"未知生成适配器：{adapter}")
        location = str(section.get("execution_location") or "local")
        if location not in LOCATIONS:
            raise AppError("VALIDATION_ERROR", stage="settings", message="execution_location 不合法")
        section["adapter"] = adapter
        section["execution_location"] = location
        section["tested_context_tokens"] = _int_in(section.get("tested_context_tokens"), 1024, 262144, "tested_context_tokens")
        section["declared_context_tokens"] = _int_in(section.get("declared_context_tokens"), 512, 262144, "declared_context_tokens")
        section["max_output_tokens"] = _int_in(section.get("max_output_tokens"), 256, 131072, "max_output_tokens")
        protocol = str(section.get("thinking_protocol") or "")
        if protocol and protocol != "deepseek":
            raise AppError("VALIDATION_ERROR", stage="settings",
                           message=f"未知思考协议：{protocol}")
        section["thinking_protocol"] = protocol
        section["supports_thinking"] = bool(section.get("supports_thinking")) and protocol == "deepseek"
        if section.get("thinking") is not None:
            section["thinking"] = "enabled" if section["thinking"] in (True, "enabled") else "disabled"
        if section.get("reasoning_effort") not in (None, ""):
            effort = str(section["reasoning_effort"]).lower()
            if effort not in ("none", "low", "high", "max"):
                raise AppError("VALIDATION_ERROR", stage="settings",
                               message=f"推理强度不合法：{section['reasoning_effort']}")
            section["reasoning_effort"] = effort
        roles = section.get("role_thinking")
        if roles is not None:
            if not isinstance(roles, dict):
                raise AppError("VALIDATION_ERROR", stage="settings", message="role_thinking 必须是对象。")
            cleaned: dict[str, Any] = {}
            for role, item in roles.items():
                if role not in ("writer", "verifier", "style_analyzer"):
                    raise AppError("VALIDATION_ERROR", stage="settings", message=f"未知角色：{role}")
                if not isinstance(item, dict):
                    raise AppError("VALIDATION_ERROR", stage="settings", message=f"{role} 的思考配置必须是对象。")
                entry: dict[str, Any] = {}
                if item.get("thinking") is not None:
                    entry["thinking"] = "enabled" if item["thinking"] in (True, "enabled") else "disabled"
                if item.get("reasoning_effort") not in (None, ""):
                    effort = str(item["reasoning_effort"]).lower()
                    if effort not in ("none", "low", "high", "max"):
                        raise AppError("VALIDATION_ERROR", stage="settings",
                                       message=f"{role} 推理强度不合法：{item['reasoning_effort']}")
                    entry["reasoning_effort"] = effort
                if entry:
                    cleaned[role] = entry
            section["role_thinking"] = cleaned
    elif key == "embedding":
        adapter = str(section.get("adapter") or "none")
        if adapter not in EMBED_ADAPTERS:
            raise AppError("VALIDATION_ERROR", stage="settings", message=f"未知嵌入适配器：{adapter}")
        location = str(section.get("execution_location") or "local")
        if location not in LOCATIONS:
            raise AppError("VALIDATION_ERROR", stage="settings", message="execution_location 不合法")
        section["adapter"] = adapter
        section["execution_location"] = location
    elif key == "privacy":
        mode = str(section.get("mode") or "local_only")
        if mode not in PRIVACY_MODES:
            raise AppError("VALIDATION_ERROR", stage="settings", message="隐私模式不合法")
        section["mode"] = mode
    elif key == "chapter":
        section["target_chars"] = _int_in(section.get("target_chars"), 300, 20000, "target_chars")
        section["soft_min_chars"] = _int_in(section.get("soft_min_chars"), 200, 20000, "soft_min_chars")
        section["soft_max_chars"] = _int_in(section.get("soft_max_chars"), 300, 30000, "soft_max_chars")
        section["max_calls"] = _int_in(section.get("max_calls"), 1, 60, "max_calls")
        section["max_revision_rounds"] = _int_in(section.get("max_revision_rounds"), 0, 2, "max_revision_rounds")
    elif key == "server":
        section["port"] = _int_in(section.get("port"), 1024, 65535, "port")
    return section


def _int_in(value: Any, low: int, high: int, name: str) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise AppError("VALIDATION_ERROR", stage="settings", message=f"{name} 必须是整数")
    if number < low or number > high:
        raise AppError("VALIDATION_ERROR", stage="settings", message=f"{name} 超出范围 {low}-{high}")
    return number
