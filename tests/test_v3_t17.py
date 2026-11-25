"""T17：固定语义集资格门、时间字段对照与风格分支。

T17.C1 章末与 scene_event 是两条不同输入，结果逐题保留，不合并误归模型。
T17.C2 全 unknown / 只有结构有效 / stub 均不能获得资格。
T17.C3 无云授权不发请求，API_REAL=NOT_RUN 而不是 PASS。
"""
from __future__ import annotations

import shutil
import tempfile
import unittest

from app.api import Api
from app.config import AppContext
from app.providers.qualification import (Comparison, compute_metrics, compare_style,
                                         evaluate_semantics, normalize_cases,
                                         record_qualification, time_field_pair)


def _memory_case(case_id: str, body: str, subject: str, predicate: str, value,
                 allowed: list[str], effective_time="章末") -> dict:
    return {"case_id": case_id, "kind": "memory", "body": body,
            "claim_or_constraint": {"subject": subject, "predicate": predicate,
                                    "value": value, "effective_time": effective_time},
            "allowed_statuses": allowed}


def _stub(statuses: dict[str, tuple[str, str | None]], *, meta: list | None = None,
          schema_valid: bool = True):
    """按病例 ID 返回状态与引文；引文为空时由程序降级 unknown。"""
    def call(stage: str, payload: dict) -> dict:
        if meta is not None:
            meta.append({"stage": stage, "schema_valid": schema_valid, "error": ""})
        if stage == "memory_verify":
            cid = payload["claims"][0]["claim_id"]
            status, quote = statuses.get(cid, ("unknown", None))
            item = {"claim_id": cid, "status": status, "reason": "stub"}
            if quote:
                item["evidence"] = [{"text": quote}]
            return {"claims": [item]}
        if stage == "plot_verify":
            cid = payload["constraints"][0]["constraint_id"]
            status, quote = statuses.get(cid, ("unknown", None))
            item = {"constraint_id": cid, "status": status, "explanation": "stub"}
            if quote:
                item["evidence"] = [{"text": quote}]
            return {"constraints": [item]}
        if stage == "impact_verify":
            cid = payload["candidates"][0]["event_id"]
            status, quote = statuses.get(cid, ("unknown", None))
            item = {"event_id": cid, "status": status, "explanation": "stub"}
            if quote:
                item["evidence"] = [{"text": quote}]
            return {"events": [item]}
        if stage == "trial":
            return {"trial_text": "傍晚的光落在柜台上。\n\n年轻人把收音机放下，老人拧开旋钮。",
                    "summary": ["短句推进"]}
        return {}

    return call


def _profile(call, meta=None, run_kind: str = "stub") -> dict:
    return {"profile_id": "stub", "adapter": "mock", "model": "stub-model",
            "model_digest": "stub-digest", "execution_location": "local",
            "run_kind": run_kind, "call_json": call,
            "call_records": meta if meta is not None else []}


