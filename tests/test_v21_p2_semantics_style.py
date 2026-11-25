"""v2.1 P2 剩余项回归：引文消歧、语义分工、语义 POV、视角强过滤、场景规则消费、
索引代隔离、样文/正文分别授权、嵌入基址与认证。"""
from __future__ import annotations

import json
import shutil
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from app.config import AppContext
from app.errors import AppError
from app.providers.base import EgressGate
from app.providers.embedding import OllamaEmbedding, OpenAICompatEmbedding
from app.providers.openai_compat import OpenAICompatProvider
from app.story.verification import (consume_receipts, locate_quote, review_quality,
                                    verify_claims)
from app.util import json_dumps, sha256_text

FIRST_PERSON = (
    "我把门锁上，沿着巷子往里走。雨落在伞面上，声音很碎。\n\n"
    "“他昨天来过。”摊主说，“他问我有没有见过你。”\n\n我停下来，回头看了一眼。摊子的灯灭了。\n\n"
    "“他还说，他明天还会来。”摊主又补了一句。\n\n我没有回答，继续往前走。巷子尽头的墙上有水渍。\n"
)
COMMENTARY = (
    "第1章 香烟\n\n他转身把烟盒放回桌上。他把烟盒推远，停了一会儿。\n\n"
    "烟丝的干燥程度，其实说明它放了很久。因为潮气会先让烟丝发软，所以这盒烟不该出现在海边的仓库。\n\n"
    "所谓“新货”，说到底只是换个包装。可见，这个结论并不难下。\n"
)


class _OpenAIHandler(BaseHTTPRequestHandler):
    calls: list[dict] = []

    def _record(self, body: dict | None = None) -> None:
        type(self).calls.append({"path": self.path, "headers": dict(self.headers),
                                 "body": body or {}})

    def do_GET(self) -> None:  # noqa: N802
        self._record()
        self._send({"data": [{"id": "m-a"}]})

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8") if length else "{}"
        try:
            body = json.loads(raw)
        except Exception:
            body = {"raw": raw}
        self._record(body)
        if self.path == "/v1/embeddings":
            inputs = body.get("input") or []
            self._send({"data": [{"embedding": [0.1, 0.2, 0.3, 0.4]} for _ in inputs],
                        "model": body.get("model") or "m"})
            return
        self._send({"choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}],
                    "model": "m-a", "usage": {"prompt_tokens": 3, "completion_tokens": 2}})

    def _send(self, payload: dict) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(payload).encode("utf-8"))

    def log_message(self, *args) -> None:
        return


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="novel-agent-p2-")
        self.ctx = AppContext(self.root)
        self.db = self.ctx.db
        self.db.set_config("generation", {**self.ctx.config_generation, "adapter": "mock",
                                          "mock_mode": "normal", "tested_context_tokens": 8192,
                                          "max_output_tokens": 2048})
        self.db.set_config("chapter", {**self.ctx.config_chapter, "target_chars": 1000,
                                       "soft_min_chars": 500, "soft_max_chars": 1400})
        self.server = None

    def tearDown(self) -> None:
        if self.server is not None:
            self.server.shutdown()
        shutil.rmtree(self.root, ignore_errors=True)

    def _serve_openai(self) -> int:
        _OpenAIHandler.calls = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _OpenAIHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self.server.server_address[1]

    def _book_and_snapshot(self, sample: str, title: str = "夜班"):
        from app.story.memory import StoryMemory
        from app.style.service import StyleService
        self.memory = StoryMemory(self.ctx)
        self.style = StyleService(self.ctx)
        book = self.memory.create_book("现代悬疑长篇，主角刑警陈默，沿海小城。", title)
        book_id = book["book"]["book_id"]
        self.style.import_source(book_id, "sample.txt", sample.encode("utf-8"))
        candidate = self.style.rebuild_candidate(book_id)
        trial = self.style.trial_write(book_id)
        snap = self.style.confirm(book_id, trial["profile_version"], trial["trial_id"],
                                  "op-confirm", candidate["profile"]["content_hash"])
        return book_id, candidate, snap


