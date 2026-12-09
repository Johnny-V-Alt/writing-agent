"""T03：逐 ID 覆盖、精确证据、完整 claim_hash 与依赖的 receipt，提交 gate 真实消费。"""
from __future__ import annotations

import json
import shutil
import tempfile
import unittest

from app.config import AppContext
from app.providers.base import GenerateRequest, GenerateResult
from app.providers.request_resolver import resolve_stage_request
from app.story.memory import StoryMemory
from app.story.verification import consume_receipts, record_receipts, verify_claims
from app.util import sha256_text

BODY = "陈默把信交给老周，老周把信收进衣袋。"
CFG = {"tested_context_tokens": 8192, "max_output_tokens": 1024}
PROMPT = "prompt.memory_verify.v1"


class _StubProvider:
    """模型侧声明：按 claim_id 返回状态/原样引文；decide 返回 None 表示该 ID 未回。"""

    def __init__(self, *, status: str = "supported", quote: str = "老周把信收进衣袋",
                 decide=None, probe=None) -> None:
        self.status = status
        self.quote = quote
        self.decide = decide
        self.probe = probe

    def generate(self, req: GenerateRequest) -> GenerateResult:
        if self.probe is not None:
            self.probe()
        items = []
        for claim in req.payload.get("claims") or []:
            cid = str(claim.get("claim_id") or "")
            status = self.decide(cid) if self.decide else self.status
            if status is None:
                continue
            item = {"claim_id": cid, "status": status, "reason": "stub"}
            if self.quote:
                item["evidence"] = [{"text": self.quote}]
            items.append(item)
        parsed = {"claims": items}
        return GenerateResult(text=json.dumps(parsed, ensure_ascii=False), parsed=parsed,
                              provider_id="stub", model_id="stub")


def _provider_call(provider: _StubProvider):
    def call_json(stage: str, payload: dict) -> dict:
        resolved = resolve_stage_request(stage, payload, CFG, response_mode="json")
        req = GenerateRequest(stage=stage, messages=resolved.messages, payload=resolved.payload,
                              response_mode="json", temperature=resolved.temperature,
                              max_output_tokens=resolved.max_output_tokens,
                              data_categories=["novel_body", "novel_memory"])
        result = provider.generate(req)
        return result.parsed if isinstance(result.parsed, dict) else {}

    return call_json


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="novel-agent-t03-")
        self.ctx = AppContext(self.root)
        self.db = self.ctx.db
        self.memory = StoryMemory(self.ctx)
        book = self.memory.create_book("现代悬疑长篇，主角陈默。", "核查回执")
        self.book_id = book["book"]["book_id"]
        self._add_character(self.book_id, "chen", "陈默")
        self._add_character(self.book_id, "zhou", "老周")

    def tearDown(self) -> None:
        self.db.close()
        shutil.rmtree(self.root, ignore_errors=True)

    def _add_character(self, book_id: str, cid: str, name: str) -> None:
        self.db.execute(
            "INSERT INTO character_states(character_id,book_id,name,aliases_json,state_json,"
            "version,status,updated_at) VALUES(?,?,?,?,?,?,?,?)",
            (cid, book_id, name, "[]", "{}", 1, "active", "2026-01-01T12:00:00+08:00"))

    def _delta(self, *, book_id: str | None = None, label: str = "章中",
               entity: str = "story_event", after: dict | None = None) -> dict:
        return {
            "book_id": book_id or self.book_id, "chapter_no": 1, "scene_id": "scene1",
            "critical_unknowns": [],
            "operations": [{
                "op": "add", "entity_type": entity, "target_id": "",
                "subject_name": "陈默",
                "after": after or {"description": "陈默把信交给老周。", "actors": ["陈默", "老周"]},
                "epistemic": "objective",
                "effective_at": {"chapter_no": 1, "scene_order": 1, "sequence": 1,
                                 "story_time_label": label},
                "evidence": [{"text": BODY, "start": 0, "end": len(BODY)}],
                "validation": "proposed",
            }],
        }

    def _run(self, *, status: str = "supported", decide=None, delta: dict | None = None,
             label: str = "章中", deps: dict | None = None, book_id: str | None = None,
             job_id: str = "job-a", request_id: str = "req-a",
             probe=None) -> tuple[dict, dict, list[str]]:
        provider = _StubProvider(status=status, decide=decide, probe=probe)
        call = _provider_call(provider)
        captured: dict = {}

        def verifier(requests: list[dict]) -> dict:
            out = verify_claims(call, BODY, requests, context={"dependencies": deps or {}})
            captured["verification"] = out
            return out

        target_book = book_id or self.book_id
        validated = self.memory.validate_delta(
            BODY, delta or self._delta(book_id=target_book, label=label), verifier=verifier)
        verification = captured.get("verification") or {
            "claims": {}, "body_hash": sha256_text(BODY), "dependencies": deps or {}}
        receipts = record_receipts(self.db, verification, job_id=job_id,
                                   request_id=request_id, book_id=target_book)
        return validated, verification, receipts

    def _claim_hashes(self, verification: dict) -> dict[str, str]:
        return {str(cid): str(item.get("claim_hash") or "")
                for cid, item in (verification.get("claims") or {}).items()}

    def _gate(self, verification: dict, receipts: list[str], *, book_id: str | None = None,
              body_hash: str | None = None, deps: dict | None = None, prompt: str = PROMPT,
              job_id: str = "job-a", request_id: str = "req-a",
              claim_hashes: dict | None = None) -> dict:
        return consume_receipts(self.db, receipts, context={
            "body_hash": body_hash or verification.get("body_hash") or sha256_text(BODY),
            "job_id": job_id, "request_id": request_id,
            "book_id": book_id or self.book_id,
            "claim_hashes": (claim_hashes if claim_hashes is not None
                             else self._claim_hashes(verification)),
            "prompt_version": prompt,
            "dependencies": deps if deps is not None else verification.get("dependencies") or {},
        })

    def _assert_no_commit(self) -> None:
        self.assertEqual(self.db.q1("SELECT COUNT(*) AS n FROM chapters")["n"], 0)
        self.assertEqual(int(self.db.q1("SELECT memory_version FROM books WHERE book_id=?",
                                        (self.book_id,))["memory_version"]), 0)


