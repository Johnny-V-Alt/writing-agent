"""运行配置与数据根。数据默认放在用户本地应用数据目录，不进入开发工作区。"""
from __future__ import annotations

import json
import os
import shutil
from typing import Any

from .db import Database, make_daily_checkpoint, seed_config
from .util import ensure_dir, sha256_bytes

APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DELETION_LEDGER = "deletion-ledger.jsonl"


def append_deletion_ledger(data_root: str, record: dict) -> None:
    """删除/撤回账本独立于可恢复库，恢复旧备份后仍生效。"""
    ensure_dir(data_root)
    path = os.path.join(data_root, DELETION_LEDGER)
    data = {"created_at": __import__("datetime").datetime.now().isoformat(timespec="seconds"),
            "state": "applied", **record}
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(data, ensure_ascii=False) + "\n")


def _latest_deletion_intents(data_root: str) -> dict[tuple[str, str], dict]:
    path = os.path.join(data_root, DELETION_LEDGER)
    latest: dict[tuple[str, str], dict] = {}
    if not os.path.exists(path):
        return latest
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            key = (str(rec.get("book_id") or ""), str(rec.get("source_revision_id") or ""))
            if not key[0] or not key[1]:
                continue
            if key not in latest or int(rec.get("epoch") or 0) >= int(latest[key].get("epoch") or 0):
                latest[key] = rec
    return latest


def apply_deletion_ledger(db: Database, data_root: str) -> dict[str, Any]:
    """把账本中的删除/撤回重新应用到数据库（幂等，可中断续做）。

    返回 applied 条数、pending 未完成项与失败原因；失败不当作已完成。
    """
    latest = _latest_deletion_intents(data_root)
    applied = 0
    pending: list[dict[str, Any]] = []
    for (book_id, revision_id), rec in latest.items():
        epoch = int(rec.get("epoch") or 0)
        op = str(rec.get("op") or "revoke")
        with db.transaction() as conn:
            row = conn.execute("SELECT raw_path,clean_revision_id FROM source_revisions"
                               " WHERE book_id=? AND source_revision_id=?", (book_id, revision_id)).fetchone()
            if row is None:
                continue
            current = conn.execute(
                "SELECT MAX(epoch) AS e FROM revocations WHERE book_id=?", (book_id,)).fetchone()
            if epoch <= 0:
                # 意图在破坏性操作前落盘时还没有代次；续做时按当前最大代次补一个
                epoch = int(current["e"] or 0) + 1
            if int(current["e"] or 0) < epoch:
                conn.execute("INSERT OR REPLACE INTO revocations(book_id,source_revision_id,epoch,revoked_at)"
                             " VALUES(?,?,?,?)", (book_id, revision_id, epoch,
                                                  __import__("datetime").datetime.now().isoformat(timespec="seconds")))
            chunk_ids = [r["chunk_id"] for r in conn.execute(
                "SELECT chunk_id FROM chunks WHERE source_revision_id=?", (revision_id,)).fetchall()]
            for chunk_id in chunk_ids:
                conn.execute("DELETE FROM chunks_fts WHERE chunk_id=?", (chunk_id,))
            if op == "delete":
                conn.execute("DELETE FROM chunks WHERE source_revision_id=?", (revision_id,))
                conn.execute("DELETE FROM scenes WHERE source_revision_id=?", (revision_id,))
                conn.execute("DELETE FROM clean_revisions WHERE source_revision_id=?", (revision_id,))
                conn.execute("UPDATE source_revisions SET status='deleted' WHERE source_revision_id=?",
                             (revision_id,))
            else:
                conn.execute("UPDATE chunks SET retrieval_eligible=0 WHERE source_revision_id=?", (revision_id,))
                conn.execute("UPDATE source_revisions SET status=CASE WHEN status='deleted' THEN status"
                             " ELSE 'revoked' END WHERE source_revision_id=?", (revision_id,))
            conn.execute("UPDATE sources SET status='revoked' WHERE source_id="
                         "(SELECT source_id FROM source_revisions WHERE source_revision_id=?)", (revision_id,))
            invalid = [r["snapshot_id"] for r in conn.execute(
                "SELECT snapshot_id FROM style_snapshots WHERE book_id=? AND revocation_epoch<?",
                (book_id, epoch)).fetchall()]
            for snapshot_id in invalid:
                conn.execute("UPDATE style_snapshots SET status='invalid' WHERE snapshot_id=?", (snapshot_id,))
                conn.execute("UPDATE books SET style_snapshot_id=NULL WHERE book_id=? AND style_snapshot_id=?",
                             (book_id, snapshot_id))
        if row is not None:
            raw_path = row["raw_path"]
            clean_id = row["clean_revision_id"]
            if op == "delete":
                failed = []
                for target in (raw_path, os.path.join(data_root, "style", "derived", f"{clean_id}.txt")):
                    if not target or not os.path.exists(target):
                        continue
                    try:
                        os.remove(target)
                    except OSError as exc:
                        failed.append({"path": target, "error": str(exc)})
                if failed:
                    pending.append({"book_id": book_id, "source_revision_id": revision_id,
                                    "op": op, "epoch": epoch, "failures": failed})
                    append_deletion_ledger(data_root, {"book_id": book_id, "source_revision_id": revision_id,
                                                       "op": op, "epoch": epoch, "state": "pending",
                                                       "failures": failed})
                    continue
        if str(rec.get("state") or "applied") != "applied":
            append_deletion_ledger(data_root, {"book_id": book_id, "source_revision_id": revision_id,
                                               "op": op, "epoch": epoch, "state": "applied"})
        applied += 1
    return {"applied": applied, "pending": pending}


