"""T06：文风归纳小契约、逐规则定位与 learning_state。"""
from __future__ import annotations

import unittest

from app.prompts import build_messages
from app.style.service import _normalize_rule
from app.style.source_blocks import parse_source_blocks
from app.style.style_evidence import (
    ground_rule,
    learning_summary,
    synthesize_style,
)
from app.util import sha256_text

TEXT_A = "她把钥匙放回口袋，先看了一眼门缝。走廊没人，灯还亮着。她敲门，里面没有回应。"
TEXT_B = "老板在账本上划了两道线，没有抬头。他说，先别急着送货。窗外有人在等。"
TEXT_C = "电话响了三声就断。母亲把粥端过来，说趁热吃。她低头，没有动筷子。"


def _source_map() -> dict[str, dict]:
    return {
        "a1": {"text": TEXT_A, "source_revision_id": "src-a",
               "text_sha256": sha256_text(TEXT_A), "status": "active"},
        "b1": {"text": TEXT_B, "source_revision_id": "src-b",
               "text_sha256": sha256_text(TEXT_B), "status": "active"},
        "c1": {"text": TEXT_C, "source_revision_id": "src-c",
               "text_sha256": sha256_text(TEXT_C), "status": "active"},
        "deleted": {"text": "已撤回的样文片段。", "source_revision_id": "src-del",
                    "text_sha256": sha256_text("已撤回的样文片段。"), "status": "deleted"},
    }


def _rule(rule_id: str, *, supports: list[dict], applies_when: str = "全章",
          variation: str = "情绪高点可适度放宽", dimension: str = "rhythm",
          origin: str = "sample_inference", counters: list[dict] | None = None) -> dict:
    item = {"rule_id": rule_id, "dimension": dimension, "instruction": "句段随场景停顿",
            "applies_when": applies_when, "allowed_variation": variation,
            "confidence": 0.7, "supports": supports, "origin": origin}
    if counters:
        item["counter_supports"] = counters
    return item


class SynthesisContractTest(unittest.TestCase):
    def test_balanced_samples_carry_text_and_ids(self) -> None:
        blocks = parse_source_blocks(TEXT_A + "\n\n" + TEXT_B + "\n\n" + TEXT_C)
        samples = [
            {"chunk_id": "a1", "source_revision_id": "src-a", "text": TEXT_A},
            {"chunk_id": "b1", "source_revision_id": "src-b", "text": TEXT_B},
            {"chunk_id": "c1", "source_revision_id": "src-c", "text": TEXT_C},
        ]
        out = synthesize_style(blocks, samples)
        self.assertEqual(out.source_count, 3)
        self.assertEqual(out.allowed_source_ids, ["src-a", "src-b", "src-c"])
        self.assertTrue(out.samples)
        for sample in out.samples:
            self.assertIn("source_revision_id", sample)
            self.assertIn("chunk_id", sample)
            self.assertEqual(sample["text"][sample["start"]:sample["end"]], sample["text"])
            self.assertIn(sample["text"].strip()[-1], "。！？")
        self.assertEqual(out.contract["forbidden"], ["hash", "offset", "evidence_status", "source_count"])
        self.assertIn("quote", out.contract["quote_rule"])
        # 统计只作诊断，不直接产出规则
        self.assertEqual(out.diagnostics["role"], "diagnostic_only")
        self.assertTrue(out.diagnostics["not_rule_basis"])
        self.assertNotIn("rules", out.to_payload())


class CrossSourceTest(unittest.TestCase):
    def test_three_sources_but_one_support_is_not_cross_source(self) -> None:
        rule = ground_rule(
            _rule("r-single", supports=[{"source_revision_id": "src-a", "chunk_id": "a1",
                                         "quote": "走廊没人，灯还亮着。"}]),
            _source_map())
        # 全局有 3 个来源，但这条规则只有 1 条证据
        self.assertEqual(rule.learning_state, "single_source")
        self.assertEqual(rule.evidence_status, "single_source")
        self.assertEqual(rule.source_count, 1)
        self.assertFalse(rule.learned)
        self.assertIn("单一来源", " ".join(rule.limitations))

    def test_two_distinct_sources_make_cross_source_with_located_spans(self) -> None:
        rule = ground_rule(
            _rule("r-cross", supports=[
                {"source_revision_id": "src-a", "chunk_id": "a1", "quote": "她敲门，里面没有回应。"},
                {"source_revision_id": "src-c", "chunk_id": "c1", "quote": "她低头，没有动筷子。"},
            ]), _source_map())
        self.assertEqual(rule.learning_state, "cross_source")
        self.assertTrue(rule.learned)
        self.assertEqual(rule.source_count, 2)
        spans = rule.supports
        self.assertEqual(len(spans), 2)
        self.assertEqual(spans[0]["artifact_type"], "sample")
        self.assertEqual(spans[0]["offset_unit"], "unicode_codepoint")
        text = _source_map()[spans[0]["artifact_id"]]["text"]
        self.assertEqual(text[spans[0]["start"]:spans[0]["end"]], "她敲门，里面没有回应。")
        self.assertEqual(spans[1]["start"] + len("她低头，没有动筷子。"), spans[1]["end"])

    def test_fallback_rules_are_fallback_only(self) -> None:
        fallback = [_rule(f"r-{i}", supports=[], origin="generic_fallback") for i in range(6)]
        rules = [ground_rule(item, _source_map()) for item in fallback]
        summary = learning_summary(rules)
        self.assertEqual(summary["learning_state"], "fallback_only")
        self.assertEqual(summary["evidenced_rule_count"], 0)
        self.assertFalse(summary["author_confirmed"])


