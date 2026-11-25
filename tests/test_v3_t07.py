"""T07：学习状态四态、候选门、正式确认绑定与开发模拟隔离。"""
from __future__ import annotations

import shutil
import tempfile
import unittest
from unittest import mock

from app.api import Api
from app.config import AppContext
from app.errors import AppError
from app.style.service import StyleService, evaluate_learning_run
from app.style.style_evidence import ground_rule
from app.story.memory import StoryMemory
from app.util import json_dumps, json_loads, sha256_text

TEXT_A = ("她把钥匙放回口袋，先看了一眼门缝。走廊没人，灯还亮着。她敲门，里面没有回应。"
          "她退开半步，数着楼梯间的脚步声。雨声从铁皮檐上落下来，一声接一声。"
          "门里有人压低声音问了一句，她没有答。她把信封从门缝下面推进去，转身下楼。")
TEXT_B = ("老板在账本上划了两道线，没有抬头。他说，先别急着送货。窗外有人在等。"
          "他把算盘推到一边，起身去关门。")
TEXT_C = ("电话响了三声就断。母亲把粥端过来，说趁热吃。她低头，没有动筷子。窗外天还没亮。")

QUOTE_A1 = "她把钥匙放回口袋，先看了一眼门缝。"
QUOTE_A2 = "走廊没人，灯还亮着。"
QUOTE_A3 = "雨声从铁皮檐上落下来，一声接一声。"
QUOTE_B1 = "老板在账本上划了两道线，没有抬头。"
QUOTE_B2 = "窗外有人在等。"
QUOTE_C1 = "电话响了三声就断。"
QUOTE_C2 = "母亲把粥端过来，说趁热吃。"

FALLBACK_DIMS = ("pov", "rhythm", "dialogue", "inner", "rhetoric", "avoid")


def _fallback_profile(status: str) -> dict:
    rules = [{
        "rule_id": f"r{i}", "dimension": dim, "instruction": "通用底色兜底",
        "applies_when": "全章", "allowed_variation": "情绪高点可放宽",
        "confidence": 0.6, "evidence": [], "counterevidence": [],
        "evidence_status": "unlearned", "origin": "generic_fallback",
    } for i, dim in enumerate(FALLBACK_DIMS)]
    return {"profile_id": "profile-b1", "status": status, "core_rules": rules,
            "source_revision_ids": ["src-a", "src-b", "src-c"]}


def _ctx(root: str) -> AppContext:
    ctx = AppContext(root)
    ctx.db.set_config("generation", {**ctx.config_generation, "adapter": "mock",
                                     "mock_mode": "normal", "tested_context_tokens": 8192,
                                     "max_output_tokens": 2048})
    return ctx


class LearningRunMigrationTest(unittest.TestCase):
    """T07.C1：六条 generic_fallback 即使 status 曾 confirmed 也不是已学习。"""

    def test_confirmed_fallback_profile_is_still_fallback_only(self) -> None:
        profile = _fallback_profile("confirmed")
        run = evaluate_learning_run(profile, data_root="C:/NovelAgent/data")
        self.assertEqual(run.learning_state, "fallback_only")
        self.assertEqual(run.evidenced_rule_count, 0)
        self.assertEqual(run.rule_count, 6)
        self.assertFalse(run.learned)
        self.assertFalse(run.author_confirmed)
        self.assertFalse(run.gate["passed"])
        self.assertIn("有依据规则 0/3", run.gate["missing"])
        self.assertEqual(run.confirmation_provenance, "legacy_unknown")
        self.assertEqual(run.legacy_status, "confirmed")
        self.assertEqual({r["evidenced"] for r in run.rules}, {False})
        # 正式数据根没有通过候选门时不允许作者确认
        self.assertEqual(run.allowed_confirmation_kinds, [])

    def test_legacy_confirm_in_dev_root_is_development_test(self) -> None:
        run = evaluate_learning_run(_fallback_profile("confirmed"),
                                    data_root="D:/novel-agent/_devtest/v3_data")
        self.assertEqual(run.confirmation_provenance, "development_test")
        self.assertFalse(run.author_confirmed)
        self.assertEqual(run.allowed_confirmation_kinds, ["development_test"])


