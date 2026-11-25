"""v3.0 T12：语义推进、人物漂移与章级可读性复核。

覆盖：
- C1 不同措辞的重复初次到访失败；回忆/合理返回通过；
- C2 无因换角色与临时亲属关系必须发现；
- C3 够字数无推进不通过；短但有真实变化可按理由通过；
- 模型只能补充可定位证据的问题，不能覆盖程序硬错误；格式最多修复一次。
"""
from __future__ import annotations

import json
import os
import unittest
from pathlib import Path

from app.errors import AppError
from app.story.readability import (NO_PROGRESS_MIN_CHARS, READABILITY_PROMPT_VERSION,
                                   review_chapter)
from app.util import count_unicode_nonspace

PACK_DATA = Path(os.environ.get(
    "NOVEL_AGENT_V3_TASKS_DATA",
    r"C:\Users\ASUS\Documents\Trae-CN\default\_inspect_v3\tests-data"))

BRIEF = {"must_happen": [{"constraint_id": "mh-01", "description": "顾客到店询问收音机"}],
         "must_not_happen": []}


def _scene(scene_id: str, body: str, observed: dict | None = None) -> dict:
    return {"scene_id": scene_id, "body": body, "observed_end_state": observed or {}}


def _ledger(scene_id: str, *, status: str = "done", events: list[dict] | None = None,
            knowledge: list[str] | None = None) -> list[dict]:
    return [{"scene_id": scene_id, "status": status,
             "completed_events": events or [], "knowledge_changes": knowledge or []}]


def _findings(report: dict) -> list[dict]:
    return report["findings"]


def _kinds(report: dict) -> list[str]:
    return [str(f.get("check_kind") or "") for f in _findings(report)]


def _assert_evidence(testcase: unittest.TestCase, scenes: list[dict], report: dict) -> None:
    bodies = {s["scene_id"]: s["body"] for s in scenes}
    for finding in _findings(report):
        for ev in finding["evidence"]:
            body = bodies.get(str(ev.get("scene_id")) or "")
            testcase.assertIsNotNone(body)
            testcase.assertGreater(ev["end"], ev["start"])
            testcase.assertEqual(body[ev["start"]:ev["end"]], ev["text"])


class EventResetTest(unittest.TestCase):
    """T12.C1：不同措辞的多次初次到访失败；回忆与合理返回通过。"""

    def test_three_reworded_first_visits_fail(self) -> None:
        scenes = [
            _scene("sc-01", "顾客推门进来，问收音机修好了没有。学徒核对单据。"),
            _scene("sc-02", "顾客第一次来到店里，又问了同一台收音机。"),
            _scene("sc-03", "顾客初次走进店里，指着柜台上的收音机。"),
        ]
        report = review_chapter(scenes, [], BRIEF, {"characters": [{"name": "学徒"}]})
        self.assertIn("event_reset", _kinds(report))
        self.assertEqual(report["dimensions"]["continuity"], "fail")
        self.assertFalse(report["passed"])
        self.assertTrue(any(i in ("mh-01",) or i == "sc-03"
                            for f in _findings(report) if f["check_kind"] == "event_reset"
                            for i in f["constraint_or_memory_ids"]))
        _assert_evidence(self, scenes, report)

    def test_recall_of_first_visit_is_not_reset(self) -> None:
        scenes = [_scene("sc-01", "学徒想起第一次来店里的时候，顾客也是这样问收音机。"
                                  "学徒翻到旧单据，写下日期，把收音机推回去。")]
        report = review_chapter(scenes, [], BRIEF, {"characters": [{"name": "学徒"}]})
        self.assertNotIn("event_reset", _kinds(report))
        self.assertEqual(report["dimensions"]["continuity"], "pass")
        self.assertTrue(report["passed"])

    def test_reasonable_return_after_leaving_passes(self) -> None:
        scenes = [_scene("sc-01", "顾客离开去车里取单据。十分钟后，他回到店里，"
                                  "把单据递给学徒，写下日期。")]
        report = review_chapter(scenes, [], BRIEF, {"characters": [{"name": "学徒"}]})
        self.assertNotIn("event_reset", _kinds(report))
        self.assertEqual(report["dimensions"]["continuity"], "pass")
        self.assertTrue(report["passed"])