class ClaimGateFlipTest(_Base):
    """T03.C1：同一主张 stub 从 supported 翻 contradicted，gate 随之翻转。"""

    def test_supported_then_contradicted_flips_gate(self) -> None:
        ok, verification, receipts = self._run(status="supported")
        self.assertTrue(ok["operations"], ok["rejected"])
        self.assertEqual(len(receipts), 1)
        gate = self._gate(verification, receipts)
        self.assertTrue(gate["valid"], gate)

        bad, bad_verification, bad_receipts = self._run(status="contradicted")
        self.assertEqual(bad["operations"], [])
        self.assertTrue(bad["rejected"])
        self.assertEqual(bad["rejected"][0]["claim_status"], "contradicted")
        # 同一 claim_id：翻的是同一主张，不是换了对象
        self.assertEqual(set(bad_verification["claims"]), set(verification["claims"]))
        flipped = bad_verification["claims"][next(iter(bad_verification["claims"]))]
        self.assertEqual(flipped["status"], "contradicted")
        # 词表/预检只能给候选；模型反证与程序预检不一致必须留痕
        self.assertTrue(flipped["disagreement"])
        gate_bad = self._gate(bad_verification, bad_receipts)
        self.assertFalse(gate_bad["valid"], gate_bad)
        self.assertTrue(any("回执状态非 supported" in reason
                            for p in gate_bad["invalid"] for reason in p["reasons"]))
        self._assert_no_commit()

    def test_critical_unknown_cannot_be_dropped_by_omitting_id(self) -> None:
        validated, verification, _ = self._run(
            decide=lambda cid: None,
            delta=self._delta(entity="character_state", after={"state": {"has_key": False}}))
        self.assertEqual(validated["operations"], [])
        self.assertTrue(validated["critical_unknowns"], validated)
        self.assertEqual(validated["rejected"][0]["claim_status"], "unknown")
        missing = validated["rejected"][0]["claim"]
        self.assertTrue(missing)
        self.assertEqual(validated["claim_results"][missing[0]]["status"], "unknown")
        self._assert_no_commit()