class _FormalFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.root = tempfile.mkdtemp(prefix="novel-agent-t07-formal-")
        cls.ctx = _ctx(cls.root)
        cls.memory = StoryMemory(cls.ctx)
        cls.style = StyleService(cls.ctx)
        cls.api = Api(cls.ctx)
        cls.book_id = cls.memory.create_book("现代悬疑，沿海小城。", "门缝")["book"]["book_id"]
        for name, text in (("a.txt", TEXT_A), ("b.txt", TEXT_B), ("c.txt", TEXT_C)):
            cls.style.import_source(cls.book_id, name, text.encode("utf-8"))
        cls.candidate = cls.style.rebuild_candidate(cls.book_id)
        cls.profile = cls.candidate["profile"]

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.root, ignore_errors=True)

    def _rule(self, rule_id: str, dimension: str, quote: str) -> dict:
        source_map = self.style._source_map(self.book_id)
        for chunk_id, item in source_map.items():
            if quote in item["text"]:
                break
        else:
            raise AssertionError(f"找不到包含引文的片段：{quote}")
        out = ground_rule({
            "rule_id": rule_id, "dimension": dimension, "instruction": f"规则 {rule_id}",
            "applies_when": "全章", "allowed_variation": "情绪高点可放宽", "confidence": 0.6,
            "supports": [{"source_revision_id": item["source_revision_id"],
                          "chunk_id": chunk_id, "quote": quote}],
        }, source_map)
        return out.to_dict()

    def _insert_profile(self, rules: list[dict]) -> dict:
        base = self.style.db.q1(
            "SELECT * FROM profile_revisions WHERE book_id=? ORDER BY version DESC", (self.book_id,))
        profile = json_loads(base["payload_json"], {})
        profile["version"] = int(base["version"]) + 1
        profile["parent_version"] = int(base["version"])
        profile["core_rules"] = rules
        profile["content_hash"] = sha256_text(
            json_dumps({k: v for k, v in profile.items() if k != "content_hash"}))
        self.style.db.execute(
            "INSERT INTO profile_revisions(profile_id,version,book_id,status,payload_json,content_hash,"
            "created_at,confirmed_at,confirmation_event_id) VALUES(?,?,?,?,?,?,?,?,?)",
            (profile["profile_id"], profile["version"], self.book_id, "candidate",
             json_dumps(profile), profile["content_hash"], profile["created_at"], None, None))
        return profile


class CandidateGateTest(_FormalFixture):
    """候选门正负例：>=3 有依据规则、>=2 维、整体 >=2 来源。"""

    def test_real_candidate_without_evidence_is_fallback_only(self) -> None:
        run = self.style.evaluate_learning_run(self.profile)
        self.assertEqual(run.learning_state, "fallback_only")
        self.assertEqual(run.evidenced_rule_count, 0)
        self.assertFalse(run.gate["passed"])
        self.assertIn("有依据规则 0/3", run.gate["missing"])
        self.assertEqual(run.allowed_confirmation_kinds, [])

    def test_three_rules_two_sources_pass_the_gate(self) -> None:
        rules = [self._rule("r-a", "rhythm", QUOTE_A1),
                 self._rule("r-b", "dialogue", QUOTE_B1),
                 self._rule("r-c", "inner", QUOTE_C1)]
        profile = self._insert_profile(rules)
        run = self.style.evaluate_learning_run(profile)
        self.assertEqual(run.learning_state, "evidence_candidate")
        self.assertEqual(run.evidenced_rule_count, 3)
        self.assertEqual(len(run.dimensions), 3)
        self.assertEqual(len(run.evidence_source_ids), 3)
        self.assertTrue(run.gate["passed"])
        self.assertEqual(run.allowed_confirmation_kinds, ["author"])
        self.assertFalse(run.author_confirmed)

    def test_two_rules_stay_partial(self) -> None:
        profile = self._insert_profile([self._rule("r-a", "rhythm", QUOTE_A1),
                                        self._rule("r-b", "dialogue", QUOTE_B1)])
        run = self.style.evaluate_learning_run(profile)
        self.assertEqual(run.learning_state, "partial")
        self.assertFalse(run.gate["passed"])
        self.assertIn("有依据规则 2/3", run.gate["missing"])
        self.assertEqual(run.allowed_confirmation_kinds, [])

    def test_three_rules_one_source_stay_partial(self) -> None:
        profile = self._insert_profile([self._rule("r-a", "rhythm", QUOTE_A1),
                                        self._rule("r-b", "dialogue", QUOTE_A2),
                                        self._rule("r-c", "inner", QUOTE_A3)])
        run = self.style.evaluate_learning_run(profile)
        self.assertEqual(run.learning_state, "partial")
        self.assertFalse(run.gate["passed"])
        self.assertIn("证据来源 1/2", run.gate["missing"])

    def test_three_rules_single_dimension_stay_partial(self) -> None:
        profile = self._insert_profile([self._rule("r-a", "rhythm", QUOTE_A1),
                                        self._rule("r-b", "rhythm", QUOTE_B1),
                                        self._rule("r-c", "rhythm", QUOTE_C1)])
        run = self.style.evaluate_learning_run(profile)
        self.assertEqual(run.learning_state, "partial")
        self.assertIn("有依据维度 1/2", run.gate["missing"])