class QuoteDisambiguationTest(_Base):
    """QA-02：重复引文与任意短子串都不能被程序定位成证据。"""

    def test_duplicate_sentence_and_short_fragment_are_unknown(self) -> None:
        body = "陈默把信交给老周，然后退开。陈默对老周说，陈默把信交给老周，这次没有退。"
        self.assertIsNone(locate_quote(body, "陈默把信交给老周"))
        self.assertIsNone(locate_quote(body, "退开"))  # 唯一但过短的子串不足以证明命题
        claims = [{"claim_id": "c1", "subject_name": "陈默", "predicate": "give",
                   "value": "信", "candidate_status": "supported"}]

        def call(stage: str, payload: dict) -> dict:
            return {"claims": [{"claim_id": "c1", "status": "supported",
                                "evidence": [{"text": "陈默把信交给老周", "start": 0, "end": 3}]}]}

        out = verify_claims(call, body, claims)
        self.assertEqual(out["claims"]["c1"]["status"], "unknown")
        self.assertEqual(out["claims"]["c1"]["evidence"], [])

    def test_unique_long_quote_is_accepted_and_receipt_matches_body(self) -> None:
        body = "陈默把信交给老周，然后退开。"
        span = locate_quote(body, "陈默把信交给老周")
        self.assertEqual(span["start"], 0)
        self.assertEqual(span["text"], "陈默把信交给老周")


class SemanticDivisionTest(_Base):
    """QA-05：模型输入/返回与 gate 消费都真实存在，候选不能自己签发通过。"""

    def test_stage_input_contains_claims_and_candidates(self) -> None:
        seen: list[dict] = []
        claims = [{"claim_id": "c1", "subject_name": "陈默", "predicate": "death",
                   "value": True, "critical": True, "candidate_status": "supported",
                   "candidate_evidence": [{"text": "陈默倒在雨里"}]}]

        def call(stage: str, payload: dict) -> dict:
            seen.append(payload)
            self.assertEqual(stage, "memory_verify")
            self.assertEqual(payload["claims"][0]["claim_id"], "c1")
            self.assertEqual(payload["candidates"][0]["candidate_status"], "supported")
            return {"claims": [{"claim_id": "c1", "status": "supported",
                                "evidence": [{"text": "陈默倒在雨里"}]}]}

        out = verify_claims(call, "雨夜，陈默倒在雨里。", claims)
        self.assertTrue(seen)
        self.assertEqual(out["claims"]["c1"]["status"], "supported")
        self.assertTrue(out["claims"]["c1"]["receipt_id"].startswith("vr-"))

    def test_candidate_without_model_evidence_is_unknown(self) -> None:
        claims = [{"claim_id": "c1", "subject_name": "陈默", "predicate": "death",
                   "value": True, "candidate_status": "supported"}]

        def call(stage: str, payload: dict) -> dict:
            return {"claims": [{"claim_id": "c1", "status": "supported", "evidence": []}]}

        out = verify_claims(call, "陈默走了。", claims)
        self.assertEqual(out["claims"]["c1"]["status"], "unknown")
        self.assertEqual(out["ledger"]["missing"], [])

    def test_gate_consumes_receipt_and_fails_closed(self) -> None:
        body = "陈默把信交给老周，然后退开。"
        claim = {"claim_id": "c1", "subject_name": "陈默", "predicate": "give", "value": "信"}

        def call(stage: str, payload: dict) -> dict:
            return {"claims": [{"claim_id": "c1", "status": "supported",
                                "evidence": [{"text": "陈默把信交给老周"}]}]}

        out = verify_claims(call, body, [claim])
        rid = out["claims"]["c1"]["receipt_id"]
        self.assertFalse(consume_receipts(self.db, [rid], sha256_text(body))["valid"])
        self.db.audit("verification_receipt", {"receipt_id": rid, "body_hash": sha256_text(body),
                                               "job_id": "job-1", "request_id": "req-1"})
        self.assertFalse(consume_receipts(self.db, [rid], sha256_text(body),
                                          job_id="job-1", request_id="req-1")["valid"])
        # A locatable audit row without an explicit supported verdict must never
        # count as a successful verification. Keep a distinct complete positive.
        good_id = rid + "-complete"
        self.db.audit("verification_receipt", {"receipt_id": good_id, "body_hash": sha256_text(body),
                                               "job_id": "job-1", "request_id": "req-1", "status": "supported"})
        self.assertTrue(consume_receipts(self.db, [good_id], sha256_text(body),
                                         job_id="job-1", request_id="req-1")["valid"])


