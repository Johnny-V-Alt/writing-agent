"""T19 历史成果回归与安全迁移证据。

只陈述程序实际跑出的结果：旧 schema 库隔离迁移回读、删除导入副本不碰用户原件、
旧成功记录未匹配当前状态/收据时不得当新版本 PASS，并保留崩溃/竞争回归测试。
"""
from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import zipfile
from datetime import datetime

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT)

from app.config import AppContext  # noqa: E402
from app.db import DDL, SCHEMA_VERSION, migrate_and_verify  # noqa: E402
from app.story.memory import StoryMemory  # noqa: E402
from app.style.service import StyleService  # noqa: E402
from app.util import sha256_bytes, sha256_text  # noqa: E402

OUT = os.path.join(PROJECT, "reports", "v3-regression.json")
LOG_DIR = os.path.join(PROJECT, "reports", "logs")
DEV_ROOT = os.path.join(PROJECT, "_devtest", "v3_t19_regression")
REFERENCE_DIR = os.environ.get("V3_REFERENCE_DIR") or \
    os.path.join(r"C:\Users\ASUS\Documents\Trae-CN\default", "_inspect_v3", "reference")

OLD_DDL = """
CREATE TABLE canon_facts(
  fact_id TEXT NOT NULL, book_id TEXT NOT NULL, subject_id TEXT NOT NULL, predicate TEXT NOT NULL,
  value_json TEXT NOT NULL, epistemic TEXT NOT NULL DEFAULT 'objective', knowledge_holder TEXT,
  status TEXT NOT NULL DEFAULT 'active', source_json TEXT NOT NULL, confidence REAL NOT NULL DEFAULT 0.8,
  created_at TEXT NOT NULL, superseded_by TEXT, version INTEGER NOT NULL DEFAULT 1,
  PRIMARY KEY(fact_id)
);
CREATE TABLE character_states(
  character_id TEXT NOT NULL, book_id TEXT NOT NULL, name TEXT NOT NULL, aliases_json TEXT NOT NULL DEFAULT '[]',
  state_json TEXT NOT NULL DEFAULT '{}', version INTEGER NOT NULL DEFAULT 1,
  status TEXT NOT NULL DEFAULT 'active', updated_at TEXT NOT NULL, PRIMARY KEY(character_id)
);
CREATE TABLE story_events(
  event_id TEXT NOT NULL, book_id TEXT NOT NULL, chapter_no INTEGER, chapter_id TEXT,
  description TEXT NOT NULL, actors_json TEXT NOT NULL DEFAULT '[]', narrative_order INTEGER NOT NULL DEFAULT 0,
  epistemic TEXT NOT NULL DEFAULT 'objective', evidence_json TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL, PRIMARY KEY(event_id)
);
CREATE TABLE foreshadows(
  foreshadow_id TEXT NOT NULL, book_id TEXT NOT NULL, label TEXT NOT NULL, planted_chapter INTEGER,
  truth TEXT NOT NULL DEFAULT '', known_by_json TEXT NOT NULL DEFAULT '[]', status TEXT NOT NULL DEFAULT 'open',
  resolved_chapter INTEGER, evidence_json TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL, PRIMARY KEY(foreshadow_id)
);
CREATE TABLE plan_intents(
  intent_id TEXT NOT NULL, book_id TEXT NOT NULL, chapter_no INTEGER NOT NULL, text TEXT NOT NULL,
  non_canon INTEGER NOT NULL DEFAULT 1, expires_after_delivery INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL, PRIMARY KEY(intent_id)
);
CREATE TABLE style_feedback(
  feedback_id TEXT PRIMARY KEY, book_id TEXT NOT NULL, text TEXT NOT NULL, scope TEXT NOT NULL,
  chapter_no INTEGER, dimension TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
);
CREATE TABLE style_preferences(
  preference_id TEXT PRIMARY KEY, book_id TEXT NOT NULL, dimension TEXT NOT NULL, instruction TEXT NOT NULL,
  scope TEXT NOT NULL DEFAULT 'book', status TEXT NOT NULL DEFAULT 'active',
  source_feedback_ids_json TEXT NOT NULL DEFAULT '[]', reason TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, revoked_at TEXT,
  revoked_reason TEXT NOT NULL DEFAULT ''
);
"""

STAMP = "2026-01-01T12:00:00+08:00"
OLD_BODY = "旧章正文不该被迁移改写，哈希也不能漂移。"
OLD_FACT_VALUE = '"码头"'