class AuthorConfirmTest(_FormalFixture):
    """T07.C2 的正式一侧：作者可一次整体确认准确版本，模拟确认被拒。"""

    def test_author_confirms_whole_candidate_once(self) -> None:
        profile = self._insert_profile([self._rule("r-a", "rhythm", QUOTE_A1),
                                        self._rule("r-b", "dialogue", QUOTE_B1),
                                        self._rule("r-c", "inner", QUOTE_C1)])
        result = self.style.confirm_candidate(profile["content_hash"], "op-author-1", "author",
                                              book_id=self.book_id)
        self.assertEqual(result["snapshot"]["status"], "confirmed")
        self.assertFalse(result["idempotent"])
        book = self.style.db.q1("SELECT style_snapshot_id FROM books WHERE book_id=?", (self.book_id,))
        self.assertEqual(book["style_snapshot_id"], result["snapshot"]["snapshot_id"])
        stored = self.style.db.q1(
            "SELECT payload_json FROM profile_revisions WHERE profile_id=? AND version=?",
            (profile["profile_id"], profile["version"]))
        after = self.style.evaluate_learning_run(json_loads(stored["payload_json"], {}))
        self.assertEqual(after.learning_state, "author_confirmed")
        self.assertTrue(after.author_confirmed)
        self.assertEqual(after.confirmation_provenance, "author")
        again = self.style.confirm_candidate(profile["content_hash"], "op-author-1", "author",
                                             book_id=self.book_id)
        self.assertTrue(again["idempotent"])
        self.assertEqual(again["snapshot"]["snapshot_id"], result["snapshot"]["snapshot_id"])

    def test_development_test_confirm_rejected_in_formal_root(self) -> None:
        with self.assertRaises(AppError) as ctx:
            self.style.confirm_candidate(self.profile["content_hash"], "op-dev-1", "development_test",
                                         book_id=self.book_id)
        self.assertIn("development_test 数据根", ctx.exception.user_message)

    def test_author_confirm_without_gate_is_rejected(self) -> None:
        with self.assertRaises(AppError) as ctx:
            self.style.confirm_candidate(self.profile["content_hash"], "op-low", "author",
                                         book_id=self.book_id)
        self.assertIn("候选未达到整体确认门槛", ctx.exception.user_message)
        book = self.style.db.q1("SELECT style_snapshot_id FROM books WHERE book_id=?", (self.book_id,))
        self.assertIsNone(book["style_snapshot_id"])

    def test_api_rejects_author_confirm_without_gate(self) -> None:
        status = self.api.handle("GET", f"/api/books/{self.book_id}/style", {}, None, [])[1]
        self.assertIn("learning_run", status)
        self.assertEqual(status["learning_run"]["learning_state"], "fallback_only")
        code, payload = self.api.handle(
            "POST", f"/api/books/{self.book_id}/style/confirm-candidate", {},
            {"candidate_hash": self.profile["content_hash"], "confirmation_kind": "author",
             "operation_id": "op-api-1"}, [])
        self.assertEqual(code, 400)
        self.assertIn("候选未达到整体确认门槛", payload["error"]["user_message"])