class CorpusSemanticsTest(_Base):
    """CORPUS-03/04/05：议论独立成单元、候选可证伪、POV 来自叙述层级。"""

    def test_commentary_is_exposition_not_action(self) -> None:
        from app.style.service import StyleService
        style = StyleService(self.ctx)
        tags = style._tag_chunk(COMMENTARY)
        self.assertIn("exposition", tags["functions"])
        self.assertNotIn("action", tags["functions"])
        recall = style._tag_chunk("那时我七岁。记得院子里有棵枣树，后来树没了。")
        self.assertIn("exposition", recall["functions"])

    def test_original_paragraph_spans_are_kept(self) -> None:
        book_id, candidate, _snap = self._book_and_snapshot(COMMENTARY, "香烟")
        rows = self.db.q("SELECT text,functions_json,start,end FROM chunks WHERE book_id=?",
                         (book_id,))
        marked = [r for r in rows if "exposition" in json.loads(r["functions_json"])]
        self.assertTrue(marked)
        for row in marked:
            self.assertGreaterEqual(row["end"] - row["start"], 1)
            self.assertIn(row["text"], COMMENTARY)  # 原始段落证据仍可回指

    def test_trial_draft_never_becomes_author_evidence(self) -> None:
        book_id, candidate, snap = self._book_and_snapshot(FIRST_PERSON)
        trial = self.db.q1("SELECT text FROM trial_writes WHERE book_id=? ORDER BY created_at DESC",
                           (book_id,))
        stats = candidate["stats"]
        self.assertEqual(stats["source_count"], 1)
        self.assertNotEqual(stats["chunk_count"], 0)
        rows = self.db.q("SELECT text FROM chunks WHERE book_id=?", (book_id,))
        self.assertFalse(any(trial["text"] in r["text"] for r in rows))
        # 候选底色可证伪：每条规则的证据只能指向样文片段，不能指向生成稿
        chunk_ids = {r["chunk_id"] for r in self.db.q(
            "SELECT chunk_id FROM chunks WHERE book_id=?", (book_id,))}
        for rule in candidate["profile"]["core_rules"]:
            self.assertIn(rule.get("evidence_status", "unlearned"),
                          ("unlearned", "single_source", "multi_source", "user_preference"))
            for span in rule.get("evidence") or []:
                self.assertIn(span.get("artifact_id"), chunk_ids, rule["rule_id"])

    def test_pov_comes_from_semantic_analysis_not_pronoun_counts(self) -> None:
        book_id, candidate, _snap = self._book_and_snapshot(FIRST_PERSON)
        self.assertEqual(candidate["stats"]["pov"], "first")
        self.assertEqual(candidate["stats"]["pov_source"], "corpus_analyze")
        rows = self.db.q("SELECT pov FROM chunks WHERE book_id=?", (book_id,))
        self.assertTrue(all(r["pov"] == "first" for r in rows), [r["pov"] for r in rows])
        # 代词统计结果仍保留作对照，但不作为事实
        stats_json = self.db.q1("SELECT statistics_json FROM chunks WHERE book_id=?", (book_id,))
        statistical = json.loads(stats_json["statistics_json"])["pov_statistical"]
        self.assertNotEqual(statistical, "first")


