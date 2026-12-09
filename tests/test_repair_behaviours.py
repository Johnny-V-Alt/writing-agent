"""修复包 FIX-13/14/15 的行为验证（模拟 Provider，不依赖外部模型）。"""
from __future__ import annotations

import shutil
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from app.config import AppContext
from app.errors import AppError
from app.story.checks import (
    evaluate_constraint,
    evaluate_forbidden,
    merge_model_report,
    normalize_model_report,
    program_checks,
    report_regressed,
    sanitize_model_report,
    validate_model_report,
)
from app.story.memory import StoryMemory
from app.story.plot_semantics import evaluate_plot
from app.story.workflow import ChapterWorkflow
from app.style.service import StyleService
from app.util import json_dumps, json_loads, sha256_text

SAMPLE = (
    "第1章 雨夜\n\n雨从傍晚下到深夜，楼道的灯忽明忽暗。陈默站在门口，先敲门，又退开半步。\n\n"
    "“你找谁？”门里有人问，声音压得很低。\n\n“老周让我来。”陈默把手里的信封抬了抬，没有递过去。\n\n"
    "门开了一条缝。对方只看了一眼信封，就把门重新关上。陈默没有走，靠在墙边数着雨声。\n\n"
    "第2章 码头\n\n码头的风比城里硬。陈默沿着水线走到第三排仓库，看见门缝里有光。\n\n"
    "他没有直接推门，而是绕到侧面，先听了半分钟。里面有人在搬箱子，脚步杂乱。\n"
)

BASE_TIME = datetime(2026, 1, 1, 12, 0, 0)


def stamp(minutes: int) -> str:
    return (BASE_TIME + timedelta(minutes=minutes)).isoformat() + "+08:00"


