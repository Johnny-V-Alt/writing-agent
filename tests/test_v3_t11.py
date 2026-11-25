"""v3.0 T11：确定性的正文污染检查与固定字数口径。

覆盖：
- C1 readability.json 污染样本必须失败，引用“补充细节”的正常对白不误删；
- C2 字数只按 unicode_nonspace_v1 统计，2829 不是算法口径；
- C3 无污染正文正常通过；
- 正负例与 span 一致性。
"""
from __future__ import annotations

import inspect
import json
import os
import unittest
from pathlib import Path

from app.story import readability
from app.story.checks import program_checks
from app.story.readability import (COUNT_POLICY, COUNT_POLICY_NOTE,
                                   check_text_artifacts, count_body)
from app.util import count_han, count_unicode_nonspace

PACK_DATA = Path(os.environ.get(
    "NOVEL_AGENT_V3_TASKS_DATA",
    r"C:\Users\ASUS\Documents\Trae-CN\default\_inspect_v3\tests-data"))

TITLE = "第3章 收音机"
CLEAN_BODY = ("学徒把收音机放到柜台上，先擦了一遍外壳。\n\n"
              "“你还需要我补充细节吗？”顾客问。学徒指了指单据：“只差送修日期。”"
              "顾客写下日期，两份记录终于对上。\n\n"
              "关灯前，学徒在柜台下留了一枚硬币，留待明天再说。")


def _fixtures() -> list[dict]:
    data = json.loads((PACK_DATA / "readability.json").read_text(encoding="utf-8"))
    return list(data["tests"])


def _artifact_types(findings: list[dict]) -> list[str]:
    return [str(f.get("artifact_type") or "") for f in findings]


def _assert_spans(testcase: unittest.TestCase, body: str, findings: list[dict]) -> None:
    for finding in findings:
        testcase.assertTrue(finding["evidence"], f"{finding['finding_id']} 缺少证据")
        for ev in finding["evidence"]:
            start, end = ev["start"], ev["end"]
            testcase.assertGreater(end, start)
            testcase.assertEqual(body[start:end], ev["text"])
            testcase.assertEqual(ev["text"], body[start:end])


class ReadabilityFixtureTest(unittest.TestCase):
    """T11.C1：固定污染样本失败；正常对白对照不误删。"""

    def setUp(self) -> None:
        self.items = {item["id"]: item for item in _fixtures()}

    def test_q03_editorial_and_self_commentary_fail(self) -> None:
        body = self.items["Q03"]["body"]
        result = check_text_artifacts(body)
        types = set(_artifact_types(result["findings"]))
        self.assertIn("editorial_meta", types)
        self.assertIn("self_commentary", types)
        self.assertFalse(result["ok"])
        _assert_spans(self, body, result["findings"])
        # 命中必须指向正文中的真实片段
        self.assertTrue(any("补充细节" in ev["text"]
                            for f in result["findings"] for ev in f["evidence"]))
        self.assertFalse(any(f["suggested_minimal_fix"] in ("删除非正文内容", "删除括号")
                             for f in result["findings"]))
        report = program_checks(body=body, title=TITLE, brief={"must_happen": [],
                                                              "must_not_happen": []},
                                user_text="", authorized_types=[], chapter_policy={})
        self.assertEqual(report["dimensions"]["format"], "fail")
        self.assertTrue(any(f.get("artifact_type") == "editorial_meta"
                            for f in report["findings"]))

    def test_q04_dialogue_about_details_is_not_deleted(self) -> None:
        body = self.items["Q04"]["body"]
        result = check_text_artifacts(body)
        self.assertEqual(result["findings"], [])
        self.assertTrue(result["ok"])
        self.assertEqual(body.count("你还需要我补充细节吗"), 1)
        self.assertEqual(body, self.items["Q04"]["body"])
        report = program_checks(body=body, title=TITLE, brief={"must_happen": [],
                                                              "must_not_happen": []},
                                user_text="", authorized_types=[], chapter_policy={})
        self.assertEqual(report["dimensions"]["format"], "pass")
        self.assertFalse(any(f["category"] == "format" and f["severity"] == "hard"
                             for f in report["findings"]))

    def test_semantic_cases_do_not_get_artifact_false_positives(self) -> None:
        """Q01/Q02/Q05/Q06 的语义问题归 T12；T11 不应把它们误判为编辑污染。"""
        for key in ("Q01", "Q02", "Q05", "Q06"):
            body = self.items[key]["body"]
            result = check_text_artifacts(body)
            self.assertEqual(result["findings"], [], key)

    def test_all_fixture_spans_are_consistent(self) -> None:
        for item in self.items.values():
            result = check_text_artifacts(item["body"])
            _assert_spans(self, item["body"], result["findings"])