class StyleScopeTest(_Base):
    """STYLE-01/03：不兼容视角不给摘录；场景规则在真实请求中被消费。"""

    def test_incompatible_pov_yields_technique_only(self) -> None:
        book_id, candidate, snap = self._book_and_snapshot(FIRST_PERSON)
        snapshot_id = snap["snapshot"]["snapshot_id"]
        out = self.style.retrieve_style({
            "book_id": book_id, "style_snapshot_id": snapshot_id,
            "scene_targets": [{"scene_id": "sc-1", "functions": ["action"],
                               "pov": "third_limited", "tone": ["紧张"]}],
            "max_reference_tokens": 1200, "chapter_no": 1,
        })
        self.assertTrue(out["references"])
        for ref in out["references"]:
            self.assertIsNone(ref["excerpt"])
            self.assertIn("不兼容", ref["match_reason"])
        self.assertEqual(out["selected_substyles"], [])
        self.assertTrue(any("视角" in r for r in out["degradation_reasons"]))

    def test_scene_rules_are_consumed_by_real_stages(self) -> None:
        from app.story.workflow import ChapterWorkflow
        book_id, candidate, snap = self._book_and_snapshot(FIRST_PERSON)
        self.workflow = ChapterWorkflow(self.ctx)
        submitted = self.workflow.submit(book_id, "req-style", "去码头找人，先别揭穿。")
        deadline = time.time() + 60
        job = self.workflow.get_job(submitted["job"]["job_id"])
        while job["state"] not in {"DELIVERED", "NEEDS_CLARIFICATION", "PAUSED_RESOURCE",
                                   "NEEDS_RECOVERY", "CANCELLED"} and time.time() < deadline:
            time.sleep(0.2)
            job = self.workflow.get_job(submitted["job"]["job_id"])
        self.assertEqual(job["state"], "DELIVERED")
        row = self.workflow._load(job["job_id"])
        cp = json.loads(row["checkpoint_json"])
        maps = cp.get("scene_style_map") or []
        self.assertTrue(maps)
        for item in maps:
            self.assertEqual(item["snapshot_id"], snap["snapshot"]["snapshot_id"])
            self.assertEqual(item["profile_version"], snap["snapshot"]["profile_version"])
        audits = self.db.q("SELECT payload_json FROM audit_events WHERE event_type='style_consumption'")
        stages = {json.loads(r["payload_json"])["stage"] for r in audits}
        self.assertTrue({"draft", "quality_review"} <= stages, stages)
        checked = sum(json.loads(r["payload_json"])["checked_rules"] for r in audits)
        self.assertGreater(checked, 0)


class IndexGenerationTest(_Base):
    """INDEX-01：候选重建写新代，已确认快照与旧向量身份不变。"""

    def test_candidate_rebuild_does_not_touch_confirmed_snapshot(self) -> None:
        port = self._serve_openai()
        self.db.set_config("embedding", {"adapter": "openai_compatible",
                                         "endpoint": f"http://127.0.0.1:{port}",
                                         "model": "model-a"})
        book_id, candidate, snap = self._book_and_snapshot(FIRST_PERSON)
        gen_a = snap["snapshot"]["index_generation"]
        self.assertTrue(gen_a)
        old_rows = self.db.q("SELECT chunk_id,vector_json FROM chunk_vectors WHERE generation_id=?",
                             (gen_a,))
        self.assertTrue(old_rows)
        self.db.set_config("embedding", {"adapter": "openai_compatible",
                                         "endpoint": f"http://127.0.0.1:{port}",
                                         "model": "model-b"})
        rebuilt = self.style.rebuild_candidate(book_id)
        gen_b = rebuilt["index"].get("generation_id")
        self.assertNotEqual(gen_b, gen_a)
        self.assertEqual(self.db.q1("SELECT index_generation_id FROM style_snapshots"
                                    " WHERE snapshot_id=?", (snap["snapshot"]["snapshot_id"],))
                         ["index_generation_id"], gen_a)
        unchanged = self.db.q("SELECT chunk_id,vector_json FROM chunk_vectors WHERE generation_id=?",
                              (gen_a,))
        self.assertEqual(unchanged, old_rows)
        out = self.style.retrieve_style({
            "book_id": book_id, "style_snapshot_id": snap["snapshot"]["snapshot_id"],
            "scene_targets": [{"scene_id": "sc-1", "functions": ["action"],
                               "pov": "third_limited"}], "chapter_no": 1,
        })
        self.assertEqual(out["profile_version"], snap["snapshot"]["profile_version"])
        self.assertEqual(out["index_generation"], gen_a)
        self.assertTrue(any("不一致" in r for r in out["degradation_reasons"]),
                        out["degradation_reasons"])