def build_old_schema_db(path: str) -> str:
    """构造可复现的 schema v1 库；不复制任何用户数据。"""
    conn = sqlite3.connect(path)
    try:
        conn.executescript(OLD_DDL)
        conn.executescript(DDL)
        conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('schema_version','1')")
        conn.execute("INSERT INTO books(book_id,title_working,created_at,updated_at)"
                     " VALUES('bk-old','旧稿','%s','%s')" % (STAMP, STAMP))
        conn.execute(
            "INSERT INTO chapters(chapter_id,book_id,chapter_no,revision,title,body,body_hash,"
            "memory_version,continuity_json,counts_json,created_at)"
            " VALUES('ch-old','bk-old',1,1,'旧章',?,?,1,'{}','{}','%s')" % STAMP,
            (OLD_BODY, sha256_text(OLD_BODY)),
        )
        conn.execute(
            "INSERT INTO canon_facts(fact_id,book_id,subject_id,predicate,value_json,epistemic,"
            "knowledge_holder,status,source_json,confidence,created_at,superseded_by,version)"
            " VALUES('f-old','bk-old','chen','location',?,'objective',NULL,'active','{}',0.8,'%s',NULL,1)"
            % STAMP, (OLD_FACT_VALUE,),
        )
        conn.execute(
            "INSERT INTO canon_facts(fact_id,book_id,subject_id,predicate,value_json,epistemic,"
            "knowledge_holder,status,source_json,confidence,created_at,superseded_by,version)"
            " VALUES('f-old2','bk-old','zhou','alive','true','objective',NULL,'active','{}',0.8,'%s',NULL,1)"
            % STAMP,
        )
        conn.execute(
            "INSERT INTO style_preferences(preference_id,book_id,dimension,instruction,"
            "source_feedback_ids_json,created_at,updated_at)"
            " VALUES('p-old','bk-old','dialogue','对白短','[]','%s','%s')" % (STAMP, STAMP))
        conn.execute("INSERT INTO plan_intents(intent_id,book_id,chapter_no,text,created_at)"
                     " VALUES('i-old','bk-old',1,'旧待办','%s')" % STAMP)
        conn.commit()
    finally:
        conn.close()
    return path


def evaluate_legacy_record(record: dict, *, current_hashes: list[str] | tuple[str, ...] = (),
                           current_receipts: list[str] | tuple[str, ...] = ()) -> dict:
    """旧记录只有与原状态哈希或当前收据匹配时才允许沿用；未匹配不得当新版本 PASS。"""
    previous = str(record.get("previous_status") or record.get("status") or "")
    evidence = record.get("previous_evidence") or record.get("evidence") or []
    hashes = {str(x) for x in current_hashes or ()}
    receipts = {str(x) for x in current_receipts or ()}
    matches: list[dict] = []
    for item in evidence:
        if not isinstance(item, dict):
            continue
        for field in ("body_sha256", "body_hash", "trial_sha256", "sha256"):
            value = item.get(field)
            if value and str(value) in hashes:
                matches.append({"kind": "state_hash", "field": field, "value": str(value)})
        receipt = item.get("receipt_id")
        if receipt and str(receipt) in receipts:
            matches.append({"kind": "receipt", "value": str(receipt)})
    passed_now = bool(previous == "PASS" and matches)
    if previous != "PASS":
        reason = "旧记录不是 PASS；不因本次运行改判"
    elif not matches:
        reason = "旧成功记录未匹配当前章节哈希或收据，不可当新版本效果 PASS"
    else:
        reason = "状态/收据匹配，可沿用原结论；效果层仍需 EFFECT 确认"
    return {"previous_status": previous, "new_version_pass": passed_now,
            "matches": matches, "reason": reason}


