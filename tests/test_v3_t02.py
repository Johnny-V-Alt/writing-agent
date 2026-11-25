"""T02：生产者→核查→build_messages→Provider 全字段传播，入口捕获而非只测函数。"""
from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path

from app.config import AppContext
from app.providers.base import GenerateRequest, GenerateResult
from app.providers.request_resolver import resolve_stage_request
from app.story.claims_v3 import ClaimSchemaInvalid, claim_hash, serialize_claim, validate_claim
from app.story.memory import StoryMemory
from app.story.verification import verify_claims

PACK_DATA = Path(os.environ.get(
    "NOVEL_AGENT_V3_TASKS_DATA",
    r"C:\Users\ASUS\Documents\Trae-CN\default\_inspect_v3\tests-data"))
CFG = {"tested_context_tokens": 8192, "max_output_tokens": 1024}
CLAIM_FIELDS = ("contract_version", "claim_id", "operation_id", "book_id", "subject", "relation",
                "typed_value", "epistemic", "holder_id", "effective_time", "critical",
                "source_operation")


class _CaptureProvider:
    """真实 Provider 入口：记录最终 messages，返回模型侧声明。"""

    def __init__(self, *, status: str = "unknown", quote: str = "") -> None:
        self.requests: list[GenerateRequest] = []
        self.status = status
        self.quote = quote

    def generate(self, req: GenerateRequest) -> GenerateResult:
        self.requests.append(req)
        items = []
        for claim in req.payload.get("claims") or []:
            item = {"claim_id": claim.get("claim_id"), "status": self.status}
            if self.quote:
                item["evidence"] = [{"text": self.quote}]
            items.append(item)
        parsed = {"claims": items}
        return GenerateResult(text=json.dumps(parsed, ensure_ascii=False), parsed=parsed,
                              provider_id="stub", model_id="stub")


def _provider_call(provider: _CaptureProvider):
    def call_json(stage: str, payload: dict) -> dict:
        resolved = resolve_stage_request(stage, payload, CFG, response_mode="json")
        req = GenerateRequest(stage=stage, messages=resolved.messages, payload=resolved.payload,
                              response_mode="json", temperature=resolved.temperature,
                              max_output_tokens=resolved.max_output_tokens,
                              data_categories=["novel_body", "novel_memory"])
        result = provider.generate(req)
        return result.parsed if isinstance(result.parsed, dict) else {}

    return call_json


def _claims_from_messages(messages: list[dict[str, str]]) -> list[dict]:
    joined = "\n".join(str(m.get("content") or "") for m in messages)
    match = re.search(r"<CLAIMS>\n(.*?)\n</CLAIMS>", joined, re.S)
    if match is None:
        raise AssertionError("最终请求缺少 CLAIMS 块")
    return json.loads(match.group(1))


class RoundtripTest(unittest.TestCase):
    """T02.C1：claim-roundtrip 全部样本逐字段到达 Provider。"""

    def test_all_roundtrip_samples_reach_provider_unchanged(self) -> None:
        data = json.loads((PACK_DATA / "claim-roundtrip.json").read_text(encoding="utf-8"))
        provider = _CaptureProvider()
        call = _provider_call(provider)
        for case in data["tests"]:
            claim = validate_claim(case["claim"])
            body = case["body"]
            out = verify_claims(call, body, [{**serialize_claim(claim),
                                              "candidate_status": "unknown"}])
            self.assertTrue(provider.requests, case["id"])
            sent = _claims_from_messages(provider.requests[-1].messages)
            self.assertEqual(len(sent), 1, case["id"])
            got = sent[0]
            for field in CLAIM_FIELDS:
                self.assertEqual(got[field], serialize_claim(claim)[field],
                                 f"{case['id']}.{field}")
            self.assertEqual(claim_hash(validate_claim(got)), claim_hash(claim), case["id"])
            self.assertEqual(out["input_claims"][0]["claim_id"], claim.claim_id)

        values = {case["id"]: case["claim"] for case in data["tests"]}
        self.assertTrue(values["R03"]["typed_value"]["value"] is False)
        self.assertEqual(values["R04"]["typed_value"]["value"], 0)
        self.assertEqual(values["R06"]["holder_id"], "zhou")
        self.assertEqual(values["R05"]["relation"]["patient_id"], "zhou")

    def test_same_body_chapter_end_and_scene_event_requests_differ(self) -> None:
        """T02.C2：同正文章末仓库与进入事件主张在最终请求里可区分。"""
        data = json.loads((PACK_DATA / "claim-roundtrip.json").read_text(encoding="utf-8"))
        cases = {case["id"]: case for case in data["tests"]}
        body = cases["R01"]["body"]
        provider = _CaptureProvider()
        call = _provider_call(provider)

        def request(case: dict) -> dict:
            claim = validate_claim(case["claim"])
            verify_claims(call, body, [{**serialize_claim(claim),
                                        "candidate_status": "unknown"}])
            sent = _claims_from_messages(provider.requests[-1].messages)[0]
            return {"sent": sent, "hash": claim_hash(validate_claim(sent))}

        end = request(cases["R01"])
        event = request(cases["R02"])
        self.assertEqual(end["sent"]["effective_time"]["scope"], "chapter_end")
        self.assertEqual(event["sent"]["effective_time"]["scope"], "scene_event")
        self.assertNotEqual(end["sent"]["effective_time"], event["sent"]["effective_time"])
        self.assertNotEqual(end["hash"], event["hash"])

    def test_invalid_claim_is_rejected_not_passed(self) -> None:
        with self.assertRaises(ClaimSchemaInvalid):
            validate_claim({"claim_id": "bad"})
        with self.assertRaises(ClaimSchemaInvalid):
            verify_claims(lambda stage, payload: {}, "正文。", [{"claim_id": "bad"}])