def role_routes_from_generation(generation: dict[str, Any]) -> dict[str, Any]:
    """把 generation 配置映射为 writer/verifier/style_analyzer 三个角色 profile。

    显式 profiles/roles 优先；否则三个角色都指向本地同一端点（默认 local_only 可用），
    每个 profile 带固定指纹与独立输出上限，声明窗口与实测窗口分开记录。
    """
    from .providers.request_resolver import ROLES, profile_fingerprint

    cfg = dict(generation or {})
    profiles = cfg.get("profiles")
    routes = cfg.get("roles")
    if isinstance(profiles, dict) and profiles and isinstance(routes, dict) and routes:
        return {"profiles": profiles, "routes": routes}
    adapter = str(cfg.get("adapter") or "mock")
    built: dict[str, Any] = {}
    resolved_routes: dict[str, list[str]] = {}
    role_thinking = cfg.get("role_thinking") if isinstance(cfg.get("role_thinking"), dict) else {}
    for role in ROLES:
        profile_id = f"local:{role}"
        role_cfg = role_thinking.get(role) if isinstance(role_thinking.get(role), dict) else {}
        profile = {
            "adapter": adapter,
            "model": str(cfg.get("model") or ""),
            "endpoint": str(cfg.get("endpoint") or ""),
            "execution_location": str(cfg.get("execution_location") or "local"),
            "declared_context_tokens": int(cfg.get("declared_context_tokens") or 8192),
            "tested_context_tokens": int(cfg.get("tested_context_tokens") or 8192),
            "max_output_tokens": int(cfg.get("max_output_tokens") or 2048),
            "default_output_tokens": int(cfg.get("max_output_tokens") or 2048),
            "temperature": cfg.get("temperature") or {},
            "thinking_protocol": str(cfg.get("thinking_protocol") or ""),
            "supports_thinking": role_cfg.get("thinking") == "enabled",
            "thinking": role_cfg.get("thinking"),
            "reasoning_effort": role_cfg.get("reasoning_effort"),
            "qualified": True,
            "qualified_roles": [role],
        }
        built[profile_id] = {**profile, "profile_fingerprint": profile_fingerprint(profile)}
        resolved_routes[role] = [profile_id]
    return {"profiles": built, "routes": resolved_routes}


def default_data_root() -> str:
    override = os.environ.get("NOVEL_AGENT_DATA")
    if override:
        return os.path.abspath(override)
    local = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~/.local/share")
    return os.path.join(local, "NovelAgent", "data")


class AppContext:
    def __init__(self, data_root: str | None = None) -> None:
        self.data_root = os.path.abspath(data_root or default_data_root())
        self.dirs = {
            "style_raw": ensure_dir(os.path.join(self.data_root, "style", "raw")),
            "style_derived": ensure_dir(os.path.join(self.data_root, "style", "derived")),
            "index": ensure_dir(os.path.join(self.data_root, "index")),
            "exports": ensure_dir(os.path.join(self.data_root, "story", "exports")),
            "checkpoints": ensure_dir(os.path.join(self.data_root, "checkpoints")),
            "backups": ensure_dir(os.path.join(self.data_root, "backups")),
            "logs": ensure_dir(os.path.join(self.data_root, "logs")),
        }
        self.apply_pending_restore()
        self.db = Database(os.path.join(self.data_root, "novel-agent.db"))
        seed_config(self.db)
        replay = apply_deletion_ledger(self.db, self.data_root)
        self.deletion_pending = replay["pending"]
        if replay["pending"]:
            self.db.audit("cleanup_pending", {"pending": replay["pending"]})
        self.ensure_rolling_backup()

    def apply_pending_restore(self) -> bool:
        """启动时应用已排队的备份恢复；失败则保持原库不动。"""
        marker = os.path.join(self.data_root, "restore-pending.json")
        if not os.path.exists(marker):
            return False
        try:
            with open(marker, "r", encoding="utf-8") as fh:
                info = json.load(fh)
            source = str(info.get("source") or "")
            if not os.path.isfile(source):
                raise FileNotFoundError(source)
            with open(source, "rb") as fh:
                if sha256_bytes(fh.read()) != info.get("sha256"):
                    raise ValueError("备份哈希不匹配")
            db_path = os.path.join(self.data_root, "novel-agent.db")
            if os.path.exists(db_path):
                shutil.copy2(db_path, db_path + ".pre-restore")
            for suffix in ("-wal", "-shm"):
                stale = db_path + suffix
                if os.path.exists(stale):
                    os.remove(stale)
            shutil.copy2(source, db_path)
            os.remove(marker)
            return True
        except Exception:
            return False

    def ensure_rolling_backup(self) -> None:
        try:
            make_daily_checkpoint(self.db, self.dirs["backups"])
        except Exception:
            pass

    @property
    def config_generation(self) -> dict:
        return self.db.get_config("generation", {})

    @property
    def config_embedding(self) -> dict:
        return self.db.get_config("embedding", {})

    @property
    def config_chapter(self) -> dict:
        return self.db.get_config("chapter", {})

    @property
    def privacy_mode(self) -> str:
        return (self.db.get_config("privacy", {}) or {}).get("mode", "local_only")
