"""T00 固定基线：源码/样文身份、SQLite 一致备份、数据根隔离与当前测试记录。

只读原项目与用户原件；不改动正式数据。接口：
    snapshot(project_root, data_root) -> BaselineManifest
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime

BASELINE_VERSION = "3.0"

# 来自 reference/corpus-manifest.json（v3 包）；用于核对原件未被改动。
EXPECTED_CORPUS = {
    "我(1).docx": "c509c3fbcede69a6c0cc44864aaf02c3e37a4f2fa868d624d86f01d0f6fae6ae",
    "文化自信.docx": "ee14ef9ebc89cbf558125335f3db04f67759a40c47bceaa21e4ac7f834a952ac",
    "香烟.docx": "497fd1a1865b9573fc42d602f37cc302fdd88b262a777000eeef4fc9c55a2a5b",
}
CORPUS_DIR = "我的文章"

SOURCE_DIRS = ("app", "tests", "tools")
SOURCE_FILES = ("run.py", "README.md", "decisions.md", "start-windows.bat")


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _iter_source_files(project_root: str) -> list[str]:
    files: list[str] = []
    for name in SOURCE_FILES:
        path = os.path.join(project_root, name)
        if os.path.isfile(path):
            files.append(path)
    for directory in SOURCE_DIRS:
        root = os.path.join(project_root, directory)
        if not os.path.isdir(root):
            continue
        for current, _dirs, names in os.walk(root):
            for name in sorted(names):
                path = os.path.join(current, name)
                if os.path.isfile(path):
                    files.append(path)
    return files


def _relative(project_root: str, path: str) -> str:
    return os.path.relpath(path, project_root).replace(os.sep, "/")


def _paths_overlap(first: str, second: str) -> bool:
    a = os.path.normcase(os.path.abspath(first)).rstrip("\\/")
    b = os.path.normcase(os.path.abspath(second)).rstrip("\\/")
    if a == b:
        return True
    return (a + os.sep).startswith(b + os.sep) or (b + os.sep).startswith(a + os.sep)


def _sqlite_backup(source_db: str, dest_dir: str, label: str) -> dict:
    """用 SQLite backup API 生成一致副本（含 WAL 中已提交数据），并做 quick_check。"""
    os.makedirs(dest_dir, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    target = os.path.join(dest_dir, f"{label}-{stamp}.db")
    source = sqlite3.connect(source_db)
    dest = sqlite3.connect(target)
    try:
        source.backup(dest)
    finally:
        dest.close()
        source.close()
    check = sqlite3.connect(target)
    try:
        rows = [row[0] for row in check.execute("PRAGMA quick_check").fetchall()]
    finally:
        check.close()
    return {
        "source_db": source_db.replace(os.sep, "/"),
        "backup_path": target.replace(os.sep, "/"),
        "sha256": sha256_file(target),
        "size": os.path.getsize(target),
        "quick_check": "ok" if rows == ["ok"] else "failed",
        "quick_check_rows": rows,
    }


def _code_backup(project_root: str, stamp: str) -> str:
    target = os.path.join(project_root, "_backup", f"v3-{stamp}")
    os.makedirs(target, exist_ok=True)
    for name in ("app", "tests", "tools"):
        source = os.path.join(project_root, name)
        if os.path.isdir(source):
            shutil.copytree(source, os.path.join(target, name), dirs_exist_ok=True)
    for name in ("run.py", "README.md", "decisions.md", "start-windows.bat"):
        source = os.path.join(project_root, name)
        if os.path.isfile(source):
            shutil.copy2(source, os.path.join(target, name))
    return target.replace(os.sep, "/")


def corpus_check(project_root: str) -> dict:
    docs = []
    for filename, expected in EXPECTED_CORPUS.items():
        path = os.path.join(project_root, CORPUS_DIR, filename)
        item = {"filename": filename, "expected_sha256": expected,
                "path": path.replace(os.sep, "/"), "exists": os.path.isfile(path)}
        if item["exists"]:
            actual = sha256_file(path)
            item["actual_sha256"] = actual
            item["sha256_match"] = actual == expected
            item["bytes"] = os.path.getsize(path)
        else:
            item["actual_sha256"] = None
            item["sha256_match"] = False
            item["bytes"] = 0
        docs.append(item)
    return {
        "documents": docs,
        "all_match": all(doc["sha256_match"] for doc in docs),
        "policy": "原件只读；哈希不符时记录新版本，不覆盖原件",
    }


def _run_command(command: list[str], cwd: str, log_path: str) -> dict:
    result = subprocess.run(command, cwd=cwd, capture_output=True, text=True,
                            encoding="utf-8", errors="replace")
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    with open(log_path, "w", encoding="utf-8") as handle:
        handle.write(result.stdout)
        handle.write("\n--- stderr ---\n")
        handle.write(result.stderr)
    tail = (result.stderr or result.stdout).strip().splitlines()[-8:]
    return {"command": " ".join(command), "cwd": cwd.replace(os.sep, "/"),
            "exit_code": result.returncode, "log": log_path.replace(os.sep, "/"),
            "tail": tail}


def run_current_tests(project_root: str) -> dict:
    log_dir = os.path.join(project_root, "reports", "logs")
    return _run_command([sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"],
                        project_root, os.path.join(log_dir, "v3-baseline-tests.log"))


def snapshot(project_root: str, data_root: str, *, dev_root: str | None = None,
             run_tests: bool = False, create_dev_root: bool = True) -> dict:
    project_root = os.path.abspath(project_root)
    data_root = os.path.abspath(data_root)
    dev_root = os.path.abspath(dev_root or os.path.join(project_root, "_devtest", "v3_data"))
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")

    files = _iter_source_files(project_root)
    identities = {}
    for path in files:
        rel = _relative(project_root, path)
        identities[rel] = {"sha256": sha256_file(path), "size": os.path.getsize(path),
                           "mtime_ns": os.stat(path).st_mtime_ns}
    source_digest = hashlib.sha256(json.dumps(identities, sort_keys=True,
                                              ensure_ascii=False).encode("utf-8")).hexdigest()

    corpus = corpus_check(project_root)

    if create_dev_root:
        os.makedirs(dev_root, exist_ok=True)
    overlap = _paths_overlap(data_root, dev_root)

    backups = []
    backup_dir = os.path.join(project_root, "_backup", f"v3-data-{stamp}")
    production_db = os.path.join(data_root, "novel-agent.db")
    if os.path.isfile(production_db):
        backups.append(_sqlite_backup(production_db, backup_dir, "production"))
    dev_db = os.path.join(project_root, "_devtest", "data", "novel-agent.db")
    if os.path.isfile(dev_db) and not _paths_overlap(dev_db, production_db):
        backups.append(_sqlite_backup(dev_db, backup_dir, "development-v21"))
    backups_ok = all(item["quick_check"] == "ok" for item in backups) if backups else True

    code_backup = _code_backup(project_root, stamp)
    commands = []
    if run_tests:
        commands.append({"name": "current_tests", **run_current_tests(project_root)})

    tests_ok = all(cmd["exit_code"] == 0 for cmd in commands) if commands else None
    manifest = {
        "version": BASELINE_VERSION,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "project_root": project_root.replace(os.sep, "/"),
        "source_identity": {
            "files": identities,
            "count": len(identities),
            "aggregate_sha256": source_digest,
            "roots": list(SOURCE_DIRS),
        },
        "corpus": corpus,
        "data_roots": {
            "production": {"path": data_root.replace(os.sep, "/"),
                           "exists": os.path.isdir(data_root),
                           "db_exists": os.path.isfile(production_db),
                           "touched": False},
            "development_test": {"path": dev_root.replace(os.sep, "/"),
                                 "exists": os.path.isdir(dev_root),
                                 "created": bool(create_dev_root)},
            "overlap": overlap,
        },
        "backups": {
            "data": backups,
            "all_quick_check_ok": backups_ok,
            "code_backup": code_backup,
        },
        "commands": commands,
        "status": {
            "code": "pass" if tests_ok else ("not_run" if tests_ok is None else "fail"),
            "real_data": "pass" if corpus["all_match"] and backups_ok and not overlap else "fail",
            "real_effect": "not_run",
        },
        "notes": [
            "正式数据根不存在时只记录路径，不创建、不清理",
            "开发实验使用独立 development_test 根",
            "real_effect 指真实样文学习与真实章节生成，本卡不涉及",
        ],
    }
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="v3 T00 基线快照")
    parser.add_argument("--project-root", default=os.getcwd())
    parser.add_argument("--data-root", default=None)
    parser.add_argument("--dev-root", default=None)
    parser.add_argument("--output", default="reports/v3-baseline.json")
    parser.add_argument("--run-tests", action="store_true")
    args = parser.parse_args(argv)

    project_root = os.path.abspath(args.project_root)
    data_root = args.data_root
    if data_root is None:
        sys.path.insert(0, project_root)
        from app.config import default_data_root
        data_root = default_data_root()

    manifest = snapshot(project_root, data_root, dev_root=args.dev_root,
                        run_tests=args.run_tests)
    output = os.path.join(project_root, args.output)
    os.makedirs(os.path.dirname(output), exist_ok=True)
    with open(output, "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, ensure_ascii=False, indent=2)
    print(json.dumps({"output": output.replace(os.sep, "/"),
                      "status": manifest["status"],
                      "corpus_all_match": manifest["corpus"]["all_match"],
                      "backups": len(manifest["backups"]["data"]),
                      "overlap": manifest["data_roots"]["overlap"]}, ensure_ascii=False))
    return 0 if manifest["status"]["real_data"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
