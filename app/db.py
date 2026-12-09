"""SQLite 真源、迁移、事务与备份。"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from typing import Any, Iterator

from .util import ensure_dir, json_dumps, json_loads, new_id, now_iso, sha256_bytes, sha256_text

SCHEMA_VERSION = 2

DDL = """
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS meta(
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS config(
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS books(
  book_id TEXT PRIMARY KEY,
  title_working TEXT NOT NULL,
  genre_json TEXT NOT NULL DEFAULT '[]',
  core_idea TEXT NOT NULL DEFAULT '',
  story_direction TEXT NOT NULL DEFAULT '',
  pov_policy TEXT NOT NULL DEFAULT 'third_limited',
  style_snapshot_id TEXT,
  memory_version INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'initializing',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS boundaries(
  boundary_id TEXT PRIMARY KEY,
  book_id TEXT NOT NULL REFERENCES books(book_id),
  instruction TEXT NOT NULL,
  scope TEXT NOT NULL DEFAULT '',
  active INTEGER NOT NULL DEFAULT 1,
  source_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sources(
  source_id TEXT PRIMARY KEY,
  book_id TEXT NOT NULL REFERENCES books(book_id),
  note TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'active',
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS source_revisions(
  source_revision_id TEXT PRIMARY KEY,
  source_id TEXT NOT NULL REFERENCES sources(source_id),
  book_id TEXT NOT NULL,
  file_name TEXT NOT NULL,
  format TEXT NOT NULL,
  raw_path TEXT NOT NULL,
  raw_sha256 TEXT NOT NULL,
  source_note TEXT NOT NULL DEFAULT '',
  imported_at TEXT NOT NULL,
  author_period TEXT,
  period_basis TEXT NOT NULL DEFAULT 'unknown',
  status TEXT NOT NULL DEFAULT 'parsed',
  parser_version TEXT NOT NULL DEFAULT 'parser.v1',
  parsed_revision_id TEXT,
  clean_revision_id TEXT,
  replaces_revision_id TEXT,
  parsed_text TEXT NOT NULL DEFAULT '',
  parse_diagnostic TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS clean_revisions(
  clean_revision_id TEXT PRIMARY KEY,
  source_revision_id TEXT NOT NULL REFERENCES source_revisions(source_revision_id),
  text TEXT NOT NULL,
  mapping_json TEXT NOT NULL DEFAULT '[]',
  operations_json TEXT NOT NULL DEFAULT '[]',
  cleaner_version TEXT NOT NULL DEFAULT 'cleaner.v1',
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scenes(
  scene_id TEXT PRIMARY KEY,
  book_id TEXT NOT NULL,
  source_revision_id TEXT NOT NULL,
  clean_revision_id TEXT NOT NULL,
  ordinal INTEGER NOT NULL,
  start INTEGER NOT NULL,
  "end" INTEGER NOT NULL,
  text TEXT NOT NULL,
  boundary_reason TEXT NOT NULL DEFAULT '',
  chunker_version TEXT NOT NULL DEFAULT 'chunker.v1'
);

CREATE TABLE IF NOT EXISTS chunks(
  chunk_id TEXT PRIMARY KEY,
  book_id TEXT NOT NULL,
  source_revision_id TEXT NOT NULL,
  clean_revision_id TEXT NOT NULL,
  scene_id TEXT NOT NULL,
  parent_scene_id TEXT,
  previous_chunk_id TEXT,
  next_chunk_id TEXT,
  ordinal INTEGER NOT NULL,
  text TEXT NOT NULL,
  text_sha256 TEXT NOT NULL,
  start INTEGER NOT NULL,
  "end" INTEGER NOT NULL,
  functions_json TEXT NOT NULL DEFAULT '[]',
  pov TEXT NOT NULL DEFAULT 'unknown',
  narrator_distance TEXT NOT NULL DEFAULT 'unknown',
  tones_json TEXT NOT NULL DEFAULT '[]',
  genre_tags_json TEXT NOT NULL DEFAULT '[]',
  story_era_tags_json TEXT NOT NULL DEFAULT '[]',
  author_period TEXT,
  register TEXT NOT NULL DEFAULT '',
  dialogue_characterized INTEGER NOT NULL DEFAULT 0,
  foreign_entities_json TEXT NOT NULL DEFAULT '[]',
  retrieval_eligible INTEGER NOT NULL DEFAULT 1,
  substyle_ids_json TEXT NOT NULL DEFAULT '[]',
  statistics_json TEXT NOT NULL DEFAULT '{}',
  chunker_version TEXT NOT NULL DEFAULT 'chunker.v1',
  tagger_version TEXT NOT NULL DEFAULT 'tagger.v1',
  index_generation_id TEXT,
  vector_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_chunks_book ON chunks(book_id, source_revision_id);

CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
  chunk_id UNINDEXED,
  text,
  tokenize=trigram
);

CREATE TABLE IF NOT EXISTS profile_revisions(
  profile_id TEXT NOT NULL,
  version INTEGER NOT NULL,
  book_id TEXT NOT NULL,
  status TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  created_at TEXT NOT NULL,
  confirmed_at TEXT,
  confirmation_event_id TEXT,
  PRIMARY KEY(profile_id, version)
);

CREATE TABLE IF NOT EXISTS index_generations(
  generation_id TEXT PRIMARY KEY,
  book_id TEXT NOT NULL,
  status TEXT NOT NULL,
  embedding_provider_id TEXT NOT NULL,
  embedding_model_id TEXT NOT NULL,
  embedding_model_digest TEXT NOT NULL,
  dimensions INTEGER NOT NULL,
  normalized INTEGER NOT NULL,
  distance TEXT NOT NULL,
  embedding_recipe_version TEXT NOT NULL,
  chunker_version TEXT NOT NULL,
  tagger_version TEXT NOT NULL,
  source_revision_ids_json TEXT NOT NULL,
  chunk_count INTEGER NOT NULL,
  manifest_hash TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chunk_vectors(
  generation_id TEXT NOT NULL,
  chunk_id TEXT NOT NULL,
  book_id TEXT NOT NULL,
  vector_json TEXT NOT NULL,
  PRIMARY KEY(generation_id, chunk_id)
);

CREATE INDEX IF NOT EXISTS idx_chunk_vectors_generation ON chunk_vectors(generation_id, book_id);

CREATE TABLE IF NOT EXISTS style_snapshots(
  snapshot_id TEXT PRIMARY KEY,
  book_id TEXT NOT NULL,
  profile_id TEXT NOT NULL,
  profile_version INTEGER NOT NULL,
  index_generation_id TEXT NOT NULL,
  source_revision_ids_json TEXT NOT NULL,
  status TEXT NOT NULL,
  substyle_policy_version TEXT NOT NULL DEFAULT 'substyle.v1',
  revocation_epoch INTEGER NOT NULL,
  parent_snapshot_id TEXT,
  created_at TEXT NOT NULL,
  confirmed_at TEXT
);

CREATE TABLE IF NOT EXISTS revocations(
  book_id TEXT NOT NULL,
  source_revision_id TEXT NOT NULL,
  epoch INTEGER NOT NULL,
  revoked_at TEXT NOT NULL,
  PRIMARY KEY(book_id, source_revision_id)
);

CREATE TABLE IF NOT EXISTS style_feedback(
  feedback_id TEXT PRIMARY KEY,
  book_id TEXT NOT NULL,
  text TEXT NOT NULL,
  scope TEXT NOT NULL,
  chapter_no INTEGER,
  dimension TEXT NOT NULL DEFAULT '',
  request_id TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'recorded',
  applied_profile_version INTEGER,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS style_preferences(
  preference_id TEXT PRIMARY KEY,
  book_id TEXT NOT NULL,
  dimension TEXT NOT NULL,
  instruction TEXT NOT NULL,
  scope TEXT NOT NULL DEFAULT 'book',
  chapter_no INTEGER,
  status TEXT NOT NULL DEFAULT 'active',
  source_feedback_ids_json TEXT NOT NULL DEFAULT '[]',
  reason TEXT NOT NULL DEFAULT '',
  applied_profile_version INTEGER,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  revoked_at TEXT,
  revoked_reason TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS trial_writes(
  trial_id TEXT PRIMARY KEY,
  book_id TEXT NOT NULL,
  profile_version INTEGER NOT NULL,
  text TEXT NOT NULL,
  summary_json TEXT NOT NULL DEFAULT '[]',
  provider_fingerprint TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  confirmed_at TEXT,
  feedback TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS effect_fragments(
  fragment_id TEXT PRIMARY KEY,
  book_id TEXT NOT NULL,
  profile_version INTEGER NOT NULL,
  kind TEXT NOT NULL,
  text TEXT NOT NULL,
  basis_json TEXT NOT NULL DEFAULT '[]',
  fallback TEXT NOT NULL DEFAULT '',
  provider_fingerprint TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS canon_facts(
  fact_id TEXT NOT NULL,
  book_id TEXT NOT NULL,
  subject_id TEXT NOT NULL,
  predicate TEXT NOT NULL,
  value_json TEXT NOT NULL,
  epistemic TEXT NOT NULL DEFAULT 'objective',
  knowledge_holder TEXT,
  status TEXT NOT NULL DEFAULT 'active',
  source_json TEXT NOT NULL,
  confidence REAL NOT NULL DEFAULT 0.8,
  created_at TEXT NOT NULL,
  superseded_by TEXT,
  version INTEGER NOT NULL DEFAULT 1,
  PRIMARY KEY(fact_id, book_id)
);

CREATE TABLE IF NOT EXISTS character_states(
  character_id TEXT NOT NULL,
  book_id TEXT NOT NULL,
  name TEXT NOT NULL,
  aliases_json TEXT NOT NULL DEFAULT '[]',
  state_json TEXT NOT NULL DEFAULT '{}',
  version INTEGER NOT NULL DEFAULT 1,
  status TEXT NOT NULL DEFAULT 'active',
  updated_at TEXT NOT NULL,
  PRIMARY KEY(character_id, book_id)
);

CREATE TABLE IF NOT EXISTS story_events(
  event_id TEXT NOT NULL,
  book_id TEXT NOT NULL,
  chapter_no INTEGER,
  chapter_id TEXT,
  description TEXT NOT NULL,
  actors_json TEXT NOT NULL DEFAULT '[]',
  narrative_order INTEGER NOT NULL DEFAULT 0,
  epistemic TEXT NOT NULL DEFAULT 'objective',
  evidence_json TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL,
  PRIMARY KEY(event_id, book_id)
);

CREATE TABLE IF NOT EXISTS foreshadows(
  foreshadow_id TEXT NOT NULL,
  book_id TEXT NOT NULL,
  label TEXT NOT NULL,
  planted_chapter INTEGER,
  truth TEXT NOT NULL DEFAULT '',
  known_by_json TEXT NOT NULL DEFAULT '[]',
  status TEXT NOT NULL DEFAULT 'open',
  resolved_chapter INTEGER,
  evidence_json TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY(foreshadow_id, book_id)
);

CREATE TABLE IF NOT EXISTS chapters(
  chapter_id TEXT PRIMARY KEY,
  book_id TEXT NOT NULL,
  chapter_no INTEGER NOT NULL,
  revision INTEGER NOT NULL DEFAULT 1,
  title TEXT NOT NULL,
  body TEXT NOT NULL,
  body_hash TEXT NOT NULL,
  style_snapshot_id TEXT,
  memory_version INTEGER NOT NULL,
  continuity_json TEXT NOT NULL,
  check_report_id TEXT,
  counts_json TEXT NOT NULL DEFAULT '{}',
  length_exception_reason TEXT,
  created_at TEXT NOT NULL,
  UNIQUE(book_id, chapter_no)
);

CREATE TABLE IF NOT EXISTS chapter_revisions(
  chapter_id TEXT NOT NULL,
  book_id TEXT NOT NULL,
  chapter_no INTEGER NOT NULL,
  revision INTEGER NOT NULL,
  title TEXT NOT NULL,
  body TEXT NOT NULL,
  body_hash TEXT NOT NULL,
  continuity_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL,
  PRIMARY KEY(chapter_id, revision)
);

CREATE TABLE IF NOT EXISTS recent_summaries(
  book_id TEXT NOT NULL,
  chapter_no INTEGER NOT NULL,
  summary TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY(book_id, chapter_no)
);

CREATE TABLE IF NOT EXISTS corrections(
  correction_id TEXT PRIMARY KEY,
  book_id TEXT NOT NULL,
  user_text TEXT NOT NULL,
  target_scope TEXT NOT NULL DEFAULT '',
  supersedes_json TEXT NOT NULL DEFAULT '[]',
  status TEXT NOT NULL DEFAULT 'recorded',
  created_at TEXT NOT NULL,
  memory_version INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS memory_events(
  memory_event_id TEXT PRIMARY KEY,
  book_id TEXT NOT NULL,
  chapter_id TEXT,
  chapter_no INTEGER,
  ordinal INTEGER NOT NULL,
  payload_json TEXT NOT NULL,
  memory_version INTEGER NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs(
  job_id TEXT PRIMARY KEY,
  request_id TEXT NOT NULL,
  book_id TEXT NOT NULL,
  chapter_no INTEGER NOT NULL,
  input_hash TEXT NOT NULL,
  state TEXT NOT NULL,
  base_memory_version INTEGER NOT NULL DEFAULT 0,
  style_snapshot_id TEXT,
  revocation_epoch INTEGER NOT NULL DEFAULT 0,
  prompt_versions_json TEXT NOT NULL DEFAULT '{}',
  provider_fingerprints_json TEXT NOT NULL DEFAULT '[]',
  authorization_ids_json TEXT NOT NULL DEFAULT '[]',
  generation_calls_used INTEGER NOT NULL DEFAULT 0,
  generation_calls_limit INTEGER NOT NULL DEFAULT 18,
  revision_rounds_used INTEGER NOT NULL DEFAULT 0,
  artifact_refs_json TEXT NOT NULL DEFAULT '[]',
  resume_token TEXT,
  checkpoint_json TEXT NOT NULL DEFAULT '{}',
  error_json TEXT,
  question_json TEXT,
  cancel_requested INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(book_id, request_id)
);

CREATE TABLE IF NOT EXISTS check_reports(
  report_id TEXT PRIMARY KEY,
  job_id TEXT NOT NULL,
  request_id TEXT NOT NULL,
  body_hash TEXT NOT NULL,
  revision_round INTEGER NOT NULL,
  payload_json TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS delivery_outbox(
  delivery_id TEXT PRIMARY KEY,
  job_id TEXT NOT NULL,
  book_id TEXT NOT NULL,
  chapter_id TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  status TEXT NOT NULL,
  created_at TEXT NOT NULL,
  delivered_at TEXT
);

CREATE TABLE IF NOT EXISTS consents(
  consent_id TEXT PRIMARY KEY,
  provider_id TEXT NOT NULL,
  model_id TEXT NOT NULL,
  endpoint TEXT NOT NULL,
  stages_json TEXT NOT NULL,
  data_categories_json TEXT NOT NULL,
  scope TEXT NOT NULL,
  expiry TEXT,
  allow_raw_excerpt INTEGER NOT NULL DEFAULT 0,
  text_volume_preview TEXT NOT NULL DEFAULT '',
  revoked_at TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS egress_log(
  event_id TEXT PRIMARY KEY,
  provider_id TEXT NOT NULL,
  stage TEXT NOT NULL,
  decision TEXT NOT NULL,
  data_categories_json TEXT NOT NULL,
  payload_hash TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS egress_usage_v31(
  consent_id TEXT PRIMARY KEY,
  call_count INTEGER NOT NULL DEFAULT 0,
  chars_total INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS plan_intents(
  intent_id TEXT NOT NULL,
  book_id TEXT NOT NULL,
  chapter_no INTEGER NOT NULL,
  text TEXT NOT NULL,
  non_canon INTEGER NOT NULL DEFAULT 1,
  expires_after_delivery INTEGER NOT NULL DEFAULT 1,
  status TEXT NOT NULL DEFAULT 'pending',
  origin TEXT NOT NULL DEFAULT 'plan',
  created_at TEXT NOT NULL,
  PRIMARY KEY(intent_id, book_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_delivery_job ON delivery_outbox(job_id);

CREATE TABLE IF NOT EXISTS audit_events(
  event_id TEXT PRIMARY KEY,
  book_id TEXT,
  event_type TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  created_at TEXT NOT NULL
);
"""

from .story.provenance import DDL as MEMORY_EVIDENCE_DDL
DDL += MEMORY_EVIDENCE_DDL
from .story.context_trace import CANDIDATE_DDL
DDL += CANDIDATE_DDL

_COMPOSITE_DDL = {
    "canon_facts": """CREATE TABLE canon_facts(
  fact_id TEXT NOT NULL, book_id TEXT NOT NULL, subject_id TEXT NOT NULL, predicate TEXT NOT NULL,
  value_json TEXT NOT NULL, epistemic TEXT NOT NULL DEFAULT 'objective', knowledge_holder TEXT,
  status TEXT NOT NULL DEFAULT 'active', source_json TEXT NOT NULL, confidence REAL NOT NULL DEFAULT 0.8,
  created_at TEXT NOT NULL, superseded_by TEXT, version INTEGER NOT NULL DEFAULT 1,
  PRIMARY KEY(fact_id, book_id)
)""",
    "character_states": """CREATE TABLE character_states(
  character_id TEXT NOT NULL, book_id TEXT NOT NULL, name TEXT NOT NULL,
  aliases_json TEXT NOT NULL DEFAULT '[]', state_json TEXT NOT NULL DEFAULT '{}',
  version INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'active', updated_at TEXT NOT NULL,
  PRIMARY KEY(character_id, book_id)
)""",
    "story_events": """CREATE TABLE story_events(
  event_id TEXT NOT NULL, book_id TEXT NOT NULL, chapter_no INTEGER, chapter_id TEXT,
  description TEXT NOT NULL, actors_json TEXT NOT NULL DEFAULT '[]', narrative_order INTEGER NOT NULL DEFAULT 0,
  epistemic TEXT NOT NULL DEFAULT 'objective', evidence_json TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL, PRIMARY KEY(event_id, book_id)
)""",
    "foreshadows": """CREATE TABLE foreshadows(
  foreshadow_id TEXT NOT NULL, book_id TEXT NOT NULL, label TEXT NOT NULL, planted_chapter INTEGER,
  truth TEXT NOT NULL DEFAULT '', known_by_json TEXT NOT NULL DEFAULT '[]', status TEXT NOT NULL DEFAULT 'open',
  resolved_chapter INTEGER, evidence_json TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL, PRIMARY KEY(foreshadow_id, book_id)
)""",
    "plan_intents": """CREATE TABLE plan_intents(
  intent_id TEXT NOT NULL, book_id TEXT NOT NULL, chapter_no INTEGER NOT NULL, text TEXT NOT NULL,
  non_canon INTEGER NOT NULL DEFAULT 1, expires_after_delivery INTEGER NOT NULL DEFAULT 1,
  status TEXT NOT NULL DEFAULT 'pending', origin TEXT NOT NULL DEFAULT 'plan', created_at TEXT NOT NULL,
  PRIMARY KEY(intent_id, book_id)
)""",
}


class Database:
    def __init__(self, path: str, *, fault_after_rebuilds: int | None = None) -> None:
        self.path = path
        self.fault_after_rebuilds = fault_after_rebuilds
        self._local = threading.local()
        ensure_dir(os.path.dirname(path))
        self.init_schema()

    # --- connection ---
    def connect(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=30, isolation_level=None, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=30000")
            self._local.conn = conn
        return conn

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    def init_schema(self) -> None:
        conn = self.connect()
        conn.executescript(DDL)
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if row is None:
            conn.execute("INSERT INTO meta(key,value) VALUES('schema_version',?)", (str(SCHEMA_VERSION),))
        else:
            current = int(row["value"])
            if current > SCHEMA_VERSION:
                raise RuntimeError(
                    f"数据库 schema_version={current} 高于本程序支持的 {SCHEMA_VERSION}；拒绝写入。"
                )
            if current < SCHEMA_VERSION:
                self._backup_before_migration(current)
                self._migrate_v2(conn, current)
                conn.execute("UPDATE meta SET value=? WHERE key='schema_version'", (str(SCHEMA_VERSION),))

    def _backup_before_migration(self, current: int) -> str:
        target = f"{self.path}.pre-migration-schema{current}.bak"
        dest = sqlite3.connect(target)
        try:
            self.connect().backup(dest)
        finally:
            dest.close()
        return target

    def _migrate_v2(self, conn: sqlite3.Connection, current: int) -> None:
        """v1→v2：记忆主键按书隔离、待办状态与文风反馈作用域。可重入。"""
        conn.execute("BEGIN IMMEDIATE")
        try:
            rebuilt = 0
            for table, key in (("canon_facts", "fact_id"), ("character_states", "character_id"),
                               ("story_events", "event_id"), ("foreshadows", "foreshadow_id"),
                               ("plan_intents", "intent_id")):
                self._rebuild_composite(conn, table, key)
                rebuilt += 1
                if self.fault_after_rebuilds is not None and rebuilt >= self.fault_after_rebuilds:
                    raise RuntimeError(f"迁移故障注入：完成 {rebuilt} 个表重建后中断")
            self._ensure_column(conn, "style_feedback", "request_id", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(conn, "style_feedback", "status", "TEXT NOT NULL DEFAULT 'recorded'")
            self._ensure_column(conn, "style_feedback", "applied_profile_version", "INTEGER")
            self._ensure_column(conn, "style_preferences", "chapter_no", "INTEGER")
            self._ensure_column(conn, "style_preferences", "applied_profile_version", "INTEGER")
            self._ensure_column(conn, "plan_intents", "status", "TEXT NOT NULL DEFAULT 'pending'")
            self._ensure_column(conn, "plan_intents", "origin", "TEXT NOT NULL DEFAULT 'plan'")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    @staticmethod
    def _ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
        names = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in names:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def _rebuild_composite(self, conn: sqlite3.Connection, table: str, key: str) -> None:
        row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
        if row is None:
            return
        pk_cols = [r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall() if r["pk"]]
        if sorted(pk_cols) == sorted([key, "book_id"]):
            return
        cols = self._table_columns(conn, table)
        old = table + "_v1"
        conn.execute(f"ALTER TABLE {table} RENAME TO {old}")
        conn.execute(_COMPOSITE_DDL[table])
        conn.execute(f"INSERT OR IGNORE INTO {table}({cols}) SELECT {cols} FROM {old}")
        conn.execute(f"DROP TABLE {old}")

    @staticmethod
    def _table_columns(conn: sqlite3.Connection, table: str) -> str:
        return ",".join(r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall())

    # --- helpers ---
    def q(self, sql: str, params: tuple | list = ()) -> list[sqlite3.Row]:
        return self.connect().execute(sql, params).fetchall()

    def q1(self, sql: str, params: tuple | list = ()) -> sqlite3.Row | None:
        return self.connect().execute(sql, params).fetchone()

    def execute(self, sql: str, params: tuple | list = ()) -> sqlite3.Cursor:
        return self.connect().execute(sql, params)

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except Exception:
            conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")

    # --- config ---
    def get_config(self, key: str, default: Any = None) -> Any:
        row = self.q1("SELECT value FROM config WHERE key=?", (key,))
        if row is None:
            return default
        return json_loads(row["value"], default)

    def set_config(self, key: str, value: Any) -> None:
        self.execute(
            "INSERT INTO config(key,value,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, json_dumps(value), now_iso()),
        )

    def all_config(self) -> dict[str, Any]:
        return {row["key"]: json_loads(row["value"], None) for row in self.q("SELECT key,value FROM config")}

    # --- audit ---
    def audit(self, event_type: str, payload: dict[str, Any], book_id: str | None = None) -> str:
        event_id = new_id("ae")
        self.execute(
            "INSERT INTO audit_events(event_id,book_id,event_type,payload_json,created_at) VALUES(?,?,?,?,?)",
            (event_id, book_id, event_type, json_dumps(payload), now_iso()),
        )
        return event_id

    # --- backup ---
    def backup(self, backups_dir: str) -> dict[str, Any]:
        ensure_dir(backups_dir)
        stamp = now_iso().replace(":", "").replace("-", "")
        target = os.path.join(backups_dir, f"novel-agent-{stamp}.db")
        dest = sqlite3.connect(target)
        try:
            self.connect().backup(dest)
        finally:
            dest.close()
        with open(target, "rb") as fh:
            from .util import sha256_bytes

            digest = sha256_bytes(fh.read())
        manifest = {
            "backup_file": os.path.basename(target),
            "sha256": digest,
            "schema_version": SCHEMA_VERSION,
            "created_at": now_iso(),
            "revocation_epochs": {
                row["book_id"]: row["epoch"]
                for row in self.q("SELECT book_id, MAX(epoch) AS epoch FROM revocations GROUP BY book_id")
            },
            "books": [row["book_id"] for row in self.q("SELECT book_id FROM books")],
        }
        with open(target + ".manifest.json", "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, ensure_ascii=False, indent=2)
        self.audit("backup_created", {"file": manifest["backup_file"], "sha256": digest})
        return manifest

    @staticmethod
    def verify_backup(path: str) -> dict[str, Any]:
        with open(path, "rb") as fh:
            from .util import sha256_bytes

            digest = sha256_bytes(fh.read())
        manifest_path = path + ".manifest.json"
        manifest: dict[str, Any] = {}
        if os.path.exists(manifest_path):
            with open(manifest_path, "r", encoding="utf-8") as fh:
                manifest = json.load(fh)
        conn = sqlite3.connect(path)
        try:
            version_row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            version = int(version_row[0]) if version_row else -1
            books = [row[0] for row in conn.execute("SELECT book_id FROM books")]
        finally:
            conn.close()
        valid = version <= SCHEMA_VERSION and (not manifest or manifest.get("sha256") in (None, digest))
        return {"valid": valid, "sha256": digest, "schema_version": version, "books": books, "manifest": manifest}


@dataclass
class MigrationReport:
    """旧 schema 库隔离迁移的回读结果；只陈述实际读到的差异，不把新库当替代证据。"""
    source_db: str
    isolated_db: str
    schema_before: int
    schema_after: int
    source_sha256_before: str
    source_sha256_after: str
    source_unchanged: bool
    chapters_total: int
    chapters_unchanged: bool
    changed_chapter_ids: list[str]
    facts_total: int
    facts_unchanged: bool
    changed_fact_ids: list[str]
    backup: dict[str, Any]
    partial_failure: dict[str, Any]
    checks: dict[str, bool]
    errors: list[str]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


CHAPTER_COLUMNS = ("chapter_id,book_id,chapter_no,revision,title,body,body_hash,memory_version")
FACT_COLUMNS = ("fact_id,book_id,subject_id,predicate,value_json,epistemic,knowledge_holder,status,"
                "source_json,confidence,created_at,superseded_by,version")


def _read_only(db_path: str, sql: str) -> list[dict[str, Any]]:
    from pathlib import Path

    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in conn.execute(sql).fetchall()]
    finally:
        conn.close()


def _snapshot_state(db_path: str) -> dict[str, Any]:
    version_rows = _read_only(db_path, "SELECT value FROM meta WHERE key='schema_version'")
    version = int(version_rows[0]["value"]) if version_rows else -1
    chapters = _read_only(db_path, f"SELECT {CHAPTER_COLUMNS} FROM chapters ORDER BY chapter_id")
    facts = _read_only(db_path, f"SELECT {FACT_COLUMNS} FROM canon_facts ORDER BY fact_id, book_id")
    return {"schema_version": version, "chapters": chapters, "facts": facts}


def _row_map(rows: list[dict[str, Any]], keys: tuple[str, ...]) -> dict[tuple[Any, ...], dict[str, Any]]:
    return {tuple(row.get(k) for k in keys): dict(row) for row in rows}


def _diff_rows(before: list[dict[str, Any]], after: list[dict[str, Any]],
               keys: tuple[str, ...]) -> list[str]:
    old = _row_map(before, keys)
    new = _row_map(after, keys)
    changed = [row_id[-1] if len(row_id) == 1 else "/".join(str(x) for x in row_id)
               for row_id in old if row_id not in new or old[row_id] != new[row_id]]
    changed += [row_id[-1] if len(row_id) == 1 else "/".join(str(x) for x in row_id)
                for row_id in new if row_id not in old]
    return changed


def _file_sha256(path: str) -> str:
    with open(path, "rb") as fh:
        return sha256_bytes(fh.read())


def _copy_sqlite(src: str, dst: str) -> None:
    from pathlib import Path

    # 只读连接复制，避免打开源库时触发 WAL checkpoint 改写源文件
    source = sqlite3.connect(Path(src).resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
    target = sqlite3.connect(dst)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()


def migrate_and_verify(old_snapshot: dict[str, Any]) -> MigrationReport:
    """在隔离副本上升级旧 schema 库并回读；源库只读、备份回读、部分失败后重试。

    old_snapshot:
      db_path: 旧 schema 库路径（必填，不写入）
      work_root: 隔离工作目录（可选；默认临时目录）
      expected_chapters / expected_facts: 期望保持不变的旧行（可选，默认读源库）
      fault_after_rebuilds: 部分失败注入点（默认 1，用于验证回滚与重试）
    """
    if not isinstance(old_snapshot, dict) or not old_snapshot.get("db_path"):
        raise ValueError("old_snapshot 需要 db_path")
    source = os.path.abspath(str(old_snapshot["db_path"]))
    if not os.path.isfile(source):
        raise FileNotFoundError(source)
    work_root = os.path.abspath(str(old_snapshot.get("work_root") or
                                    tempfile.mkdtemp(prefix="novel-agent-mig-verify-")))
    ensure_dir(work_root)

    before = _snapshot_state(source)
    digest_before = _file_sha256(source)
    expected_chapters = list(old_snapshot.get("expected_chapters") or before["chapters"])
    expected_facts = list(old_snapshot.get("expected_facts") or before["facts"])
    errors: list[str] = []

    isolated = os.path.join(work_root, "isolated.db")
    _copy_sqlite(source, isolated)
    migrated = Database(isolated)
    migrated.close()
    after = _snapshot_state(isolated)
    changed_chapters = _diff_rows(expected_chapters, after["chapters"], ("chapter_id", "book_id"))
    changed_facts = _diff_rows(expected_facts, after["facts"], ("fact_id", "book_id"))

    backup_path = isolated + f".pre-migration-schema{before['schema_version']}.bak"
    backup_state: dict[str, Any] = {"path": backup_path, "exists": os.path.exists(backup_path),
                                    "valid": False, "schema_version": -1,
                                    "chapters_match": False, "facts_match": False}
    if backup_state["exists"]:
        verified = Database.verify_backup(backup_path)
        backup_state.update({"valid": bool(verified["valid"]),
                             "schema_version": int(verified["schema_version"])})
        readback = _snapshot_state(backup_path)
        backup_state["chapters_match"] = not _diff_rows(expected_chapters, readback["chapters"],
                                                        ("chapter_id", "book_id"))
        backup_state["facts_match"] = not _diff_rows(expected_facts, readback["facts"],
                                                     ("fact_id", "book_id"))
    else:
        errors.append("迁移前备份不存在")

    partial_path = os.path.join(work_root, "partial.db")
    _copy_sqlite(source, partial_path)
    fault_after = int(old_snapshot.get("fault_after_rebuilds") or 1)
    partial_failure: dict[str, Any] = {"fault_after_rebuilds": fault_after, "rolled_back": False,
                                       "schema_after_failure": -1, "state_unchanged_after_failure": False,
                                       "retry_succeeded": False, "retry_state_unchanged": False}
    try:
        Database(partial_path, fault_after_rebuilds=fault_after)
    except RuntimeError as exc:
        partial_failure["rolled_back"] = True
        partial_failure["failure"] = str(exc)
    failed_state = _snapshot_state(partial_path)
    partial_failure["schema_after_failure"] = failed_state["schema_version"]
    partial_failure["state_unchanged_after_failure"] = (
        failed_state["schema_version"] == before["schema_version"]
        and not _diff_rows(expected_chapters, failed_state["chapters"], ("chapter_id", "book_id"))
        and not _diff_rows(expected_facts, failed_state["facts"], ("fact_id", "book_id"))
    )
    if partial_failure["rolled_back"]:
        retried = Database(partial_path)
        retried.close()
        retry_state = _snapshot_state(partial_path)
        partial_failure["retry_succeeded"] = retry_state["schema_version"] == SCHEMA_VERSION
        partial_failure["retry_state_unchanged"] = not _diff_rows(
            expected_chapters, retry_state["chapters"], ("chapter_id", "book_id"))

    digest_after = _file_sha256(source)
    checks = {
        "schema_upgraded": after["schema_version"] == SCHEMA_VERSION,
        "chapters_unchanged": not changed_chapters,
        "facts_unchanged": not changed_facts,
        "backup_readback": bool(backup_state["exists"] and backup_state["valid"]
                                and backup_state["chapters_match"] and backup_state["facts_match"]
                                and backup_state["schema_version"] == before["schema_version"]),
        "partial_failure_recovered": bool(partial_failure["rolled_back"]
                                          and partial_failure["state_unchanged_after_failure"]
                                          and partial_failure["retry_succeeded"]
                                          and partial_failure["retry_state_unchanged"]),
        "source_untouched": digest_before == digest_after,
    }
    return MigrationReport(
        source_db=source,
        isolated_db=isolated,
        schema_before=int(before["schema_version"]),
        schema_after=int(after["schema_version"]),
        source_sha256_before=digest_before,
        source_sha256_after=digest_after,
        source_unchanged=checks["source_untouched"],
        chapters_total=len(after["chapters"]),
        chapters_unchanged=checks["chapters_unchanged"],
        changed_chapter_ids=changed_chapters,
        facts_total=len(after["facts"]),
        facts_unchanged=checks["facts_unchanged"],
        changed_fact_ids=changed_facts,
        backup=backup_state,
        partial_failure=partial_failure,
        checks=checks,
        errors=errors,
    )


def default_config() -> dict[str, Any]:
    return {
        "privacy": {"mode": "local_only"},
        "generation": {
            "adapter": "mock",
            "endpoint": "http://127.0.0.1:11434",
            "model": "qwen2.5:7b",
            "execution_location": "local",
            "declared_context_tokens": 8192,
            "tested_context_tokens": 8192,
            "max_output_tokens": 2048,
            "temperature": {"draft": 0.7, "plan": 0.3, "check": 0.1},
            "mock_mode": "normal",
        },
        "embedding": {
            "adapter": "none",
            "endpoint": "http://127.0.0.1:11434",
            "model": "bge-m3",
            "execution_location": "local",
            "dimensions": 0,
        },
        "chapter": {
            "target_chars": 2500,
            "soft_min_chars": 2000,
            "soft_max_chars": 3000,
            "max_calls": 18,
            "max_revision_rounds": 2,
        },
        "server": {"host": "127.0.0.1", "port": 8765},
    }


def seed_config(db: Database) -> None:
    defaults = default_config()
    for key, value in defaults.items():
        if db.q1("SELECT 1 FROM config WHERE key=?", (key,)) is None:
            db.set_config(key, value)


def fts_upsert(db: Database, chunk_id: str, text: str) -> None:
    db.execute("DELETE FROM chunks_fts WHERE chunk_id=?", (chunk_id,))
    db.execute("INSERT INTO chunks_fts(chunk_id,text) VALUES(?,?)", (chunk_id, text))


def fts_delete(db: Database, chunk_id: str) -> None:
    db.execute("DELETE FROM chunks_fts WHERE chunk_id=?", (chunk_id,))


def make_daily_checkpoint(db: Database, backups_dir: str) -> dict[str, Any] | None:
    """每天最多一个滚动备份，保留 7 个。"""
    ensure_dir(backups_dir)
    existing = sorted(f for f in os.listdir(backups_dir) if f.endswith(".db"))
    today = now_iso()[:10].replace("-", "")
    if any(today in name for name in existing):
        return None
    manifest = db.backup(backups_dir)
    while len([f for f in os.listdir(backups_dir) if f.endswith(".db")]) > 7:
        oldest = sorted(f for f in os.listdir(backups_dir) if f.endswith(".db"))[0]
        os.remove(os.path.join(backups_dir, oldest))
        man = os.path.join(backups_dir, oldest + ".manifest.json")
        if os.path.exists(man):
            os.remove(man)
    return manifest