class EgressCategoryTest(_Base):
    """NET-01/02：样文原文与正文各自授权。"""

    def _grant(self, consent_id: str, stages: list[str], categories: list[str],
               allow_raw: int = 0) -> None:
        self.db.set_config("privacy", {"mode": "consented_cloud"})
        self.db.execute("INSERT INTO consents(consent_id,provider_id,model_id,endpoint,stages_json,"
                        "data_categories_json,scope,expiry,allow_raw_excerpt,text_volume_preview,"
                        "revoked_at,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (consent_id, "mock", "mock-deterministic", "in-process://mock",
                         json_dumps(stages), json_dumps(categories), "book", None, allow_raw,
                         "", None, "2026-01-01T12:00:00+08:00"))

    def test_raw_sample_denied_without_raw_permission(self) -> None:
        from app.story.memory import StoryMemory
        from app.style.service import StyleService
        self._grant("cs-style", ["style_profile", "trial"], ["novel_memory", "style_text"], 0)
        memory = StoryMemory(self.ctx)
        style = StyleService(self.ctx)
        book = memory.create_book("现代悬疑长篇。", "夜班")
        book_id = book["book"]["book_id"]
        style.import_source(book_id, "sample.txt", FIRST_PERSON.encode("utf-8"))
        candidate = style.rebuild_candidate(book_id)  # 模型归纳被拒后只能落通用兜底
        rules = candidate["profile"]["core_rules"]
        self.assertTrue(all(r.get("origin") == "generic_fallback" for r in rules), rules)
        denied = self.db.q("SELECT decision FROM egress_log WHERE stage IN"
                           " ('style_profile','corpus_analyze')")
        self.assertTrue(denied)
        self.assertTrue(all(r["decision"] == "deny" for r in denied))
        # 未携带原文的试写阶段不冒充原文授权：类别里没有 novel_body，也未被拒绝
        style.trial_write(book_id)
        trial_row = self.db.q1("SELECT data_categories_json,decision FROM egress_log"
                               " WHERE stage='trial'")
        self.assertEqual(trial_row["decision"], "allow")
        self.assertNotIn("novel_body", json.loads(trial_row["data_categories_json"]))
        # 任何携带样文原文的请求在 allow_raw=0 授权下都必须被拒绝
        with self.assertRaises(AppError) as ctx:
            EgressGate(self.db).check(
                provider_id="mock", model_id="mock-deterministic", endpoint="in-process://mock",
                execution_location="local", stage="draft", data_categories=["style_text"],
                allow_raw_excerpt=True, payload_text="{}")
        self.assertEqual(ctx.exception.code, "CONSENT_REQUIRED")

    def test_embedding_raw_denied_without_permission(self) -> None:
        self._grant("cs-embed", ["embedding"], ["style_text"], 0)
        embed = OllamaEmbedding({"endpoint": "http://127.0.0.1:59999", "model": "bge-m3",
                                 "execution_location": "local"}, EgressGate(self.db))
        with self.assertRaises(AppError) as ctx:
            embed.embed(["样文一段"], purpose="document")
        self.assertEqual(ctx.exception.code, "CONSENT_REQUIRED")

    def test_body_needs_novel_body_category(self) -> None:
        from app.story.memory import StoryMemory
        from app.story.workflow import ChapterWorkflow
        from app.style.service import StyleService
        self._grant("cs-mem", ["brief", "plan", "draft", "plot_verify", "quality_review",
                               "extract", "revise", "impact_verify", "trial", "style_profile"],
                    ["novel_memory", "user_directive", "style_rules", "style_text"], 1)
        memory = StoryMemory(self.ctx)
        style = StyleService(self.ctx)
        workflow = ChapterWorkflow(self.ctx)
        book = memory.create_book("现代悬疑长篇。", "夜班")
        book_id = book["book"]["book_id"]
        style.import_source(book_id, "sample.txt", FIRST_PERSON.encode("utf-8"))
        candidate = style.rebuild_candidate(book_id)
        trial = style.trial_write(book_id)
        self.style = style
        style.confirm(book_id, trial["profile_version"], trial["trial_id"],
                      "op-confirm", candidate["profile"]["content_hash"])
        submitted = workflow.submit(book_id, "req-net", "去码头找人，先别揭穿。")
        deadline = time.time() + 60
        job = workflow.get_job(submitted["job"]["job_id"])
        while job["state"] not in {"DELIVERED", "NEEDS_CLARIFICATION", "PAUSED_RESOURCE",
                                   "NEEDS_RECOVERY", "CANCELLED"} and time.time() < deadline:
            time.sleep(0.2)
            job = workflow.get_job(submitted["job"]["job_id"])
        self.assertNotEqual(job["state"], "DELIVERED")
        rows = [json.loads(r["data_categories_json"]) for r in self.db.q(
            "SELECT data_categories_json FROM egress_log WHERE decision='deny'")]
        body_rows = [cats for cats in rows if "novel_body" in cats]
        self.assertTrue(body_rows)
        self.assertTrue(all("novel_memory" in cats for cats in body_rows), body_rows)