class DevelopmentRootTest(unittest.TestCase):
    """T07.C2 的开发模拟一侧：只在 development_test 根生效，不写成作者认可。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.root = tempfile.mkdtemp(prefix="novel-agent-_devtest-t07-")
        cls.ctx = _ctx(cls.root)
        cls.memory = StoryMemory(cls.ctx)
        cls.style = StyleService(cls.ctx)
        cls.book_id = cls.memory.create_book("现代悬疑，测试数据根。", "模拟")["book"]["book_id"]
        cls.style.import_source(cls.book_id, "a.txt", TEXT_A.encode("utf-8"))
        cls.profile = cls.style.rebuild_candidate(cls.book_id)["profile"]

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.root, ignore_errors=True)

    def test_simulated_confirm_stays_development_test(self) -> None:
        result = self.style.confirm_candidate(self.profile["content_hash"], "op-sim-1",
                                              "development_test", book_id=self.book_id)
        self.assertEqual(result["snapshot"]["status"], "development_test")
        run = result["learning_run"]
        self.assertEqual(run["confirmation_provenance"], "development_test")
        self.assertFalse(run["author_confirmed"])
        self.assertEqual(run["learning_state"], "fallback_only")
        book = self.style.db.q1("SELECT style_snapshot_id FROM books WHERE book_id=?", (self.book_id,))
        self.assertIsNone(book["style_snapshot_id"])
        snap = self.style.db.q1("SELECT status FROM style_snapshots WHERE snapshot_id=?",
                                (result["snapshot"]["snapshot_id"],))
        self.assertEqual(snap["status"], "development_test")

    def test_author_confirm_rejected_in_dev_root(self) -> None:
        with self.assertRaises(AppError) as ctx:
            self.style.confirm_candidate(self.profile["content_hash"], "op-sim-2", "author",
                                         book_id=self.book_id)
        self.assertIn("只允许模拟确认", ctx.exception.user_message)

    def test_stale_old_candidate_needs_rebuild(self) -> None:
        self.style.import_source(self.book_id, "d.txt", "又一篇样文。灯灭了，没有声音。".encode("utf-8"))
        with self.assertRaises(AppError) as ctx:
            self.style.confirm_candidate(self.profile["content_hash"], "op-stale",
                                         "development_test", book_id=self.book_id)
        self.assertIn("不会自动激活", ctx.exception.user_message)
        book = self.style.db.q1("SELECT style_snapshot_id FROM books WHERE book_id=?", (self.book_id,))
        self.assertIsNone(book["style_snapshot_id"])


class CandidateBuildFailureTest(unittest.TestCase):
    """T07.C3：候选构建失败不损旧活动向量/正文。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.root = tempfile.mkdtemp(prefix="novel-agent-t07-c3-")
        cls.ctx = _ctx(cls.root)
        cls.memory = StoryMemory(cls.ctx)
        cls.style = StyleService(cls.ctx)
        cls.book_id = cls.memory.create_book("现代悬疑，回滚保护。", "旧快照")["book"]["book_id"]
        cls.style.import_source(cls.book_id, "a.txt", TEXT_A.encode("utf-8"))
        candidate = cls.style.rebuild_candidate(cls.book_id)
        trial = cls.style.trial_write(cls.book_id)
        cls.confirmed = cls.style.confirm(cls.book_id, trial["profile_version"], trial["trial_id"],
                                          "op-legacy-confirm", candidate["profile"]["content_hash"])

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.root, ignore_errors=True)

    def _snapshot_state(self) -> dict:
        book = self.style.db.q1("SELECT style_snapshot_id FROM books WHERE book_id=?", (self.book_id,))
        snap = self.style.db.q1("SELECT * FROM style_snapshots WHERE snapshot_id=?",
                                (self.confirmed["snapshot"]["snapshot_id"],))
        vectors = self.style.db.q(
            "SELECT chunk_id,vector_json FROM chunk_vectors WHERE generation_id=?",
            (snap["index_generation_id"],))
        chunks = self.style.db.q(
            "SELECT chunk_id,text,pov FROM chunks WHERE book_id=? ORDER BY chunk_id", (self.book_id,))
        revisions = self.style.db.q1(
            "SELECT COUNT(*) AS n FROM profile_revisions WHERE book_id=?", (self.book_id,))
        chapters = self.style.db.q1("SELECT COUNT(*) AS n FROM chapters WHERE book_id=?",
                                    (self.book_id,))
        return {
            "snapshot_id": book["style_snapshot_id"],
            "snapshot_status": snap["status"],
            "vectors": [(r["chunk_id"], r["vector_json"]) for r in vectors],
            "chunks": [(r["chunk_id"], r["text"], r["pov"]) for r in chunks],
            "revisions": revisions["n"],
            "chapters": chapters["n"],
        }

    def test_build_failure_keeps_previous_snapshot_and_vectors(self) -> None:
        before = self._snapshot_state()
        with mock.patch.object(StyleService, "_infer_profile",
                              side_effect=RuntimeError("注入：候选构建失败")):
            with self.assertRaises(RuntimeError):
                self.style.rebuild_candidate(self.book_id)
        after = self._snapshot_state()
        self.assertEqual(after["snapshot_id"], before["snapshot_id"])
        self.assertEqual(after["snapshot_status"], before["snapshot_status"])
        self.assertEqual(after["vectors"], before["vectors"])
        self.assertEqual(after["chunks"], before["chunks"])
        self.assertEqual(after["revisions"], before["revisions"])
        self.assertEqual(after["chapters"], before["chapters"])


if __name__ == "__main__":
    unittest.main()
