"""T02 产物：在 Provider.generate 入口捕获最终 messages，逐字段比对 CLAIMS 与输入。"""
from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path
from typing import Any

from app.providers.base import GenerateRequest, GenerateResult
from app.providers.request_resolver import resolve_stage_request
from app.story.claims_v3 import claim_hash, serialize_claim, validate_claim
from app.story.verification import verify_claims
from app.util import json_dumps, sha256_text

CFG = {"tested_context_tokens": 8192, "max_output_tokens": 1024}
CLAIM_FIELDS = ("contract_version", "claim_id", "operation_id", "book_id", "subject", "relation",
                "typed_value", "epistemic", "holder_id", "effective_time", "critical",
                "source_operation")
DEFAULT_DATA = r"C:\Users\ASUS\Documents\Trae-CN\default\_inspect_v3\tests-data\claim-roundtrip.json"


class _CaptureProvider:
    def __init__(self) -> None:
        self.requests: list[GenerateRequest] = []

    def generate(self, req: GenerateRequest) -> GenerateResult:
        self.requests.append(req)
        parsed = {"claims": [{"claim_id": c.get("claim_id"), "status": "unknown"}
                            for c in req.payload.get("claims") or []]}
        return GenerateResult(text=json.dumps(parsed, ensure_ascii=False), parsed=parsed,
                              provider_id="capture", model_id="capture")


provider = _CaptureProvider()


def call_json(stage: str, payload: dict[str, Any]) -> dict[str, Any]:
    resolved = resolve_stage_request(stage, payload, CFG, response_mode="json")
    req = GenerateRequest(stage=stage, messages=resolved.messages, payload=resolved.payload,
                          response_mode="json", temperature=resolved.temperature,
                          max_output_tokens=resolved.max_output_tokens,
                          data_categories=["novel_body", "novel_memory"])
    result = provider.generate(req)
    return result.parsed if isinstance(result.parsed, dict) else {}


def claims_from_messages(messages: list[dict[str, str]]) -> list[dict[str, Any]]:
    joined = "\n".join(str(m.get("content") or "") for m in messages)
    match = re.search(r"<CLAIMS>\n(.*?)\n</CLAIMS>", joined, re.S)
    if match is None:
        raise RuntimeError("最终请求缺少 CLAIMS 块")
    return json.loads(match.group(1))


def compare(case: dict[str, Any]) -> dict[str, Any]:
    claim = validate_claim(case["claim"])
    body = case["body"]
    verify_claims(call_json, body, [{**serialize_claim(claim), "candidate_status": "unknown"}])
    req = provider.requests[-1]
    sent = claims_from_messages(req.messages)[0]
    fields = {field: {"input": serialize_claim(claim)[field], "final": sent[field],
                      "equal": serialize_claim(claim)[field] == sent[field]}
              for field in CLAIM_FIELDS}
    return {
        "id": case["id"],
        "body_hash": sha256_text(body),
        "input_claim_hash": claim_hash(claim),
        "final_claim_hash": claim_hash(validate_claim(sent)),
        "request_payload_hash": sha256_text(json_dumps(req.payload)),
        "request_messages_hash": sha256_text(json_dumps(req.messages)),
        "provider_stage": req.stage,
        "fields": fields,
        "fields_equal": all(item["equal"] for item in fields.values()),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", default=DEFAULT_DATA)
    parser.add_argument("--output", default="reports/v3-claim-roundtrip.json")
    args = parser.parse_args()
    data = json.loads(Path(args.data).read_text(encoding="utf-8"))
    cases = [compare(case) for case in data["tests"]]
    pair = [c for c in cases if c["id"] in ("R01", "R02")]
    distinct = (len(pair) == 2
                and pair[0]["final_claim_hash"] != pair[1]["final_claim_hash"]
                and pair[0]["request_messages_hash"] != pair[1]["request_messages_hash"])
    report = {
        "task": "T02",
        "contract": data.get("version"),
        "capture_point": "Provider.generate(req)",
        "cases": cases,
        "same_body_distinct_requests": distinct,
        "status": "pass" if all(c["fields_equal"] for c in cases) and distinct else "fail",
    }
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"status": report["status"], "cases": len(cases),
                      "distinct": distinct}, ensure_ascii=False))
    return 0 if report["status"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
