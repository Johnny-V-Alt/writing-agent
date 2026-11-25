"""T20：真实重建接口的流程/类型/权限/错误路径，使用隔离数据根与 Provider stub。

本测试只证明 CODE 行为，不伪造真实模型效果；真实 DATA/EFFECT 由
tools/v3_rebuild_author.py 对三篇原件实际运行后写入 reports/v3-author-learning.json。
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from app.errors import AppError
from app.providers.base import GenerateResult
from app.util import sha256_bytes
from tools.v3_rebuild_author import LearningRun, SourceIntegrityError, rebuild_user_corpus
from tools.v3_regression import make_docx

TEXT_A = ("雨从傍晚下到深夜。老周把门口的灯拉亮，先看了一眼柜台上的单据。"
          "来的人穿着旧外套，把纸袋放在桌沿，没有立刻开口。"
          "老周问了一句，对方只说东西是替人送来的。")
TEXT_B = ("收音机的外壳有一道细缝。老周用螺丝刀撬开，里面的灰落在报纸上。"
          "纸袋里还有一张折过的收据，日期比对方说的早了两天。"
          "老周把收据放回去，没有抬头。")
TEXT_C = ("年轻人站在门口，手一直插在口袋里。他说自己不急着取，只是先来问问。"
          "老周把台灯挪近，灯下的铜线亮了一下，又暗下去。"
          "门外有人经过，脚步声停在窗下，过了一会儿才走远。")
OLD_TRIAL_SHA = "872689371694b86a4365c13b08680b547cb16082281e3f94a3214e5f475194a8"


def _trial_text() -> str:
    return "\n\n".join([
        "傍晚的修理铺里，老周把台灯往桌角挪了挪，光落在拆开的收音机上。"
        "年轻人站在柜台外，手指扣着纸袋的边，先说自己只是替人送来。"
        "老周没有接话，把后盖上的螺丝一颗颗摆进小碟，顺序没有乱。"
        "机内夹着一张折过的收据，纸边发黄，日期比对方说的早了两天。"
        "老周把收据放回原处，又用指腹按了按，确认它没有移位。",
        "“这机器放了不少年。”年轻人说，声音比刚才低。"
        "老周嗯了一声，把音量旋钮转到底，喇叭里先是一阵沙，随后才有人声。"
        "年轻人往前半步，又停住，视线落在老周手边，不看收音机。"
        "老周把旋钮调回去，顺手把收据压在账本下面，没有解释。",
        "窗外的雨小了。老周把工具一件件收回布卷，最后才合上后盖。"
        "年轻人问能不能明天来取，老周说可以，别的没多说。"
        "门关上以后，老周坐了一会儿，把账本翻到那一页，手指停在日期上。"
        "他还没有决定要不要当面问清楚，只把台灯又往近处挪了一点。",
        "柜台上还留着纸袋压出的折痕。老周把折痕抹平，又把单据按日期排好。"
        "最上面一张写着送修人的名字，和年轻人报的名字只差一个字。"
        "他没有立刻去翻旧账，只把这张单据单独夹进硬纸板里。"
        "隔壁的卷帘门拉下来，街上安静得能听见雨滴落在铁皮上。",
        "老周重新坐下，把收音机推到桌子中央。"
        "他想起很多年前也有人拿过一台差不多的机器来，修好以后没有再回来取。"
        "那台机器后来一直放在柜子最下层，积了灰，也没有人问起。"
        "这一次他把收据留在手边，没有放回机内，也没有告诉年轻人。",
    ])


def _result(stage: str, parsed: dict | None = None, text: str = "") -> GenerateResult:
    return GenerateResult(text=text or json.dumps(parsed or {}, ensure_ascii=False),
                          parsed=parsed, provider_id="stub", model_id="stub-fixed",
                          model_digest="stub:fixed", fingerprint="stub:fixed", schema_valid=True)


class _StubProvider:
    provider_id = "stub"

    def __init__(self, config: dict | None = None, *, bad_quotes: bool = False,
                 unavailable: bool = False) -> None:
        self.config = config or {"max_output_tokens": 2048,
                                 "temperature": {"draft": 0.7, "plan": 0.3, "check": 0.1}}
        self.bad_quotes = bad_quotes
        self.unavailable = unavailable
        self.calls: list[str] = []

    def probe(self) -> dict:
        return {"available": True, "health": "ready", "provider_id": "stub",
                "model_id": "stub-fixed", "model_digest": "stub:fixed",
                "execution_location": "local", "normalized": False,
                "installed_models": ["stub-fixed"]}

    def capabilities(self) -> dict:
        return self.probe()

    def generate(self, req) -> GenerateResult:
        self.calls.append(req.stage)
        if self.unavailable and req.stage in ("style_profile", "corpus_analyze", "trial"):
            raise AppError("MODEL_UNAVAILABLE", stage=req.stage, message="stub 注入不可用")
        if req.stage == "initialization":
            parsed = {"title": "修理铺的旧收音机", "genre": ["现实"],
                      "core_idea": "修理铺傍晚，老修表匠接手旧收音机，发现记录矛盾。",
                      "direction": "先不指控，停在决定核对之前。",
                      "characters": ["老周", "年轻人"], "boundaries": []}
            return _result(req.stage, parsed)
        if req.stage == "corpus_analyze":
            out = []
            for source in req.payload.get("sources") or []:
                samples = source.get("samples") or []
                quote = str((samples[0] if samples else {}).get("text") or "")[:24]
                out.append({"source_revision_id": source.get("source_revision_id"),
                            "pov": "third_limited", "evidence": [{"text": quote}] if quote else [],
                            "genre": "现实", "notes": "stub"})
            return _result(req.stage, {"sources": out, "limitations": []})
        if req.stage == "style_profile":
            samples = (req.payload.get("candidates") or {}).get("samples") or []
            rules = []
            for idx, dimension in enumerate(("rhythm", "dialogue", "inner")):
                if idx >= len(samples):
                    break
                sample = samples[idx]
                quote = str(sample.get("text") or "")[:16]
                if self.bad_quotes:
                    quote = "这句话不在样文里"
                rules.append({
                    "rule_id": f"r-{dimension}", "dimension": dimension,
                    "instruction": f"stub 规则：{dimension}", "applies_when": "全章",
                    "allowed_variation": "情绪高点可放宽", "confidence": 0.7,
                    "origin": "sample_inference",
                    "supports": [{"source_revision_id": sample["source_revision_id"],
                                  "chunk_id": sample["chunk_id"], "quote": quote}],
                })
            return _result(req.stage, {"core_rules": rules, "substyles": []})
        if req.stage == "trial":
            return _result(req.stage, {"trial_text": _trial_text(), "summary": ["stub 摘要"]})
        return _result(req.stage, {})


def _manifest(root: str, texts: list[tuple[str, str]], *, bad_sha: bool = False,
              missing: bool = False) -> dict:
    sources = []
    for index, (name, text) in enumerate(texts, 1):
        path = os.path.join(root, name)
        if missing and index == 2:
            path = os.path.join(root, "不存在-" + name)
            expected = "0" * 64
        else:
            with open(path, "wb") as fh:
                fh.write(make_docx(text))
            with open(path, "rb") as fh:
                expected = sha256_bytes(fh.read())
        if bad_sha and index == 1:
            expected = "0" * 64
        sources.append({"source_id": f"user-doc-{index:02d}", "filename": name,
                        "path": path, "sha256": expected,
                        "nonspace_chars": len([c for c in text if not c.isspace()])})
    return {"version": "test-1", "sources": sources,
            "total_nonspace_chars": sum(s["nonspace_chars"] for s in sources)}


class RebuildFlowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="novel-agent-t20-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = os.path.join(self.tmp, "_devtest", "author")
        self.manifest = _manifest(self.tmp, [("a.docx", TEXT_A), ("b.docx", TEXT_B),
                                            ("c.docx", TEXT_C)])
        self.stub = _StubProvider()
        self._env = patch.dict(os.environ, {"NOVEL_AGENT_T20_ADAPTER": "mock"})

    def _run(self, stub: _StubProvider | None = None) -> LearningRun:
        provider = stub or self.stub
        self._env.start()
        self.addCleanup(self._env.stop)
        with patch("app.style.service.get_generation", lambda db, **kwargs: provider), \
                patch("app.story.memory.get_generation", lambda db, **kwargs: provider):
            return rebuild_user_corpus(self.root, self.manifest)

    def test_flow_builds_candidate_trial_and_leaves_awaiting_author(self) -> None:
        run = self._run()
        self.assertIsInstance(run, LearningRun)
        self.assertEqual(run.status, "pass")
        self.assertTrue(run.checks["T20.C1"], run.checks)
        self.assertTrue(run.checks["T20.C2"], run.checks)
        self.assertTrue(run.checks["T20.C3"], run.checks)
        self.assertEqual(run.learning["learning_state"], "evidence_candidate")
        self.assertTrue(run.learning["gate"]["passed"])
        self.assertEqual(len(run.rule_coverage), 3)
        self.assertTrue(all(r["valid"] for r in run.rule_coverage if r["claimed_learned"]))
        self.assertEqual(run.confirmation["author_confirmation"], "AWAITING_USER")
        self.assertFalse(run.confirmation["snapshot_written"])
        self.assertEqual(run.confirmation["profile_status"], "candidate")
        self.assertEqual(run.sources[0]["sha256_before"], run.sources[0]["sha256_after"])
        self.assertFalse(run.provenance["previous_trial"]["reused"])
        self.assertTrue(run.provenance["old_trial_excluded"])
        self.assertNotEqual(run.provenance["new_trial"]["sha256"], OLD_TRIAL_SHA)
        main = run.trial["main"]
        self.assertEqual(main["status"], "REAL")
        self.assertTrue(500 <= main["chars"] <= 800, main["chars"])
        self.assertTrue(main["hard_gate"], main["readability"])
        self.assertEqual(len(main["dimensions"]), 5)
        self.assertEqual(run.trial["neutral"]["status"], "REAL")
        self.assertFalse(run.trial["neutral"]["mock"])
        self.assertTrue(run.leakage["passed"], run.leakage)
        self.assertEqual(run.provider["provider_id"], "stub")
        self.assertEqual(run.provider["model_digest"], "stub:fixed")

    def test_refuses_non_dev_root(self) -> None:
        formal_like = os.path.join(self.tmp, "NovelAgent", "data")
        with self.assertRaises(PermissionError):
            rebuild_user_corpus(formal_like, self.manifest)

    def test_source_hash_mismatch_rejected_before_import(self) -> None:
        manifest = _manifest(self.tmp, [("a.docx", TEXT_A), ("b.docx", TEXT_B),
                                        ("c.docx", TEXT_C)], bad_sha=True)
        self._env.start()
        self.addCleanup(self._env.stop)
        with patch("app.style.service.get_generation", lambda db, **kwargs: self.stub), \
                patch("app.story.memory.get_generation", lambda db, **kwargs: self.stub):
            with self.assertRaises(SourceIntegrityError):
                rebuild_user_corpus(self.root, manifest)

    def test_missing_source_rejected(self) -> None:
        manifest = _manifest(self.tmp, [("a.docx", TEXT_A), ("b.docx", TEXT_B),
                                        ("c.docx", TEXT_C)], missing=True)
        self._env.start()
        self.addCleanup(self._env.stop)
        with patch("app.style.service.get_generation", lambda db, **kwargs: self.stub), \
                patch("app.story.memory.get_generation", lambda db, **kwargs: self.stub):
            with self.assertRaises(SourceIntegrityError):
                rebuild_user_corpus(self.root, manifest)

    def test_invalid_manifest_type_rejected(self) -> None:
        with self.assertRaises(TypeError):
            rebuild_user_corpus(self.root, 123)

    def test_provider_unavailable_is_data_fail_not_pass(self) -> None:
        run = self._run(_StubProvider(unavailable=True))
        self.assertEqual(run.status, "data_fail")
        self.assertFalse(run.checks["T20.C1"])
        self.assertEqual(run.learning["learning_state"], "fallback_only")
        self.assertEqual(run.trial["main"]["status"], "NOT_RUN")
        self.assertFalse(run.leakage["passed"])

    def test_ungrounded_model_quotes_are_data_fail(self) -> None:
        run = self._run(_StubProvider(bad_quotes=True))
        self.assertEqual(run.status, "data_fail")
        self.assertFalse(run.checks["T20.C1"])
        self.assertEqual(run.candidate_gate["coverage"]["claimed_learned_count"], 0)
        self.assertTrue(any(r["reasons"] for r in run.rule_coverage))

    def test_learning_run_serializes(self) -> None:
        run = self._run()
        data = run.to_dict()
        self.assertEqual(data["book_id"], run.book_id)
        self.assertIn("rule_coverage", data)
        self.assertIn("provenance", data)


if __name__ == "__main__":
    unittest.main()