class CharacterDriftTest(unittest.TestCase):
    """T12.C2：无因换角色或临时亲属关系必须发现。"""

    def test_role_swap_across_scenes_is_detected(self) -> None:
        scenes = [
            _scene("sc-01", "学徒在柜台后整理零件，把螺丝按大小排好。"),
            _scene("sc-02", "学生把零件摆在柜台上，又低头看单据。"),
            _scene("sc-03", "服务员端来一杯水，放在柜台边。"),
        ]
        report = review_chapter(scenes, [], BRIEF, {"characters": [{"name": "学徒"}]})
        self.assertIn("character_drift", _kinds(report))
        self.assertEqual(report["dimensions"]["character"], "fail")
        self.assertFalse(report["passed"])
        _assert_evidence(self, scenes, report)

    def test_boss_becomes_father_relation_is_detected(self) -> None:
        body = ("老板赵师傅不认识顾客。学徒在一旁整理零件。\n\n"
                "没有新人物到场，叙述忽然称顾客为赵师傅的父亲，两人商量起了家事。")
        scenes = [_scene("sc-01", body)]
        report = review_chapter(scenes, [], BRIEF,
                                {"characters": [{"name": "学徒"}, {"name": "赵师傅"}]})
        self.assertIn("relationship_drift", _kinds(report))
        self.assertEqual(report["dimensions"]["character"], "fail")
        self.assertFalse(report["passed"])
        _assert_evidence(self, scenes, report)

    def test_registered_roles_pass(self) -> None:
        scenes = [_scene("sc-01", "学徒把修好的收音机交给老板，老板写下日期收进抽屉。")]
        report = review_chapter(scenes, [], BRIEF,
                                {"characters": [{"name": "学徒"}, {"name": "老板"}]})
        self.assertNotIn("character_drift", _kinds(report))
        self.assertNotIn("relationship_drift", _kinds(report))
        self.assertEqual(report["dimensions"]["character"], "pass")
        self.assertTrue(report["passed"])


class ProgressTest(unittest.TestCase):
    """T12.C3：够字数却无推进不能 pass；短但有真实变化可按理由处理。"""

    def test_enough_words_without_progress_fails(self) -> None:
        body = ("灯很暗，气氛很紧张。未知的秘密仿佛即将揭晓。每个人都感到不安。\n\n"
                "空气更加紧张，秘密更近了，所有人依旧不安，窗外的雨一直没有停。")
        self.assertGreater(count_unicode_nonspace(body), NO_PROGRESS_MIN_CHARS)
        scenes = [_scene("sc-01", body)]
        report = review_chapter(scenes, [], BRIEF, {"characters": [{"name": "学徒"}]})
        self.assertIn("no_progress", _kinds(report))
        self.assertEqual(report["dimensions"]["progress"], "fail")
        self.assertFalse(report["passed"])
        _assert_evidence(self, scenes, report)

    def test_short_body_with_real_change_passes_by_reason(self) -> None:
        scenes = [_scene("sc-01", "学徒把修好的收音机递给顾客。")]
        report = review_chapter(scenes, _ledger("sc-01", events=[{
            "event_type": "visit", "subject_id": "顾客", "scene_id": "sc-01",
            "evidence": []}]), BRIEF, {"characters": [{"name": "学徒"}]})
        self.assertEqual(report["dimensions"]["progress"], "pass")
        self.assertTrue(any("按理由通过" in note for note in report["notes"]))
        self.assertTrue(report["passed"])

    def test_short_body_without_change_is_unknown(self) -> None:
        scenes = [_scene("sc-01", "灯还亮着。")]
        report = review_chapter(scenes, [], BRIEF, {"characters": [{"name": "学徒"}]})
        self.assertEqual(report["dimensions"]["progress"], "unknown")
        self.assertFalse(report["passed"])