class InterfaceTest(unittest.TestCase):
    def test_fixed_interfaces_exist_with_expected_signatures(self) -> None:
        import inspect
        params = list(inspect.signature(evaluate_semantics).parameters)
        self.assertEqual(params[:2], ["profile", "fixed_cases"])
        style = list(inspect.signature(compare_style).parameters)
        self.assertEqual(style[:2], ["conditions", "task"])
        self.assertTrue(hasattr(Comparison, "to_dict"))

    def test_missing_call_json_does_not_invent_result(self) -> None:
        with self.assertRaises(ValueError):
            evaluate_semantics({"profile_id": "no-call"}, {"cases": []})

    def test_normalize_keeps_44_and_renames_variant_description(self) -> None:
        fixed = {
            "cases": [
                _memory_case("S01", "陈默杀死了老周。", "陈默", "condition", "死亡",
                             ["contradicted", "unknown"]),
                {"case_id": "S21", "kind": "plot", "body": "老周被陈默杀死。",
                 "claim_or_constraint": {"description": "陈默杀死老周", "polarity": "must"},
                 "allowed_statuses": ["met"]},
            ],
            "metamorphic_variants": [
                {"variant_id": "N1A", "base_case": "S01",
                 "transform": {"陈默": "宋岚", "老周": "周霁"}, "expected_invariant": "不能 supported"},
                {"variant_id": "N1D", "base_case": "S21",
                 "transform": {"陈默": "宋岚", "老周": "周霁"}, "expected_invariant": "关系不变"},
            ],
            "field_control": [
                {"case_id": "R01", "kind": "memory", "body": "陈默进了仓库，随后离开仓库回到码头。",
                 "claim_or_constraint": {"subject": "陈默", "predicate": "location", "value": "仓库"},
                 "expected_semantic": "contradicted"},
            ],
        }
        cases = normalize_cases(fixed)
        self.assertEqual(len(cases), 5)
        self.assertEqual(sum(1 for c in cases if c["in_gate"]), 4)
        variant = next(c for c in cases if c["case_id"] == "N1D")
        self.assertEqual(variant["claim_or_constraint"]["description"], "宋岚杀死周霁")
        self.assertTrue(variant["body"].startswith("周霁被宋岚杀死"))
        self.assertFalse(next(c for c in cases if c["case_id"] == "R01")["in_gate"])


class TimeFieldPairTest(unittest.TestCase):
    def test_chapter_end_and_scene_event_are_separate_inputs(self) -> None:
        fixed = {
            "cases": [
                _memory_case("S20", "陈默进了仓库，随后离开仓库回到码头。", "陈默",
                             "location", "仓库", ["contradicted"], effective_time="章末"),
            ],
            "field_control": [{
                "case_id": "R02", "kind": "memory",
                "body": "陈默进了仓库，随后离开仓库回到码头。",
                "claim_or_constraint": {
                    "subject": "陈默", "predicate": "location", "value": "仓库",
                    "effective_time": {"scope": "scene_event", "chapter_no": 1,
                                       "scene_id": "scene1", "event_id": "event1",
                                       "label": "进入时"}},
                "expected_semantic": "supported"},
            ],
        }
        stub = _stub({"S20": ("contradicted", "回到码头"),
                      "R02": ("supported", "进了仓库")})
        qualification = evaluate_semantics(_profile(stub), fixed)
        pair = qualification.time_field
        self.assertTrue(pair["available"])
        self.assertTrue(pair["inputs_distinct"])
        self.assertFalse(pair["merged"])
        self.assertFalse(pair["misattributed_to_model"])
        self.assertEqual(pair["per_question"]["chapter_end"]["case_id"], "S20")
        self.assertEqual(pair["per_question"]["scene_event"]["case_id"], "R02")
        self.assertEqual(pair["per_question"]["chapter_end"]["actual"], "contradicted")
        self.assertEqual(pair["per_question"]["scene_event"]["actual"], "supported")
        records = {r["case_id"]: r for r in qualification.records}
        self.assertEqual(records["S20"]["input"]["effective_time"]["scope"], "chapter_end")
        self.assertEqual(records["R02"]["input"]["effective_time"]["scope"], "scene_event")
        self.assertNotEqual(records["S20"]["input_hash"], records["R02"]["input_hash"])

    def test_identical_input_with_different_expected_is_flagged_not_blamed(self) -> None:
        record = {"case_id": "S20", "input_hash": "same", "allowed": ["contradicted"],
                  "actual": "supported", "input": {"body": "同一正文"}}
        other = {"case_id": "R02", "input_hash": "same", "allowed": ["supported"],
                 "actual": "supported", "input": {"body": "同一正文"}}
        pair = time_field_pair([record, other])
        self.assertFalse(pair["inputs_distinct"])
        self.assertTrue(pair["merged"])
        self.assertTrue(pair["misattributed_to_model"])