class GateRejectionTest(_Base):
    """T03.C2：缺 ID/重复 ID/错书/错 body/旧 time/无调用均不 commit。"""

    def test_missing_claim_id_yields_no_receipt(self) -> None:
        validated, verification, receipts = self._run(decide=lambda cid: None)
        self.assertEqual(validated["operations"], [])
        self.assertEqual(validated["rejected"][0]["claim_status"], "unknown")
        # 程序补出的缺项回执只能是 unknown，gate 不得把它当 supported 放行
        self.assertTrue(all(item["status"] == "unknown"
                            for item in verification["claims"].values()))
        gate = self._gate(verification, receipts)
        self.assertFalse(gate["valid"], gate)
        self.assertTrue(any("回执状态非 supported" in reason
                            for p in gate["invalid"] for reason in p["reasons"]))
        self._assert_no_commit()

    def test_duplicate_receipt_ids_are_rejected(self) -> None:
        _, verification, receipts = self._run()
        self.assertTrue(receipts)
        gate = self._gate(verification, receipts + receipts)
        self.assertFalse(gate["valid"])
        self.assertEqual(gate["invalid"], ["重复回执 ID"])
        self._assert_no_commit()

    def test_wrong_book_is_rejected(self) -> None:
        other = self.memory.create_book("另一本。", "同正文")["book"]["book_id"]
        self._add_character(other, "chen", "陈默")
        _, verification, receipts = self._run()
        self.assertTrue(self._gate(verification, receipts)["valid"])
        gate = self._gate(verification, receipts, book_id=other)
        self.assertFalse(gate["valid"], gate)
        self.assertTrue(any("book 不一致" in p["reasons"] for p in gate["invalid"]))

    def test_wrong_body_hash_is_rejected(self) -> None:
        _, verification, receipts = self._run()
        gate = self._gate(verification, receipts, body_hash=sha256_text("另一段正文。"))
        self.assertFalse(gate["valid"], gate)
        self.assertTrue(any("正文 hash 不一致" in p["reasons"] for p in gate["invalid"]))
        self._assert_no_commit()

    def test_changed_effective_time_invalidates_old_receipt(self) -> None:
        _, verification, receipts = self._run(label="章中")
        self.assertTrue(self._gate(verification, receipts)["valid"])
        # 同正文仅时间变化，语义命题ID及hash都必须改变，旧回执不能再用。
        _, changed, _ = self._run(label="章末")
        # Claim identity now includes semantic content, including effective time.
        self.assertFalse(set(changed["claims"]) & set(verification["claims"]))
        old_hash = self._claim_hashes(verification)
        new_hash = self._claim_hashes(changed)
        self.assertNotEqual(old_hash, new_hash)
        gate = self._gate(verification, receipts, claim_hashes=new_hash)
        self.assertFalse(gate["valid"], gate)
        self.assertTrue(any("回执主张不在当前操作" in reason
                            for p in gate["invalid"] for reason in p["reasons"]))
        self._assert_no_commit()

    def test_unknown_receipt_id_without_call_is_rejected(self) -> None:
        _, verification, _ = self._run()
        gate = self._gate(verification, ["vr-0000000000000000"])
        self.assertFalse(gate["valid"])
        self.assertTrue(gate["missing"])
        self._assert_no_commit()

    def test_dependency_and_prompt_changes_invalidate_receipt(self) -> None:
        deps = {"model_digest": "m1", "style_snapshot_id": "s1", "rules_hash": "r1",
                "revision": 0}
        _, verification, receipts = self._run(deps=deps)
        self.assertTrue(self._gate(verification, receipts)["valid"])
        for changed in ({**deps, "model_digest": "m2"}, {**deps, "style_snapshot_id": "s2"},
                        {**deps, "rules_hash": "r2"}, {**deps, "revision": 1}):
            gate = self._gate(verification, receipts, deps=changed)
            self.assertFalse(gate["valid"], changed)
        gate = self._gate(verification, receipts, prompt="prompt.memory_verify.v2")
        self.assertFalse(gate["valid"])
        self.assertTrue(any("prompt 版本不一致" in p["reasons"] for p in gate["invalid"]))
        self._assert_no_commit()


class CrossBookAndTransactionTest(_Base):
    """T03.C3：两书同正文不能共享回执；等模型时不得持有写事务。"""

    def test_same_body_across_books_cannot_share_receipt(self) -> None:
        other = self.memory.create_book("第二本，同正文。", "隔离")["book"]["book_id"]
        self._add_character(other, "chen", "陈默")
        _, verification, receipts = self._run()
        self.assertTrue(self._gate(verification, receipts)["valid"])
        self.assertFalse(self._gate(verification, receipts, book_id=other)["valid"])
        self.assertFalse(self._gate(verification, receipts, job_id="job-b")["valid"])
        self.assertFalse(self._gate(verification, receipts, request_id="req-b")["valid"])

    def test_model_wait_is_outside_transaction(self) -> None:
        conn = self.db.connect()
        seen: list[bool] = []

        def probe() -> None:
            seen.append(conn.in_transaction)
            # 等模型时同一连接必须可立即写入，证明没有把事务开在模型调用外面
            self.db.audit("t03_model_wait_probe", {"phase": "generate"})

        validated, verification, receipts = self._run(probe=probe)
        self.assertTrue(validated["operations"], validated["rejected"])
        self.assertEqual(seen, [False])
        self.assertTrue(self.db.q1(
            "SELECT 1 FROM audit_events WHERE event_type='t03_model_wait_probe'") is not None)
        self.assertTrue(self._gate(verification, receipts)["valid"])


if __name__ == "__main__":
    unittest.main()