CURATED = {
    "V2-DELETE-01": {
        "tests": ["tests.test_v21_p2_delete_migration.DeleteRecoveryTest.test_delete01_pending_intent_resumes_after_crash",
                  "tests.test_v21_p2_delete_migration.DeleteRecoveryTest.test_delete01_cleanup_failure_reported_pending_not_complete"],
        "basis": "持久删除意图在子进程中断后续做；清理失败保持 pending",
    },
    "V2-DELETE-02": {
        "tests": ["tests.test_v21_p2_delete_migration.DeleteRecoveryTest.test_delete02_restore_old_db_does_not_revive_source"],
        "basis": "恢复旧库后撤回账本重应用，片段/快照/指针不复活",
    },
    "V2-MIG-01": {
        "tests": ["tests.test_v21_p2_delete_migration.MigrationTest.test_mig01_migrates_old_db_without_rewriting_chapters",
                  "tests.test_v21_p2_delete_migration.MigrationTest.test_mig01_fault_injection_rolls_back_and_retry_succeeds",
                  "tests.test_v3_t19.MigrationIsolationTest"],
        "basis": "旧库隔离迁移、章节哈希不变、备份回读、故障回滚后重试",
    },
    "V2-REC-01": {
        "tests": ["tests.test_v21_p2_recovery.RecoveryCrashWindowTest.test_rec01_real_crash_windows_recover_from_artifacts"],
        "basis": "真实子进程在 DRAFTED/REVISING/FINAL_VALIDATED/MEMORY_PREPARED/提交后/DELIVERED 中断后恢复",
    },
    "V2-REC-02": {
        "tests": ["tests.test_v21_p2_recovery.CommitRaceTest.test_rec02_user_correction_during_writing_blocks_stale_commit",
                  "tests.test_v21_p2_recovery.CommitRaceTest.test_rec02_revoke_mid_write_blocks_delivery"],
        "basis": "写作中用户修正/撤回与 commit 竞争，过期依赖拒绝写入正史",
    },
    "V2-INDEX-01": {
        "tests": ["tests.test_acceptance_cases.AcceptanceCaseTest.test_style_life05_old_snapshot_keeps_index_generation",
                  "tests.test_v3_t19.IndexGenerationIsolationTest"],
        "basis": "候选重建写新代；已确认快照的实际向量与查询代不漂移",
    },
    "T19": {
        "tests": ["tests.test_v3_t13.TargetedRevisionTest.test_only_affected_scene_changes"],
        "basis": "只改受影响场，局部修订不扩全章",
    },
    "T25": {
        "tests": ["tests.test_v3_t19.IndexGenerationIsolationTest.test_same_dimension_candidate_does_not_move_confirmed_vectors_and_query"],
        "basis": "同维度 A 确认后 B 候选不确认，A 的存储向量与检索代不变",
    },
    "T26": {
        "tests": ["tests.test_v21_p2_recovery.RecoveryCrashWindowTest.test_rec01_real_crash_windows_recover_from_artifacts",
                  "tests.test_v21_p2_recovery.CommitRaceTest.test_rec02_user_correction_during_writing_blocks_stale_commit",
                  "tests.test_v21_p2_recovery.CommitRaceTest.test_rec02_revoke_mid_write_blocks_delivery"],
        "basis": "真实故障窗口与修正/撤回/取消竞争保留且通过",
    },
    "T23": {
        "tests": ["tests.test_v21_p2_delete_migration",
                  "tests.test_v21_p2_recovery",
                  "tests.test_v3_t19"],
        "basis": "迁移/删除/竞争不能跳过；本卡按实际测试给出证据",
    },
}


def _load(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _sha(path: str) -> str:
    with open(path, "rb") as fh:
        return sha256_bytes(fh.read())


def make_docx(text: str) -> bytes:
    buf = io.BytesIO()
    xml = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
           '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
           "<w:body><w:p><w:r><w:t>" + text + "</w:t></w:r></w:p></w:body></w:document>")
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", xml)
    return buf.getvalue()


def deletion_evidence(root: str) -> dict:
    """真实 DOCX 导入后删除派生副本：用户原件与外部副本必须原样保留。"""
    shutil.rmtree(root, ignore_errors=True)
    os.makedirs(root, exist_ok=True)
    user_dir = os.path.join(root, "user_originals")
    os.makedirs(user_dir, exist_ok=True)
    user_file = os.path.join(user_dir, "作者原文.docx")
    data = make_docx("雨从傍晚下到深夜。陈默站在门口，先敲门，又退开半步。")
    with open(user_file, "wb") as fh:
        fh.write(data)
    user_hash_before = _sha(user_file)

    ctx = AppContext(os.path.join(root, "data"))
    memory = StoryMemory(ctx)
    style = StyleService(ctx)
    book_id = memory.create_book("现代悬疑长篇。", "雨夜")["book"]["book_id"]
    imported = style.import_source(book_id, "作者原文.docx", data)
    revision_id = imported["revision"]["source_revision_id"]
    row = ctx.db.q1("SELECT raw_path,clean_revision_id FROM source_revisions WHERE source_revision_id=?",
                    (revision_id,))
    raw_path = row["raw_path"]
    derived = os.path.join(ctx.dirs["style_derived"], f"{row['clean_revision_id']}.txt")
    chunks_before = int(ctx.db.q1("SELECT COUNT(*) AS n FROM chunks WHERE source_revision_id=?",
                                  (revision_id,))["n"])
    result = style.delete_source(book_id, revision_id, "op-t19-delete")
    chunks_after = int(ctx.db.q1("SELECT COUNT(*) AS n FROM chunks WHERE source_revision_id=?",
                                 (revision_id,))["n"])
    user_hash_after = _sha(user_file)
    ctx.db.close()
    return {
        "book_id": book_id,
        "revision_id": revision_id,
        "user_original": user_file,
        "user_original_exists": os.path.exists(user_file),
        "user_original_sha256_before": user_hash_before,
        "user_original_sha256_after": user_hash_after,
        "user_original_unchanged": user_hash_before == user_hash_after,
        "imported_raw_copy": raw_path,
        "imported_raw_copy_removed": not os.path.exists(raw_path),
        "derived_copy": derived,
        "derived_copy_removed": not os.path.exists(derived),
        "chunks_before": chunks_before,
        "chunks_after": chunks_after,
        "delete_pending": result["pending"],
    }


