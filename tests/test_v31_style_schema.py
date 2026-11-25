"""The style contract accepts explicit v3.1 fields without accepting arbitrary ones."""
from __future__ import annotations

import copy
import json
import unittest
from pathlib import Path

from jsonschema import Draft202012Validator


class StyleSchemaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = json.loads((Path(__file__).parent / "schemas.json").read_text(encoding="utf-8"))

    def valid(self, definition, value):
        return Draft202012Validator({"$defs": self.root["$defs"],
            "$ref": "#/$defs/"+definition}).is_valid(value)

    def induction(self):
        return {"model_rule_count": 3, "applied": True, "degraded_reason": "",
            "sample_coverage": {"source-1": {"available_nonspace_chars": 100,
                "selected_nonspace_chars": 80, "coverage_ratio": .8, "uncovered_reason": "bounded input"}},
            "structure_repair_calls": 1, "unresolved_output_fields": [],
            "specificity_gate": {"passed": True, "reasons": [], "grounded_rules": 3,
                                 "author_patterns": 2, "source_count": 2},
            "support_review": "same_model_isolated", "model_substyle_count": 1,
            "substyle_rejections": []}

    def rule(self):
        return {"rule_id": "r-1", "dimension": "rhythm", "instruction": "event then reflection",
            "applies_when": "retrospective", "allowed_variation": "short action beats", "confidence": .8,
            "evidence": [], "counterevidence": [], "evidence_status": "unlearned", "origin": "sample_inference",
            "kind": "author_pattern", "pattern": "event followed by comment",
            "technique_steps": ["event", "comment"], "avoid_overgeneralization": ["not every scene"],
            "counterevidence_search": "checked provided sources", "semantic_support": "supported"}

    def profile(self):
        return {"schema_version": "1.0", "profile_id": "profile-book", "version": 1,
            "parent_version": None, "status": "confirmed", "evidence_quality": "multi_source",
            "core_rules": [self.rule()], "substyles": [], "source_revision_ids": [],
            "feedback_event_ids": [], "created_at": "2026-11-12T00:00:00Z",
            "confirmed_at": "2026-11-12T00:00:01Z", "confirmation_event_id": "op-1",
            "change_summary": "synthetic fixture", "content_hash": "a"*64,
            "style_induction": self.induction(), "confirmation_kind": "author",
            "confirmation_provenance": "author", "confirmation_source": "local_user_action",
            "confirmed_trial_id": "trial-1", "confirmed_trial_hash": "b"*64,
            "legacy_status": "candidate", "learning_state": "evidence_candidate",
            "learning_gate": {"min_evidenced_rules": 3, "min_dimensions": 2, "min_evidence_sources": 2,
                              "passed": True, "missing": [], "sources_resolved": True}}

    def test_explicit_profile_induction_and_confirmation_fields_validate(self):
        self.assertTrue(self.valid("StyleProfile", self.profile()))

    def test_induction_unknown_fields_and_wrong_types_rejected(self):
        for change in ({"trust_me": True}, {"model_rule_count": "3"}, {"structure_repair_calls": 2}):
            self.assertFalse(self.valid("StyleInduction", {**self.induction(), **change}))
        nested = self.induction()
        nested["sample_coverage"]["source-1"]["coverage_ratio"] = 1.5
        self.assertFalse(self.valid("StyleInduction", nested))

    def test_rule_unknown_fields_bad_kinds_and_steps_rejected(self):
        self.assertTrue(self.valid("StyleRule", self.rule()))
        for change in ({"invented": True}, {"kind": "guaranteed_author"},
                       {"semantic_support": "assumed"}, {"technique_steps": "step"}):
            self.assertFalse(self.valid("StyleRule", {**self.rule(), **change}))

    def test_confirmation_hash_and_source_remain_strict(self):
        for change in ({"confirmed_trial_hash": "not-a-hash"}, {"confirmation_source": "model_claim"},
                       {"confirmed_trial_id": ""}, {"unknown_confirmation_field": True}):
            self.assertFalse(self.valid("StyleProfile", {**self.profile(), **change}))

    def test_model_grouped_substyle_shape_is_explicit(self):
        value = {"substyle_id": "sub-1", "label": "retrospective", "applicability": {
            "functions": ["inner"], "pov": ["first"], "tones": [], "genres": [], "author_period": None,
            "document_forms": ["essay"], "description": "limited transfer"},
            "rules": [self.rule()], "incompatible_substyle_ids": [], "source_revision_ids": [],
            "origin": "model_grouped_supported_rules", "semantic_support": "supported"}
        self.assertTrue(self.valid("Substyle", value))
        unknown = copy.deepcopy(value); unknown["applicability"]["anything"] = True
        self.assertFalse(self.valid("Substyle", unknown))

    def test_review_context_and_quote_metadata_are_not_open_objects(self):
        value = {"reason": "supported organization", "evidence": [{"artifact_id": "c-1", "text": "quote"}],
            "identity": "same_model_isolated", "context_refs": [{"chunk_id": "c-1", "source_revision_id": "s-1",
                "artifact_hash": "c"*64, "context_start": 0, "context_end": 10,
                "evidence_markers": [{"start": 0, "end": 5, "text": "quote"}]}]}
        self.assertTrue(self.valid("StyleSupportReview", value))
        value["context_refs"][0]["unchecked"] = True
        self.assertFalse(self.valid("StyleSupportReview", value))


if __name__ == "__main__":
    unittest.main()
