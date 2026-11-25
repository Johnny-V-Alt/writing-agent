from __future__ import annotations

import tempfile
import shutil
import unittest

from app.config import AppContext
from app.errors import AppError
from app.prompts import build_messages
from app.story.workflow import ChapterWorkflow
from app.style.service import StyleService, _learning_status

SAMPLE = (
    "第1章 雨夜\n\n雨从傍晚下到深夜，楼道的灯忽明忽暗。陈默站在门口，先敲门，又退开半步。\n\n"
    "“你找谁？”门里有人问，声音压得很低。\n\n“老周让我来。”陈默把手里的信封抬了抬，没有递过去。\n\n"
    "门开了一条缝。对方只看了一眼信封，就把门重新关上。陈默没有走，靠在墙边数着雨声。\n\n"
    "第2章 码头\n\n码头的风比城里硬。陈默沿着水线走到第三排仓库，看见门缝里有光。\n\n"
    "他没有直接推门，而是绕到侧面，先听了半分钟。里面有人在搬箱子，脚步杂乱。\n"
)


def _profile(pov: str = "first", rule_origin: str = "generic_fallback",
             status: str = "unlearned") -> dict:
    return {
        "version": 3,
        "_snapshot_id": "ss-test",
        "_generation_id": "idx-test",
        "_profile_version": 3,
        "pov_analysis": {"pov": pov},
        "core_rules": [{
            "rule_id": "r-pov", "dimension": "pov",
            "instruction": f"沿用样文视角（{pov}），不擅自切换",
            "applies_when": "全章", "evidence_status": status,
            "origin": rule_origin, "evidence": [],
        }, {
            "rule_id": "r-rhythm", "dimension": "rhythm",
            "instruction": "短句推进，动作具体",
            "applies_when": "全章", "evidence_status": status,
            "origin": rule_origin, "evidence": [],
        }],
        "substyles": [{
            "substyle_id": "sub-dialogue-first",
            "applicability": {"functions": ["dialogue"], "pov": ["first"], "tones": ["克制"]},
            "rules": [{"rule_id": "sub-r1", "dimension": "dialogue",
                       "instruction": "台词之间用动作承接", "evidence_status": "unlearned",
                       "origin": "sample_inference", "evidence": []}],
        }, {
            "substyle_id": "sub-action-third",
            "applicability": {"functions": ["action"], "pov": ["third_limited"], "tones": ["紧张"]},
            "rules": [{"rule_id": "sub-r2", "dimension": "rhythm",
                       "instruction": "动作句短，因果靠先后动作", "evidence_status": "single_source",
                       "origin": "sample_inference", "evidence": []}],
        }],
    }


class SceneStyleMapTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="novel-agent-map-")
        self.ctx = AppContext(self.root)
        self.style = StyleService(self.ctx)
        self.workflow = ChapterWorkflow(self.ctx)

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def test_book_pov_overrides_plan_and_filters_substyle(self) -> None:
        scene = {"scene_id": "sc-1", "functions": ["dialogue"], "pov": "first", "tone": ["克制"]}
        item = self.style.adapt_style("third_limited", scene, _profile(pov="first"), [])
        self.assertEqual(item["effective_pov"], "third_limited")
        self.assertTrue(any("计划自报视角 first" in x for x in item["exclusions"]))
        self.assertTrue(any("sub-dialogue-first" in x for x in item["exclusions"]))
        rule = next(r for r in item["rules"] if r["rule_id"] == "r-pov")
        self.assertIn("third_limited", rule["instruction"])
        self.assertNotIn("sub-dialogue-first", item["substyle_ids"])

    def test_scene_scope_changes_rules(self) -> None:
        action = self.style.adapt_style(
            "third_limited", {"scene_id": "sc-1", "functions": ["action"], "pov": "third_limited"},
            _profile(pov="third_limited"), [])
        dialogue = self.style.adapt_style(
            "third_limited", {"scene_id": "sc-2", "functions": ["dialogue"], "pov": "third_limited"},
            _profile(pov="third_limited"), [])
        self.assertIn("sub-action-third", action["substyle_ids"])
        self.assertNotIn("sub-action-third", dialogue["substyle_ids"])
        self.assertNotEqual(action["active_rule_ids"], dialogue["active_rule_ids"])

    def test_technique_only_is_kept(self) -> None:
        scene = {"scene_id": "sc-1", "functions": ["transition"], "pov": "third_limited"}
        ref = {"chunk_id": "chk-1", "target_scene_ids": ["sc-1"], "excerpt": None,
               "technique_notes": ["以动作承接对白，不在段末解释情绪"],
               "fingerprint_ref": "hash-1", "match_reason": "脱实体风险高"}
        item = self.style.adapt_style("third_limited", scene, _profile(pov="third_limited"), [ref])
        self.assertEqual(item["reference_modes"][0]["mode"], "technique_only")
        tech = [r for r in item["rules"] if r["origin"] == "technique_only"]
        self.assertTrue(tech and tech[0]["instruction"])

    def test_zero_match_does_not_default_to_primary(self) -> None:
        # 目标场景无任何子风格匹配时，不得把主要子风格强塞进来
        scene = {"scene_id": "sc-1", "functions": ["transition"], "pov": "first"}
        item = self.style.adapt_style("first", scene, _profile(pov="first"), [])
        self.assertEqual(item["substyle_ids"], [])

    def test_rule_text_reaches_messages_and_gate_rejects_ids_only(self) -> None:
        scene = {"scene_id": "sc-1", "functions": ["action"], "pov": "third_limited"}
        item = self.style.adapt_style("third_limited", scene, _profile(pov="third_limited"), [])
        maps = ChapterWorkflow._style_map_for_prompt([item])
        messages = build_messages("draft", {"plan": {}, "scene_style_map": maps})
        text = "\n".join(str(m.get("content") or "") for m in messages)
        for rule in maps[0]["rules"]:
            self.assertIn(rule["instruction"], text)
        job = {"job_id": "job-x", "book_id": "bk-x"}
        self.workflow._audit_style_consumption("draft", {"scene_style_map": maps}, messages, job)
        with self.assertRaises(AppError) as ctx:
            self.workflow._audit_style_consumption(
                "draft", {"scene_style_map": maps}, [{"role": "user", "content": "只有ID"}], job)
        self.assertEqual(ctx.exception.code, "STYLE_RULES_NOT_CONSUMED")
        tampered = [{**maps[0], "rules_hash": "0" * 64}]
        with self.assertRaises(AppError) as ctx2:
            self.workflow._audit_style_consumption(
                "draft", {"scene_style_map": tampered}, messages, job)
        self.assertEqual(ctx2.exception.code, "STYLE_MAP_INVALID")

    def test_fallback_profile_cannot_claim_learned(self) -> None:
        status, reasons = _learning_status(_profile())
        self.assertEqual(status, "unlearned")
        self.assertTrue(any("AUTHOR_STYLE_LEARNED" in r for r in reasons))

    def test_candidate_with_fallback_rules_is_unlearned(self) -> None:
        from app.story.memory import StoryMemory
        memory = StoryMemory(self.ctx)
        created = memory.create_book("现代悬疑长篇，主角刑警陈默，沿海小城，不要写超自然。", "雨夜码头")
        book_id = created["book"]["book_id"]
        self.style.import_source(book_id, "sample.txt", SAMPLE.encode("utf-8"))
        self.style.rebuild_candidate(book_id)
        status = self.style.status(book_id)
        self.assertNotEqual(status["learning_status"], "AUTHOR_STYLE_LEARNED")
        self.assertTrue(status["learning_reasons"])

    def test_same_chapter_map_does_not_drift(self) -> None:
        from app.story.memory import StoryMemory
        memory = StoryMemory(self.ctx)
        created = memory.create_book("现代悬疑长篇，主角刑警陈默，沿海小城，不要写超自然。", "雨夜码头")
        book_id = created["book"]["book_id"]
        self.style.import_source(book_id, "sample.txt", SAMPLE.encode("utf-8"))
        candidate = self.style.rebuild_candidate(book_id)
        trial = self.style.trial_write(book_id)
        snapshot = self.style.confirm(book_id, trial["profile_version"], trial["trial_id"],
                                      "op-confirm", candidate["profile"]["content_hash"])
        book = self.ctx.db.q1("SELECT * FROM books WHERE book_id=?", (book_id,))
        job = {"job_id": "job-map", "book_id": book_id,
               "style_snapshot_id": snapshot["snapshot"]["snapshot_id"]}
        cp = {"plan": {"scenes": [{"scene_id": "sc-1", "functions": ["action"],
                                   "pov": "third_limited", "tone": ["紧张"]}]},
              "style_pack": {"references": []}}
        first = self.workflow._scene_style_maps(book, cp, job)
        self.style.record_feedback(book_id, "以后都少用比喻", scope="long_term", chapter_no=1)
        self.style.rebuild_candidate(book_id)
        second = self.workflow._scene_style_maps(book, cp, job)
        self.assertEqual(first, second)
        self.assertEqual(cp["scene_style_map"], first)


if __name__ == "__main__":
    unittest.main()
