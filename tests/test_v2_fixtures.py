"""v2 语义 fixtures 逐条执行：真实调用事实/剧情/授权判定，不 mock 判定函数。"""
from __future__ import annotations

import json
import os
import unittest

from app.story.checks import program_checks
from app.story.plot_semantics import evaluate_forbidden_plot, evaluate_plot
from app.story.semantics import claim_verdict

FIXTURE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "fixtures", "semantic-fixtures.json")
NAMES = ["陈默", "老周", "林舟", "赵青", "两人"]


class V2SemanticFixtureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        with open(FIXTURE_PATH, encoding="utf-8") as handle:
            cls.fixtures = json.load(handle)["fixtures"]

    def test_fact_fixtures(self) -> None:
        for fx in self.fixtures:
            if fx["kind"] != "fact":
                continue
            with self.subTest(fixture=fx["fixture_id"]):
                names = NAMES + [str(fx["claim"].get("subject") or "")]
                verdict = claim_verdict(fx["body"], fx["claim"], names)
                self.assertEqual(verdict["status"], fx["expected_status"],
                                 json.dumps(verdict, ensure_ascii=False))

    def test_plot_fixtures(self) -> None:
        for fx in self.fixtures:
            if fx["kind"] != "plot":
                continue
            with self.subTest(fixture=fx["fixture_id"]):
                description = fx["constraint"]["description"]
                forbidden = fx["constraint"].get("polarity") == "must_not_happen"
                verdict = ((evaluate_forbidden_plot if forbidden else evaluate_plot)
                           (fx["body"], description))
                self.assertEqual(verdict["status"], fx["expected_status"],
                                 json.dumps(verdict, ensure_ascii=False))

    def test_authorization_fixtures(self) -> None:
        policy = {"target_chars": 2500, "soft_min_chars": 2000, "soft_max_chars": 3000}
        for fx in self.fixtures:
            if fx["kind"] != "authorization":
                continue
            with self.subTest(fixture=fx["fixture_id"]):
                report = program_checks(
                    body=fx["final_body"], title="试写", brief={}, user_text=fx["user_text"],
                    authorized_types=set(), chapter_policy=policy)
                status = "allow" if report["dimensions"]["authorization"] == "pass" else "deny"
                self.assertEqual(status, fx["expected_status"],
                                 json.dumps(report["findings"], ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
