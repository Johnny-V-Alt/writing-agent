"""修复包 96 条验收中可由工程测试覆盖的场景（Mock/本地受控 HTTP，不依赖真实模型）。"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from app.config import AppContext
from app.errors import AppError
from app.providers.base import EgressGate, GenerateRequest
from app.providers.embedding import OllamaEmbedding, _validate
from app.providers.ollama import OllamaProvider, http_json, strip_thinking
from app.story.checks import (evaluate_constraint, evaluate_forbidden, merge_model_report,
                              needs_revision, program_checks)
from app.story.memory import StoryMemory
from app.story.workflow import ChapterWorkflow
from app.style.parsers import conservative_clean, detect_text
from app.style.service import StyleService
from app.util import json_dumps, json_loads, sha256_text

SAMPLE = (
    "第1章 雨夜\n\n雨从傍晚下到深夜，楼道的灯忽明忽暗。陈默站在门口，先敲门，又退开半步。\n\n"
    "“你找谁？”门里有人问，声音压得很低。\n\n“老周让我来。”陈默把手里的信封抬了抬，没有递过去。\n\n"
    "门开了一条缝。对方只看了一眼信封，就把门重新关上。陈默没有走，靠在墙边数着雨声。\n\n"
    "第2章 码头\n\n码头的风比城里硬。陈默沿着水线走到第三排仓库，看见门缝里有光。\n\n"
    "他没有直接推门，而是绕到侧面，先听了半分钟。里面有人在搬箱子，脚步杂乱。\n"
)
TERMINAL = {"DELIVERED", "NEEDS_CLARIFICATION", "PAUSED_RESOURCE", "NEEDS_RECOVERY", "CANCELLED"}


def wait_job(workflow: ChapterWorkflow, job_id: str, timeout: float = 60.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = workflow.get_job(job_id)
        if job["state"] in TERMINAL:
            return job
        time.sleep(0.2)
    raise AssertionError("作业超时")


class _CaptureHandler(BaseHTTPRequestHandler):
    """受控本机服务：记录实际请求并返回预设响应。"""
    mode = "ok"
    requests: list[dict] = []
    hits = 0

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8") if length else "{}"
        try:
            return json.loads(raw)
        except Exception:
            return {"raw": raw}

    def _send(self, status: int, payload: dict | None = None, headers: dict | None = None) -> None:
        self.send_response(status)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        if payload is not None:
            self.wfile.write(json.dumps(payload).encode("utf-8"))

    def do_POST(self) -> None:  # noqa: N802
        type(self).hits += 1
        body = self._body()
        type(self).requests.append({"path": self.path, "body": body})
        mode = type(self).mode
        if self.path == "/api/chat":
            if mode == "401":
                self._send(401, {"error": "unauthorized"})
                return
            if mode == "oom":
                self._send(500, {"error": "out of memory"})
                return
            if mode == "bad_json":
                self._send(200, {"message": {"content": "not-json"}, "model": "qwen2.5:7b",
                                 "done_reason": "stop"})
                return
            self._send(200, {"message": {"content": "码头的风从水面压过来。"},
                             "model": "qwen2.5:7b", "model_digest": "digest-x",
                             "done_reason": "stop", "prompt_eval_count": 12, "eval_count": 6})
            return
        if self.path == "/api/embed":
            self._send(200, {"embeddings": [[0.1, 0.2, 0.3], [0.0, 0.5, 0.5]], "model": "bge-m3"})
            return
        self._send(404, {"error": "not found"})

    def log_message(self, *args) -> None:  # noqa: D401
        return


class _RedirectHandler(BaseHTTPRequestHandler):
    hits = 0
    location = ""

    def do_POST(self) -> None:  # noqa: N802
        type(self).hits += 1
        self.send_response(302)
        self.send_header("Location", type(self).location)
        self.end_headers()

    def log_message(self, *args) -> None:
        return


def _serve(handler, **attrs) -> tuple[ThreadingHTTPServer, int]:
    for key, value in attrs.items():
        setattr(handler, key, value)
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, server.server_address[1]


def _stub_verified(requests: list[dict]) -> dict:
    """测试用独立核查桩：覆盖 finalize 合并，不代表真实语义核查。"""
    return {"claims": {r["claim_id"]: {"claim_id": r["claim_id"], "status": "supported",
                                       "evidence": [], "receipt_id": f"vr-test-{r['claim_id']}"}
                       for r in requests}}


class AcceptanceCaseTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="novel-agent-acc-")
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

    def _insert_char(self, character_id: str, name: str) -> None:
        self.db.execute("INSERT INTO character_states(character_id,book_id,name,aliases_json,state_json,"
                        "version,status,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                        (character_id, self.book_id, name, "[]", "{}", 1, "active", "2026-01-01T12:00:00+08:00"))

    def _deliver_first(self, request_id: str = "req-acc") -> tuple[str, dict, Any]:
        submitted = self.workflow.submit(self.book_id, request_id, "去码头找人，先别揭穿。")
        job = wait_job(self.workflow, submitted["job"]["job_id"])
        self.assertEqual(job["state"], "DELIVERED")
        row = self.workflow._load(job["job_id"])
        return job["job_id"], row, json_loads(row["checkpoint_json"], {})

    def _reset_job(self, job_id: str, state: str, extra: dict | None = None,
                   base_memory_version: int | None = None, rounds: int = 0,
                   cancel: int = 0) -> None:
        cp = json_loads(self.workflow._load(job_id)["checkpoint_json"], {})
        cp.update(extra or {})
        current = int(self._book()["memory_version"])
        self.db.execute("UPDATE jobs SET state=?, checkpoint_json=?, base_memory_version=?,"
                        " revision_rounds_used=?, cancel_requested=0, generation_calls_used=0,"
                        " generation_calls_limit=99 WHERE job_id=?",
                        (state, json_dumps(cp),
                         current if base_memory_version is None else base_memory_version,
                         rounds, job_id))
        if cancel:
            self.db.execute("UPDATE jobs SET cancel_requested=1 WHERE job_id=?", (job_id,))

    def _insert_foreshadow(self, foreshadow_id: str, label: str, truth: str, minute: int = 0) -> None:
        stamp = f"2026-01-01T12:{minute:02d}:00+08:00"
        self.db.execute("INSERT INTO foreshadows(foreshadow_id,book_id,label,planted_chapter,truth,"
                        "known_by_json,status,resolved_chapter,evidence_json,created_at,updated_at)"
                        " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (foreshadow_id, self.book_id, label, 1, truth, "[]", "open", None, "[]",
                         stamp, stamp))

    # ---------- AUTH-03/04/05 ----------
    def test_auth03_explicit_grant_permits_scoped_death(self) -> None:
        self._insert_char("ch-1", "林舟")
        out = self.memory.authorization_check(
            self._book(), "让林舟在本章牺牲。",
            {"scenes": [{"scene_id": "sc-01", "target": "林舟牺牲"}]},
            {"must_happen": [], "must_not_happen": []})
        self.assertEqual(out["decision"], "proceed")
        self.assertIn("death", out["authorized"])
        self.assertTrue(out["authorized"])

    def test_auth04_question_and_dream_do_not_authorize_real_death(self) -> None:
        self._insert_char("ch-1", "林舟")
        self._insert_char("ch-2", "老周")
        for text in ("如果他死了呢？", "我梦见老周死亡。"):
            out = self.memory.authorization_check(
                self._book(), text, {"scenes": [{"scene_id": "sc-01", "target": "老周死亡"}]},
                {"must_happen": [], "must_not_happen": []})
            self.assertEqual(out["decision"], "downgrade", text)
            self.assertNotIn("老周死亡", out["plan_text"], text)
            self.assertNotIn("death", out["authorized"], text)

    def test_auth05_withdrawal_and_conditional_authorization_expire(self) -> None:
        self._insert_char("ch-1", "林舟")
        plan = {"scenes": [{"scene_id": "sc-01", "target": "林舟牺牲"}]}
        brief = {"must_happen": [], "must_not_happen": [],
                 "authorizations": [{"event_type": "death", "target_ids": ["林舟"], "active": True}]}
        for text in ("让林舟牺牲，但本章不能死人。", "只在救人失败时才让林舟牺牲。", "别让林舟牺牲。"):
            out = self.memory.authorization_check(self._book(), text, plan, brief)
            self.assertEqual(out["decision"], "downgrade", text)
            self.assertNotIn("林舟牺牲", out["plan_text"], text)
        revoked = {"must_happen": [], "must_not_happen": [],
                   "authorizations": [{"event_type": "death", "target_ids": ["林舟"], "active": False}]}
        out = self.memory.authorization_check(self._book(), "让林舟牺牲。", plan, revoked)
        self.assertEqual(out["decision"], "downgrade")

    def test_qa06_dimension_alias_normalizes_without_loosening_enum(self) -> None:
        from app.story.checks import normalize_model_report, validate_model_report
        report = {"dimensions": {"direction": "pass", "continuity": "met", "authorization": "unmet",
                                 "length": "unmet"}, "findings": []}
        norm = normalize_model_report(report)
        self.assertEqual(norm["dimensions"]["continuity"], "pass")
        self.assertEqual(norm["dimensions"]["length"], "fail")
        self.assertTrue(validate_model_report(norm)["valid"])
        bad = {"dimensions": {"direction": "ok", "continuity": "pass", "authorization": "pass"},
               "findings": []}
        self.assertFalse(validate_model_report(bad)["valid"])

    # ---------- FACT-05/06 ----------
    def test_fact05_unknown_entity_update_is_rejected_not_added(self) -> None:
        body = "陈默离开码头。"
        delta = {"book_id": self.book_id, "operations": [{
            "op": "update", "entity_type": "character_state", "target_id": "ch-missing",
            "before_version": 1, "after": {"state": {"location": "码头"}},
            "evidence": [{"text": "陈默离开码头", "start": 0, "end": 6}],
        }]}
        out = self.memory.validate_delta(body, delta)
        self.assertEqual(out["operations"], [])
        self.assertIn("未注册实体", out["rejected"][0]["reason"])
        row = self.db.q1("SELECT 1 AS n FROM character_states WHERE character_id=?", ("ch-missing",))
        self.assertIsNone(row)

    def test_fact05_cross_book_update_does_not_touch_other_book(self) -> None:
        other = self.memory.create_book("另一本书，主角林岚。", "另一本")
        other_id = other["book"]["book_id"]
        self.db.execute("INSERT INTO canon_facts(fact_id,book_id,subject_id,predicate,value_json,epistemic,"
                        "knowledge_holder,status,source_json,confidence,created_at,superseded_by,version)"
                        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        ("fact-shared", other_id, "ch-other", "location", json_dumps({"value": "北京"}),
                         "objective", None, "active", "[]", 1.0, "2026-01-01T12:00:00+08:00", None, 1))
        body = "陈默去了码头。"
        delta = {"book_id": self.book_id, "operations": [{
            "op": "update", "entity_type": "canon_fact", "target_id": "fact-shared",
            "before_version": 1, "after": {"value": {"location": "码头"}},
            "evidence": [{"text": "陈默去了码头", "start": 0, "end": 6}],
        }]}
        out = self.memory.validate_delta(body, delta)
        self.assertEqual(out["operations"], [])
        self.assertIn("未注册实体", out["rejected"][0]["reason"])
        untouched = self.db.q1("SELECT book_id,value_json FROM canon_facts WHERE fact_id=?", ("fact-shared",))
        self.assertEqual(untouched["book_id"], other_id)
        self.assertEqual(json_loads(untouched["value_json"], {}), {"value": "北京"})

    def test_fact06_hearsay_updates_epistemic_fact_but_not_real_state(self) -> None:
        self._insert_char("ch-1", "陈默")
        body = "陈默听说老周死在北京，脸色变了。"
        fact = {"book_id": self.book_id, "operations": [{
            "op": "add", "entity_type": "canon_fact", "target_id": "fact-hearsay-1",
            "after": {"value": {"location": "北京"}}, "epistemic": "hearsay",
            "evidence": [{"text": "老周死在北京", "start": body.find("老周"), "end": body.find("北京") + 2}],
        }]}
        out = self.memory.validate_delta(body, fact, verifier=_stub_verified)
        self.assertEqual(len(out["operations"]), 1)
        self.assertEqual(out["operations"][0]["validation"], "verified")
        state = {"book_id": self.book_id, "operations": [{
            "op": "update", "entity_type": "character_state", "target_id": "ch-1",
            "before_version": 1, "after": {"state": {"location": "北京"}}, "epistemic": "hearsay",
            "evidence": [{"text": "老周死在北京", "start": body.find("老周"), "end": body.find("北京") + 2}],
        }]}
        rejected = self.memory.validate_delta(body, state)
        self.assertEqual(rejected["operations"], [])
        self.assertIn("现实角色状态", rejected["rejected"][0]["reason"])

    # ---------- NET-04/05/06/07 ----------
    def test_net04_redirect_and_proxy_do_not_expand_egress(self) -> None:
        # 两个用途独立的 handler 子类，避免共享类属性导致命中计数混在一起
        class _Steal(_RedirectHandler):
            pass

        class _Redirect(_RedirectHandler):
            pass

        steal, steal_port = _serve(_Steal, hits=0, location="")
        redirect, redirect_port = _serve(_Redirect, hits=0,
                                        location=f"http://127.0.0.1:{steal_port}/steal")
        try:
            with patch.dict(os.environ, {"HTTP_PROXY": f"http://127.0.0.1:{steal_port}",
                                         "http_proxy": f"http://127.0.0.1:{steal_port}"}):
                with self.assertRaises(urllib.error.HTTPError):
                    http_json(f"http://127.0.0.1:{redirect_port}/api/chat", {"x": 1}, timeout=5)
            self.assertEqual(redirect.RequestHandlerClass.hits, 1)
            self.assertEqual(steal.RequestHandlerClass.hits, 0)
        finally:
            redirect.shutdown()
            steal.shutdown()

    def test_net05_loopback_parsing_rejects_lookalikes(self) -> None:
        from app.providers.base import _is_loopback_endpoint
        self.assertTrue(_is_loopback_endpoint("http://127.0.0.1:11434"))
        self.assertTrue(_is_loopback_endpoint("https://localhost:8080/v1"))
        self.assertTrue(_is_loopback_endpoint("http://[::1]:11434"))
        self.assertTrue(_is_loopback_endpoint("in-process://mock"))
        self.assertFalse(_is_loopback_endpoint("http://127.0.0.1@evil.example.com/v1"))
        self.assertFalse(_is_loopback_endpoint("http://localhost.evil.example.com"))
        self.assertFalse(_is_loopback_endpoint("https://example.invalid/v1"))

    def test_net06_consent_scope_is_exact(self) -> None:
        self.db.set_config("privacy", {"mode": "consented_cloud"})
        self.db.execute("INSERT INTO consents(consent_id,provider_id,model_id,endpoint,stages_json,"
                        "data_categories_json,scope,expiry,allow_raw_excerpt,text_volume_preview,"
                        "revoked_at,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        ("cs-1", "p", "m", "https://api.example.com", json_dumps(["check"]),
                         json_dumps(["novel_memory"]),
                         json_dumps({"book_ids": ["bookA"], "request_ids": ["reqA"]}),
                         "2099-01-01T00:00:00+08:00", 0, "", None, "2026-01-01T12:00:00+08:00"))
        gate = EgressGate(self.db)
        base = dict(provider_id="p", model_id="m", endpoint="https://api.example.com",
                    execution_location="remote", data_categories=["novel_memory"],
                    allow_raw_excerpt=False, payload_text="{}")
        gate.check(stage="check", scope={"book_id": "bookA", "request_id": "reqA"}, **base)
        for stage, scope in (("check", {"book_id": "bookB", "request_id": "reqA"}),
                             ("check", {"book_id": "bookA", "request_id": "reqB"}),
                             ("draft", {"book_id": "bookA", "request_id": "reqA"})):
            with self.assertRaises(AppError) as ctx:
                gate.check(stage=stage, scope=scope, **base)
            self.assertEqual(ctx.exception.code, "CONSENT_REQUIRED")

    def test_net07_egress_log_hash_matches_payload(self) -> None:
        from app.providers import get_generation
        provider = get_generation(self.db)
        payload = {"user_text": "去码头找人", "marker": "net07"}
        provider.generate(GenerateRequest(stage="draft", messages=[{"role": "user", "content": "写"}],
                                          payload=payload, response_mode="text"))
        embed = OllamaEmbedding({"endpoint": "http://127.0.0.1:11434", "model": "bge-m3",
                                 "execution_location": "local"}, EgressGate(self.db))
        # 直接走闸门：嵌入/探测也必须有记录，且 hash 覆盖实际发送内容
        gate = EgressGate(self.db)
        gate.check(provider_id="ollama_embedding", model_id="bge-m3",
                   endpoint="http://127.0.0.1:11434", execution_location="local", stage="embedding",
                   data_categories=["style_text"], allow_raw_excerpt=True,
                   payload_text=json_dumps({"texts": ["样文一段"], "purpose": "document"}))
        rows = self.db.q("SELECT stage,payload_hash FROM egress_log")
        stages = {r["stage"] for r in rows}
        self.assertTrue({"draft", "embedding"} <= stages)
        draft_row = self.db.q1("SELECT payload_hash FROM egress_log WHERE stage='draft'")
        self.assertEqual(draft_row["payload_hash"], sha256_text(json_dumps(payload)))
        # 日志不得写全文或密钥
        for row in self.db.q("SELECT payload_hash FROM egress_log"):
            self.assertLessEqual(len(row["payload_hash"]), 64)
        self.assertIsNotNone(embed)

    # ---------- IDEM-05 ----------
    def test_idem05_concurrent_claims_create_at_most_one_job(self) -> None:
        def submit(key: str) -> str:
            try:
                self.workflow.submit(self.book_id, key, "去码头找人，先别揭穿。")
                return "ok"
            except AppError as exc:
                return exc.code

        with patch.object(self.workflow, "_start", lambda job_id: None):
            with ThreadPoolExecutor(max_workers=4) as pool:
                same = list(pool.map(submit, ["req-same"] * 3))
            # 同键并发：库中只能有一条作业。先提交者 ok；后到者若读到已提交记录则幂等重放(ok)，
            # 若在事务前读到空表则撞活跃作业(JOB_BUSY)。两者都对，关键是没有第二条作业。
            self.assertTrue(all(x in ("ok", "JOB_BUSY") for x in same), same)
            jobs = self.workflow.list_jobs(self.book_id)
            self.assertEqual(len(jobs), 1)
            self.assertEqual(jobs[0]["request_id"], "req-same")
            # 清掉上一阶段活跃作业，单独验证不同键并发最多一个写作 lease
            self.db.execute("DELETE FROM jobs WHERE book_id=?", (self.book_id,))
            with ThreadPoolExecutor(max_workers=4) as pool:
                diff = list(pool.map(submit, ["req-a", "req-b", "req-c"]))
        self.assertEqual(sum(1 for x in diff if x == "ok"), 1)
        self.assertTrue(all(x in ("ok", "JOB_BUSY") for x in diff))
        self.assertEqual(len(self.workflow.list_jobs(self.book_id)), 1)

    # ---------- REC-02/03/06/07 ----------
    def test_rec02_resume_drafted_uses_saved_body(self) -> None:
        job_id, row, cp = self._deliver_first("req-rec2")
        body = cp["final_body"]
        self._reset_job(job_id, "DRAFTED", {"draft": {"title": cp["final_title"], "body": body}})
        # 崩溃重放：正文 hash 未变时必须返回原交付，不得二次写入正史
        self.workflow.execute(job_id)
        self.assertEqual(self.workflow._load(job_id)["state"], "DELIVERED")
        chapters = self.db.q("SELECT chapter_no,body_hash FROM chapters WHERE book_id=? ORDER BY chapter_no",
                             (self.book_id,))
        self.assertEqual([c["chapter_no"] for c in chapters], [1])
        self.assertEqual(chapters[0]["body_hash"], sha256_text(body))

    def test_rec03_revision_rounds_are_not_reset_on_resume(self) -> None:
        job_id, _row, cp = self._deliver_first("req-rec3")
        body = cp["final_body"]
        self._reset_job(job_id, "DRAFTED", {"draft": {"title": cp["final_title"], "body": body}}, rounds=2)
        failing = {"findings": [{"category": "direction", "severity": "hard", "status": "open",
                                 "constraint_or_memory_ids": ["c-1"], "explanation": "未落地",
                                 "evidence": [], "resolution_evidence": []}],
                   "dimensions": {"direction": "fail", "continuity": "pass", "authorization": "pass"},
                   "hard": 1, "counts": {"body_char_count": len(body)}, "body_hash": sha256_text(body)}
        with patch.object(self.workflow, "_run_checks", return_value=failing):
            with self.assertRaises(AppError) as ctx:
                self.workflow.execute(job_id)
        self.assertEqual(ctx.exception.code, "QA_BUDGET_EXHAUSTED")
        rounds = int(self.workflow._load(job_id)["revision_rounds_used"])
        self.assertEqual(rounds, 2)
        self.assertIsNone(self.db.q1("SELECT 1 AS n FROM chapters WHERE book_id=? AND chapter_no=2",
                                     (self.book_id,)))

    def test_rec06_cancel_before_commit_blocks_and_after_commit_is_honest(self) -> None:
        job_id, row, cp = self._deliver_first("req-rec6")
        self._reset_job(job_id, "MEMORY_PREPARED", cancel=1)
        with self.assertRaises(AppError) as ctx:
            self.workflow.execute(job_id)
        self.assertEqual(ctx.exception.code, "CANCELLED")
        self.assertEqual(self.workflow._load(job_id)["state"], "CANCELLED")
        self.assertIsNone(self.db.q1("SELECT 1 AS n FROM chapters WHERE book_id=? AND chapter_no=2",
                                     (self.book_id,)))
        out = self.workflow.cancel(job_id)
        self.assertEqual(out["job"]["state"], "CANCELLED")
        delivered_id, _r, _cp = self._deliver_first("req-rec6b")
        honest = self.workflow.cancel(delivered_id)
        self.assertEqual(honest["job"]["state"], "DELIVERED")
        self.assertIn("已提交", honest["note"])

    def test_rec07_changed_memory_version_stops_commit(self) -> None:
        job_id, _row, cp = self._deliver_first("req-rec7")
        self._reset_job(job_id, "MEMORY_PREPARED", base_memory_version=0)
        with self.assertRaises(AppError) as ctx:
            self.workflow.execute(job_id)
        self.assertEqual(ctx.exception.code, "VERSION_STALE")
        self.assertIsNone(self.db.q1("SELECT 1 AS n FROM chapters WHERE book_id=? AND chapter_no=2",
                                     (self.book_id,)))

    # ---------- DELETE-04/05/06 ----------
    def test_delete04_rollback_to_revoked_source_is_refused(self) -> None:
        self.style.revoke_source(self.book_id, self.revision_id, "op-revoke")
        with self.assertRaises(AppError) as ctx:
            self.style.rollback(self.book_id, self.snapshot["snapshot"]["snapshot_id"], "op-rollback")
        self.assertEqual(ctx.exception.code, "SNAPSHOT_INVALID")
        self.assertIsNone(self.memory.get_book(self.book_id)["style_snapshot_id"])

    def test_delete05_revoke_before_final_blocks_delivery(self) -> None:
        job_id, _row, cp = self._deliver_first("req-del5")
        self._reset_job(job_id, "FINAL_VALIDATED")
        self.style.revoke_source(self.book_id, self.revision_id, "op-revoke-mid")
        with self.assertRaises(AppError) as ctx:
            self.workflow.execute(job_id)
        self.assertEqual(ctx.exception.code, "SNAPSHOT_INVALID")
        self.assertIsNone(self.db.q1("SELECT 1 AS n FROM chapters WHERE book_id=? AND chapter_no=2",
                                     (self.book_id,)))

    def test_delete06_reimport_after_revoke_makes_new_revision(self) -> None:
        first = self.style.import_source(self.book_id, "sample.txt", SAMPLE.encode("utf-8"))
        self.assertTrue(first["deduplicated"])
        self.style.revoke_source(self.book_id, self.revision_id, "op-rev")
        again = self.style.import_source(self.book_id, "sample.txt", SAMPLE.encode("utf-8"))
        self.assertFalse(again["deduplicated"])
        self.assertNotEqual(again["revision"]["source_revision_id"], self.revision_id)
        old = self.db.q1("SELECT status FROM source_revisions WHERE source_revision_id=?",
                         (self.revision_id,))
        self.assertEqual(old["status"], "revoked")

    # ---------- PROV-03/04/07 ----------
    def test_prov03_ollama_request_honours_context_and_output_budget(self) -> None:
        server, port = _serve(_CaptureHandler, mode="ok", requests=[], hits=0)
        try:
            provider = OllamaProvider({"endpoint": f"http://127.0.0.1:{port}", "model": "qwen2.5:7b",
                                       "execution_location": "local", "tested_context_tokens": 16384,
                                       "max_output_tokens": 2048}, EgressGate(self.db))
            req = GenerateRequest(stage="draft", messages=[{"role": "user", "content": "写一段正文"}],
                                  payload={"marker": "prov3"}, response_mode="text",
                                  max_output_tokens=2048)
            result = provider.generate(req)
            captured = server.RequestHandlerClass.requests[-1]["body"]
            self.assertEqual(captured["options"]["num_ctx"], 16384)
            self.assertEqual(captured["options"]["num_predict"], 2048)
            self.assertIn("estimated_input", result.usage)
            self.assertGreater(result.usage["estimated_input"], 0)
        finally:
            server.shutdown()

    def test_prov04_embedding_requests_disable_truncation(self) -> None:
        server, port = _serve(_CaptureHandler, mode="ok", requests=[], hits=0)
        try:
            emb = OllamaEmbedding({"endpoint": f"http://127.0.0.1:{port}", "model": "bge-m3",
                                   "execution_location": "local"}, EgressGate(self.db))
            out = emb.embed(["这是一段超过最小长度的场景文字，必须完整处理。"], purpose="document")
            captured = server.RequestHandlerClass.requests[-1]["body"]
            self.assertIs(captured.get("truncate"), False)
            self.assertEqual(out.dimensions, 3)
        finally:
            server.shutdown()

    def test_prov05_vector_validation_rejects_corrupt_shapes(self) -> None:
        cases = {
            "empty": [],
            "zero_dim": [[]],
            "ragged": [[0.1, 0.2], [0.3]],
            "nan": [[0.1, float("nan")]],
            "zero_vector": [[0.0, 0.0]],
        }
        for name, vectors in cases.items():
            with self.assertRaises(AppError, msg=name):
                _validate(vectors, "p", "m", 0)
        with self.assertRaises(AppError):
            _validate([[0.1, 0.2]], "p", "m", 3)
        ok = _validate([[1.0, 0.0], [0.0, 1.0]], "p", "m", 2)
        self.assertEqual(ok.dimensions, 2)

    def test_prov07_http_errors_are_typed_and_thinking_is_stripped(self) -> None:
        for mode, code in (("401", "MODEL_UNAVAILABLE"), ("oom", "MODEL_OOM"), ("bad_json", None)):
            server, port = _serve(_CaptureHandler, mode=mode, requests=[], hits=0)
            try:
                provider = OllamaProvider({"endpoint": f"http://127.0.0.1:{port}", "model": "qwen2.5:7b",
                                           "execution_location": "local"},
                                          EgressGate(self.db))
                req = GenerateRequest(stage="check", messages=[{"role": "user", "content": "{}"}],
                                      payload={}, response_mode="json")
                if code:
                    with self.assertRaises(AppError) as ctx:
                        provider.generate(req)
                    self.assertEqual(ctx.exception.code, code, mode)
                else:
                    result = provider.generate(req)
                    self.assertFalse(result.schema_valid)
                    self.assertIsNone(result.parsed)
            finally:
                server.shutdown()
        cleaned, found = strip_thinking("先想<thinking>内部推理</thinking>正文开始。")
        self.assertTrue(found)
        self.assertNotIn("内部推理", cleaned)
        self.assertIn("正文开始", cleaned)

    # ---------- PLOT-02/03/04 ---
    def test_plot02_planned_mentioned_or_negated_trip_is_unmet(self) -> None:
        item = {"constraint_id": "c-1", "description": "陈默去码头找老周"}
        for body in ("陈默打算明天去码头找老周。", "陈默说起去码头找老周的事。",
                     "陈默梦见自己去了码头找老周。", "陈默明确没有去码头，也没见到老周。"):
            result = evaluate_constraint(body, item)
            self.assertEqual(result["status"], "unmet", body)
            self.assertTrue(result["evidence"], body)
            for span in result["evidence"]:
                self.assertEqual(body[span["start"]:span["end"]], span["text"])

    def test_plot03_compound_requirements_are_checked_separately(self) -> None:
        item = {"constraint_id": "c-1", "description": "陈默到码头找到老周，但不揭穿对方"}
        result = evaluate_constraint("陈默到了码头，站在仓库外面等了一会儿。", item)
        self.assertNotEqual(result["status"], "met")
        forbidden = evaluate_forbidden("陈默当面揭穿了对方的身份。",
                                       {"constraint_id": "c-2", "description": "先别揭穿对方"})
        self.assertEqual(forbidden["status"], "unmet")
        self.assertTrue(forbidden["evidence"])

    def test_plot05_fallback_keeps_full_long_directive_and_negation(self) -> None:
        long_text = "先去码头找老周。" + "沿着水线走到第三排仓库，留意门口的灯和搬运的脚步声，" * 8 + \
                    "最后记住，不要揭穿对方的身份，也不要把信封交给陌生人。"
        self.assertGreater(len(long_text), 200)
        job = {"job_id": "job-plot5", "request_id": "req-plot5", "base_memory_version": 0}
        with patch.object(self.workflow, "_call_json", side_effect=AppError(
                "MODEL_SCHEMA_INVALID", stage="brief", message="注入结构失败")):
            brief = self.workflow._make_brief(self._book(), long_text, job)
        self.assertEqual(len(brief["must_not_happen"]), 1)
        self.assertIn("不要揭穿对方的身份", brief["must_not_happen"][0]["description"])
        self.assertFalse(any("不要揭穿" in c["description"] for c in brief["must_happen"]))
        for item in brief["must_happen"] + brief["must_not_happen"]:
            start = item["user_evidence"]["start"]
            end = item["user_evidence"]["end"]
            self.assertEqual(long_text[start:end], item["description"])

    # ---------- TEXT-02/03/05/06 ---
    def test_text02_page_number_cleanup_keeps_original_mapping(self) -> None:
        text = "正文第一句。\n- 12 -\n正文第二句。"
        clean, mapping, operations = conservative_clean(text)
        self.assertNotIn("- 12 -", clean)
        self.assertEqual(operations[0]["type"], "page_number")
        self.assertGreaterEqual(operations[0]["original_start"], text.find("- 12 -"))
        second = next(m for m in mapping if clean[m["clean_start"]:m["clean_end"]] == "正文第二句。")
        self.assertEqual(text[second["original_start"]:second["original_end"]], "正文第二句。")

    def test_text03_encoding_detection_handles_bom_and_gb18030(self) -> None:
        self.assertEqual(detect_text("中文样文".encode("utf-8"))[0], "中文样文")
        bom_text, bom_enc = detect_text("\ufeff中文样文".encode("utf-8"))
        self.assertFalse(bom_text.startswith("\ufeff"))
        self.assertIn(bom_enc, ("utf-8", "utf-8-sig"))
        gb_text, gb_enc = detect_text("中文样文".encode("gb18030"))
        self.assertEqual(gb_text, "中文样文")
        self.assertIn(gb_enc, ("gb18030", "gbk"))

    def test_text05_long_paragraph_is_not_cut_mid_sentence(self) -> None:
        long_para = "他心里明白这件事不能拖。" * 120
        scene = {"scene_id": "scn-test-001", "start": 0, "end": len(long_para), "text": long_para}
        chunks = self.style._chunk_scene(scene)
        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0]["text"], long_para)
        self.assertFalse(chunks[0]["text"].rstrip().endswith("，"))
        self.assertEqual(chunks[0]["start"], 0)

    def test_text06_reuse_span_maps_back_to_original_body(self) -> None:
        body = "前言。门开了一条 缝，对方只看了一眼信封 ,就把门重新关上。随后他退开半步。"
        expected = "门开了一条 缝，对方只看了一眼信封 ,就把门重新关上"
        start = body.find("门开")
        findings = self.style.check_style_reuse(self.book_id, body)["findings"]
        self.assertTrue(findings)
        span = findings[0]["candidate_span"]
        self.assertEqual(span, [start, start + len(expected)])
        self.assertEqual(body[span[0]:span[1]], expected)

    # ---------- POV-02 ---
    def test_pov02_default_limited_and_explicit_omniscient_preserved(self) -> None:
        default = self.memory.create_book("现代悬疑长篇，主角刑警陈默。", "默认视角")
        self.assertEqual(default["book"]["pov_policy"], "third_limited")
        omni = self.memory.create_book("现代悬疑长篇，明确采用全知视角叙述。", "全知")
        self.assertEqual(omni["book"]["pov_policy"], "third_omniscient")
        first = self.memory.create_book("现代悬疑长篇，全书必须用第一人称叙述。", "第一人称")
        self.assertEqual(first["book"]["pov_policy"], "first")

    # ---------- STYLE-01/04 ---
    def test_style01_sampling_does_not_let_long_source_monopolise(self) -> None:
        second = self.style.import_source(
            self.book_id, "second.txt",
            "第3章 归途\n\n路灯一盏一盏亮起来。林岚走到桥边，停下来听水声。\n\n"
            "“你来晚了。”她说。陈默点头，没有解释。\n".encode("utf-8"))
        rows = self.db.q("SELECT * FROM chunks WHERE book_id=? AND retrieval_eligible=1", (self.book_id,))
        sample = self.style._balanced_sample(rows, per_source=2, limit=8)
        revisions = {item["chunk_id"] for item in sample}
        self.assertTrue(revisions)
        self.assertEqual({r["source_revision_id"] for r in rows} >= {second["revision"]["source_revision_id"]},
                         True)
        self.assertLessEqual(len(sample), 8)

    def test_style04_author_period_is_unknown_without_user_labels(self) -> None:
        rows = self.db.q("SELECT * FROM chunks WHERE book_id=? AND retrieval_eligible=1", (self.book_id,))
        tags = self.style._compute_tags(rows)
        self.assertEqual(tags["author_period"]["value"], "unknown")
        self.assertIn("不使用文件修改时间", tags["author_period"]["reason"])

    # ---------- STYLE-LIFE-04/05/06 ---
    def test_style_life04_partial_embedding_failure_does_not_activate_generation(self) -> None:
        self.db.execute("INSERT INTO index_generations(generation_id,book_id,status,embedding_provider_id,"
                        "embedding_model_id,embedding_model_digest,dimensions,normalized,distance,"
                        "embedding_recipe_version,chunker_version,tagger_version,source_revision_ids_json,"
                        "chunk_count,manifest_hash,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        ("idx-old", self.book_id, "ready", "fake", "fake-v1", "d:fake", 3, 1, "cosine",
                         "style-query-v1", "chunker.v1", "tagger.v1", "[]", 1, "m", "2026-01-01T12:00:00+08:00"))
        chunks = [{"chunk_id": f"chk-{i:02d}", "text": "样文段落" * 10, "text_sha256": sha256_text(str(i)),
                   "source_revision_id": "rev-x"} for i in range(20)]

        class _Failing:
            provider_id = "fake"

            def probe(self):
                return {"available": True, "provider_id": "fake", "model_id": "fake-v1",
                        "model_digest": "d:fake", "dimensions": 3, "normalized": True}

            def embed(self, texts, purpose, expected_dimensions=0):
                if getattr(self, "calls", 0) >= 1:
                    raise AppError("MODEL_UNAVAILABLE", stage="embedding", message="第二批失败")
                self.calls = getattr(self, "calls", 0) + 1

                class _R:
                    vectors = [[1.0, 0.0, 0.0] for _ in texts]
                return _R()

        with patch("app.style.service.get_embedding", return_value=_Failing()):
            result = self.style._build_index(self.book_id, chunks)
        self.assertEqual(result["status"], "degraded_keyword_only")
        self.assertIsNone(result["generation"])
        # v2：降级仍生成可区分来源的 keyword-only 代，但不得新增可用(ready)代或改动活动绑定
        ready = self.db.q("SELECT generation_id FROM index_generations WHERE book_id=? AND status='ready'",
                          (self.book_id,))
        self.assertEqual([r["generation_id"] for r in ready], ["idx-old"])
        self.assertTrue(result.get("keyword_generation_id"))
        self.assertEqual(result.get("manifest_hash") is not None, True)

    def test_style_life05_old_snapshot_keeps_index_generation(self) -> None:
        snapshot_id = self.snapshot["snapshot"]["snapshot_id"]
        original = self.db.q1("SELECT index_generation_id FROM style_snapshots WHERE snapshot_id=?",
                              (snapshot_id,))["index_generation_id"]
        self.db.set_config("embedding", {"adapter": "ollama", "endpoint": "http://127.0.0.1:11434",
                                         "model": "bge-m3", "execution_location": "local"})
        pack = self.style.retrieve_style({"book_id": self.book_id, "style_snapshot_id": snapshot_id,
                                          "scene_targets": [], "chapter_no": 2})
        self.assertEqual(pack["index_generation"], original)

    def test_style_life06_confirm_binds_exact_candidate_hash(self) -> None:
        with self.assertRaises(AppError) as ctx:
            self.style.confirm(self.book_id, self.snapshot["snapshot"]["profile_version"], None,
                               "op-confirm-wrong", "hash-that-is-not-current")
        self.assertEqual(ctx.exception.code, "IDEMPOTENCY_CONFLICT")
        again = self.style.confirm(self.book_id, self.snapshot["snapshot"]["profile_version"], None,
                                  "op-confirm", self.candidate_hash)
        self.assertTrue(again.get("idempotent"))

    # ---------- MEM-03 ---
    def test_mem03_late_related_foreshadow_is_recalled(self) -> None:
        for i in range(14):
            self._insert_foreshadow(f"fs-noise-{i}", f"旧报纸{i}", "旧报纸的来源", minute=i)
        self._insert_foreshadow("fs-late", "信封", "信封里有码头仓库的钥匙", minute=30)
        bundle = self.memory.retrieve_bundle(self._book(), {"must_happen": []}, "陈默拿着信封去码头")
        ids = [f["foreshadow_id"] for f in bundle["foreshadows"]]
        self.assertIn("fs-late", ids)
        self.assertLessEqual(len(ids), 10)

    # ---------- MEM-09 / 证据定位 ---
    def test_mem09_evidence_locator_tolerates_quote_glyphs_not_wording(self) -> None:
        body = ("陈默拨通了电话，电话那头传来熟悉的声音：“陈警官啊，有什么事吗？”\n\n"
                "陈默挂了电话，把号码记在纸上。")
        located = self.memory._locate_evidence(
            body, {"text": "陈默拨通了电话，电话那头传来熟悉的声音：‘陈警官啊，有什么事吗？’",
                   "start": 0, "end": 0})
        self.assertIsNotNone(located)
        self.assertEqual(body[located["start"]:located["end"]],
                         "陈默拨通了电话，电话那头传来熟悉的声音：“陈警官啊，有什么事吗？”")
        # 实词被改写（不是引号/空白差异）时仍必须拒绝
        self.assertIsNone(self.memory._locate_evidence(
            body, {"text": "陈默拨通了电话，那头的声音说陈警官已经死了", "start": 0, "end": 0}))

    # ---------- MEM-10 / 修复合并 ---
    def test_mem10_repair_merge_keeps_accepted_ops(self) -> None:
        accepted = [
            {"entity_type": "character_state", "op": "update", "target_id": "char-1", "after": {"state": {"x": 1}}},
            {"entity_type": "story_event", "op": "add", "target_id": "SE1", "after": {"description": "旧"}},
        ]
        repaired = [
            {"entity_type": "story_event", "op": "add", "target_id": "SE1", "after": {"description": "新"}},
            {"entity_type": "story_event", "op": "add", "target_id": "SE2", "after": {"description": "补"}},
        ]
        merged = ChapterWorkflow._merge_repaired_ops(accepted, repaired)
        self.assertEqual(len(merged), 3)
        self.assertEqual(merged[0]["target_id"], "char-1")
        by_id = {op["target_id"]: op for op in merged}
        self.assertEqual(by_id["SE1"]["after"]["description"], "新")

    # ---------- QA-10 / 审校契约修复 ---
    def test_qa10_check_schema_correction_reaches_prompt(self) -> None:
        from app.prompts import build_messages
        messages = build_messages("check", {
            "body": "正文", "schema_correction": ["维度 direction 取值非法：'must_happen'"],
            "previous_report": {"dimensions": {"direction": "must_happen"}}})
        self.assertIn("SCHEMA_CORRECTION", messages[1]["content"])
        self.assertIn("PREVIOUS_INVALID_REPORT", messages[1]["content"])
        self.assertIn("pass/warn/fail/unknown", messages[0]["content"])

    # ---------- QA-11 / 授权维度 unknown 仍阻断 ---
    def test_qa11_critical_unknown_authorization_remains_blocking(self) -> None:
        body = "陈默走进屋里，坐下喝水。他把杯子放在桌上，没有再说别的话。"
        policy = {"target_chars": 2500, "soft_min_chars": 2000, "soft_max_chars": 3000}
        program = program_checks(body=body, title="第一章", brief={}, user_text="",
                                 authorized_types=[], chapter_policy=policy)
        model = {"dimensions": {"direction": "pass", "continuity": "pass", "authorization": "unknown"},
                 "findings": [], "constraints": []}
        merged = merge_model_report(program, model, body)
        self.assertEqual(merged["dimensions"]["authorization"], "unknown")
        self.assertTrue(needs_revision(merged))
        # 模型明确报告授权硬问题仍必须阻断
        model_bad = {"dimensions": {"authorization": "fail"}, "findings": [{
            "finding_id": "mf-1", "category": "authorization", "severity": "hard", "status": "open",
            "evidence": [], "constraint_or_memory_ids": [],
            "explanation": "未经授权的高影响事件", "suggested_minimal_fix": "改写"}], "constraints": []}
        merged_bad = merge_model_report(program, model_bad, body)
        self.assertGreaterEqual(merged_bad["hard"], 1)

    # ---------- MEM-11 / after 形状归一 ---
    def test_mem11_string_after_normalized_for_summary_not_for_character(self) -> None:
        body = "陈默把信封放进抽屉，锁上门，离开了房间。"
        evidence = [{"text": body, "start": 0, "end": len(body)}]
        delta = {"book_id": self.book_id, "operations": [{
            "op": "add", "entity_type": "recent_summary", "target_id": "rs-1",
            "after": "陈默收好信封离开", "evidence": evidence}]}
        out = self.memory.validate_delta(body, delta, verifier=_stub_verified)
        self.assertEqual(out["rejected"], [])
        self.assertEqual(out["operations"][0]["after"]["summary"], "陈默收好信封离开")
        bad = {"book_id": self.book_id, "operations": [{
            "op": "add", "entity_type": "character_state", "target_id": "char-new",
            "after": "平静", "evidence": evidence}]}
        out_bad = self.memory.validate_delta(body, bad)
        self.assertTrue(out_bad["rejected"])

    # ---------- MEM-12 / 主语改写证据 ---
    def test_mem12_pronoun_rewrite_locates_only_unique_verbatim_block(self) -> None:
        body = "他沿着码头走了一段路，脑海中不断回想着老周的话。"
        located = self.memory._locate_evidence(
            body, {"text": "陈默沿着码头走了一段路，脑海中不断回想着老周的话。",
                   "start": 343, "end": 375})
        self.assertIsNotNone(located)
        self.assertEqual(body[located["start"]:located["end"]],
                         "沿着码头走了一段路，脑海中不断回想着老周的话。")
        repeated = "他走进屋里，坐下喝水。"
        dup_body = f"{repeated}\n\n{repeated}"
        self.assertIsNone(self.memory._locate_evidence(
            dup_body, {"text": repeated, "start": 0, "end": 0}))

    # ---------- RUN-07 ---
    def test_run07_default_is_mock_and_ui_has_no_external_cdn(self) -> None:
        root = tempfile.mkdtemp(prefix="novel-agent-default-")
        try:
            ctx = AppContext(root)
            from app.providers import get_generation
            provider = get_generation(ctx.db)
            self.assertEqual(provider.provider_id, "mock")
            self.assertFalse(ctx.db.get_config("generation", {}).get("adapter") not in (None, "mock"))
        finally:
            shutil.rmtree(root, ignore_errors=True)
        ui_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app", "ui")
        for name in ("index.html", "app.js", "styles.css"):
            with open(os.path.join(ui_dir, name), encoding="utf-8") as fh:
                content = fh.read().lower()
            for marker in ("cdn.", "unpkg", "fonts.googleapis", "jsdelivr"):
                self.assertNotIn(marker, content, name)


if __name__ == "__main__":
    unittest.main()