class ProviderProtocolTest(_Base):
    """PROV-01：根、/v1、/v1/ 基址不重复路径，认证头随请求发送且不进日志。"""

    def test_embedding_and_generation_paths_and_auth(self) -> None:
        port = self._serve_openai()
        gate = EgressGate(self.db)
        key = "sk-local-secret"
        results = []
        for base in (f"http://127.0.0.1:{port}", f"http://127.0.0.1:{port}/v1",
                     f"http://127.0.0.1:{port}/v1/"):
            embed = OpenAICompatEmbedding({"endpoint": base, "model": "m-a", "api_key": key,
                                           "execution_location": "local"}, gate)
            results.append(embed.embed(["样文一段"], purpose="document").vectors[0])
        embed_calls = [c for c in _OpenAIHandler.calls if c["path"].endswith("/embeddings")]
        self.assertEqual(len(embed_calls), 3)
        for call in embed_calls:
            self.assertEqual(call["path"], "/v1/embeddings")
            self.assertEqual(call["headers"].get("Authorization"), f"Bearer {key}")
        self.assertTrue(all(vec == [0.1, 0.2, 0.3, 0.4] for vec in results))

        provider = OpenAICompatProvider({"endpoint": f"http://127.0.0.1:{port}/v1/",
                                         "model": "m-a", "api_key": key,
                                         "execution_location": "local"}, gate)
        from app.providers.base import GenerateRequest
        req = GenerateRequest(stage="draft", messages=[{"role": "user", "content": "写一段"}],
                              payload={"user_text": "写一段"}, response_mode="text")
        out = provider.generate(req)
        self.assertGreater(len(out.text), 0)
        chat = [c for c in _OpenAIHandler.calls if c["path"].endswith("/chat/completions")]
        self.assertEqual(chat[0]["path"], "/v1/chat/completions")
        self.assertEqual(chat[0]["headers"].get("Authorization"), f"Bearer {key}")
        # 日志只留哈希，不含密钥或正文
        for row in self.db.q("SELECT payload_hash FROM egress_log"):
            self.assertLessEqual(len(row["payload_hash"]), 64)
            self.assertNotIn(key, row["payload_hash"])


class QualityNormalizationTest(unittest.TestCase):
    """真实模型把维度/状态写成别名时只做等价归一，不得崩掉整章或静默放行。"""

    def test_aliases_are_normalized_and_finding_stays_open(self) -> None:
        body = "他把收音机放在柜台上。维修记录写着上周三。"
        parsed = {"dimensions": {"fmt": "warn", "pov": "pass"},
                  "findings": [{"category": "fmt", "severity": "critical",
                                "status": "known_open",
                                "evidence": [{"text": "维修记录写着上周三"}],
                                "explanation": "格式问题"}]}
        out = review_quality(lambda stage, payload: parsed, body, {})
        self.assertEqual(out["dimensions"]["format"], "warn")
        self.assertEqual(out["dimensions"]["style_pov"], "pass")
        finding = out["findings"][0]
        self.assertEqual((finding["category"], finding["severity"], finding["status"]),
                         ("format", "hard", "open"))

    def test_unrecognized_status_becomes_unknown_not_fixed(self) -> None:
        body = "他把收音机放在柜台上。维修记录写着上周三。"
        parsed = {"dimensions": {}, "findings": [{
            "category": "format", "severity": "weird", "status": "半开",
            "evidence": [{"text": "维修记录写着上周三"}], "explanation": "x"}]}
        out = review_quality(lambda stage, payload: parsed, body, {})
        finding = out["findings"][0]
        self.assertEqual(finding["severity"], "major")
        self.assertEqual(finding["status"], "unknown")


    def test_invalid_dimension_value_is_unknown_and_unknown_key_is_ignored(self) -> None:
        out = review_quality(lambda stage, payload: {"dimensions": {"format": "known",
                                                                   "bogus": "pass"}},
                             "正文。", {})
        self.assertEqual(out["dimensions"].get("format"), "unknown")
        self.assertNotIn("bogus", out["dimensions"])


if __name__ == "__main__":
    unittest.main()