class CountPolicyTest(unittest.TestCase):
    """T11.C2：固定 unicode_nonspace 口径；2829 不是算法依据。"""

    def test_count_follows_unicode_nonspace_policy(self) -> None:
        body = "第一段  　结尾\n\n第二段。 abc"
        counts = count_body(body)
        self.assertEqual(counts["count_policy"], COUNT_POLICY)
        self.assertEqual(counts["body_char_count"], count_unicode_nonspace(body))
        self.assertEqual(counts["han_char_count"], count_han(body))
        report = program_checks(body=body, title=TITLE,
                                brief={"must_happen": [], "must_not_happen": []},
                                user_text="", authorized_types=[], chapter_policy={})
        self.assertEqual(report["counts"], counts)

    def test_2829_is_observed_value_not_algorithm(self) -> None:
        self.assertNotIn("2829", inspect.getsource(count_body))
        self.assertIn("2829", COUNT_POLICY_NOTE)
        self.assertIn("不作为", COUNT_POLICY_NOTE)
        body = ("字" * 2000) + (" " * 37) + ("字" * 829)
        counts = count_body(body)
        self.assertEqual(counts["body_char_count"], count_unicode_nonspace(body))
        self.assertEqual(counts["body_char_count"], 2829)
        # 下一个字数不会被 2829 归为问题或通过
        self.assertEqual(count_body("字" * 2830)["body_char_count"], 2830)


class CleanBodyTest(unittest.TestCase):
    """T11.C3：不存在问题时正常 pass。"""

    def test_clean_body_passes(self) -> None:
        result = check_text_artifacts(CLEAN_BODY)
        self.assertEqual(result["findings"], [])
        self.assertTrue(result["ok"])
        report = program_checks(body=CLEAN_BODY, title=TITLE,
                                brief={"must_happen": [], "must_not_happen": []},
                                user_text="", authorized_types=[], chapter_policy={})
        self.assertEqual(report["dimensions"]["format"], "pass")
        self.assertFalse(any(f["category"] == "format" and f["severity"] == "hard"
                             for f in report["findings"]))


class PositiveNegativeTest(unittest.TestCase):
    """T11 必须产物：程序可读性正负例与 span 一致性。"""

    def test_markdown_outline_and_placeholders_fail_with_spans(self) -> None:
        body = ("## 场景二：核对记录\n\n"
                "- 情节：发现缺页\n\n"
                "学徒翻到缺页那一张。（待补充）\n\n"
                "TODO：补写老板的反应")
        result = check_text_artifacts(body)
        types = set(_artifact_types(result["findings"]))
        self.assertIn("outline_markup", types)
        self.assertIn("placeholder", types)
        _assert_spans(self, body, result["findings"])

    def test_exact_duplicate_paragraph_is_program_finding(self) -> None:
        para = "学徒把缺页那一张摊平，用镇纸压住了纸角，然后照着记录逐行核对。"
        body = f"{para}\n\n{para}\n\n老板推门进来，问单据对上没有。"
        result = check_text_artifacts(body)
        dup = [f for f in result["findings"] if f.get("artifact_type") == "duplicate_paragraph"]
        self.assertEqual(len(dup), 1)
        self.assertEqual(dup[0]["category"], "progress")
        self.assertEqual(dup[0]["evidence"][0]["start"], body.rfind(para))
        _assert_spans(self, body, result["findings"])
        report = program_checks(body=body, title=TITLE,
                                brief={"must_happen": [], "must_not_happen": []},
                                user_text="", authorized_types=[], chapter_policy={})
        self.assertEqual(report["dimensions"]["progress"], "fail")

    def test_chapter_heading_in_body_fails(self) -> None:
        body = "第4章 缺页\n\n学徒把缺页那一张摊平，照着记录逐行核对。"
        result = check_text_artifacts(body)
        self.assertTrue(any(f.get("artifact_type") == "chapter_heading"
                            for f in result["findings"]))
        _assert_spans(self, body, result["findings"])

    def test_narrative_mention_of_detail_is_not_meta(self) -> None:
        body = "学徒补充了一些细节，又把单据折好放回抽屉。\n\n他停了一下，没有再说。"
        result = check_text_artifacts(body)
        self.assertEqual(result["findings"], [])


if __name__ == "__main__":
    unittest.main()
