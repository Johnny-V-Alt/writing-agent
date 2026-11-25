"""T01 ClaimV3 正负例：完整序列化、canonical hash、false/0 保真与缺字段拒绝。"""
from __future__ import annotations

import copy
import json
import os
import sys
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from app.story.claims_v3 import (ClaimSchemaInvalid, adapt_legacy_claim, canonical_json,
                                 claim_hash, serialize_claim, validate_claim)


def base_claim() -> dict:
    return {
        "contract_version": "3.0",
        "claim_id": "time-end",
        "operation_id": "op-time-end",
        "book_id": "book-synthetic",
        "subject": {"id": "chen", "name": "陈默", "aliases": []},
        "relation": {"predicate": "location", "agent_id": None, "patient_id": None,
                     "object_ids": [], "property_path": ["location"]},
        "typed_value": {"kind": "string", "value": "仓库"},
        "epistemic": "objective",
        "holder_id": None,
        "effective_time": {"scope": "chapter_end", "chapter_no": 1, "scene_id": "scene1",
                           "event_id": None, "label": "章末"},
        "critical": True,
        "source_operation": {"entity_type": "character_state", "op": "update",
                             "target_id": "chen", "before_version": 1},
    }


class ClaimHashTest(unittest.TestCase):
    """T01.C1 同一主张只改时间范围，hash 必须不同。"""

    def test_time_scope_changes_hash(self) -> None:
        claim_end = validate_claim(base_claim())
        event = base_claim()
        event["effective_time"] = {"scope": "scene_event", "chapter_no": 1, "scene_id": "scene1",
                                   "event_id": "event1", "label": "进入时"}
        claim_event = validate_claim(event)
        self.assertNotEqual(claim_hash(claim_end), claim_hash(claim_event))
        self.assertEqual(len(claim_hash(claim_end)), 64)

    def test_hash_includes_roles_holder_and_value_kind(self) -> None:
        original = validate_claim(base_claim())
        variants = []
        changed = base_claim()
        changed["relation"]["agent_id"] = "zhou"
        variants.append(changed)
        changed = base_claim()
        changed["holder_id"] = "zhou"
        changed["epistemic"] = "belief"
        variants.append(changed)
        changed = base_claim()
        changed["typed_value"] = {"kind": "boolean", "value": True}
        variants.append(changed)
        hashes = {claim_hash(original)} | {claim_hash(validate_claim(item)) for item in variants}
        self.assertEqual(len(hashes), 4)

    def test_serialize_is_stable_and_canonical(self) -> None:
        claim = validate_claim(base_claim())
        first = serialize_claim(claim)
        second = serialize_claim(validate_claim(copy.deepcopy(first)))
        self.assertEqual(canonical_json(first), canonical_json(second))
        self.assertEqual(claim_hash(validate_claim(first)), claim_hash(claim))
        text = canonical_json(first)
        self.assertIn("陈默", text)  # ensure_ascii=false
        self.assertNotIn("\\u", text)
        self.assertEqual(text, json.dumps(first, ensure_ascii=False, sort_keys=True,
                                          separators=(",", ":")))


class ClaimValueFidelityTest(unittest.TestCase):
    """T01.C2 false/0/空集合 往返后类型和值不变。"""

    def test_false_roundtrip(self) -> None:
        data = base_claim()
        data["relation"] = {"predicate": "has_key", "agent_id": None, "patient_id": None,
                            "object_ids": [], "property_path": ["has_key"]}
        data["typed_value"] = {"kind": "boolean", "value": False}
        claim = validate_claim(data)
        payload = serialize_claim(claim)
        self.assertIs(payload["typed_value"]["value"], False)
        again = validate_claim(payload)
        self.assertIs(again.typed_value.value, False)
        self.assertEqual(again.typed_value.kind, "boolean")

    def test_zero_roundtrip(self) -> None:
        data = base_claim()
        data["relation"] = {"predicate": "balance", "agent_id": None, "patient_id": None,
                            "object_ids": [], "property_path": ["balance"]}
        data["typed_value"] = {"kind": "integer", "value": 0}
        claim = validate_claim(data)
        payload = serialize_claim(claim)
        self.assertEqual(payload["typed_value"]["value"], 0)
        self.assertNotIsInstance(payload["typed_value"]["value"], bool)
        again = validate_claim(payload)
        self.assertEqual(again.typed_value.value, 0)
        self.assertEqual([], serialize_claim(claim)["relation"]["object_ids"])

    def test_kind_mismatch_rejected(self) -> None:
        data = base_claim()
        data["typed_value"] = {"kind": "integer", "value": False}
        with self.assertRaises(ClaimSchemaInvalid) as ctx:
            validate_claim(data)
        self.assertEqual(ctx.exception.code, "CLAIM_SCHEMA_INVALID")


class ClaimSchemaInvalidTest(unittest.TestCase):
    """T01.C3 缺 time/subject/roles 结构返回 CLAIM_SCHEMA_INVALID，而不是 None。"""

    def _assert_invalid(self, mutate) -> None:
        data = base_claim()
        mutate(data)
        with self.assertRaises(ClaimSchemaInvalid) as ctx:
            validate_claim(data)
        self.assertEqual(ctx.exception.code, "CLAIM_SCHEMA_INVALID")
        self.assertIsNotNone(ctx.exception)

    def test_missing_time(self) -> None:
        self._assert_invalid(lambda data: data.pop("effective_time"))

    def test_missing_subject(self) -> None:
        self._assert_invalid(lambda data: data.pop("subject"))

    def test_missing_relation_role(self) -> None:
        self._assert_invalid(lambda data: data["relation"].pop("agent_id"))

    def test_missing_time_scope(self) -> None:
        self._assert_invalid(lambda data: data["effective_time"].pop("scope"))

    def test_invalid_epistemic(self) -> None:
        self._assert_invalid(lambda data: data.__setitem__("epistemic", "rumor"))

    def test_unknown_field_rejected(self) -> None:
        self._assert_invalid(lambda data: data.__setitem__("holder", "zhou"))


class LegacyAdapterTest(unittest.TestCase):
    def test_legacy_fields_mapped_at_single_seam(self) -> None:
        legacy = base_claim()
        legacy["subject_name"] = "陈默"
        legacy["knowledge_holder"] = "zhou"
        adapted = adapt_legacy_claim(legacy)
        self.assertNotIn("subject_name", adapted)
        self.assertEqual(adapted["holder_id"], "zhou")
        self.assertIsInstance(validate_claim(adapted), type(validate_claim(base_claim())))


if __name__ == "__main__":
    unittest.main()