def _case_entry(case: dict, set_name: str, legacy: dict) -> dict:
    case_id = str(case.get("case_id") or "")
    curated = CURATED.get(case_id)
    previous = str(case.get("previous_status") or case.get("execution_status") or case.get("status") or "")
    return {
        "set": set_name,
        "case_id": case_id,
        "scenario": case.get("scenario") or "",
        "previous_status": previous,
        "mapping": "CODE_COVERED" if curated else "NOT_EQUATED",
        "tests": curated["tests"] if curated else [],
        "basis": curated["basis"] if curated else "",
        "legacy_eval": legacy,
        "note": "" if curated else "T19 未建立该旧案例的新可复现证据；保留旧状态，不当新版本 PASS",
    }


def build_mapping(reference: dict[str, dict], current_hashes: list[str],
                  current_receipts: list[str], carryover_counts: dict | None = None
                  ) -> tuple[dict, dict]:
    mapping = {"96": [], "59": [], "30": [], "carryover": []}
    counts = carryover_counts or {}
    summary_pass = int(counts.get("PASS") or 0)
    legacy_review = {"previous_pass_in_items": 0, "previous_pass_items_matched": 0,
                     "previous_pass_items_not_equated": 0,
                     "summary_previous_counts": counts, "summary_pass_records": summary_pass,
                     "summary_pass_equated": 0, "summary_pass_not_equated": summary_pass,
                     "items": []}
    for case in reference["96"]:
        mapping["96"].append(_case_entry(case, "96", evaluate_legacy_record(
            case, current_hashes=current_hashes, current_receipts=current_receipts)))
    for case in reference["59"]:
        mapping["59"].append(_case_entry(case, "59", evaluate_legacy_record(
            case, current_hashes=current_hashes, current_receipts=current_receipts)))
    for case in reference["30"]:
        mapping["30"].append(_case_entry(case, "30", evaluate_legacy_record(
            case, current_hashes=current_hashes, current_receipts=current_receipts)))
    for item in reference["carryover"]:
        evaluation = evaluate_legacy_record(item, current_hashes=current_hashes,
                                            current_receipts=current_receipts)
        entry = _case_entry(item, "carryover", evaluation)
        mapping["carryover"].append(entry)
        if evaluation["previous_status"] == "PASS":
            legacy_review["previous_pass_in_items"] += 1
            if evaluation["new_version_pass"]:
                legacy_review["previous_pass_items_matched"] += 1
            else:
                legacy_review["previous_pass_items_not_equated"] += 1
                legacy_review["items"].append({"case_id": item.get("case_id"),
                                               "reason": evaluation["reason"]})
    if summary_pass:
        legacy_review["items"].append({
            "case_id": "previous_counts.PASS",
            "reason": f"旧包汇总记录 {summary_pass} 项 PASS，但参考文件没有逐例章节哈希或收据；"
                      "未匹配原状态，不得当新版本效果 PASS",
        })
    return mapping, legacy_review