def wait_job(workflow: ChapterWorkflow, job_id: str, timeout: float = 60.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = workflow.get_job(job_id)
        if job["state"] not in ("RECEIVED", "BRIEFED", "CONTEXT_READY", "PLANNED", "DRAFTED",
                                "CHECKED", "REVISING", "FINAL_VALIDATED", "MEMORY_PREPARED", "COMMITTED"):
            return job
        time.sleep(0.2)
    raise AssertionError("作业超时")


def stub_verifier(requests: list[dict]) -> dict:
    """测试用独立核查桩：只验证 finalize 的覆盖/合并逻辑，不校验语义。"""
    return {"claims": {r["claim_id"]: {"claim_id": r["claim_id"], "status": "supported",
                                       "evidence": [], "receipt_id": f"vr-test-{r['claim_id']}"}
                       for r in requests}}


class RepairBehaviourTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="novel-agent-repair-")
        self.ctx = AppContext(self.root)
        self.db = self.ctx.db
        self.db.set_config("generation", {**self.ctx.config_generation, "adapter": "mock",
                                          "mock_mode": "normal", "tested_context_tokens": 8192,
                                          "max_output_tokens": 2048})
        self.db.set_config("chapter", {**self.ctx.config_chapter, "target_chars": 1000,
                                       "soft_min_chars": 500, "soft_max_chars": 1400})
        self.memory = StoryMemory(self.ctx)
        self.style = StyleService(self.ctx)
        self.workflow = ChapterWorkflow(self.ctx)
        book = self.memory.create_book("现代悬疑长篇，主角刑警陈默，沿海小城。", "雨夜码头")
        self.book_id = book["book"]["book_id"]
        imported = self.style.import_source(self.book_id, "sample.txt", SAMPLE.encode("utf-8"))
        self.revision_id = imported["revision"]["source_revision_id"]
        candidate = self.style.rebuild_candidate(self.book_id)
        trial = self.style.trial_write(self.book_id)
        self.candidate_hash = candidate["profile"]["content_hash"]
        self.snapshot = self.style.confirm(self.book_id, trial["profile_version"], trial["trial_id"],
                                           "op-confirm", self.candidate_hash)

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    # ---------- helpers ----------
    def _book(self) -> dict:
        return self.memory.get_book(self.book_id)

    def _insert_fact(self, fact_id: str, subject: str, predicate: str, value: dict,
                     holder: str | None = None, minute: int = 0) -> None:
        self.db.execute(
            "INSERT INTO canon_facts(fact_id,book_id,subject_id,predicate,value_json,epistemic,"
            "knowledge_holder,status,source_json,confidence,created_at,superseded_by,version)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (fact_id, self.book_id, subject, predicate, json_dumps(value), "objective", holder,
             "active", "[]", 1.0, stamp(minute), None, 1))

    def _insert_char(self, character_id: str, name: str, state: dict | None = None) -> None:
        self.db.execute("INSERT INTO character_states(character_id,book_id,name,aliases_json,state_json,"
                        "version,status,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                        (character_id, self.book_id, name, "[]", json_dumps(state or {}), 1,
                         "active", stamp(0)))

    def _insert_foreshadow(self, fs_id: str, label: str, truth: str, minute: int, status: str = "open") -> None:
        self.db.execute(
            "INSERT INTO foreshadows(foreshadow_id,book_id,label,planted_chapter,truth,known_by_json,"
            "status,resolved_chapter,evidence_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (fs_id, self.book_id, label, 1, truth, "[]", status, None, "[]", stamp(minute), stamp(minute)))

    def _insert_event(self, book_id: str, event_id: str, desc: str, actors: list[str]) -> None:
        self.db.execute(
            "INSERT INTO story_events(event_id,book_id,chapter_no,chapter_id,description,actors_json,"
            "narrative_order,epistemic,evidence_json,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (event_id, book_id, 1, None, desc, json_dumps(actors), 1, "objective", "[]", stamp(0)))

    def _state_delta(self, body: str, state: dict, before_version: int = 1,
                     epistemic: str = "objective") -> dict:
        return {
            "schema_version": "1.0", "delta_id": "delta-support", "request_id": "req-support",
            "book_id": self.book_id, "base_memory_version": 0,
            "final_body_hash": sha256_text(body), "critical_unknowns": [],
            "operations": [{
                "op": "update", "entity_type": "character_state", "target_id": "ch-1",
                "before_version": before_version, "after": {"state": state},
                "epistemic": epistemic,
                "effective_at": {"chapter_no": 1, "scene_order": 1, "sequence": 1},
                "evidence": [{"text": body, "start": 0, "end": len(body)}],
                "validation": "proposed",
            }],
        }

    # ---------- 事实支持：否定/模态/未遂不得支持肯定断言 ----------
    def test_negated_death_does_not_support_death_fact(self) -> None:
        self._insert_char("ch-1", "陈默")
        body = "陈默没有死亡，只是肩膀挨了一刀。"
        out = self.memory.validate_delta(body, self._state_delta(body, {"condition": "死亡"}))
        self.assertEqual(out["operations"], [])
        self.assertTrue(out["rejected"])
        self.assertIn("否定", out["rejected"][0]["reason"])

    def test_dream_death_does_not_support_real_death_fact(self) -> None:
        self._insert_char("ch-1", "陈默")
        body = "陈默梦见老周死亡，惊出一身冷汗。"
        out = self.memory.validate_delta(body, self._state_delta(body, {"condition": "死亡"}))
        self.assertEqual(out["operations"], [])
        self.assertIn("模态", out["rejected"][0]["reason"])

    def test_negated_presence_does_not_support_location_fact(self) -> None:
        self._insert_char("ch-1", "陈默")
        body = "陈默没有去北京，他改去了码头。"
        out = self.memory.validate_delta(body, self._state_delta(body, {"location": "在北京"}))
        self.assertEqual(out["operations"], [])
        self.assertIn("否定", out["rejected"][0]["reason"])

    def test_attempt_and_plan_do_not_support_real_fact(self) -> None:
        self._insert_char("ch-1", "陈默")
        for body in ("陳默差点死在海里，被人拖了上来。", "陈默准备去北京，车票还没买。"):
            out = self.memory.validate_delta(body, self._state_delta(body, {"condition": "死亡","location": "在北京"}))
            self.assertEqual(out["operations"], [], body)
            self.assertTrue(out["rejected"], body)

    def test_positive_death_and_location_evidence_still_accepted(self) -> None:
        self._insert_char("ch-1", "陈默")
        body = "老周死了。陈默在码头守了一夜。"
        out = self.memory.validate_delta(body, self._state_delta(
            body, {"condition": "死亡", "location": "在北京"}, before_version=1))
        # 同一操作里两个值必须都能被同一证据支持；死亡成立、在北京不成立 → 拒绝
        self.assertEqual(out["operations"], [])
        body2 = "陈默死了，随后在北京找到了旧档案。"
        out2 = self.memory.validate_delta(body2, self._state_delta(
            body2, {"condition": "死亡", "location": "在北京"}), verifier=stub_verifier)
        self.assertEqual(len(out2["operations"]), 1)
        self.assertEqual(out2["operations"][0]["validation"], "verified")

    def test_subjective_dream_fact_allowed_but_real_state_rejected(self) -> None:
        self._insert_char("ch-1", "陈默")
        body = "陈默梦见老周死亡。"
        out = self.memory.validate_delta(body, self._state_delta(body, {"condition": "死亡"},
                                                                epistemic="dream"))
        self.assertEqual(out["operations"], [])
        self.assertIn("现实角色状态", out["rejected"][0]["reason"])

    # ---------- 逐剧情约束 met/unmet/unknown ----------
    def test_constraint_met_with_located_evidence(self) -> None:
        body = "陈默抵达码头，向值夜人打听老周去了哪里。"
        result = evaluate_constraint(body, {"constraint_id": "c-1",
                                            "description": "陈默去码头找老周"})
        self.assertEqual(result["status"], "met")
        self.assertTrue(result["evidence"])
        for span in result["evidence"]:
            self.assertEqual(body[span["start"]:span["end"]], span["text"])

    def test_constraint_unmet_when_only_negated(self) -> None:
        body = "陈默没有去码头，他留在仓库里。"
        result = evaluate_constraint(body, {"constraint_id": "c-1",
                                            "description": "陈默去码头找老周"})
        self.assertEqual(result["status"], "unmet")
        self.assertTrue(result["evidence"])
        self.assertEqual(body[result["evidence"][0]["start"]:result["evidence"][0]["end"]],
                         result["evidence"][0]["text"])

    def test_constraint_unknown_states_missing_clue(self) -> None:
        body = "陈默在仓库里整理旧账本。"
        result = evaluate_constraint(body, {"constraint_id": "c-1",
                                            "description": "陈默去码头找老周"})
        self.assertEqual(result["status"], "unknown")
        self.assertIn("未出现", result["reason"])
        self.assertTrue(result["missing_terms"])

    def test_program_direction_is_fail_unknown_or_pass_by_constraints(self) -> None:
        brief = {"must_happen": [{"constraint_id": "c-1", "description": "陈默去码头找老周"}],
                 "must_not_happen": []}
        met = program_checks(body="陈默抵达码头，向值夜人打听老周去了哪里。", title="码头",
                             brief=brief, user_text="去码头找老周", authorized_types=[],
                             chapter_policy={"soft_min_chars": 1, "soft_max_chars": 3000})
        self.assertEqual(met["dimensions"]["direction"], "pass")
        unmet = program_checks(body="陈默没有去码头，他留在仓库里。", title="仓库",
                               brief=brief, user_text="去码头找老周", authorized_types=[],
                               chapter_policy={"soft_min_chars": 1, "soft_max_chars": 3000})
        self.assertEqual(unmet["dimensions"]["direction"], "fail")
        self.assertTrue(any(f["category"] == "direction" and f["severity"] == "hard"
                            for f in unmet["findings"]))
        unknown = program_checks(body="陈默在仓库里整理旧账本。", title="仓库",
                                 brief=brief, user_text="去码头找老周", authorized_types=[],
                                 chapter_policy={"soft_min_chars": 1, "soft_max_chars": 3000})
        self.assertEqual(unknown["dimensions"]["direction"], "unknown")
        self.assertTrue(any(f["category"] == "direction" and f["status"] == "unknown"
                            for f in unknown["findings"]))

    def test_forbidden_action_negated_is_not_violation(self) -> None:
        body = "陈默始终没有揭穿对方的身份。"
        result = evaluate_forbidden(body, {"constraint_id": "c-2", "description": "先别揭穿对方"})
        self.assertEqual(result["status"], "met")
        violation = evaluate_forbidden("陈默直接揭穿了对方的身份。",
                                       {"constraint_id": "c-2", "description": "先别揭穿对方"})
        self.assertEqual(violation["status"], "unmet")

    def test_model_constraint_without_evidence_cannot_clear_unknown(self) -> None:
        program = program_checks(body="陈默在仓库里整理旧账本。", title="仓库",
                                 brief={"must_happen": [{"constraint_id": "c-1",
                                                         "description": "陈默去码头找老周"}],
                                        "must_not_happen": []},
                                 user_text="去码头找老周", authorized_types=[],
                                 chapter_policy={"soft_min_chars": 1, "soft_max_chars": 3000})
        silently = merge_model_report(program, {"constraints": [
            {"constraint_id": "c-1", "status": "met", "evidence": None}],
            "dimensions": {"direction": "pass"}}, "陈默在仓库里整理旧账本。")
        self.assertEqual(silently["dimensions"]["direction"], "unknown")
        located = merge_model_report(program, {"constraints": [
            {"constraint_id": "c-1", "status": "met",
             "evidence": {"text": "陈默在仓库里", "start": 0, "end": 6}}],
            "dimensions": {"direction": "pass"}}, "陈默在仓库里整理旧账本。")
        self.assertEqual(located["dimensions"]["direction"], "pass")

    def test_model_program_conflict_uses_evidence_backed_verdict(self) -> None:
        """程序 met + 模型有正文证据的 unmet 时采用反证；程序 unmet 不能被无证据 met 覆盖。"""
        body = "陈默去码头找老周。"
        program = program_checks(body=body, title="码头",
                                 brief={"must_happen": [{"constraint_id": "c-1",
                                                         "description": "陈默去码头找老周"}],
                                        "must_not_happen": []},
                                 user_text="去码头找老周", authorized_types=[],
                                 chapter_policy={"soft_min_chars": 1, "soft_max_chars": 3000})
        self.assertEqual(program["constraints"]["must_happen"][0]["status"], "met")
        merged = merge_model_report(program, {"constraints": [
            {"constraint_id": "c-1", "status": "unmet",
             "evidence": {"text": "陈默去码头", "start": 0, "end": 5},
             "explanation": "只到了码头，没有找老周"}],
            "dimensions": {"direction": "fail"}}, body)
        self.assertEqual(merged["dimensions"]["direction"], "fail")
        self.assertTrue(any(f["category"] == "direction" and f["severity"] == "hard"
                            and f["status"] == "open"
                            and f["constraint_or_memory_ids"] == ["c-1"]
                            for f in merged["findings"]))
        missing_body = "陈默在仓库里整理旧账本。"
        unmet = program_checks(body=missing_body, title="仓库",
                               brief={"must_happen": [{"constraint_id": "c-1",
                                                       "description": "陈默去码头找老周"}],
                                      "must_not_happen": []},
                               user_text="去码头找老周", authorized_types=[],
                               chapter_policy={"soft_min_chars": 1, "soft_max_chars": 3000})
        self.assertEqual(unmet["constraints"]["must_happen"][0]["status"], "unknown")
        kept = merge_model_report(unmet, {"constraints": [
            {"constraint_id": "c-1", "status": "met", "evidence": []}],
            "dimensions": {"direction": "pass"}}, missing_body)
        self.assertEqual(kept["dimensions"]["direction"], "unknown")

    def test_model_unmet_constraint_becomes_traceable_direction_finding(self) -> None:
        body = "陈默在仓库里整理旧账本。"
        program = program_checks(body=body, title="仓库",
                                 brief={"must_happen": [{"constraint_id": "c-1",
                                                         "description": "陈默去码头找老周"}],
                                        "must_not_happen": []},
                                 user_text="去码头找老周", authorized_types=[],
                                 chapter_policy={"soft_min_chars": 1, "soft_max_chars": 3000})
        merged = merge_model_report(program, {"constraints": [
            {"constraint_id": "c-1", "status": "unmet",
             "evidence": {"text": "陈默在仓库里", "start": 0, "end": 6},
             "explanation": "正文只写了仓库，没有去码头"}],
            "dimensions": {"direction": "fail"}}, body)
        self.assertEqual(merged["dimensions"]["direction"], "fail")
        direction = [f for f in merged["findings"]
                     if f["category"] == "direction" and f["severity"] == "hard"
                     and f["status"] == "open"]
        self.assertTrue(direction)
        specific = [f for f in direction if f["constraint_or_memory_ids"] == ["c-1"]]
        self.assertEqual(len(specific), 1)
        self.assertTrue(specific[0]["evidence"])
        self.assertIn("陈默去码头找老周", specific[0]["explanation"])
        self.assertIn("陈默去码头找老周", specific[0]["suggested_minimal_fix"])
        self.assertFalse(any("没有给出可追踪的问题证据" in f["explanation"]
                             for f in merged["findings"]))
        self.assertEqual(merged["hard"], 1)

    # ---------- AUTH-06 / QA-05 / QA-06 / FACT-07 ----------
    def test_prohibition_tail_in_must_happen_moves_to_forbidden(self) -> None:
        """“做A但不做B”的禁止尾句必须拆到 must_not_happen。

        否则禁令被当成必须发生的动作，正文合规也会判 unknown，卡死交付。
        """
        must, moved = ChapterWorkflow._split_prohibition_tail(
            [{"constraint_id": "c-3", "description": "结尾出现新的疑点但不揭穿真相",
             "user_evidence": {"text": "结尾出现新的疑点但不揭穿真相", "start": 0, "end": 16}}],
            "结尾出现新的疑点但不揭穿真相", "req-1", "hash-1")
        self.assertEqual(len(must), 1)
        self.assertEqual(must[0]["description"], "结尾出现新的疑点")
        self.assertEqual(len(moved), 1)
        self.assertEqual(moved[0]["description"], "不揭穿真相")
        self.assertEqual(moved[0]["constraint_id"], "c-3-nf")
        self.assertEqual(moved[0]["user_evidence"]["start"], 9)
        self.assertEqual(moved[0]["user_evidence"]["end"], 14)

    def test_model_dimension_abbreviation_is_canonicalized(self) -> None:
        """模型把 dimensions/format/length 写成 dims/fmt/len 时换回规范名；未知维度仍拒绝。"""
        body = "他把修好的收音机递过去。"
        dims = {"direction": "pass", "continuity": "pass", "authorization": "pass",
                "fmt": "pass", "len": "pass"}
        sane = sanitize_model_report({"dims": dims, "findings": []}, body)
        self.assertEqual(sane["dimensions"]["format"], "pass")
        self.assertEqual(sane["dimensions"]["length"], "pass")
        self.assertNotIn("fmt", sane["dimensions"])
        self.assertNotIn("dims", sane)
        self.assertTrue(validate_model_report(sane, body)["valid"])
        bad = sanitize_model_report(
            {"dimensions": {"direction": "pass", "continuity": "pass",
                            "authorization": "pass", "mystery": "pass"}, "findings": []}, body)
        self.assertFalse(validate_model_report(bad, body)["valid"])

    def test_draft_dedupes_identical_long_paragraphs(self) -> None:
        """小模型续写会整段复读；完全相同的长段落只保留第一次，短句不动。"""
        para = "小张回到柜台，把维修记录本收进抽屉，心里记下了那处不一致，打算明天再查。"
        short = "他停了一下。"
        text = f"第2章 傍晚\n\n{para}\n\n{short}\n\n{para}\n\n{short}"
        out = ChapterWorkflow._split_title_body(text, 2)
        self.assertEqual(out["title"], "第2章 傍晚")
        self.assertEqual(out["body"], f"{para}\n\n{short}\n\n{short}")
        self.assertNotIn(para, out["body"][len(para) + 2:])

    def test_relationship_major_requires_authorization(self) -> None:
        self._insert_char("ch-2", "林岚")
        plan = {"scenes": [{"scene_id": "sc-01", "target": "林岚永久背叛陈默",
                            "change": "两人彻底决裂"}]}
        out = self.memory.authorization_check(
            self._book(), "陈默去码头找老周。", plan,
            {"must_happen": [{"constraint_id": "c-1", "description": "陈默去码头找老周"}],
             "must_not_happen": []})
        self.assertEqual(out["decision"], "downgrade")
        self.assertNotIn("永久背叛", out["plan_text"])
        self.assertTrue(any("relationship_major" in a for a in out["assumptions"]))

    def test_ordinary_argument_does_not_trigger_relationship_impact(self) -> None:
        self._insert_char("ch-2", "林岚")
        plan = {"scenes": [{"scene_id": "sc-01", "target": "陈默和林岚争吵了几句"}]}
        out = self.memory.authorization_check(
            self._book(), "陈默去码头找老周。", plan,
            {"must_happen": [{"constraint_id": "c-1", "description": "陈默去码头找老周"}],
             "must_not_happen": []})
        self.assertEqual(out["decision"], "proceed")
        self.assertEqual(out["assumptions"], [])

    def test_revision_with_new_hard_error_is_regressed(self) -> None:
        before = {"findings": [{"category": "direction", "severity": "hard", "status": "open",
                                "constraint_or_memory_ids": ["c-1"], "explanation": "未落地"}],
                  "dimensions": {}}
        same_count_new_identity = {"findings": [
            {"category": "authorization", "severity": "hard", "status": "open",
             "constraint_or_memory_ids": ["c-2"], "explanation": "泄露秘密"}]}
        self.assertTrue(report_regressed(before, same_count_new_identity))
        same_identity = {"findings": [{"category": "direction", "severity": "hard", "status": "open",
                                       "constraint_or_memory_ids": ["c-1"], "explanation": "仍未落地"}]}
        self.assertFalse(report_regressed(before, same_identity))
        self.assertFalse(report_regressed(before, {"findings": []}))

    def test_model_report_schema_and_evidence_validation(self) -> None:
        body = "陈默走进码头。"
        valid = {"dimensions": {"direction": "pass", "continuity": "pass", "authorization": "pass"},
                 "findings": [{"category": "progress", "severity": "minor", "status": "open",
                               "evidence": [{"text": "陈默走进码头", "start": 0, "end": 6}]}]}
        self.assertTrue(validate_model_report(valid, body)["valid"])
        missing = {"dimensions": {"direction": "pass"}, "findings": []}
        bad_enum = {"dimensions": {"direction": "ok", "continuity": "pass", "authorization": "pass"},
                    "findings": []}
        out_of_bounds = {"dimensions": {"direction": "pass", "continuity": "pass", "authorization": "pass"},
                         "findings": [{"category": "progress", "severity": "minor", "status": "open",
                                       "evidence": [{"text": "不存在", "start": 999, "end": 1003}]}]}
        for report in (missing, bad_enum, out_of_bounds):
            result = validate_model_report(report, body)
            self.assertFalse(result["valid"])
            self.assertTrue(result["errors"])

    def test_resource_failure_is_recoverable_but_stale_canon_is_not_silently_rebased(self) -> None:
        with patch.object(self.workflow,'_start'):
            submitted=self.workflow.submit(self.book_id,'stale-canon-checkpoint','去码头找人。')
        jid=submitted['job']['job_id']
        self.workflow._fail(jid,AppError('MODEL_UNAVAILABLE',stage='brief'))
        cp=json_loads(self.workflow._load(jid)['checkpoint_json'],{})
        self.assertEqual(cp['resume_state'],'RECEIVED')
        self.workflow._fail(jid,AppError('VERSION_STALE',stage='commit'))
        cp=json_loads(self.workflow._load(jid)['checkpoint_json'],{})
        self.assertIsNone(cp['resume_state'])
        with self.assertRaises(AppError) as caught:self.workflow.resume(jid)
        self.assertEqual(caught.exception.code,'VALIDATION_ERROR')

    def test_unknown_critical_review_pauses_without_rewriting_candidate(self) -> None:
        def unknown(book,cp,body,title,job):
            return {'dimensions':{'direction':'unknown','continuity':'pass','authorization':'pass'},
                    'findings':[],'body_hash':sha256_text(body),'counts':{'body_char_count':len(body)},'hard':0,'major':0}
        with patch.object(self.workflow,'_run_checks',side_effect=unknown), \
             patch.object(self.workflow,'_revise_scenes',side_effect=AssertionError('unknown is not a prose conflict')):
            submitted=self.workflow.submit(self.book_id,'critical-review-unknown','去码头找人，先别揭穿。')
            job=wait_job(self.workflow,submitted['job']['job_id'])
        self.assertEqual(job['state'],'NEEDS_RECOVERY');self.assertEqual(job['error']['code'],'CRITICAL_UNKNOWN')
        self.assertEqual(job['revision_rounds_used'],0)
        self.assertEqual(self.db.q1('SELECT COUNT(*) FROM chapters WHERE book_id=?',(self.book_id,))[0],0)

    def test_extraction_failure_resumes_after_final_validation_without_rechecking_prose(self) -> None:
        with patch.object(self.workflow,'_extract',side_effect=AppError('MODEL_UNAVAILABLE',stage='extract')):
            submitted=self.workflow.submit(self.book_id,'resume-final-checkpoint','去码头找人，先别揭穿。')
            jid=submitted['job']['job_id'];failed=wait_job(self.workflow,jid)
        self.assertEqual(failed['state'],'PAUSED_RESOURCE')
        row=self.workflow._load(jid);cp=json_loads(row['checkpoint_json'],{})
        self.assertEqual(cp['resume_state'],'FINAL_VALIDATED')
        before_hash=sha256_text(cp['final_body']);before_revisions=row['revision_rounds_used']
        self.assertEqual(self.db.q1('SELECT COUNT(*) FROM chapters')[0],0)
        self.assertEqual(self.db.q1('SELECT COUNT(*) FROM memory_events')[0],0)
        with patch.object(self.workflow,'_run_checks',side_effect=AssertionError('Final prose must not be rechecked on memory-only recovery')):
            self.workflow.resume(jid);delivered=wait_job(self.workflow,jid)
        self.assertEqual(delivered['state'],'DELIVERED',delivered.get('error'))
        self.assertEqual(delivered['revision_rounds_used'],before_revisions)
        cp2=json_loads(self.workflow._load(jid)['checkpoint_json'],{})
        self.assertEqual(sha256_text(cp2['final_body']),before_hash)

    def test_invalid_receipt_keeps_error_identity_and_recovers_from_memory_stage(self) -> None:
        with patch('app.story.workflow.consume_receipts',return_value={'valid':False,'missing':['injected'],'invalid':[]}):
            job=wait_job(self.workflow,self.workflow.submit(self.book_id,'bad-receipt-checkpoint','去码头找人，先别揭穿。')['job']['job_id'])
        self.assertEqual(job['state'],'NEEDS_RECOVERY')
        self.assertEqual(job['error']['code'],'VERIFICATION_RECEIPT_INVALID')
        cp=json_loads(self.workflow._load(job['job_id'])['checkpoint_json'],{})
        self.assertEqual(cp['resume_state'],'FINAL_VALIDATED')
        self.assertEqual(self.db.q1('SELECT COUNT(*) FROM chapters')[0],0)
        with patch.object(self.workflow,'_run_checks',side_effect=AssertionError('Receipt recovery must not redraft/review prose')):
            self.workflow.resume(job['job_id']);recovered=wait_job(self.workflow,job['job_id'])
        self.assertEqual(recovered['state'],'DELIVERED',recovered.get('error'))

    def test_memory_validation_does_not_swallow_operational_budget_error(self) -> None:
        self._insert_char('ch-1','陈默');body='陈默站在码头。'
        error=AppError('QA_BUDGET_EXHAUSTED',stage='memory_verify')
        def failed(requests):raise error
        with self.assertRaises(AppError) as caught:self.memory.validate_delta(body,self._state_delta(body,{'location':'码头'}),verifier=failed)
        self.assertIs(caught.exception,error)

    def test_identical_state_claims_produce_one_receipt_not_duplicate_receipts(self) -> None:
        self._insert_char('ch-1','陈默');body='陈默知道钥匙归老周保管。'
        delta=self._state_delta(body,{'known_facts':['钥匙归老周保管','钥匙归老周保管']})
        delta['operations'][0]['knowledge_holder']='ch-1'
        checked=self.memory.validate_delta(body,delta,verifier=stub_verifier)
        self.assertEqual(len(checked['operations']),1)
        receipts=checked['operations'][0]['claim_receipts']
        self.assertEqual(len(receipts),1);self.assertEqual(len(receipts),len(set(receipts)))

    def test_repair_batch_claim_ids_cannot_overwrite_retained_receipt_hashes(self) -> None:
        from app.story.verification import verify_claims,record_receipts,consume_receipts
        self._insert_char('ch-1','陈默')
        body='陈默站在码头。陈默捡起了信封。';deps={'scope':'engineering-regression'}
        def verifier(requests):
            self.assertEqual(len(requests),len({r['claim_id'] for r in requests}))
            def call(stage,payload):return {'claims':[{'claim_id':c['claim_id'],'status':'supported',
                'evidence':[{'text':body}]} for c in payload['claims']]}
            checked=verify_claims(call,body,requests,context={'dependencies':deps})
            record_receipts(self.db,checked,job_id='j',request_id='r',book_id=self.book_id)
            return checked
        first=self.memory.validate_delta(body,self._state_delta(body,{'location':'码头'}),verifier=verifier)
        repair={'book_id':self.book_id,'operations':[{'op':'add','entity_type':'story_event','target_id':'evt',
            'after':{'description':'陈默捡起了信封。','actors':['ch-1'],'narrative_order':1},'epistemic':'objective',
            'evidence':[{'text':'陈默捡起了信封。'}]}]}
        second=self.memory.validate_delta(body,repair,verifier=verifier)
        self.assertTrue(first['operations']);self.assertTrue(second['operations'])
        self.assertFalse(set(first['claim_hashes']) & set(second['claim_hashes']))
        hashes={**first['claim_hashes'],**second['claim_hashes']}
        receipts=[r for op in first['operations']+second['operations'] for r in op['claim_receipts']]
        def consume(expected):return consume_receipts(self.db,receipts,sha256_text(body),job_id='j',request_id='r',
            book_id=self.book_id,context={'dependencies':deps,'claim_hashes':expected})
        self.assertTrue(consume(hashes)['valid'])
        tampered=dict(hashes);tampered[next(iter(tampered))]='0'*64
        self.assertFalse(consume(tampered)['valid'])
        repeat=self.memory.validate_delta(body,self._state_delta(body,{'location':'码头'}),verifier=verifier)
        self.assertEqual(first['claim_hashes'],repeat['claim_hashes'])

    def test_typed_unknown_closes_only_after_its_operation_is_independently_supported(self) -> None:
        self._insert_char('ch-1','陈默')
        body='陈默站在码头。';delta=self._state_delta(body,{'location':'码头'})
        delta['critical_unknowns']=[{'kind':'memory_evidence_ambiguity','operation_target_ids':['ch-1'],'reason':'位置需核查'}]
        checked=self.memory.validate_delta(body,delta,verifier=stub_verifier)
        self.assertEqual(checked['critical_unknowns'],[])
        self.assertTrue(checked['resolved_declared_unknowns'])
        def unknown(requests):return {'claims':{r['claim_id']:{'claim_id':r['claim_id'],'status':'unknown','evidence':[]} for r in requests}}
        blocked=self.memory.validate_delta(body,delta,verifier=unknown)
        self.assertTrue(blocked['critical_unknowns'])

    def test_critical_unknowns_block_delivery(self) -> None:
        submitted = self.workflow.submit(self.book_id, "req-unknown", "去码头找人，先别揭穿。")
        job = wait_job(self.workflow, submitted["job"]["job_id"])
        self.assertEqual(job["state"], "DELIVERED")
        row = self.workflow._load(job["job_id"])
        cp = json_loads(row["checkpoint_json"], {})
        body = cp["final_body"]
        delta = {
            "book_id": self.book_id,
            "critical_unknowns": ["下一章陈默是否还活着未知"],
            "operations": [{
                "op": "add", "entity_type": "recent_summary", "target_id": "sum-unknown",
                "after": {"summary": body[:20]},
                "evidence": [{"text": body[:20], "start": 0, "end": min(20, len(body))}],
            }],
        }
        self.db.execute("UPDATE jobs SET state='FINAL_VALIDATED', cancel_requested=0,"
                        " generation_calls_limit=99, generation_calls_used=0 WHERE job_id=?",
                        (job["job_id"],))
        with patch.object(self.workflow, "_extract", return_value=delta):
            with self.assertRaises(AppError) as ctx:
                self.workflow.execute(job["job_id"])
        self.assertEqual(ctx.exception.code, "CRITICAL_UNKNOWN")
        chapter = self.db.q1("SELECT 1 AS n FROM chapters WHERE book_id=? AND chapter_no=2",
                             (self.book_id,))
        self.assertIsNone(chapter)

    def test_relevant_fact_survives_many_newer_facts(self) -> None:
        self._insert_char("ch-1", "陈默")
        self._insert_fact("fact-relevant", "ch-1", "location", {"value": "码头"}, minute=0)
        for i in range(60):
            self._insert_fact(f"fact-noise-{i}", f"unit-{i}", "misc", {"note": "无关记录"}, minute=i + 1)
        bundle = self.memory.retrieve_bundle(self._book(), {"must_happen": []}, "陈默去码头找人")
        ids = [f["fact_id"] for f in bundle["relevant_facts"]]
        self.assertIn("fact-relevant", ids)
        self.assertLessEqual(len(bundle["relevant_facts"]), 40)
        self.assertEqual(bundle["fallback_facts"], [])
        self.assertIn("fact-relevant", [f["fact_id"] for f in bundle["facts"]])

    def test_early_foreshadow_recalled_at_late_chapter(self) -> None:
        self._insert_foreshadow("fs-key", "信封", "信封里有码头仓库的钥匙", minute=0)
        for i in range(15):
            self._insert_foreshadow(f"fs-noise-{i}", f"旧报纸{i}", "旧报纸的来源", minute=i + 5)
        bundle = self.memory.retrieve_bundle(self._book(), {"must_happen": []}, "陈默拿着信封去码头")
        self.assertLessEqual(len(bundle["foreshadows"]), 10)
        self.assertEqual(bundle["foreshadows"][0]["foreshadow_id"], "fs-key")

    def test_same_event_id_isolated_between_books(self) -> None:
        other = self.memory.create_book("另一本书，主角林岚。", "另一本")
        other_id = other["book"]["book_id"]
        self._insert_event(self.book_id, "ev-same", "陈默在码头撞见老周", ["陈默"])
        self._insert_event(other_id, "ev-same", "林岚在旧城找到钥匙", ["林岚"])
        bundle = self.memory.retrieve_bundle(self._book(), {"must_happen": []}, "陈默去码头")
        descs = [e["description"] for e in bundle["story_events"]]
        self.assertIn("陈默在码头撞见老周", descs)
        self.assertNotIn("林岚在旧城找到钥匙", descs)
        delta = {"book_id": self.book_id, "operations": [{
            "op": "add", "entity_type": "story_event", "target_id": "ev-same",
            "after": {"description": "陈默走进码头"},
            "evidence": [{"text": "陈默走进码头", "start": 0, "end": 6}],
        }]}
        out = self.memory.validate_delta("陈默走进码头。", delta, verifier=stub_verifier)
        self.assertEqual(out["rejected"], [])
        self.assertEqual(out["operations"][0]["target_id"], f"ev-same@{self.book_id}")

    def test_character_knowledge_gap(self) -> None:
        self._insert_char("ch-1", "陈默")
        self._insert_char("ch-2", "林岚")
        self._insert_fact("fact-secret", "ch-2", "secret", {"value": "老周把钥匙交给林岚"},
                          holder="林岚", minute=0)
        bundle = self.memory.retrieve_bundle(self._book(), {"must_happen": []}, "陈默问林岚")
        knowledge = bundle["character_knowledge"]
        self.assertNotIn("fact-secret", knowledge["陈默"]["known_fact_ids"])
        self.assertIn("fact-secret", knowledge["林岚"]["known_fact_ids"])

    def test_correction_supersedes_old_fact(self) -> None:
        self._insert_char("ch-1", "陈默", {"location": "旧仓库", "alive": True})
        self._insert_fact("fact-old-loc", "ch-1", "location", {"value": "旧仓库"}, minute=0)
        before = int(self._book()["memory_version"])
        out = self.memory.correct_story(self.book_id, "陈默现在在码头")
        self.assertEqual(out["memory_version"], before + 1)
        self.assertIn("fact-old-loc", out["correction"]["supersedes"])
        old = self.db.q1("SELECT status,superseded_by FROM canon_facts WHERE fact_id=? AND book_id=?",
                         ("fact-old-loc", self.book_id))
        self.assertEqual(old["status"], "superseded")
        self.assertTrue(old["superseded_by"])
        active = self.db.q1("SELECT value_json FROM canon_facts WHERE book_id=? AND subject_id='ch-1'"
                            " AND predicate='location' AND status='active'", (self.book_id,))
        self.assertEqual(json_loads(active["value_json"], {}), {"value": "码头"})

    def test_revise_chapter_reprojects_facts(self) -> None:
        self._insert_char("ch-1", "陈默", {"alive": True})
        self._insert_fact("fact-alive", "ch-1", "alive", {"value": True}, minute=0)
        submitted = self.workflow.submit(self.book_id, "req-revise", "去码头找人，先别揭穿。")
        job = wait_job(self.workflow, submitted["job"]["job_id"])
        self.assertEqual(job["state"], "DELIVERED")
        chapter = self.memory.get_chapter(self.book_id, 1)
        before = int(self._book()["memory_version"])
        out = self.memory.revise_chapter(chapter["chapter_id"], "让陈默下线",
                                         new_body="陈默死了。后事由林岚处理。", new_title="第1章 裂口")
        self.assertEqual(out["revision"], 2)
        self.assertEqual(out["title"], "第1章 裂口")
        after = int(self._book()["memory_version"])
        self.assertEqual(after, before + 1)
        self.assertTrue(any(c.get("fact") == "alive" and c.get("value") is False
                            for c in out["memory_changes"]))
        active = self.db.q1("SELECT value_json FROM canon_facts WHERE book_id=? AND subject_id='ch-1'"
                            " AND predicate='alive' AND status='active'", (self.book_id,))
        self.assertEqual(json_loads(active["value_json"], {}).get("value"), False)
        revisions = self.db.q("SELECT revision FROM chapter_revisions WHERE chapter_id=?",
                              (chapter["chapter_id"],))
        self.assertEqual(len(revisions), 2)

    def test_pending_beat_persists_then_fulfilled(self) -> None:
        self.db.execute("INSERT INTO plan_intents(intent_id,book_id,chapter_no,text,non_canon,"
                        "expires_after_delivery,status,origin,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                        ("pi-keep", self.book_id, 1, "陈默必须把信封交给老周", 1, 0, "pending", "brief", stamp(0)))
        self.db.execute("INSERT INTO plan_intents(intent_id,book_id,chapter_no,text,non_canon,"
                        "expires_after_delivery,status,origin,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                        ("pi-expire", self.book_id, 1, "本章开头下雨", 1, 1, "pending", "plan", stamp(1)))
        snapshot_id = self.snapshot["snapshot"]["snapshot_id"]
        version = int(self._book()["memory_version"])
        self.memory.commit_chapter(self.book_id, version, "第1章", "陈默在码头等老周，信封还在口袋里。",
                                   {}, {"operations": []}, snapshot_id, "", {}, "req-beat-1", "job-beat-1")
        kept = self.db.q1("SELECT status FROM plan_intents WHERE intent_id='pi-keep' AND book_id=?",
                          (self.book_id,))
        self.assertEqual(kept["status"], "pending")
        gone = self.db.q1("SELECT 1 AS n FROM plan_intents WHERE intent_id='pi-expire' AND book_id=?",
                          (self.book_id,))
        self.assertIsNone(gone)
        version = int(self._book()["memory_version"])
        self.memory.commit_chapter(self.book_id, version, "第2章", "他把信封交给老周，转身就走。",
                                   {}, {"operations": []}, snapshot_id, "", {}, "req-beat-2", "job-beat-2")
        done = self.db.q1("SELECT status FROM plan_intents WHERE intent_id='pi-keep' AND book_id=?",
                          (self.book_id,))
        self.assertEqual(done["status"], "fulfilled")

    def test_pending_beat_overridden_by_user(self) -> None:
        self.db.execute("INSERT INTO plan_intents(intent_id,book_id,chapter_no,text,non_canon,"
                        "expires_after_delivery,status,origin,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                        ("pi-old", self.book_id, 1, "陈默要去仓库找钥匙", 1, 0, "pending", "brief", stamp(0)))
        self.memory.sync_pending_beats(self.book_id, {"pending_user_beats": []}, 2, "这章不用去仓库找钥匙了")
        row = self.db.q1("SELECT status FROM plan_intents WHERE intent_id='pi-old' AND book_id=?",
                         (self.book_id,))
        self.assertEqual(row["status"], "overridden")

    # ---------- FIX-13 ----------
    def test_feedback_scope_current_vs_character(self) -> None:
        current = self.style.record_feedback(self.book_id, "这段对白太长", "current", 3)
        self.assertEqual(current["scope"], "chapter")
        self.assertEqual(current["status"], "recorded")
        self.assertIsNone(current["preference"])
        character = self.style.record_feedback(self.book_id, "这个角色说话要慢一点", "current", 3)
        self.assertEqual(character["scope"], "character")
        self.assertIsNone(character["preference"])
        listed = self.style.list_feedback(self.book_id)
        self.assertGreaterEqual(len(listed["feedback"]), 2)

    def test_core_long_term_preference_requires_confirmation(self) -> None:
        fb = self.style.record_feedback(self.book_id, "以后都用第一人称", "long_term", 4)
        self.assertEqual(fb["status"], "pending_confirmation")
        pref = fb["preference"]
        row = self.db.q1("SELECT status FROM style_preferences WHERE preference_id=?",
                         (pref["preference_id"],))
        self.assertEqual(row["status"], "pending_confirmation")
        old_snapshot = self.snapshot["snapshot"]["snapshot_id"]
        pack = self.style.retrieve_style({"book_id": self.book_id, "style_snapshot_id": old_snapshot,
                                          "scene_targets": [], "chapter_no": 5})
        self.assertFalse(any("第一人称" in r.get("instruction", "") for r in pack["core_rules"]))
        confirmed = self.style.confirm(self.book_id, pack["profile_version"], None, "op-confirm-2",
                                       self.candidate_hash)
        row = self.db.q1("SELECT status FROM style_preferences WHERE preference_id=?",
                         (pref["preference_id"],))
        self.assertEqual(row["status"], "active")
        pack2 = self.style.retrieve_style({"book_id": self.book_id,
                                           "style_snapshot_id": confirmed["snapshot"]["snapshot_id"],
                                           "scene_targets": [], "chapter_no": 6})
        self.assertTrue(any("第一人称" in r.get("instruction", "") for r in pack2["core_rules"]))
        self.assertTrue(all(isinstance(s, str) for s in pack2["selected_substyles"]))

    def test_non_core_long_term_preference_applied_next_chapter(self) -> None:
        fb = self.style.record_feedback(self.book_id, "以后都少用比喻", "long_term", 4)
        self.assertEqual(fb["status"], "applied_long_term")
        snapshot_id = self.snapshot["snapshot"]["snapshot_id"]
        pack = self.style.retrieve_style({"book_id": self.book_id, "style_snapshot_id": snapshot_id,
                                          "scene_targets": [], "chapter_no": 5})
        self.assertTrue(any("少用比喻" in r.get("instruction", "")
                            and r.get("origin") == "explicit_user_feedback" for r in pack["core_rules"]))
        older = self.style.retrieve_style({"book_id": self.book_id, "style_snapshot_id": snapshot_id,
                                           "scene_targets": [], "chapter_no": 2})
        # 长期偏好按全书范围生效，不随章节变化
        self.assertTrue(any("少用比喻" in r.get("instruction", "") for r in older["core_rules"]))

    def test_feedback_request_id_is_idempotent(self) -> None:
        first = self.style.record_feedback(self.book_id, "对白太长", "current", 3, "fb-1")
        second = self.style.record_feedback(self.book_id, "对白太长", "current", 3, "fb-1")
        self.assertTrue(second["duplicate"])
        self.assertEqual(first["feedback_id"], second["feedback_id"])

    def test_revoke_preference_removes_from_rules(self) -> None:
        fb = self.style.record_feedback(self.book_id, "以后都少用比喻", "long_term", 4)
        pid = fb["preference"]["preference_id"]
        self.style.revoke_preference(self.book_id, pid, "作者收回")
        snapshot_id = self.snapshot["snapshot"]["snapshot_id"]
        pack = self.style.retrieve_style({"book_id": self.book_id, "style_snapshot_id": snapshot_id,
                                          "scene_targets": [], "chapter_no": 5})
        self.assertFalse(any("少用比喻" in r.get("instruction", "") for r in pack["core_rules"]))

    # ---------- FIX-15 ----------
    def test_fit_stage_budget_keeps_hard_constraints(self) -> None:
        bundle = {
            "boundaries": ["不要写超自然"],
            "core_facts": [{"fact_id": "fact-lock", "predicate": "rule", "value": {"value": "主角不能死"}}],
            "relevant_facts": [{"fact_id": f"fact-{i}", "predicate": "misc",
                                "value": {"value": "很长的普通事实" * 4}} for i in range(40)],
            "story_events": [{"event_id": f"ev-{i}", "description": "很久以前的事件" * 5} for i in range(12)],
            "foreshadows": [{"foreshadow_id": f"fs-{i}", "label": "旧线索" * 6} for i in range(10)],
            "recent_summaries": [{"chapter_no": i, "summary": "摘要" * 20} for i in range(3)],
        }
        payload = {"body": "陈默走进码头。", "brief": {"must_happen": []}, "memory": bundle,
                   "authorizations": [], "style_rules": [], "program_findings": [], "job_id": "job-budget",
                   "style_references": [{"excerpt": "参考段落" * 30}]}
        self.db.set_config("generation", {**self.ctx.config_generation, "adapter": "mock",
                                          "mock_mode": "normal", "tested_context_tokens": 4096,
                                          "max_output_tokens": 2048})
        self.workflow._fit_stage_budget("check", payload, 900)
        self.assertEqual(payload["style_references"], [])
        self.assertEqual(bundle["story_events"], [])
        self.assertEqual(bundle["foreshadows"], [])
        self.assertLessEqual(len(bundle["relevant_facts"]), 10)
        self.assertEqual(bundle["boundaries"], ["不要写超自然"])
        self.assertEqual(bundle["core_facts"][0]["fact_id"], "fact-lock")
        draft_payload = {"body": "正文", "brief": {"must_happen": []}, "memory": dict(bundle)}
        self.workflow._fit_stage_budget("draft", draft_payload, 2048)
        self.assertEqual(draft_payload["memory"]["boundaries"], ["不要写超自然"])
        self.db.set_config("generation", {**self.ctx.config_generation, "adapter": "mock",
                                          "mock_mode": "normal", "tested_context_tokens": 2048,
                                          "max_output_tokens": 2048})
        with self.assertRaises(AppError) as ctx:
            self.workflow._fit_stage_budget("check", dict(payload), 900)
        self.assertEqual(ctx.exception.code, "MODEL_CAPABILITY_INSUFFICIENT")

    def test_check_model_report_cached_between_calls(self) -> None:
        submitted = self.workflow.submit(self.book_id, "req-cache", "去码头找人，先别揭穿。")
        job = wait_job(self.workflow, submitted["job"]["job_id"])
        self.assertEqual(job["state"], "DELIVERED")
        row = self.workflow._load(job["job_id"])
        cp = json_loads(row["checkpoint_json"], {})
        body = cp.get("final_body") or cp.get("draft", {}).get("body")
        title = cp.get("final_title") or cp.get("draft", {}).get("title")
        book = self.db.q1("SELECT * FROM books WHERE book_id=?", (self.book_id,))
        self.db.execute("UPDATE jobs SET generation_calls_limit=99, generation_calls_used=0 WHERE job_id=?",
                        (job["job_id"],))
        self.workflow._run_checks(book, cp, body, title, row)
        used_once = int(self.db.q1("SELECT generation_calls_used FROM jobs WHERE job_id=?",
                                   (job["job_id"],))["generation_calls_used"])
        self.workflow._run_checks(book, cp, body, title, row)
        used_twice = int(self.db.q1("SELECT generation_calls_used FROM jobs WHERE job_id=?",
                                    (job["job_id"],))["generation_calls_used"])
        self.assertEqual(used_twice, used_once)
        cached = self.db.q("SELECT 1 FROM audit_events WHERE event_type='check_model_cache' AND book_id=?",
                           (self.book_id,))
        self.assertTrue(cached)

    def test_continuation_merge_deduplicates_overlap(self) -> None:
        first = "第1章 雨夜\n\n雨从傍晚下到深夜，楼道的灯忽明忽暗。"
        second = "雨从傍晚下到深夜，楼道的灯忽明忽暗。陈默靠在墙边数着雨声。"
        merged = ChapterWorkflow._merge_continuation(first, second)
        self.assertEqual(merged.count("雨从傍晚下到深夜"), 1)
        self.assertIn("陈默靠在墙边数着雨声", merged)

    def test_confirm_binds_candidate_own_index_generation(self) -> None:
        first = self.style.rebuild_candidate(self.book_id)
        second = self.style.rebuild_candidate(self.book_id)
        self.assertNotEqual(first["profile"]["index_generation_id"],
                            second["profile"]["index_generation_id"])
        trial = self.style.trial_write(self.book_id, first["profile"]["version"])
        snap = self.style.confirm(self.book_id, first["profile"]["version"], trial["trial_id"],
                                  "op-bind-1", first["profile"]["content_hash"])
        self.assertEqual(snap["snapshot"]["index_generation"], first["profile"]["index_generation_id"])

    def test_evidence_offsets_snap_only_unique_quote(self) -> None:
        dims = {k: "pass" for k in ("direction", "continuity", "authorization", "character",
                                    "style_pov", "style_rhythm", "style_dialogue", "style_inner",
                                    "style_rhetoric", "progress", "ending", "format", "length", "reuse")}
        body = "陈默把信交给老周。"
        report = {"dimensions": dims, "findings": [],
                  "constraints": [{"constraint_id": "1", "status": "met",
                                   "evidence": {"text": "陈默把信交给老周", "start": 0, "end": 2}}]}
        fixed = normalize_model_report(report, body)
        self.assertTrue(validate_model_report(fixed, body)["valid"])
        ambiguous = {"dimensions": dims, "findings": [],
                     "constraints": [{"constraint_id": "1", "status": "met",
                                      "evidence": {"text": "陈默", "start": 0, "end": 1}}]}
        self.assertFalse(validate_model_report(normalize_model_report(ambiguous, "陈默走了。陈默又回来。"),
                                               "陈默走了。陈默又回来。")["valid"])

    def test_model_report_single_evidence_object_and_quote_glyphs_are_normalized(self) -> None:
        dims = {k: "pass" for k in ("direction", "continuity", "authorization", "character",
                                    "style_pov", "style_rhythm", "style_dialogue", "style_inner",
                                    "style_rhetoric", "progress", "ending", "format", "length", "reuse")}
        body = "李明说：“我今天要取回收音机。”"
        report = {"dimensions": dims,
                  "findings": [{"category": "direction", "severity": "minor", "status": "fixed",
                                "evidence": {"text": "李明说：‘我今天要取回收音机。’", "start": 0, "end": 3}}],
                  "constraints": [{"constraint_id": "1", "status": "met",
                                   "evidence": {"text": "李明说：‘我今天要取回收音机。’", "start": 0, "end": 3}}]}
        norm = normalize_model_report(report, body)
        self.assertIsInstance(norm["findings"][0]["evidence"], list)
        self.assertTrue(validate_model_report(norm, body)["valid"])
        self.assertEqual(norm["constraints"][0]["evidence"]["text"], body)
        fabricated = {"dimensions": dims, "findings": [],
                      "constraints": [{"constraint_id": "1", "status": "met",
                                       "evidence": {"text": "王五说：‘我今天要取回电视。’", "start": 0, "end": 12}}]}
        self.assertFalse(validate_model_report(normalize_model_report(fabricated, body), body)["valid"])

    def test_event_summary_foreshadow_unverified_not_written(self) -> None:
        body = "陈默走进仓库，关上灯。"
        ev = [{"text": body, "start": 0, "end": len(body)}]
        delta = {"book_id": self.book_id, "operations": [
            {"op": "add", "entity_type": "story_event", "target_id": "ev-v2",
             "before_version": 0, "after": {"description": "陈默去了北京。"}, "evidence": ev},
            {"op": "add", "entity_type": "recent_summary", "target_id": "rs-v2",
             "before_version": 0, "after": {"summary": "陈默杀死了老周。"}, "evidence": ev},
            {"op": "add", "entity_type": "foreshadow", "target_id": "fs-v2",
             "before_version": 0, "after": {"label": "老周已经死亡。"}, "evidence": ev},
        ]}
        out = self.memory.validate_delta(body, delta)
        self.assertEqual(out["operations"], [])
        self.assertEqual(len(out["rejected"]), 3)
        self.assertIsNone(self.db.q1("SELECT 1 AS n FROM story_events WHERE event_id='ev-v2'"))
        self.assertIsNone(self.db.q1("SELECT 1 AS n FROM recent_summaries WHERE book_id=? AND chapter_no=0",
                                     (self.book_id,)))

    def test_partial_event_description_falls_back_to_body_sentence(self) -> None:
        body = "陈默走进仓库，把箱子收进柜子。"
        ev = [{"text": body, "start": 0, "end": len(body)}]
        delta = {"book_id": self.book_id, "operations": [
            {"op": "add", "entity_type": "story_event", "target_id": "ev-grounded",
             "before_version": 0,
             "after": {"description": "陈默走进仓库，又离开了码头。"}, "evidence": ev},
        ]}
        out = self.memory.validate_delta(body, delta, verifier=stub_verifier)
        self.assertEqual(len(out["operations"]), 1)
        op = out["operations"][0]
        self.assertEqual(op["after"]["description"], body)
        self.assertEqual(op["description_source"], "chapter_body")
        self.assertEqual(out["rejected"], [])

        # 与正文完全无覆盖的事件描述仍然拒绝，不得借回退改写
        wrong = {"book_id": self.book_id, "operations": [
            {"op": "add", "entity_type": "story_event", "target_id": "ev-wrong",
             "before_version": 0,
             "after": {"description": "陈默去了北京。"}, "evidence": ev},
        ]}
        out_bad = self.memory.validate_delta(body, wrong)
        self.assertEqual(out_bad["operations"], [])
        self.assertEqual(len(out_bad["rejected"]), 1)

    def test_sanitize_drops_unlocatable_evidence_to_unknown(self) -> None:
        dims = {k: "pass" for k in ("direction", "continuity", "authorization", "character",
                                    "style_pov", "style_rhythm", "style_dialogue", "style_inner",
                                    "style_rhetoric", "progress", "ending", "format", "length", "reuse")}
        dims["progress"] = "open"
        body = "陈默走进仓库。"
        report = {"dimensions": dims, "findings": [],
                  "constraints": [{"constraint_id": "1", "status": "met",
                                   "evidence": {"text": "顾客取回了收音机。", "start": 0, "end": 5},
                                   "explanation": "模型臆造"}]}
        out = sanitize_model_report(report, body)
        self.assertEqual(out["dimensions"]["progress"], "unknown")
        self.assertEqual(out["constraints"][0]["status"], "unknown")
        self.assertTrue(validate_model_report(out, body)["valid"])

    def test_finding_status_alias_and_quantified_object_are_normalized(self) -> None:
        dims = {k: "pass" for k in ("direction", "continuity", "authorization", "character",
                                    "style_pov", "style_rhythm", "style_dialogue", "style_inner",
                                    "style_rhetoric", "progress", "ending", "format", "length", "reuse")}
        report = {"dimensions": dims, "constraints": [],
                  "findings": [{"category": "format", "severity": "minor", "status": "met",
                                "evidence": []}]}
        norm = normalize_model_report(report, "正文")
        self.assertEqual(norm["findings"][0]["status"], "fixed")
        self.assertTrue(validate_model_report(norm, "正文")["valid"])
        body = "他发现，记录本上的日期与顾客说的不一致。"
        result = evaluate_plot(body, "学徒在维修记录上发现一处不一致。")
        self.assertEqual(result["status"], "met")
        self.assertTrue(result["evidence"])
        contradicted = evaluate_plot("学徒没有发现记录上的不一致。", "学徒在维修记录上发现一处不一致。")
        self.assertEqual(contradicted["status"], "unmet")


if __name__ == "__main__":
    unittest.main()
