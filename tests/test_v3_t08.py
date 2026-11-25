from __future__ import annotations

import re
import shutil
import tempfile
import unittest
from unittest.mock import patch

from app import prompts
from app.config import AppContext
from app.errors import AppError
from app.prompts import build_messages
from app.story.workflow import ChapterWorkflow, style_map_for_prompt
from app.style.service import StyleService, resolve_scene_style
from app.util import json_dumps, json_loads, sha256_text

SAMPLE = (
    "第1章 雨夜\n\n雨从傍晚下到深夜，楼道的灯忽明忽暗。陈默站在门口，先敲门，又退开半步。\n\n"
    "“你找谁？”门里有人问，声音压得很低。\n\n“老周让我来。”陈默把手里的信封抬了抬，没有递过去。\n\n"
    "门开了一条缝。对方只看了一眼信封，就把门重新关上。陈默没有走，靠在墙边数着雨声。\n\n"
    "第2章 码头\n\n码头的风比城里硬。陈默沿着水线走到第三排仓库，看见门缝里有光。\n\n"
    "他没有直接推门，而是绕到侧面，先听了半分钟。里面有人在搬箱子，脚步杂乱。\n"
)


def _profile(pov: str = "third_limited") -> dict:
    return {
        "version": 3, "_snapshot_id": "ss-t08", "_generation_id": "idx-t08", "_profile_version": 3,
        "pov_analysis": {"pov": pov},
        "core_rules": [{
            "rule_id": "r-rhythm", "dimension": "rhythm",
            "instruction": "短句推进，动作具体", "applies_when": "全章",
            "evidence_status": "cross_source", "origin": "sample_inference",
            "evidence": [{"artifact_type": "sample", "artifact_id": "chk-core", "artifact_hash": "h"}],
        }],
        "substyles": [{
            "substyle_id": "sub-action-third",
            "applicability": {"functions": ["action"], "pov": ["third_limited"]},
            "rules": [{"rule_id": "sub-r2", "dimension": "rhythm",
                       "instruction": "动作句短，因果靠先后动作", "evidence_status": "single_source",
                       "origin": "sample_inference", "evidence": []}],
        }],
    }


def _ref(chunk_id: str, pov: str, excerpt: str | None, notes: list[str], scene_id: str = "sc-1") -> dict:
    return {"chunk_id": chunk_id, "target_scene_ids": [scene_id], "pov": pov,
            "excerpt": excerpt, "technique_notes": notes, "fingerprint_ref": f"fp-{chunk_id}",
            "match_reason": "视角/功能匹配"}


class StyleConsumptionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="novel-agent-t08-")
        self.ctx = AppContext(self.root)
        self.db = self.ctx.db
        self.db.set_config("generation", {**self.ctx.config_generation, "adapter": "mock",
                                          "mock_mode": "normal", "tested_context_tokens": 8192,
                                          "max_output_tokens": 2048})
        self.db.set_config("chapter", {**self.ctx.config_chapter, "target_chars": 1000,
                                       "soft_min_chars": 500, "soft_max_chars": 1400})
        from app.story.memory import StoryMemory
        self.memory = StoryMemory(self.ctx)
        self.style = StyleService(self.ctx)
        self.workflow = ChapterWorkflow(self.ctx)
        book = self.memory.create_book("现代悬疑长篇，主角刑警陈默，沿海小城。", "雨夜码头")
        self.book_id = book["book"]["book_id"]
        self.style.import_source(self.book_id, "sample.txt", SAMPLE.encode("utf-8"))
        candidate = self.style.rebuild_candidate(self.book_id)
        trial = self.style.trial_write(self.book_id)
        self.snapshot_id = self.style.confirm(
            self.book_id, trial["profile_version"], trial["trial_id"],
            "op-confirm", candidate["profile"]["content_hash"])["snapshot"]["snapshot_id"]
        self.book = self.memory.get_book(self.book_id)
        self.job = {"job_id": "job-t08", "book_id": self.book_id, "chapter_no": 1,
                    "request_id": "req-t08", "style_snapshot_id": self.snapshot_id}

    def tearDown(self) -> None:
        self.ctx.db.close()
        shutil.rmtree(self.root, ignore_errors=True)

    def _cp(self, scenes: list[dict], refs: list[dict], pov_request: dict | None = None) -> dict:
        return {"plan": {"scenes": scenes}, "style_pack": {"references": refs, "core_rules": []},
                "brief": {"must_happen": []}, "bundle": {}, "pov_request": pov_request}

    # ---------- 固定接口 ----------
    def test_fixed_interfaces_return_executable_rules(self) -> None:
        scene = {"scene_id": "sc-1", "functions": ["action"], "pov": "third_limited"}
        item = resolve_scene_style(scene, self.book, _profile(), [])
        self.assertEqual(item["effective_pov"], "third_limited")
        self.assertTrue(item["rules_hash"] and item["active_rule_ids"])
        maps = style_map_for_prompt([item])
        expected = sha256_text(json_dumps(
            [f"{r['rule_id']}:{r['instruction']}" for r in maps[0]["rules"]]))
        self.assertEqual(maps[0]["rules_hash"], expected)
        text = "\n".join(str(m.get("content") or "")
                         for m in build_messages("draft", {"scene_style_map": maps}))
        for rule in maps[0]["rules"]:
            self.assertIn(rule["instruction"], text)

    # ---------- T08.C1 ----------
    def test_missing_rules_in_messages_must_fail(self) -> None:
        scene = {"scene_id": "sc-1", "functions": ["action"], "pov": "third_limited"}
        maps = style_map_for_prompt([resolve_scene_style(scene, self.book, _profile(), [])])
        self.assertTrue(maps[0]["rules"])
        real_build = prompts.build_messages

        def leaky(stage: str, payload: dict) -> list[dict[str, str]]:
            # 故意让 build_messages 漏掉 SCENE_STYLE_MAP 段落
            return [{**m, "content": re.sub(r"<SCENE_STYLE_MAP>.*?</SCENE_STYLE_MAP>", "",
                                            m["content"], flags=re.S)}
                    for m in real_build(stage, payload)]

        with patch.object(prompts, "build_messages", side_effect=leaky):
            messages = prompts.build_messages("draft", {"scene_style_map": maps})
        self.assertNotIn("SCENE_STYLE_MAP", "\n".join(m["content"] for m in messages))
        with self.assertRaises(AppError) as ctx:
            self.workflow._audit_style_consumption(
                "draft", {"scene_style_map": maps}, messages, self.job)
        self.assertEqual(ctx.exception.code, "STYLE_RULES_NOT_CONSUMED")
        # 对照：规则完整进入 messages 时同一审计必须通过
        good = build_messages("draft", {"scene_style_map": maps})
        self.workflow._audit_style_consumption("draft", {"scene_style_map": maps}, good, self.job)

    # ---------- T08.C2 ----------
    def test_first_excerpt_downgraded_to_technique_for_third_limited(self) -> None:
        scene = {"scene_id": "sc-1", "functions": ["action"], "pov": "third_limited"}
        first_ref = _ref("chk-first", "first", "我沿着水线走到第三排仓库，先听了半分钟。",
                         ["以动作承接对白，心理贴近当下", "不在段末解释情绪"])
        third_ref = _ref("chk-third", "third_limited", "他沿着水线走到第三排仓库。",
                         ["环境细节服务于压迫感"])
        item = resolve_scene_style(scene, {"pov_policy": "third_limited"},
                                   _profile(pov="first"), [first_ref, third_ref])
        modes = {m["chunk_id"]: m["mode"] for m in item["reference_modes"]}
        self.assertEqual(modes["chk-first"], "technique_only")
        self.assertEqual(modes["chk-third"], "excerpt")
        tech = [r for r in item["rules"] if r["origin"] == "technique_only"
                and r["rule_id"] == "tech-chk-first"]
        self.assertTrue(tech and "以动作承接对白" in tech[0]["instruction"])
        self.assertTrue(any("视角" in x and "不兼容" in x for x in item["exclusions"]))

        # 请求装配阶段：first 摘录不得进入 style_references，只保留技巧规则文本
        cp = self._cp([scene], [first_ref, third_ref])
        with patch.object(self.workflow.style, "profile_for_snapshot",
                          return_value=_profile(pov="first")):
            payload = self.workflow._draft_payload(self.book, cp, self.job)
        self.assertEqual([r["chunk_id"] for r in payload["style_references"]], ["chk-third"])
        texts = [r["instruction"] for r in payload["scene_style_map"][0]["rules"]]
        self.assertTrue(any("以动作承接对白" in t for t in texts))
        self.assertNotIn("我沿着水线", json_dumps(payload["scene_style_map"]))

    # ---------- T08.C3 ----------
    def test_r1_r2_capture_and_old_chapter_hash_stable(self) -> None:
        scene = {"scene_id": "sc-1", "functions": ["action"], "pov": "third_limited"}
        cp = self._cp([scene], [])
        with patch.object(self.workflow.style, "profile_for_snapshot", return_value=_profile()):
            first = self.workflow._scene_style_maps(self.book, cp, self.job)
            maps = style_map_for_prompt(first)
            payload_r1 = {"body": "陈默推门进去，看见地上有一串湿脚印。",
                          "issues": [], "scene_style_map": maps,
                          "style_rules": [{"rule_id": "r-rhythm", "instruction": "短句推进，动作具体"}]}
            payload_r2 = {"body": "陈默没有进门，先退到墙边，等脚步声过去。",
                          "issues": [{"finding_id": "f-1"}], "scene_style_map": maps,
                          "style_rules": [{"rule_id": "r-rhythm", "instruction": "短句推进，动作具体"}]}
            messages_r1 = build_messages("revise", payload_r1)
            messages_r2 = build_messages("revise", payload_r2)
            self.assertNotEqual(messages_r1, messages_r2)
            hashes = []
            for messages in (messages_r1, messages_r2):
                self.workflow._audit_style_consumption(
                    "revise", {"scene_style_map": maps}, messages, self.job)
                hashes.append(sha256_text("\n".join(str(m.get("content") or "") for m in messages)))
            self.assertNotEqual(hashes[0], hashes[1])
            # 旧章重放：同一 checkpoint 再算一次，rules_hash 与冻结值一致
            cached = cp["scene_style_map"]
            replay = self.workflow._scene_style_maps(self.book, cp, self.job)
            self.assertEqual(cached, replay)
            self.assertEqual([m["rules_hash"] for m in replay],
                             [m["rules_hash"] for m in first])

        rows = [json_loads(r["payload_json"], {}) for r in self.db.q(
            "SELECT payload_json FROM audit_events WHERE event_type='style_consumption'"
            " AND book_id=? ORDER BY created_at", (self.book_id,))]
        revise = [r for r in rows if r.get("stage") == "revise"]
        self.assertEqual(len(revise), 2)
        self.assertNotEqual(revise[0]["messages_hash"], revise[1]["messages_hash"])
        self.assertEqual([s["rules_hash"] for s in revise[0]["scenes"]],
                         [s["rules_hash"] for s in revise[1]["scenes"]])


if __name__ == "__main__":
    unittest.main()