class ProducerPropagationTest(unittest.TestCase):
    """T02.C3：从 memory 生产者出发，在 Provider.generate 入口捕获最终主张。"""

    BODY = "陈默把信交给老周，老周把信收进衣袋。"

    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="novel-agent-t02-")
        self.ctx = AppContext(self.root)
        self.db = self.ctx.db
        self.memory = StoryMemory(self.ctx)
        book = self.memory.create_book("现代悬疑长篇，主角陈默。", "全字段传播")
        self.book_id = book["book"]["book_id"]
        for cid, name in (("chen", "陈默"), ("zhou", "老周")):
            self.db.execute(
                "INSERT INTO character_states(character_id,book_id,name,aliases_json,state_json,"
                "version,status,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (cid, self.book_id, name, "[]", "{}", 1, "active", "2026-01-01T12:00:00+08:00"))

    def tearDown(self) -> None:
        self.ctx.db.close()
        shutil.rmtree(self.root, ignore_errors=True)

    def _delta(self, entity: str, after: dict) -> dict:
        return {
            "book_id": self.book_id, "chapter_no": 1, "scene_id": "scene1",
            "critical_unknowns": [],
            "operations": [{
                "op": "add", "entity_type": entity, "target_id": "",
                "subject_name": "陈默",
                "after": after, "epistemic": "objective",
                "effective_at": {"chapter_no": 1, "scene_order": 1, "sequence": 1,
                                 "story_time_label": "章中"},
                "evidence": [{"text": self.BODY, "start": 0, "end": len(self.BODY)}],
                "validation": "proposed",
            }],
        }

    def _run(self, entity: str, after: dict) -> tuple[dict, list[dict]]:
        provider = _CaptureProvider(status="supported", quote="老周把信收进衣袋")
        call = _provider_call(provider)
        seen: list[list[dict]] = []

        def verifier(requests: list[dict]) -> dict:
            out = verify_claims(call, self.BODY, requests)
            seen.append(_claims_from_messages(provider.requests[-1].messages))
            return out

        validated = self.memory.validate_delta(self.BODY, self._delta(entity, after),
                                               verifier=verifier)
        self.assertTrue(provider.requests)
        self.assertEqual(provider.requests[-1].stage, "memory_verify")
        return validated, seen[-1]

    def test_story_event_carries_roles_and_scene_time(self) -> None:
        validated, sent = self._run(
            "story_event", {"description": "陈默把信交给老周。", "actors": ["陈默", "老周"]})
        self.assertTrue(validated["operations"], validated["rejected"])
        claim = sent[0]
        self.assertEqual(claim["effective_time"]["scope"], "scene_event")
        self.assertEqual(claim["relation"]["agent_id"], "chen")
        self.assertEqual(claim["relation"]["patient_id"], "zhou")
        self.assertEqual(claim["subject"]["id"], "chen")

    def test_character_state_defaults_to_chapter_end(self) -> None:
        validated, sent = self._run("character_state", {"state": {"has_key": False}})
        self.assertTrue(validated["operations"], validated["rejected"])
        claim = sent[0]
        self.assertEqual(claim["effective_time"]["scope"], "chapter_end")
        self.assertEqual(claim["subject"]["id"], "chen")
        self.assertTrue(claim["typed_value"]["value"] is False)
        self.assertEqual(claim["typed_value"]["kind"], "boolean")


if __name__ == "__main__":
    unittest.main()
