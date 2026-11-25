"""T07 证据：学习状态迁移、候选门正负例、候选失败保护、界面状态截图。

只读/只写开发数据根；正式数据根不创建、不修改。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from urllib.error import URLError

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT)

from app.config import AppContext  # noqa: E402
from app.errors import AppError  # noqa: E402
from app.story.memory import StoryMemory  # noqa: E402
from app.style.service import StyleService, evaluate_learning_run  # noqa: E402
from app.style.style_evidence import ground_rule  # noqa: E402
from app.util import json_dumps, json_loads, now_iso, sha256_bytes, sha256_text  # noqa: E402

REPORTS = os.path.join(PROJECT, "reports")
SHOT = os.path.join(REPORTS, "v3-t07-style-ui.png")
DEV_ROOT = os.path.join(PROJECT, "_devtest", "v3_t07_ui")
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"

TEXT_A = ("她把钥匙放回口袋，先看了一眼门缝。走廊没人，灯还亮着。她敲门，里面没有回应。"
          "她退开半步，数着楼梯间的脚步声。雨声从铁皮檐上落下来，一声接一声。")
TEXT_B = "老板在账本上划了两道线，没有抬头。他说，先别急着送货。窗外有人在等。"
TEXT_C = "电话响了三声就断。母亲把粥端过来，说趁热吃。她低头，没有动筷子。"
FALLBACK_DIMS = ("pov", "rhythm", "dialogue", "inner", "rhetoric", "avoid")


def _fallback_profile(status: str = "confirmed") -> dict:
    rules = [{"rule_id": f"r{i}", "dimension": dim, "instruction": "通用底色兜底",
              "applies_when": "全章", "allowed_variation": "情绪高点可放宽", "confidence": 0.6,
              "evidence": [], "counterevidence": [], "evidence_status": "unlearned",
              "origin": "generic_fallback"} for i, dim in enumerate(FALLBACK_DIMS)]
    return {"profile_id": "profile-b1", "status": status, "core_rules": rules}


def _ctx(root: str) -> AppContext:
    ctx = AppContext(root)
    ctx.db.set_config("generation", {**ctx.config_generation, "adapter": "mock", "mock_mode": "normal"})
    return ctx


def _rule(style: StyleService, book_id: str, rule_id: str, dimension: str, quote: str) -> dict:
    source_map = style._source_map(book_id)
    for chunk_id, item in source_map.items():
        if quote in item["text"]:
            break
    else:
        raise RuntimeError(f"找不到包含引文的片段：{quote}")
    return ground_rule({
        "rule_id": rule_id, "dimension": dimension, "instruction": f"规则 {rule_id}",
        "applies_when": "全章", "allowed_variation": "情绪高点可放宽", "confidence": 0.6,
        "supports": [{"source_revision_id": item["source_revision_id"],
                      "chunk_id": chunk_id, "quote": quote}],
    }, source_map).to_dict()


def _insert_profile(style: StyleService, book_id: str, rules: list[dict]) -> dict:
    base = style.db.q1("SELECT * FROM profile_revisions WHERE book_id=? ORDER BY version DESC", (book_id,))
    profile = json_loads(base["payload_json"], {})
    profile["version"] = int(base["version"]) + 1
    profile["parent_version"] = int(base["version"])
    profile["core_rules"] = rules
    profile["content_hash"] = sha256_text(
        json_dumps({k: v for k, v in profile.items() if k != "content_hash"}))
    style.db.execute(
        "INSERT INTO profile_revisions(profile_id,version,book_id,status,payload_json,content_hash,"
        "created_at,confirmed_at,confirmation_event_id) VALUES(?,?,?,?,?,?,?,?,?)",
        (profile["profile_id"], profile["version"], book_id, "candidate", json_dumps(profile),
         profile["content_hash"], profile["created_at"], None, None))
    return profile


def _seed_three_sources(style: StyleService, book_id: str) -> None:
    for name, text in (("a.txt", TEXT_A), ("b.txt", TEXT_B), ("c.txt", TEXT_C)):
        style.import_source(book_id, name, text.encode("utf-8"))


def migration_evidence() -> dict:
    formal = evaluate_learning_run(_fallback_profile(), data_root="C:/NovelAgent/data")
    dev = evaluate_learning_run(_fallback_profile(), data_root="D:/novel-agent/_devtest/v3_data")
    return {
        "input": {"legacy_status": "confirmed", "rule_count": 6, "origin": "generic_fallback"},
        "formal_root": formal.to_dict(),
        "dev_root": dev.to_dict(),
        "checks": {
            "fallback_only": formal.learning_state == "fallback_only" and dev.learning_state == "fallback_only",
            "evidenced_zero": formal.evidenced_rule_count == 0,
            "not_author_confirmed": formal.author_confirmed is False and dev.author_confirmed is False,
            "legacy_provenance": formal.confirmation_provenance == "legacy_unknown"
                                and dev.confirmation_provenance == "development_test",
        },
    }


def gate_evidence(root: str) -> dict:
    ctx = _ctx(root)
    memory = StoryMemory(ctx)
    style = StyleService(ctx)
    book_id = memory.create_book("现代悬疑，候选门证据。", "门缝")["book"]["book_id"]
    _seed_three_sources(style, book_id)
    candidate = style.rebuild_candidate(book_id)["profile"]

    fallback = style.evaluate_learning_run(candidate).to_dict()
    positive_rules = [_rule(style, book_id, "r-a", "rhythm", "她把钥匙放回口袋，先看了一眼门缝。"),
                      _rule(style, book_id, "r-b", "dialogue", "老板在账本上划了两道线，没有抬头。"),
                      _rule(style, book_id, "r-c", "inner", "电话响了三声就断。")]
    positive_profile = _insert_profile(style, book_id, positive_rules)
    positive = style.evaluate_learning_run(positive_profile).to_dict()
    two_rules = style.evaluate_learning_run(_insert_profile(
        style, book_id, positive_rules[:2])).to_dict()
    one_source = style.evaluate_learning_run(_insert_profile(style, book_id, [
        _rule(style, book_id, "r-a", "rhythm", "她把钥匙放回口袋，先看了一眼门缝。"),
        _rule(style, book_id, "r-b", "dialogue", "走廊没人，灯还亮着。"),
        _rule(style, book_id, "r-c", "inner", "雨声从铁皮檐上落下来，一声接一声。")])).to_dict()
    one_dim = style.evaluate_learning_run(_insert_profile(style, book_id, [
        _rule(style, book_id, "r-a", "rhythm", "她把钥匙放回口袋，先看了一眼门缝。"),
        _rule(style, book_id, "r-b", "rhythm", "老板在账本上划了两道线，没有抬头。"),
        _rule(style, book_id, "r-c", "rhythm", "电话响了三声就断。")])).to_dict()

    confirmed = style.confirm_candidate(positive_profile["content_hash"], "op-gate-author", "author",
                                        book_id=book_id)
    stored = style.db.q1("SELECT payload_json FROM profile_revisions WHERE profile_id=? AND version=?",
                         (positive_profile["profile_id"], positive_profile["version"]))
    after = style.evaluate_learning_run(json_loads(stored["payload_json"], {})).to_dict()
    try:
        style.confirm_candidate(candidate["content_hash"], "op-dev-rejected", "development_test",
                                book_id=book_id)
        dev_rejected = ""
    except AppError as exc:
        dev_rejected = exc.user_message
    dev_rule = {"rejected": bool(dev_rejected), "message": dev_rejected}
    return {
        "real_candidate": {"learning_state": fallback["learning_state"],
                           "evidenced_rule_count": fallback["evidenced_rule_count"],
                           "gate": fallback["gate"]},
        "positive": {"learning_state": positive["learning_state"],
                     "evidenced_rule_count": positive["evidenced_rule_count"],
                     "dimensions": positive["dimensions"],
                     "evidence_source_ids": positive["evidence_source_ids"],
                     "gate": positive["gate"],
                     "allowed_confirmation_kinds": positive["allowed_confirmation_kinds"]},
        "negatives": {
            "two_rules": {"learning_state": two_rules["learning_state"], "missing": two_rules["gate"]["missing"]},
            "one_source": {"learning_state": one_source["learning_state"],
                           "missing": one_source["gate"]["missing"]},
            "one_dimension": {"learning_state": one_dim["learning_state"],
                              "missing": one_dim["gate"]["missing"]},
        },
        "author_confirm": {"snapshot_status": confirmed["snapshot"]["status"],
                           "book_snapshot_id": style.db.q1(
                               "SELECT style_snapshot_id FROM books WHERE book_id=?", (book_id,))["style_snapshot_id"],
                           "after_state": after["learning_state"],
                           "author_confirmed": after["author_confirmed"]},
        "development_test_in_formal_root": dev_rule,
        "checks": {
            "positive_gate_passed": positive["gate"]["passed"] is True,
            "two_rules_partial": two_rules["learning_state"] == "partial",
            "one_source_partial": "证据来源 1/2" in "；".join(one_source["gate"]["missing"]),
            "one_dimension_partial": "有依据维度 1/2" in "；".join(one_dim["gate"]["missing"]),
            "author_confirmed": after["learning_state"] == "author_confirmed",
            "dev_rejected_in_formal": bool(dev_rejected),
        },
    }


def failure_protection(root: str) -> dict:
    ctx = _ctx(root)
    memory = StoryMemory(ctx)
    style = StyleService(ctx)
    book_id = memory.create_book("现代悬疑，失败保护。", "旧快照")["book"]["book_id"]
    style.import_source(book_id, "a.txt", TEXT_A.encode("utf-8"))
    candidate = style.rebuild_candidate(book_id)
    trial = style.trial_write(book_id)
    confirmed = style.confirm(book_id, trial["profile_version"], trial["trial_id"],
                              "op-legacy", candidate["profile"]["content_hash"])

    def snapshot() -> dict:
        book = style.db.q1("SELECT style_snapshot_id FROM books WHERE book_id=?", (book_id,))
        snap = style.db.q1("SELECT * FROM style_snapshots WHERE snapshot_id=?",
                           (confirmed["snapshot"]["snapshot_id"],))
        vectors = style.db.q("SELECT chunk_id,vector_json FROM chunk_vectors WHERE generation_id=?",
                             (snap["index_generation_id"],))
        chunks = style.db.q("SELECT chunk_id,text,pov FROM chunks WHERE book_id=? ORDER BY chunk_id",
                            (book_id,))
        revisions = style.db.q1("SELECT COUNT(*) AS n FROM profile_revisions WHERE book_id=?", (book_id,))
        return {"snapshot_id": book["style_snapshot_id"], "snapshot_status": snap["status"],
                "vectors_sha256": sha256_text(json_dumps([(r["chunk_id"], r["vector_json"]) for r in vectors])),
                "chunks_sha256": sha256_text(json_dumps([(r["chunk_id"], r["text"], r["pov"]) for r in chunks])),
                "profile_revisions": int(revisions["n"])}

    before = snapshot()
    original = StyleService._infer_profile

    def _boom(self, *args, **kwargs):
        raise RuntimeError("注入：候选构建失败")

    StyleService._infer_profile = _boom
    failure = ""
    try:
        style.rebuild_candidate(book_id)
    except RuntimeError as exc:
        failure = str(exc)
    finally:
        StyleService._infer_profile = original
    after = snapshot()
    return {"injected_error": failure, "before": before, "after": after,
            "checks": {"raised": bool(failure), "unchanged": before == after}}


def _wait_health(port: int, timeout: float = 25.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1) as resp:
                if resp.status == 200:
                    return True
        except (URLError, OSError):
            time.sleep(0.3)
    return False


def ui_screenshot() -> dict:
    if os.path.isdir(DEV_ROOT):
        shutil.rmtree(DEV_ROOT, ignore_errors=True)
    ctx = _ctx(DEV_ROOT)
    memory = StoryMemory(ctx)
    style = StyleService(ctx)
    book_id = memory.create_book("现代悬疑，界面状态证据。", "门缝")["book"]["book_id"]
    _seed_three_sources(style, book_id)
    candidate = style.rebuild_candidate(book_id)
    port = 8799
    stdout = open(os.path.join(REPORTS, "logs", "_t07_server.out"), "wb")
    stderr = open(os.path.join(REPORTS, "logs", "_t07_server.err"), "wb")
    proc = subprocess.Popen([sys.executable, "run.py", "--data", DEV_ROOT, "--port", str(port)],
                            cwd=PROJECT, stdout=stdout, stderr=stderr)
    shot = {"path": "", "sha256": "", "learning_state": "", "gate_passed": None, "note": ""}
    try:
        if not _wait_health(port):
            shot["note"] = "服务未在限定时间内就绪"
            return shot
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/books/{book_id}/style",
                                    timeout=3) as resp:
            status = json.loads(resp.read().decode("utf-8"))
        run = status.get("learning_run") or {}
        shot["learning_state"] = run.get("learning_state", "")
        shot["gate_passed"] = (run.get("gate") or {}).get("passed")
        if os.path.exists(SHOT):
            os.remove(SHOT)
        profile_dir = os.path.join(tempfile.mkdtemp(prefix="t07-chrome-"), "profile")
        args = [CHROME, "--headless=new", "--disable-gpu", "--hide-scrollbars",
                f"--user-data-dir={profile_dir}", "--window-size=1500,2400",
                "--virtual-time-budget=4000", f"--screenshot={SHOT}",
                f"http://127.0.0.1:{port}/#style"]
        result = subprocess.run(args, capture_output=True, timeout=90)
        if os.path.exists(SHOT):
            with open(SHOT, "rb") as fh:
                data = fh.read()
            shot["path"] = "v3-t07-style-ui.png"
            shot["sha256"] = sha256_bytes(data)
            shot["bytes"] = len(data)
            shot["note"] = "" if len(data) > 10000 else "截图过小，可能未渲染完成"
        else:
            shot["note"] = "Chrome 未生成截图：" + result.stderr.decode("utf-8", "replace")[-200:]
        shutil.rmtree(os.path.dirname(profile_dir), ignore_errors=True)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        stdout.close()
        stderr.close()
        shutil.rmtree(DEV_ROOT, ignore_errors=True)
    return shot


def main() -> int:
    os.makedirs(os.path.join(REPORTS, "logs"), exist_ok=True)
    roots = []
    result: dict = {"status": "", "generated_at": now_iso(), "run_kind": "local_real"}
    try:
        result["migration"] = migration_evidence()
        gate_root = tempfile.mkdtemp(prefix="novel-agent-t07-report-gate-")
        roots.append(gate_root)
        result["gate"] = gate_evidence(gate_root)
        fail_root = tempfile.mkdtemp(prefix="novel-agent-t07-report-fail-")
        roots.append(fail_root)
        result["failure_protection"] = failure_protection(fail_root)
        result["ui_screenshot"] = ui_screenshot()
        checks = {
            "T07.C1": all(result["migration"]["checks"].values()),
            "T07.C2": all(result["gate"]["checks"].values())
                      and result["ui_screenshot"].get("learning_state") == "fallback_only",
            "T07.C3": all(result["failure_protection"]["checks"].values()),
        }
        result["checks"] = checks
        result["status"] = "pass" if all(checks.values()) else "fail"
    finally:
        for root in roots:
            shutil.rmtree(root, ignore_errors=True)
    path = os.path.join(REPORTS, "v3-learning-migration.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2)
    print(json.dumps({"status": result["status"], "checks": result.get("checks"),
                      "screenshot": result.get("ui_screenshot")}, ensure_ascii=False))
    return 0 if result["status"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
