"""P0 独立语义核查回归：候选预检不得签发，Provider 结果必须决定 gate。"""
from __future__ import annotations

import shutil
import tempfile
import unittest

from app.config import AppContext
from app.providers.request_resolver import BudgetExceeded, resolve_stage_request
from app.story.memory import StoryMemory
from app.story.semantics import claim_verdict
from app.story.verification import consume_receipts, verify_claims, verify_impact, verify_plot
from app.util import sha256_text

NAMES = ["陈默", "老周", "林舟"]


class SemanticCandidateTest(unittest.TestCase):
    """词表/正则只做候选：不得把施害者判成死者，也不得把别人的年龄算到主体。"""

    def test_killer_is_not_victim(self) -> None:
        body = "陈默杀死了老周。"
        killer = claim_verdict(body, {"subject": "陈默", "predicate": "condition", "value": "死亡"},
                               NAMES + ["陈默"])
        victim = claim_verdict(body, {"subject": "老周", "predicate": "condition", "value": "死亡"},
                               NAMES)
        self.assertEqual(killer["status"], "unknown")
        self.assertFalse(killer["evidence"])
        self.assertEqual(victim["status"], "supported")
        self.assertEqual(victim["evidence"][0]["text"], "陈默杀死了老周")

    def test_age_binds_to_named_subject(self) -> None:
        body = "老周四十岁，陈默十八岁。"
        wrong = claim_verdict(body, {"subject": "陈默", "predicate": "age", "value": 40},
                              NAMES)
        right = claim_verdict(body, {"subject": "陈默", "predicate": "age", "value": 18},
                              NAMES)
        self.assertEqual(wrong["status"], "unknown")
        self.assertEqual(right["status"], "supported")
        self.assertEqual(right["evidence"][0]["text"], "陈默十八岁")

    def test_pronoun_without_disambiguation_is_unknown(self) -> None:
        verdict = claim_verdict("他杀死了老周。",
                                {"subject": "陈默", "predicate": "condition", "value": "死亡"}, NAMES)
        self.assertEqual(verdict["status"], "unknown")


class SemanticProviderTest(unittest.TestCase):
    BODY = "陈默把信递给老周，老周把信收进衣袋。"

    def test_missing_evidence_or_result_becomes_unknown(self) -> None:
        claims = [{"claim_id": "c1", "subject_name": "老周", "predicate": "possession",
                   "value": "信", "candidate_status": "unknown"}]

        def fabricate(stage: str, payload: dict) -> dict:
            return {"claims": [{"claim_id": "c1", "status": "supported",
                                "evidence": [{"text": "老周把信烧了"}]}]}

        def fail(stage: str, payload: dict) -> dict:
            raise RuntimeError("provider down")

        fabricated = verify_claims(fabricate, self.BODY, claims)
        failed = verify_claims(fail, self.BODY, claims)
        self.assertEqual(fabricated["claims"]["c1"]["status"], "unknown")
        self.assertEqual(failed["claims"]["c1"]["status"], "unknown")
        self.assertIn("未返回", failed["claims"]["c1"]["reason"])

    def test_provider_result_flips(self) -> None:
        claims = [{"claim_id": "c1", "subject_name": "老周", "predicate": "possession",
                   "value": "信", "candidate_status": "unknown"}]

        def supported(stage: str, payload: dict) -> dict:
            return {"claims": [{"claim_id": "c1", "status": "supported",
                                "evidence": [{"text": "老周把信收进衣袋"}]}]}

        def contradicted(stage: str, payload: dict) -> dict:
            return {"claims": [{"claim_id": "c1", "status": "contradicted",
                                "evidence": [{"text": "老周把信收进衣袋"}]}]}

        up = verify_claims(supported, self.BODY, claims)["claims"]["c1"]
        down = verify_claims(contradicted, self.BODY, claims)["claims"]["c1"]
        self.assertEqual(up["status"], "supported")
        self.assertEqual(down["status"], "contradicted")
        self.assertEqual(up["receipt_id"] != down["receipt_id"], True)

    def test_plot_requires_locatable_evidence(self) -> None:
        body = "陈默走进码头，向值夜人打听老周。"
        constraints = [{"constraint_id": "k1", "kind": "must_happen",
                        "description": "陈默抵达码头并打听老周"}]

        def met_without_evidence(stage: str, payload: dict) -> dict:
            return {"constraints": [{"constraint_id": "k1", "status": "met"}]}

        def invalid_status(stage: str, payload: dict) -> dict:
            return {"constraints": [{"constraint_id": "k1", "status": "yes"}]}

        def missing(stage: str, payload: dict) -> dict:
            return {"constraints": []}

        for call in (met_without_evidence, invalid_status, missing):
            out = verify_plot(call, body, constraints, {}, [])
            self.assertEqual(out["constraints"]["k1"]["status"], "unknown")
        ok = verify_plot(lambda stage, payload: {"constraints": [
            {"constraint_id": "k1", "status": "met", "evidence": [{"text": "陈默走进码头"}]}]},
            body, constraints, {}, [])
        self.assertEqual(ok["constraints"]["k1"]["status"], "met")

    def test_impact_denied_outside_candidates_blocks(self) -> None:
        body = "陈默把老周推下楼梯，老周不再动弹。"
        candidates = [{"event_id": "e1", "description": "陈默推老周下楼"}]

        def deny_extra(stage: str, payload: dict) -> dict:
            return {"events": [{"event_id": "e2", "status": "denied",
                                "evidence": [{"text": "老周不再动弹"}]}]}

        def authorized_without_evidence(stage: str, payload: dict) -> dict:
            return {"events": [{"event_id": "e1", "status": "authorized"}]}

        extra = verify_impact(deny_extra, body, [], {}, candidates)
        bare = verify_impact(authorized_without_evidence, body, [], {}, candidates)
        self.assertEqual(extra["dimensions"]["authorization"], "fail")
        self.assertEqual(bare["dimensions"]["authorization"], "unknown")


class SemanticGateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="novel-agent-semantic-")
        self.ctx = AppContext(self.root)
        self.db = self.ctx.db
        self.memory = StoryMemory(self.ctx)
        book = self.memory.create_book("现代悬疑长篇，主角陈默。", "语义核查")
        self.book_id = book["book"]["book_id"]
        self.db.execute(
            "INSERT INTO character_states(character_id,book_id,name,aliases_json,state_json,"
            "version,status,updated_at) VALUES(?,?,?,?,?,?,?,?)",
            ("ch-1", self.book_id, "陈默", "[]", "{}", 1, "active", "2026-01-01T12:00:00+08:00"))

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def _delta(self, body: str) -> dict:
        return {
            "book_id": self.book_id, "critical_unknowns": [],
            "operations": [{
                "op": "update", "entity_type": "character_state", "target_id": "ch-1",
                "before_version": 1, "after": {"state": {"condition": "死亡"}},
                "epistemic": "objective",
                "effective_at": {"chapter_no": 1, "scene_order": 1, "sequence": 1},
                "evidence": [{"text": body, "start": 0, "end": len(body)}],
                "validation": "proposed",
            }],
        }

    @staticmethod
    def _verifier(status: str, quote: str):
        def verify(requests: list[dict]) -> dict:
            return {"claims": {r["claim_id"]: {
                "claim_id": r["claim_id"], "status": status,
                "evidence": [{"text": quote, "start": 0, "end": len(quote)}],
                "receipt_id": f"vr-{status}-{r['claim_id']}",
            } for r in requests}}
        return verify

    def test_program_candidate_does_not_sign_verified(self) -> None:
        body = "陈默已经死亡。"
        out = self.memory.validate_delta(body, self._delta(body))
        self.assertEqual(out["operations"], [])
        self.assertTrue(out["rejected"])
        self.assertIn("fail closed", out["rejected"][0]["reason"])

    def test_verifier_result_drives_gate(self) -> None:
        body = "陈默已经死亡。"
        ok = self.memory.validate_delta(body, self._delta(body),
                                        verifier=self._verifier("supported", "陈默已经死亡"))
        self.assertEqual(ok["operations"][0]["validation"], "verified")
        self.assertEqual(ok["operations"][0]["claims"][0]["status"], "supported")
        down = self.memory.validate_delta(body, self._delta(body),
                                          verifier=self._verifier("contradicted", "陈默已经死亡"))
        self.assertEqual(down["operations"], [])
        self.assertTrue(down["rejected"])

    def test_verifier_failure_is_critical_unknown(self) -> None:
        body = "陈默已经死亡。"

        def broken(requests: list[dict]) -> dict:
            raise RuntimeError("provider down")

        out = self.memory.validate_delta(body, self._delta(body), verifier=broken)
        self.assertEqual(out["operations"], [])
        self.assertTrue(out["critical_unknowns"])

    def test_receipt_not_reusable_across_job(self) -> None:
        body = "陈默已经死亡。"
        body_hash = sha256_text(body)
        self.db.audit("verification_receipt", {
            "receipt_id": "vr-claim", "body_hash": body_hash, "claim_id": "cl-1-1",
            "status": "supported", "evidence": [body], "job_id": "job-a",
            "request_id": "req-a", "stage": "memory_verify",
        }, self.book_id)
        same = consume_receipts(self.db, ["vr-claim"], body_hash, job_id="job-a",
                                request_id="req-a", book_id=self.book_id)
        other_job = consume_receipts(self.db, ["vr-claim"], body_hash, job_id="job-b",
                                     request_id="req-a", book_id=self.book_id)
        other_body = consume_receipts(self.db, ["vr-claim"], sha256_text(body + "另一句"),
                                      job_id="job-a", request_id="req-a", book_id=self.book_id)
        self.assertTrue(same["valid"])
        self.assertFalse(other_job["valid"])
        self.assertFalse(other_body["valid"])


class BudgetConsistencyTest(unittest.TestCase):
    def test_output_reserve_equals_actual_request(self) -> None:
        cfg = {"tested_context_tokens": 8192, "max_output_tokens": 2048}
        resolved = resolve_stage_request("memory_verify", {"body": "陈默", "claims": []}, cfg,
                                         max_output_tokens=2048)
        record = resolved.budget_record()
        self.assertEqual(record["output_reserve"], resolved.max_output_tokens)
        self.assertEqual(record["max_output_tokens"], 2048)
        self.assertEqual(record["total_upper_bound"],
                         resolved.input_tokens + resolved.max_output_tokens + resolved.safety_margin)

    def test_overflow_raises_with_same_budget_record(self) -> None:
        cfg = {"tested_context_tokens": 1024, "max_output_tokens": 2048}
        with self.assertRaises(BudgetExceeded) as ctx:
            resolve_stage_request("draft", {"body": "雨" * 500}, cfg, max_output_tokens=2048)
        self.assertEqual(ctx.exception.detail["resolved"]["output_reserve"], 2048)
        self.assertGreater(ctx.exception.detail["overflow_tokens"], 0)


if __name__ == "__main__":
    unittest.main()