class ModelReviewTest(unittest.TestCase):
    """模型只补充证据问题；不能覆盖程序硬错误；格式最多修复一次。"""

    def _reset_scenes(self) -> list[dict]:
        return [
            _scene("sc-01", "顾客推门进来，问收音机修好了没有。"),
            _scene("sc-02", "顾客初次走进店里，指着柜台上的收音机。"),
        ]

    def test_model_saying_author_like_cannot_clear_program_reset(self) -> None:
        calls: list[dict] = []

        def fake(payload: dict) -> dict:
            calls.append(payload)
            return {"findings": [], "dimensions": {"continuity": "pass", "progress": "pass"},
                    "note": "很像作者"}

        report = review_chapter(self._reset_scenes(), [], BRIEF,
                                {"characters": [{"name": "学徒"}], "model_id": "stub-reader-v1"},
                                model_review=fake)
        self.assertIn("event_reset", _kinds(report))
        self.assertEqual(report["dimensions"]["continuity"], "fail")
        self.assertFalse(report["passed"])
        self.assertTrue(report["model"]["used"])
        self.assertEqual(report["model"]["model_id"], "stub-reader-v1")
        self.assertEqual(report["model"]["prompt_version"], READABILITY_PROMPT_VERSION)
        self.assertEqual(calls[0]["prompt_version"], READABILITY_PROMPT_VERSION)
        self.assertIn("scenes", calls[0])
        self.assertIn("ledger", calls[0])
        self.assertIn("brief", calls[0])

    def test_model_finding_with_locatable_evidence_blocks(self) -> None:
        scenes = [_scene("sc-01", "学徒翻到旧单据，写下日期，把收音机推回去。")]
        quote = "学徒翻到旧单据"

        def fake(payload: dict) -> dict:
            return {"findings": [{"category": "progress", "severity": "hard",
                                  "evidence": [{"text": quote}],
                                  "explanation": "只有重复核对，没有新变化",
                                  "suggested_minimal_fix": "补一个改变信息的动作"}]}

        report = review_chapter(scenes, [], BRIEF,
                                {"characters": [{"name": "学徒"}], "model_id": "stub-reader-v1"},
                                model_review=fake)
        model_findings = [f for f in _findings(report) if f["checker"] == "model"]
        self.assertEqual(len(model_findings), 1)
        self.assertEqual(model_findings[0]["status"], "open")
        self.assertEqual(model_findings[0]["evidence"][0]["text"], quote)
        self.assertEqual(report["dimensions"]["progress"], "fail")
        self.assertFalse(report["passed"])

    def test_model_finding_without_evidence_is_unknown(self) -> None:
        scenes = [_scene("sc-01", "学徒翻到旧单据，写下日期，把收音机推回去。")]

        def fake(payload: dict) -> dict:
            return {"findings": [{"category": "continuity", "severity": "hard",
                                  "evidence": [{"text": "正文里没有这句话"}],
                                  "explanation": "位置漂移"}]}

        report = review_chapter(scenes, [], BRIEF,
                                {"characters": [{"name": "学徒"}], "model_id": "stub-reader-v1"},
                                model_review=fake)
        model_findings = [f for f in _findings(report) if f["checker"] == "model"]
        self.assertEqual(model_findings[0]["status"], "unknown")
        self.assertEqual(report["dimensions"]["continuity"], "unknown")
        self.assertFalse(report["passed"])

    def test_invalid_model_format_repairs_once_then_raises(self) -> None:
        scenes = [_scene("sc-01", "学徒翻到旧单据，写下日期。")]
        states = {"calls": 0}

        def repair_once(payload: dict) -> dict:
            states["calls"] += 1
            if states["calls"] == 1:
                return {"findings": {"bad": 1}}
            return {"findings": []}

        report = review_chapter(scenes, [], BRIEF,
                                {"characters": [{"name": "学徒"}], "model_id": "stub-reader-v1"},
                                model_review=repair_once)
        self.assertEqual(report["model"]["format_repairs"], 1)
        self.assertEqual(report["model"]["calls"], 2)

        def always_invalid(payload: dict) -> dict:
            return {"findings": {"bad": 1}}

        with self.assertRaises(AppError) as ctx:
            review_chapter(scenes, [], BRIEF,
                           {"characters": [{"name": "学徒"}], "model_id": "stub-reader-v1"},
                           model_review=always_invalid)
        self.assertEqual(ctx.exception.code, "MODEL_SCHEMA_INVALID")
        self.assertEqual(ctx.exception.stage, "quality_review")


class ReadabilityFixtureTest(unittest.TestCase):
    """固定病例：六个样本的实际结果、证据与模型/提示记录。"""

    def setUp(self) -> None:
        data = json.loads((PACK_DATA / "readability.json").read_text(encoding="utf-8"))
        self.items = {item["id"]: item for item in data["tests"]}
        self.memory = {"characters": [{"name": "学徒"}, {"name": "赵师傅"}],
                       "model_id": "fixture-review-v1"}

    def _report(self, key: str) -> dict:
        body = self.items[key]["body"]
        return review_chapter([_scene("sc-01", body)], [], BRIEF, self.memory)

    def test_fixture_expected_issues_are_captured(self) -> None:
        mapping = {"Q01": "event_reset", "Q03": "editorial_meta",
                   "Q05": "relationship_drift", "Q06": "no_progress"}
        captured = {key: set(_kinds(self._report(key))) for key in self.items}
        for key, expected in mapping.items():
            self.assertIn(expected, captured[key], key)
        self.assertEqual(captured["Q02"], set())
        self.assertEqual(captured["Q04"], set())
        self.assertTrue(any("self_commentary" in kinds for kinds in captured.values()))

    def test_fixture_spans_are_exact(self) -> None:
        for key, item in self.items.items():
            scenes = [_scene("sc-01", item["body"])]
            report = review_chapter(scenes, [], BRIEF, self.memory)
            _assert_evidence(self, scenes, report)


if __name__ == "__main__":
    unittest.main()
