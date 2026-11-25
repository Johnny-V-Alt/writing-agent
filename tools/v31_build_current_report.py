"""Build a public-safe report from current local evidence, without model/Key access.

Private inputs remain local. Only allowlisted counts, hashes and verdicts enter
the summary. A missing proof stays unknown; file existence is never acceptance.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
from typing import Any

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
from tools.v31_delivery import assert_public_summary, build_delivery_report, derive_acceptance


def digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def object_hash(value: Any) -> str:
    return digest(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode())


def load_json(path: Path) -> dict:
    if not path.is_file():
        return {}
    if path.stat().st_size > 50_000_000:
        raise ValueError("Evidence exceeds the bounded local input size")
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError("Evidence must be a JSON object: " + path.name)
    return value


class ReadOnlyDB:
    """The production fingerprint helpers only need these three read methods."""
    def __init__(self, path: Path):
        self.path = str(path.resolve())
        self.conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA query_only=ON")

    def q(self, sql, params=()):
        return self.conn.execute(sql, params).fetchall()

    def q1(self, sql, params=()):
        return self.conn.execute(sql, params).fetchone()

    def get_config(self, name, default=None):
        row = self.q1("SELECT value FROM config WHERE key=?", (name,))
        return json.loads(row["value"]) if row else default

    def close(self):
        self.conn.close()


def _number(value):
    return isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value)


def _status(raw, success="passed"):
    if not raw:
        return "not_run"
    if raw.get(success) is True:
        return "pass"
    return "fail" if raw.get(success) is False or raw.get("status") in ("failed", "fail", "blocked") else "incomplete"


def ref(root, path, component, status, kind, actual):
    if path is None or not path.is_file():
        return []
    target = path.resolve()
    if not target.is_relative_to(root.resolve()):
        raise ValueError("Evidence references must stay in the report root")
    return [{"check_id": component + ".CURRENT", "artifact": target.relative_to(root.resolve()).as_posix(),
        "artifact_sha256": digest(target.read_bytes()), "status": status, "run_kind": kind,
        "command": "python -B tools/v31_build_current_report.py (read-only evidence normalization)",
        "expected": "Current complete evidence satisfies the documented component gates",
        "actual": actual}]


def _artifact_run_kind(raw, adapter, remote):
    calls = raw.get("calls") or []
    real = (adapter not in (None, "", "mock") and isinstance(calls, list) and calls and
            all(isinstance(c, dict) and c.get("model") and c.get("schema_valid") is True and
                c.get("finish_reason") == "stop" for c in calls))
    return ("cloud_real" if remote else "local_real") if real else "unknown"


def normalize_qualification(raw, current, path, root, adapter, remote):
    kind = _artifact_run_kind(raw, adapter, remote)
    status = "pass" if raw.get("status") == "qualified" else _status(raw)
    runs = []
    for run in raw.get("runs") or []:
        if not isinstance(run, dict):
            continue
        groups = {}
        for name in ("core44", "fields6", "transfer12"):
            source = (run.get("groups") or {}).get(name) or {}
            # metrics/gate contain no per-case body, claims or model reasoning.
            groups[name] = {"metrics": source.get("metrics") or {}, "gate": source.get("gate") or {}}
        runs.append({"run_id": run.get("run_id"), "passed": run.get("passed"), "groups": groups,
                     "identity_stable": run.get("identity_stable"), "actual_calls": run.get("actual_calls")})
    row = {"status": status, "run_kind": kind, "fingerprint": raw.get("fingerprint"),
           "expires_at": raw.get("expires_at"), "runs": runs}
    row["evidence"] = ref(root, path, "qualification", status, kind,
                           "status=" + str(raw.get("status", "not_run")) + "; real_calls=" + str(raw.get("api_live_calls", "unknown")))
    return row


def normalize_pairs(raw):
    pairs = []
    for source in raw.get("pairs") or []:
        if not isinstance(source, dict):
            continue
        reviews = source.get("review") or {}
        author, neutral = reviews.get("author") or {}, reviews.get("neutral") or {}
        dimensions = author.get("dimensions") or []
        applicable = [d for d in dimensions if isinstance(d, dict) and d.get("applicable") is True and _number(d.get("score"))]
        scores = [d["score"] for d in applicable]
        # Recompute aggregate from the saved real dimension rows; never use a
        # default number or assume that a missing/null score was a successful one.
        mean = sum(scores) / len(scores) if scores else None
        neutral_scores = [d["score"] for d in neutral.get("dimensions") or []
                          if isinstance(d, dict) and d.get("applicable") is True and _number(d.get("score"))]
        neutral_mean = sum(neutral_scores) / len(neutral_scores) if neutral_scores else None
        pairs.append({"task_id": source.get("task_id"), "conditions_matched": source.get("conditions_matched"),
            "evaluation_valid": author.get("evaluation_valid") is True and neutral.get("evaluation_valid") is True,
            "author_basic_pass": author.get("passed"), "author_mean": mean,
            "author_min": min(scores) if scores else None, "applicable_dimensions": len(scores),
            "mean_gain": mean - neutral_mean if mean is not None and neutral_mean is not None else None,
            "dimension_scores": [{"dimension": d.get("dimension"), "score": d.get("score")} for d in applicable]})
    return pairs


def normalize_style(raw, current, path, root, adapter, remote):
    kind = _artifact_run_kind(raw, adapter, remote)
    candidate = raw.get("candidate") or {}
    common = {"candidate_hash": raw.get("candidate_hash"), "index_generation_id": candidate.get("index_generation_id"),
              "trial_hash": None}
    pairs = raw.get("pairs") or []
    if pairs and isinstance(pairs[0], dict):
        common["trial_hash"] = (pairs[0].get("body_hashes") or {}).get("author")
    specificity = raw.get("specificity") or {}
    data_status = "pass" if specificity.get("passed") is True else "fail" if raw else "not_run"
    effect_status = _status(raw)
    if raw and raw.get("complete") is not True:
        effect_status = "incomplete" if raw.get("status") not in ("failed", "fail") else "fail"
    data = {**common, "status": data_status, "specificity": {k: specificity.get(k) for k in
        ("passed", "grounded_rules", "author_patterns", "source_count")},
        "dependency_fingerprint": raw.get("evaluation_fingerprint")}
    effect = {**common, "status": effect_status, "run_kind": kind, "pairs": normalize_pairs(raw),
              "dependency_fingerprint": raw.get("evaluation_fingerprint")}
    data["evidence"] = ref(root, path, "style_data", data_status, kind, "Actual specificity verdict and current candidate/index hashes")
    effect["evidence"] = ref(root, path, "style_effect", effect_status, kind, "Real saved paired dimension scores; pairs=" + str(len(effect["pairs"])))
    return data, effect


def normalize_replay(raw):
    child = raw.get("child") or {}
    before, after = raw.get("before") or {}, raw.get("after") or {}
    def same_table(name):
        left, right = (before.get("tables") or {}).get(name), (after.get("tables") or {}).get(name)
        return left == right if left and right else None
    rows = child.get("chapters") or []
    distinct = len(rows) == 2 and {r.get("chapter_no") for r in rows if isinstance(r, dict)} == {1, 2}
    memory_tables = ("canon_facts", "character_states", "story_events", "foreshadows", "recent_summaries", "memory_events", "corrections")
    memory_equal = [same_table(n) for n in memory_tables]
    return {"real_process_restart": bool(raw.get("process_restart") is True and raw.get("returncode") == 0 and
                child.get("process_pid") and child.get("process_pid") != raw.get("parent_pid")),
        "same_jobs": all(r.get("same_job") is True for r in rows) if distinct else None,
        "same_bodies": all(r.get("same_body") is True for r in rows) if distinct else None,
        "zero_added_calls": (child.get("model_call_attempts") == 0 and child.get("worker_start_attempts") == 0 and
            before["generation_calls"] == after["generation_calls"]) if "generation_calls" in before and "generation_calls" in after else None,
        "zero_added_chapters": same_table("chapters"),
        "zero_added_memory": (all(v is True for v in memory_equal) and before.get("memory_version") == after.get("memory_version"))
                             if all(v is not None for v in memory_equal) else None}


def normalize_chapters(raw, observations):
    chapters = []
    for item in raw.get("chapters") or []:
        if not isinstance(item, dict):
            continue
        review = item.get("independent_review") or {}
        seen = observations.get(str(item.get("chapter_no"))) or {}
        scores = [d["score"] for d in review.get("dimensions") or []
                  if isinstance(d, dict) and d.get("applicable") is True and _number(d.get("score"))]
        style = bool(review.get("evaluation_valid") is True and len(scores) >= 3 and
                     sum(scores)/len(scores) >= 3 and min(scores) >= 2) if scores else None
        chapters.append({"chapter_no": item.get("chapter_no"), "state": item.get("state"),
            "chars": item.get("chars"), "body_hash": item.get("body_hash"),
            "quality_pass": review.get("passed"), "style_pass": style,
            "continuity_checked": seen.get("continuity_checked"), "outbox_consistent": seen.get("outbox_consistent"),
            "memory_version_consistent": seen.get("memory_version_consistent"),
            "stopped": item.get("stopped_without_external_directive")})
    status = _status(raw)
    if status == "pass" and (len(chapters) != 2 or any(row["memory_version_consistent"] is not True for row in chapters)):
        status = "incomplete"
    return {"status": status, "run_kind": raw.get("run_kind", "unknown"), "real_effect": raw.get("real_effect"),
            "chapters": chapters, "replay": normalize_replay(raw.get("replay") or {})}


def chapter_observations(project, raw):
    """Read only the explicit isolated DB, emit only hashes/status/version checks."""
    observations = {}
    if not raw.get("development_root") or not raw.get("book_id"):
        return observations
    dev = Path(raw["development_root"]).resolve()
    allowed = (project / "_devtest").resolve()
    if not dev.is_relative_to(allowed) or dev == allowed or not (dev / "novel-agent.db").is_file():
        return observations
    db = ReadOnlyDB(dev / "novel-agent.db")
    try:
        book = db.q1("SELECT memory_version FROM books WHERE book_id=?", (raw["book_id"],))
        latest = db.q1("SELECT MAX(memory_version) AS v FROM chapters WHERE book_id=?", (raw["book_id"],))
        book_matches_last_commit = bool(book and latest and book["memory_version"] == latest["v"])
        for item in raw.get("chapters") or []:
            number = item.get("chapter_no")
            chapter = db.q1("SELECT chapter_id,body,body_hash,memory_version,check_report_id FROM chapters WHERE book_id=? AND chapter_no=?",
                             (raw["book_id"], number))
            job = db.q1("SELECT state,base_memory_version FROM jobs WHERE book_id=? AND job_id=?", (raw["book_id"], item.get("job_id")))
            if not chapter or not job:
                continue
            outbox = db.q("SELECT status,payload_json FROM delivery_outbox WHERE book_id=? AND chapter_id=? AND job_id=?",
                          (raw["book_id"], chapter["chapter_id"], item.get("job_id")))
            event_versions = db.q("SELECT DISTINCT memory_version FROM memory_events WHERE book_id=? AND chapter_id=?",
                                  (raw["book_id"], chapter["chapter_id"]))
            observed = {"memory_version": chapter["memory_version"], "body_hash": chapter["body_hash"],
                        "outbox_rows": len(outbox), "outbox_consistent": False, "continuity_checked": None,
                        "memory_version_consistent": bool(book_matches_last_commit and
                            chapter["memory_version"] == job["base_memory_version"] + 1 and
                            all(row["memory_version"] == chapter["memory_version"] for row in event_versions))}
            binding = db.q1("SELECT p.content_hash,s.index_generation_id FROM jobs j JOIN style_snapshots s"
                " ON s.snapshot_id=j.style_snapshot_id JOIN profile_revisions p ON p.profile_id=s.profile_id"
                " AND p.version=s.profile_version WHERE j.book_id=? AND j.job_id=?", (raw["book_id"], item.get("job_id")))
            if binding:
                observed.update(candidate_hash=binding["content_hash"], index_generation_id=binding["index_generation_id"])
            if len(outbox) == 1:
                payload = json.loads(outbox[0]["payload_json"])
                observed["outbox_consistent"] = bool(outbox[0]["status"] == "delivered" and job["state"] == "DELIVERED" and
                    chapter["body_hash"] == item.get("body_hash") == digest(chapter["body"].encode()) == payload.get("body_hash") and
                    payload.get("body") == chapter["body"] and payload.get("memory_version") == chapter["memory_version"] and
                    payload.get("chapter_id") == chapter["chapter_id"] and payload.get("book_id") == raw["book_id"])
            report = db.q1("SELECT body_hash,payload_json FROM check_reports WHERE report_id=?", (chapter["check_report_id"],))
            if report and report["body_hash"] == chapter["body_hash"]:
                dimensions = json.loads(report["payload_json"]).get("dimensions") or {}
                observed["continuity_checked"] = dimensions.get("continuity") == "pass" if "continuity" in dimensions else None
            observations[str(number)] = observed
    finally:
        db.close()
    return observations


def _live_scope(scope, row, now, book_id):
    try:
        expires = datetime.fromisoformat(str(row["expiry"]).replace("Z", "+00:00"))
        return (not row["revoked_at"] and expires.tzinfo is not None and expires > now and
                book_id in (scope.get("book_ids") or []))
    except (ValueError, TypeError):
        return False


def read_current(data_root, now):
    metadata = {"current": {}, "author_confirmation": {}, "consented_scopes": [], "adapter": None, "remote": None,
                "book_id": None, "model": None, "endpoint": None, "style_checkpoint_path": None}
    path = data_root / "novel-agent.db"
    if not path.is_file():
        return metadata
    db = ReadOnlyDB(path)
    try:
        # No SecretStore/resolve_secret/provider/acceptance service is instantiated.
        from app.providers.registry import dependency_fingerprint
        from app.providers.runtime import config_for_stage
        cfg = config_for_stage(db, "memory_verify")
        from app.providers.request_resolver import profile_fingerprint
        metadata.update(adapter=cfg.get("adapter"), remote=cfg.get("execution_location") == "remote",
                        model=cfg.get("model"), endpoint=cfg.get("endpoint"), verifier_profile_fingerprint=profile_fingerprint(cfg))
        current = metadata["current"]
        current["qualification_fingerprint"] = dependency_fingerprint(db)
        book_id = db.get_config("v31_calibration_book_id", "")
        metadata["book_id"] = book_id
        state = db.get_config("acceptance_v31_state", {}) or {}
        metadata["style_checkpoint_path"] = state.get("style_checkpoint_path")
        row = db.q1("SELECT version,status,content_hash,payload_json FROM profile_revisions WHERE book_id=? ORDER BY version DESC LIMIT 1", (book_id,))
        if row:
            profile = json.loads(row["payload_json"])
            current.update(candidate_hash=row["content_hash"], index_generation_id=profile.get("index_generation_id"),
                           profile_version=row["version"], profile_status=row["status"])
            from app.style.evaluation import evaluation_fingerprint
            style_binding = evaluation_fingerprint(SimpleNamespace(db=db), book_id)
            current["component_fingerprints"] = {"style_effect": style_binding, "style_data": style_binding}
            trial = db.q1("SELECT text,confirmed_at FROM trial_writes WHERE book_id=? AND profile_version=? ORDER BY created_at DESC LIMIT 1", (book_id, row["version"]))
            if trial:
                current["trial_hash"] = digest(trial["text"].encode())
            # An author label alone is not proof of the requested source/trial.
            kind = profile.get("confirmation_kind") or profile.get("confirmation_provenance")
            metadata["author_confirmation"] = {"kind": kind, "candidate_hash": row["content_hash"],
                "index_generation_id": profile.get("index_generation_id"), "trial_hash": profile.get("confirmed_trial_hash"),
                "source": profile.get("confirmation_source"), "confirmed_at": profile.get("confirmed_at")}
        for row in db.q("SELECT model_id,endpoint,scope,expiry,revoked_at FROM consents"):
            scope = json.loads(row["scope"])
            if (row["model_id"] == cfg.get("model") and str(row["endpoint"]).rstrip("/") == str(cfg.get("endpoint")).rstrip("/") and
                    isinstance(scope, dict) and _live_scope(scope, row, now, book_id)):
                metadata["consented_scopes"].append(scope.get("plan_id"))
    finally:
        db.close()
    return metadata


def select_style_evidence(root, data_root, metadata):
    canonical = root / "style-evaluation.json"
    chosen = canonical if canonical.is_file() else None
    raw_path = metadata.get("style_checkpoint_path")
    if raw_path:
        path = Path(raw_path).resolve()
        allowed = (data_root / "checkpoints").resolve()
        if path.is_relative_to(allowed) and path.is_file() and (chosen is None or path.stat().st_mtime_ns > chosen.stat().st_mtime_ns):
            # Private checkpoint copies stay local and are labelled private;
            # the public summary contains only a path/hash, never their content.
            content = path.read_bytes()
            target = root / "private" / ("style-checkpoint-" + digest(content) + ".json")
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                target.write_bytes(content)
            chosen = target
    return chosen


def normalize_engineering(raw, path, root, project):
    total = raw.get("tests_run", raw.get("testsRun"))
    good = (isinstance(total, int) and not isinstance(total, bool) and total > 0 and
            raw.get("exit_code") == 0 and raw.get("failures") == 0 and raw.get("errors") == 0)
    manifest = raw.get("code_manifest") or {}
    current = bool(manifest) and isinstance(manifest, dict)
    if current:
        for rel, expected in manifest.items():
            target = (project / rel).resolve()
            if not target.is_relative_to(project.resolve()) or not target.is_file() or digest(target.read_bytes()) != expected:
                current = False
                break
    status = "pass" if good and current else "stale" if good else "fail" if raw else "not_run"
    return {"status": status, "tests_run": total, "manifest_current": current,
        "evidence": ref(root, path, "engineering", status, "program", "tests=" + str(total) + "; current code manifest=" + str(current))}


def build_summary(project: Path, data_root: Path, report_root: Path, now=None):
    now = now or datetime.now(timezone.utc)
    report_root.mkdir(parents=True, exist_ok=True)
    metadata = read_current(data_root, now)
    current = metadata["current"]
    qpath = report_root / "model-qualification.json"
    spath = select_style_evidence(report_root, data_root, metadata)
    tpath, epath = report_root / "two-chapters.json", report_root / "regression-final.json"
    qual, style, chapters, engineering = load_json(qpath), load_json(spath) if spath else {}, load_json(tpath), load_json(epath)
    data, effect = normalize_style(style, current, spath, report_root, metadata["adapter"], metadata["remote"])
    observed = chapter_observations(project, chapters)
    two = normalize_chapters(chapters, observed)
    two_bindings = {"qualification_fingerprint": chapters.get("qualification_fingerprint"),
                    "styles": sorted({object_hash({k: row.get(k) for k in ("candidate_hash", "index_generation_id")})
                                      for row in observed.values()})}
    two["dependency_fingerprint"] = object_hash(two_bindings)
    expected_style = object_hash({k: current.get(k) for k in ("candidate_hash", "index_generation_id")})
    current.setdefault("component_fingerprints", {})["two_chapters"] = object_hash({
        "qualification_fingerprint": current.get("qualification_fingerprint"), "styles": [expected_style]})
    two["evidence"] = ref(report_root, tpath, "two_chapters", two["status"], two["run_kind"], "Actual chapters and process replay; missing proofs stay unknown")
    safe_metadata = {"captured_at": now.isoformat(), "current": current, "book_id": metadata["book_id"],
                     "chapter_state_observations": observed, "author_confirmation": metadata["author_confirmation"]}
    assert_public_summary(safe_metadata)
    metadata_artifact = report_root / ("current-state-metadata-" + object_hash(safe_metadata)[:20] + ".json")
    metadata_artifact.write_text(json.dumps(safe_metadata, ensure_ascii=False, indent=2), encoding="utf-8")
    if observed:
        two["evidence"] += ref(report_root, metadata_artifact, "two_chapters_state", two["status"], two["run_kind"], "Read-only dev DB: outbox/hash/version/continuity checks")
    same_api_profile = ((qual.get("binding") or {}).get("profiles") or {}).get("memory_verify") == metadata.get("verifier_profile_fingerprint")
    credential_proved = bool(same_api_profile and metadata.get("verifier_profile_fingerprint") and
        any(c.get("stage") == "memory_verify" and c.get("request_sent") is True and c.get("schema_valid") is True and c.get("model")
            for c in qual.get("calls") or []))
    external_categories = []
    if int(qual.get("api_live_calls") or 0) > 0: external_categories.append("synthetic_case")
    if style.get("calls"): external_categories.append("authorized_style_calibration_data")
    if any(isinstance(c.get("calls"), dict) and int(c["calls"].get("used") or 0) > 0 for c in chapters.get("chapters") or []):
        external_categories.append("authorized_development_story_data")
    summary = {"version": "3.1", "generated_at": now.isoformat(), "current": current,
        "api": {"required": metadata["remote"] is True, "secret_ready": True if credential_proved else None,
            "secret_readiness_basis": "Successful saved response under the same current API profile; credential was not read" if credential_proved else "unknown; no credential was read",
            "required_scopes": ["author_samples", "two_chapters"],
            "consented_scopes": sorted(set(s for s in metadata["consented_scopes"] if isinstance(s, str)))},
        "checks": {"engineering": normalize_engineering(engineering, epath, report_root, project),
            "qualification": normalize_qualification(qual, current, qpath, report_root, metadata["adapter"], metadata["remote"]),
            "style_data": data, "style_effect": effect, "two_chapters": two},
        "author_confirmation": metadata["author_confirmation"], "changed_files": engineering.get("changed_files") or [],
        "tests": {"command": "python -W ignore::ResourceWarning -X utf8 -B -m unittest discover -s tests -q",
            "result": "tests=" + str(engineering.get("tests_run", "not_run")) + "; failures=" + str(engineering.get("failures", "unknown")) + "; errors=" + str(engineering.get("errors", "unknown"))},
        "external_data": {"destination": metadata["endpoint"] or "unknown", "categories": external_categories,
            "call_summary": "Current attempt only: qualification actual network attempts=" + str(qual.get("api_live_calls", "unknown")) +
                "; style completed comparison responses=" + str(len(style.get("calls") or [])) +
                "; two chapter count=" + str(len(chapters.get("chapters") or [])) + "; no new calls made by report builder"},
        "user_entry": {"startup_command": "D:\\novel-agent\\start-novel-agent.bat (data: D:\\novel-agent\\data)", "url": "http://127.0.0.1:8899/"}}
    assert_public_summary(summary)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, default=PROJECT)
    parser.add_argument("--data-root", type=Path)
    parser.add_argument("--report-root", type=Path)
    args = parser.parse_args(argv)
    project = args.project.resolve()
    data_root = (args.data_root or project / "data").resolve()
    report_root = (args.report_root or project / "reports/v31").resolve()
    summary = build_summary(project, data_root, report_root)
    path = report_root / "current-evidence-summary.json"
    report = report_root / "delivery-report.md"
    for target in (path, report):
        if target.exists():
            history = report_root / "history"
            history.mkdir(exist_ok=True)
            prior = history / (target.stem + "-" + digest(target.read_bytes())[:16] + target.suffix)
            if not prior.exists():
                prior.write_bytes(target.read_bytes())
    path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    report.write_text(build_delivery_report(summary, report_root), encoding="utf-8")
    print(json.dumps({"summary": str(path), "report": str(report),
                      "acceptance": derive_acceptance(summary, report_root)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