class InvalidEvidenceTest(unittest.TestCase):
    def test_missing_quote_is_never_learned(self) -> None:
        rule = ground_rule(
            _rule("r-missing", supports=[{"source_revision_id": "src-a", "chunk_id": "a1",
                                          "quote": "此处为自造证据句。"}]),
            _source_map())
        self.assertEqual(rule.learning_state, "invalid")
        self.assertFalse(rule.learned)
        self.assertIn("引用不在原文中", rule.degradation_reason)

    def test_ambiguous_quote_is_never_learned(self) -> None:
        text = "他站住。他站住。"
        source_map = {"dup": {"text": text, "source_revision_id": "src-dup",
                              "text_sha256": sha256_text(text), "status": "active"}}
        rule = ground_rule(_rule("r-dup", supports=[
            {"source_revision_id": "src-dup", "chunk_id": "dup", "quote": "他站住。"}]), source_map)
        self.assertEqual(rule.learning_state, "invalid")
        self.assertFalse(rule.learned)
        self.assertIn("出现多次", rule.degradation_reason)

    def test_deleted_source_is_never_learned(self) -> None:
        rule = ground_rule(
            _rule("r-del", supports=[{"source_revision_id": "src-del", "chunk_id": "deleted",
                                      "quote": "已撤回的样文片段。"}]),
            _source_map())
        self.assertEqual(rule.learning_state, "invalid")
        self.assertFalse(rule.learned)
        self.assertIn("来源已deleted", rule.degradation_reason)

    def test_mismatched_source_id_is_rejected(self) -> None:
        rule = ground_rule(
            _rule("r-mismatch", supports=[{"source_revision_id": "src-b", "chunk_id": "a1",
                                           "quote": "走廊没人，灯还亮着。"}]),
            _source_map())
        self.assertEqual(rule.learning_state, "invalid")
        self.assertIn("来源 ID 与片段不一致", rule.degradation_reason)


class ToneVariationTest(unittest.TestCase):
    def test_warm_angry_ironic_keep_their_own_scope(self) -> None:
        rules = [
            ground_rule(_rule("r-warm", dimension="inner", applies_when="母子相处的温情段落",
                              variation="放慢节奏，允许完整一句心理",
                              supports=[{"source_revision_id": "src-c", "chunk_id": "c1",
                                         "quote": "母亲把粥端过来，说趁热吃。"}]), _source_map()),
            ground_rule(_rule("r-angry", dimension="inner", applies_when="被逼问后的愤怒段落",
                              variation="短句顶上去，不解释理由",
                              supports=[{"source_revision_id": "src-b", "chunk_id": "b1",
                                         "quote": "老板在账本上划了两道线，没有抬头。"}]), _source_map()),
            ground_rule(_rule("r-ironic", dimension="inner", applies_when="反讽自嘲段落",
                              variation="让台词表面客气、动作拆穿",
                              supports=[{"source_revision_id": "src-a", "chunk_id": "a1",
                                         "quote": "她把钥匙放回口袋，先看了一眼门缝。"}]), _source_map()),
        ]
        self.assertEqual([r.rule_id for r in rules], ["r-warm", "r-angry", "r-ironic"])
        self.assertEqual([r.applies_when for r in rules],
                         ["母子相处的温情段落", "被逼问后的愤怒段落", "反讽自嘲段落"])
        self.assertEqual([r.allowed_variation for r in rules],
                         ["放慢节奏，允许完整一句心理", "短句顶上去，不解释理由",
                          "让台词表面客气、动作拆穿"])
        for rule in rules:
            self.assertEqual(rule.dimension, "inner")
            self.assertNotIn("克制", rule.instruction)
            self.assertIn("适用范围限于", " ".join(rule.limitations))
        # 三条规则不被合并成一条"统一克制"
        self.assertEqual(len({r.rule_id for r in rules}), 3)


class ServiceGroundingTest(unittest.TestCase):
    def test_normalize_rule_uses_supports_and_ignores_model_offsets(self) -> None:
        chunk = {"chunk_id": "a1", "text": TEXT_A, "source_revision_id": "src-a",
                 "text_sha256": sha256_text(TEXT_A), "retrieval_eligible": 1}
        raw = {"rule_id": "r-a", "dimension": "rhythm", "instruction": "停顿落在动作之后",
               "applies_when": "全章", "confidence": 0.6,
               "supports": [{"source_revision_id": "src-a", "chunk_id": "a1",
                             "quote": "走廊没人，灯还亮着。", "start": 999, "end": 1000}]}
        out = _normalize_rule(raw, 0, {"source_count": 3}, {"a1": chunk})
        self.assertEqual(out["learning_state"], "single_source")
        self.assertNotEqual(out["evidence"][0]["start"], 999)
        self.assertEqual(out["evidence"][0]["start"], TEXT_A.find("走廊没人，灯还亮着。"))

    def test_prompt_demands_quotes_not_offsets(self) -> None:
        payload = {"stats": {}, "sample_chunks": [], "candidates": {"contract": {"x": 1}}}
        messages = build_messages("style_profile", payload)
        text = "\n".join(m["content"] for m in messages)
        self.assertIn("SYNTHESIS_CONTRACT", text)
        self.assertIn("不要填写 hash", text)
        self.assertIn("对白比例或短句为主直接写成无条件规则", text)


if __name__ == "__main__":
    unittest.main()
