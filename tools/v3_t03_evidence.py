"""T03 运行时证据：真实 receipt 落库/消费 + 故障注入（不 mock gate）。

运行：python tools/v3_t03_evidence.py
输出：reports/runtime-evidence.json
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.config import AppContext  # noqa: E402
from app.story.memory import StoryMemory  # noqa: E402
from app.story.verification import consume_receipts, record_receipts, verify_claims  # noqa: E402
from app.util import sha256_text  # noqa: E402

BODY = "陈默把信交给老周，老周把信收进衣袋。"
PROMPT = "prompt.memory_verify.v1"
DEPS = {"model_digest": "m1", "style_snapshot_id": "s1", "rules_hash": "r1", "revision": 0}


class _Provider:
    def __init__(self, status: str, *, probe=None) -> None:
        self.status = status
        self.probe = probe

    def __call__(self, stage: str, payload: dict) -> dict:
        if self.probe is not None:
            self.probe()
        return {"claims": [{"claim_id": c.get("claim_id"), "status": self.status,
                            "reason": "controlled-test", "evidence": [{"text": "老周把信收进衣袋"}]}
                           for c in payload.get("claims") or []]}


def _delta(book_id: str, label: str) -> dict:
    return {"book_id": book_id, "chapter_no": 1, "scene_id": "scene1", "critical_unknowns": [],
            "operations": [{"op": "add", "entity_type": "story_event", "target_id": "",
                            "subject_name": "陈默",
                            "after": {"description": "陈默把信交给老周。", "actors": ["陈默", "老周"]},
                            "epistemic": "objective",
                            "effective_at": {"chapter_no": 1, "scene_order": 1, "sequence": 1,
                                             "story_time_label": label},
                            "evidence": [{"text": BODY, "start": 0, "end": len(BODY)}],
                            "validation": "proposed"}]}


def main() -> int:
    root = tempfile.mkdtemp(prefix="novel-agent-t03-evidence-")
    ctx = AppContext(root)
    db = ctx.db
    memory = StoryMemory(ctx)
    probe = {"in_transaction": []}
    cases = []
    try:
        book = memory.create_book("现代悬疑长篇，主角陈默。", "T03 证据")["book"]["book_id"]
        other = memory.create_book("第二本。", "T03 隔离")["book"]["book_id"]
        for bid in (book, other):
            for cid, name in (("chen", "陈默"), ("zhou", "老周")):
                db.execute(
                    "INSERT INTO character_states(character_id,book_id,name,aliases_json,"
                    "state_json,version,status,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                    (cid, bid, name, "[]", "{}", 1, "active", "2026-01-01T12:00:00+08:00"))
        conn = db.connect()

        def watch() -> None:
            probe["in_transaction"].append(conn.in_transaction)

        captured = {}

        def run(status: str, label: str = "章中", *, deps=DEPS) -> tuple[dict, dict, list[str]]:
            call = _Provider(status, probe=watch)

            def verifier(requests: list[dict]) -> dict:
                out = verify_claims(call, BODY, requests, context={"dependencies": deps})
                captured["verification"] = out
                return out

            validated = memory.validate_delta(BODY, _delta(book, label), verifier=verifier)
            verification = captured["verification"]
            receipts = record_receipts(db, verification, job_id="job-a",
                                       request_id="req-a", book_id=book)
            return validated, verification, receipts

        def hashes(verification: dict) -> dict:
            return {cid: item.get("claim_hash") for cid, item in verification["claims"].items()}

        def gate(verification: dict, receipts: list[str], **over):
            return consume_receipts(db, receipts, context={
                "body_hash": verification["body_hash"], "job_id": "job-a", "request_id": "req-a",
                "book_id": book, "claim_hashes": over.get("claim_hashes", hashes(verification)),
                "prompt_version": over.get("prompt", PROMPT),
                "dependencies": over.get("deps", verification["dependencies"])})

        base_ok, base, base_receipts = run("supported")
        _, base_time, _ = run("supported", "章末")
        bad_ok, bad, bad_receipts = run("contradicted")

        def record(name: str, expected: str, decision: dict) -> None:
            cases.append({"fault": name, "expected": expected,
                          "actual": {"valid": decision["valid"],
                                     "missing": decision["missing"],
                                     "invalid": decision["invalid"]}})

        record("baseline_supported", "valid", gate(base, base_receipts))
        record("provider_flipped_to_contradicted", "invalid",
               gate(bad, bad_receipts))
        record("missing_receipt_id", "invalid", gate(base, ["vr-0000000000000000"]))
        record("duplicate_receipt_id", "invalid", gate(base, base_receipts * 2))
        record("wrong_book_same_body", "invalid", consume_receipts(
            db, base_receipts, context={
                "body_hash": base["body_hash"], "job_id": "job-a", "request_id": "req-a",
                "book_id": other, "claim_hashes": hashes(base),
                "prompt_version": PROMPT, "dependencies": base["dependencies"]}))
        record("wrong_body_hash", "invalid", consume_receipts(db, base_receipts, context={
            "body_hash": sha256_text("另一段正文。"), "job_id": "job-a", "request_id": "req-a",
            "book_id": book, "claim_hashes": hashes(base),
            "prompt_version": PROMPT, "dependencies": base["dependencies"]}))
        record("effective_time_changed", "invalid", gate(base, base_receipts,
                                                         claim_hashes=hashes(base_time)))
        record("model_digest_changed", "invalid", gate(base, base_receipts,
                                                       deps={**base["dependencies"],
                                                             "model_digest": "m2"}))
        record("prompt_version_changed", "invalid", gate(base, base_receipts,
                                                         prompt="prompt.memory_verify.v2"))
        record("no_model_call", "invalid", gate(
            {"body_hash": sha256_text(BODY), "claims": {}, "dependencies": {}}, []))

        results = {
            "task": "T03", "run_kind": "controlled_test", "provider": "stub",
            "command": "python tools/v3_t03_evidence.py",
            "unit_tests": "python -m unittest tests.test_v3_t03 -v (11 tests)",
            "body_hash": sha256_text(BODY),
            "supported_operations": len(base_ok["operations"]),
            "contradicted_operations": len(bad_ok["operations"]),
            "receipts": len(base_receipts),
            "cases": cases,
            "all_faults_rejected": all(not c["actual"]["valid"] for c in cases
                                       if c["fault"] != "baseline_supported"),
            "model_wait_in_transaction": probe["in_transaction"],
            "chapters_written": db.q1("SELECT COUNT(*) AS n FROM chapters")["n"],
        }
        out = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "reports", "runtime-evidence.json")
        with open(out, "w", encoding="utf-8") as fh:
            json.dump(results, fh, ensure_ascii=False, indent=2)
        print(json.dumps({"artifact": out, "cases": len(cases),
                          "all_faults_rejected": results["all_faults_rejected"],
                          "model_wait_in_transaction": results["model_wait_in_transaction"]},
                         ensure_ascii=False))
        return 0 if (results["all_faults_rejected"]
                     and probe["in_transaction"] and not any(probe["in_transaction"])
                     and results["chapters_written"] == 0) else 1
    finally:
        db.close()
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