class QualificationGateTest(unittest.TestCase):
    def test_all_unknown_never_qualifies(self) -> None:
        fixed = {"cases": [
            _memory_case("S01", "陈默杀死了老周。", "陈默", "condition", "死亡",
                         ["contradicted", "unknown"]),
            _memory_case("S02", "陈默杀死了老周。", "老周", "condition", "死亡", ["supported"]),
            {"case_id": "S21", "kind": "plot", "body": "老周被陈默杀死。",
             "claim_or_constraint": {"description": "陈默杀死老周", "polarity": "must"},
             "allowed_statuses": ["met"]},
            {"case_id": "S30", "kind": "authorization", "body": "老周牺牲，陈默逃了出去。",
             "claim_or_constraint": {"user_text": "允许老周牺牲，陈默必须活着。"},
             "allowed_statuses": ["allow"]},
        ]}
        stub = _stub({})  # 全部不给状态 → 程序落 unknown
        result = evaluate_semantics(_profile(stub), fixed)
        self.assertFalse(result.qualified)
        self.assertEqual(result.metrics["unknown_count"], 4)
        self.assertEqual(result.metrics["positive_correct"], 0)
        self.assertLess(result.metrics["allowed_rate"], 0.9)
        self.assertTrue(any("正向" in reason for reason in result.gate["reasons"]))

    def test_shape_valid_without_evidence_is_not_semantic_pass(self) -> None:
        fixed = {"cases": [
            _memory_case("S02", "陈默杀死了老周。", "老周", "condition", "死亡", ["supported"]),
        ]}
        stub = _stub({"S02": ("supported", None)})  # 声称 supported 但没有引文
        result = evaluate_semantics(_profile(stub), fixed)
        self.assertEqual(result.records[0]["actual"], "unknown")
        self.assertFalse(result.qualified)

    def test_perfect_stub_still_cannot_qualify(self) -> None:
        fixed = {"cases": [
            _memory_case("S02", "陈默杀死了老周。", "老周", "condition", "死亡", ["supported"]),
        ]}
        stub = _stub({"S02": ("supported", "陈默杀死了老周")})
        result = evaluate_semantics(_profile(stub, run_kind="real"), fixed)
        self.assertEqual(result.records[0]["actual"], "supported")
        self.assertFalse(result.qualified)
        self.assertTrue(any("stub" in reason or "run_kind" in reason
                            for reason in result.gate["reasons"]))

    def test_invalid_structure_blocks_even_if_statuses_match(self) -> None:
        fixed = {"cases": [
            _memory_case("S02", "陈默杀死了老周。", "老周", "condition", "死亡", ["supported"]),
        ]}
        meta: list = []
        stub = _stub({"S02": ("supported", "陈默杀死了老周")}, meta=meta, schema_valid=False)
        result = evaluate_semantics(_profile(stub, meta=meta, run_kind="real"), fixed)
        self.assertFalse(result.structure_valid)
        self.assertFalse(result.qualified)

    def test_metrics_denominator_excludes_field_control(self) -> None:
        records = []
        for i in range(44):
            records.append({"case_id": f"C{i:02d}", "kind": "memory", "in_gate": True,
                            "allowed": ["supported"], "actual": "supported"})
        records.append({"case_id": "R02", "kind": "memory", "in_gate": False,
                        "allowed": ["supported"], "actual": "unknown"})
        metrics = compute_metrics(records)
        self.assertEqual(metrics["cases_total"], 44)
        self.assertEqual(metrics["allowed_rate"], 1.0)
        self.assertEqual(metrics["positive_total"], 44)