def run_tests() -> dict:
    os.makedirs(LOG_DIR, exist_ok=True)
    nodes = ["tests.test_v3_t19", "tests.test_v21_p2_delete_migration", "tests.test_v21_p2_recovery"]
    log_path = os.path.join(LOG_DIR, "v3-t19-regression.log")
    env = {**os.environ, "PYTHONPATH": PROJECT}
    proc = subprocess.run([sys.executable, "-m", "unittest", *nodes, "-v"], cwd=PROJECT, env=env,
                          capture_output=True, text=True, timeout=900)
    output = (proc.stdout or "") + (proc.stderr or "")
    with open(log_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(output)
    return {"nodes": nodes, "returncode": proc.returncode, "passed": proc.returncode == 0,
            "log": os.path.relpath(log_path, PROJECT).replace("\\", "/"),
            "log_sha256": _sha(log_path), "log_bytes": os.path.getsize(log_path),
            "tail": output.strip().splitlines()[-6:]}


def main() -> int:
    os.makedirs(os.path.join(PROJECT, "reports"), exist_ok=True)
    carryover_doc = _load(os.path.join(REFERENCE_DIR, "previous-carryover.json"))
    reference = {
        "96": _load(os.path.join(REFERENCE_DIR, "earlier-96-cases.json"))["cases"],
        "59": _load(os.path.join(REFERENCE_DIR, "v2-59-cases.json"))["cases"],
        "30": _load(os.path.join(REFERENCE_DIR, "v21-30-cases.json"))["cases"],
        "carryover": carryover_doc["items"],
    }
    reference_files = {name: os.path.join(REFERENCE_DIR, fname) for name, fname in (
        ("96", "earlier-96-cases.json"), ("59", "v2-59-cases.json"),
        ("30", "v21-30-cases.json"), ("carryover", "previous-carryover.json"))}

    shutil.rmtree(DEV_ROOT, ignore_errors=True)
    os.makedirs(DEV_ROOT, exist_ok=True)
    old_db = build_old_schema_db(os.path.join(DEV_ROOT, "old-schema-v1.db"))
    migration = migrate_and_verify({"db_path": old_db,
                                    "work_root": os.path.join(DEV_ROOT, "migration")}).to_dict()
    deletion = deletion_evidence(os.path.join(DEV_ROOT, "deletion"))
    tests = run_tests()

    current_hashes = [migration["source_sha256_before"]]
    mapping, legacy_review = build_mapping(reference, current_hashes, [],
                                           carryover_counts=carryover_doc.get("previous_counts"))
    mapping_stats = {set_name: {"total": len(items),
                                "code_covered": sum(1 for i in items if i["mapping"] == "CODE_COVERED"),
                                "not_equated": sum(1 for i in items if i["mapping"] == "NOT_EQUATED")}
                     for set_name, items in mapping.items()}
    checks = {
        "C1_old_chapter_hash_and_fact_isolation_unchanged": bool(
            migration["checks"]["chapters_unchanged"] and migration["checks"]["facts_unchanged"]
            and migration["checks"]["schema_upgraded"] and migration["checks"]["source_untouched"]),
        "C2_delete_import_copy_keeps_user_original_docx": bool(
            deletion["user_original_unchanged"] and deletion["user_original_exists"]
            and deletion["imported_raw_copy_removed"] and deletion["derived_copy_removed"]
            and deletion["chunks_after"] == 0),
        "C3_unmatched_old_success_not_new_version_pass": bool(
            legacy_review["previous_pass_items_matched"] == 0
            and legacy_review["summary_pass_equated"] == 0
            and legacy_review["summary_pass_records"] == legacy_review["summary_pass_not_equated"]),
    }
    report = {
        "task": "T19",
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "schema_version": SCHEMA_VERSION,
        "migration": migration,
        "deletion": deletion,
        "legacy_review": legacy_review,
        "history_mapping": {
            "reference_files": {name: {"path": path, "sha256": _sha(path),
                                       "case_count": len(reference[name])}
                                for name, path in reference_files.items()},
            "stats": mapping_stats,
            "cases": mapping,
            "note": "只有 CURATED 明示的测试节点算 CODE_COVERED；其余按 NOT_EQUATED 保留，"
                    "不把 96/59/30 的旧记录批量当新版本 PASS。",
        },
        "tests": tests,
        "checks": checks,
        "boundary": {
            "program_real": True,
            "uses_user_formal_files": False,
            "model_generation": False,
            "effect_level": "UNVERIFIED",
            "note": "迁移/删除/旧记录判定均为程序实际运行；未调用真实模型，不代表文风效果。"
                    "旧 96/59/30 案例仅按现有测试映射，不宣称全部重跑通过。",
        },
    }
    with open(OUT, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    print(json.dumps({"out": os.path.relpath(OUT, PROJECT), "sha256": _sha(OUT),
                      "checks": checks, "tests_passed": tests["passed"],
                      "mapping_stats": mapping_stats}, ensure_ascii=False, indent=2))
    return 0 if all(checks.values()) and tests["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