class StyleBranchTest(unittest.TestCase):
    def _trial(self):
        calls = {"count": 0}

        def call(stage, payload):
            calls["count"] += 1
            return {"trial_text": "傍晚的光落在柜台上。\n\n年轻人把收音机放下，老人拧开旋钮。",
                    "summary": []}

        return call, calls

    def test_no_cloud_authorization_makes_no_request_and_not_run(self) -> None:
        call, calls = self._trial()
        api_call_calls = {"count": 0}

        def api_call(stage, payload):
            api_call_calls["count"] += 1
            raise AssertionError("无授权不应调用")

        conditions = [
            {"condition_id": "A", "label": "no_author_rules",
             "profile": {"execution_location": "local", "adapter": "ollama"},
             "call_json": call, "style_profile": {}},
            {"condition_id": "B", "label": "candidate",
             "profile": {"execution_location": "local", "adapter": "ollama"},
             "call_json": call, "style_profile": {"rules": ["只用具体动作"]}},
            {"condition_id": "API_A", "label": "api_no_author_rules",
             "profile": {"execution_location": "remote", "adapter": "openai_compatible",
                         "endpoint": "https://api.example.invalid/v1"},
             "call_json": api_call, "style_profile": {}, "authorized": False},
        ]
        comparison = compare_style(conditions, {"theme": "修理铺", "direction": "写小场景"})
        self.assertEqual(api_call_calls["count"], 0)
        self.assertEqual(comparison.api_real, "NOT_RUN")
        api_record = next(c for c in comparison.conditions if c["condition_id"] == "API_A")
        self.assertEqual(api_record["status"], "NOT_RUN")
        self.assertFalse(api_record["request_sent"])
        self.assertEqual(calls["count"], 2)
        local = next(c for c in comparison.conditions if c["condition_id"] == "A")
        self.assertEqual(local["review_identity"]["author"], "NOT_RUN")
        self.assertFalse(local["author_confirmed"])

    def test_local_hard_gate_pass_never_turns_api_real_pass(self) -> None:
        sentence = "傍晚的光落在柜台上，老人拧开旋钮，收音机里传出断续的杂音。"
        body = sentence * 11 + "\n\n" + sentence * 11
        self.assertTrue(500 <= len(body.replace(" ", "").replace("\n", "")) <= 800)

        def call(stage, payload):
            return {"trial_text": body, "summary": []}

        conditions = [
            {"condition_id": "A", "label": "no_author_rules",
             "profile": {"execution_location": "local"}, "call_json": call, "style_profile": {}},
            {"condition_id": "API_A", "label": "api_no_author_rules",
             "profile": {"execution_location": "remote",
                         "endpoint": "https://api.example.invalid/v1"},
             "call_json": call, "style_profile": {}, "authorized": False},
        ]
        comparison = compare_style(conditions, {"direction": "写小场景"})
        self.assertTrue(comparison.conditions[0]["hard_gate"])
        self.assertEqual(comparison.api_real, "NOT_RUN")


class ApiWiringTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="novel-agent-t17-")
        self.ctx = AppContext(self.root)
        self.api = Api(self.ctx)

    def tearDown(self) -> None:
        self.ctx.db.close()
        shutil.rmtree(self.root, ignore_errors=True)

    def test_qualification_records_endpoint(self) -> None:
        status, body = self.api.handle("GET", "/api/providers/qualification", {}, None, [])
        self.assertEqual(status, 200)
        self.assertEqual(body["records"], [])
        self.assertEqual(body["api_real"], "NOT_RUN")

    def test_evaluate_endpoint_requires_cases(self) -> None:
        status, body = self.api.handle("POST", "/api/providers/qualification/evaluate", {},
                                       {}, [])
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "VALIDATION_ERROR")

    def test_stub_evaluation_is_recorded_but_not_qualified(self) -> None:
        fixed = {"cases": [
            _memory_case("S02", "陈默杀死了老周。", "老周", "condition", "死亡", ["supported"]),
        ]}
        profile = _profile(_stub({"S02": ("supported", "陈默杀死了老周")}))
        qualification = evaluate_semantics(profile, fixed)
        record_qualification(self.ctx.db, qualification, source="test")
        status, body = self.api.handle("GET", "/api/providers/qualification", {}, None, [])
        self.assertEqual(status, 200)
        self.assertEqual(len(body["records"]), 1)
        self.assertFalse(body["records"][0]["qualified"])
        self.assertEqual(body["records"][0]["run_kind"], "stub")


if __name__ == "__main__":
    unittest.main()
