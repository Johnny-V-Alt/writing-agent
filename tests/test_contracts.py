"""契约测试：用 schemas.json 校验实际运行产物（模拟 Provider，不代表模型质量）。"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
import unittest

from jsonschema import Draft202012Validator

from app.config import AppContext
from app.providers import probe_all
from app.story.memory import StoryMemory
from app.story.workflow import ChapterWorkflow
from app.style.service import StyleService
from app.util import json_loads

SCHEMA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schemas.json")
ACTIVE = {"RECEIVED", "BRIEFED", "CONTEXT_READY", "PLANNED", "DRAFTED", "CHECKED", "REVISING",
          "FINAL_VALIDATED", "MEMORY_PREPARED", "COMMITTED"}

SAMPLE = (
    "第1章 雨夜\n\n雨从傍晚下到深夜，楼道的灯忽明忽暗。陈默站在门口，先敲门，又退开半步。\n\n"
    "“你找谁？”门里有人问，声音压得很低。\n\n“老周让我来。”陈默把手里的信封抬了抬，没有递过去。\n\n"
    "门开了一条缝。对方只看了一眼信封，就把门重新关上。陈默没有走，靠在墙边数着雨声。\n\n"
    "第2章 码头\n\n码头的风比城里硬。陈默沿着水线走到第三排仓库，看见门缝里有光。\n\n"
    "他没有直接推门，而是绕到侧面，先听了半分钟。里面有人在搬箱子，脚步杂乱。\n"
)


def _wait(workflow: ChapterWorkflow, job_id: str, timeout: float = 60.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = workflow.get_job(job_id)
        if job["state"] not in ACTIVE:
            return job
        time.sleep(0.2)
    raise AssertionError("作业超时")


class ContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.root = tempfile.mkdtemp(prefix="novel-agent-contract-")
        cls.ctx = AppContext(cls.root)
        cls.db = cls.ctx.db
        cls.db.set_config("generation", {**cls.ctx.config_generation, "adapter": "mock",
                                         "mock_mode": "normal", "tested_context_tokens": 8192,
                                         "max_output_tokens": 2048})
        cls.db.set_config("chapter", {**cls.ctx.config_chapter, "target_chars": 1000,
                                     "soft_min_chars": 500, "soft_max_chars": 1400})
        cls.memory = StoryMemory(cls.ctx)
        cls.style = StyleService(cls.ctx)
        cls.workflow = ChapterWorkflow(cls.ctx)
        book = cls.memory.create_book("现代悬疑长篇，主角刑警陈默，沿海小城，不要写超自然。", "雨夜码头")
        cls.book_id = book["book"]["book_id"]
        imported = cls.style.import_source(cls.book_id, "sample.txt", SAMPLE.encode("utf-8"))
        cls.revision_id = imported["revision"]["source_revision_id"]
        candidate = cls.style.rebuild_candidate(cls.book_id)
        cls.profile = candidate["profile"]
        trial = cls.style.trial_write(cls.book_id)
        cls.snapshot = cls.style.confirm(cls.book_id, trial["profile_version"], trial["trial_id"],
                                         "op-confirm", candidate["profile"]["content_hash"])
        submitted = cls.workflow.submit(cls.book_id, "req-contract", "去码头找人，先别揭穿。")
        cls.job = _wait(cls.workflow, submitted["job"]["job_id"])
        assert cls.job["state"] == "DELIVERED", cls.job
        cls.delivery = cls.job["delivery"]

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.root, ignore_errors=True)

    @classmethod
    def _schema(cls, name: str) -> Draft202012Validator:
        with open(SCHEMA_PATH, encoding="utf-8") as fh:
            root = json.load(fh)
        return Draft202012Validator({"$schema": root["$schema"], "$defs": root["$defs"],
                                     "$ref": f"#/$defs/{name}"})

    def _check(self, name: str, data: dict) -> None:
        errors = sorted(self._schema(name).iter_errors(data), key=lambda e: list(e.path))
        if errors:
            lines = [f"{name} 契约不符：" + err.message +
                     " @" + "/".join(str(p) for p in err.path) for err in errors[:6]]
            self.fail("\n".join(lines))

    def test_chapter_output_contract(self) -> None:
        self._check("ChapterOutput", self.delivery)
        self.assertEqual(self.delivery["next_action"], "wait_for_user_guidance")

    def test_chapter_brief_contract(self) -> None:
        row = self.db.q1("SELECT checkpoint_json FROM jobs WHERE job_id=?", (self.job["job_id"],))
        cp = json_loads(row["checkpoint_json"], {})
        self._check("ChapterBrief", cp["brief"])

    def test_check_report_contract(self) -> None:
        row = self.db.q1("SELECT payload_json FROM check_reports WHERE request_id=? ORDER BY created_at DESC",
                         ("req-contract",))
        self._check("CheckReport", json_loads(row["payload_json"], {}))

    def test_memory_operation_contract(self) -> None:
        rows = self.db.q("SELECT payload_json FROM memory_events WHERE book_id=? ORDER BY ordinal", (self.book_id,))
        self.assertTrue(rows)
        for row in rows:
            self._check("MemoryOperation", json_loads(row["payload_json"], {}))

    def test_style_contract(self) -> None:
        self._check("StyleProfile", self.profile)
        query = {
            "contract_version": "1.0", "request_id": "req-contract-style", "book_id": self.book_id,
            "style_snapshot_id": self.snapshot["snapshot"]["snapshot_id"], "tokenizer_id": "provider-selected-tokenizer",
            "max_reference_tokens": 1600,
            "scene_targets": [{"scene_id": "sc-01", "functions": ["dialogue", "action"],
                               "pov": "third_limited", "tone": ["克制"], "register": "日常口语",
                               "genre_hint": "悬疑", "expression_need": "雨夜等待"}],
        }
        self._check("StyleQuery", query)
        pack = self.style.retrieve_style(query)
        self._check("StylePack", pack)

    def test_sample_chunk_contract(self) -> None:
        row = self.db.q1("SELECT * FROM chunks WHERE book_id=? AND retrieval_eligible=1", (self.book_id,))
        self._check("SampleChunk", {
            "schema_version": "1.0",
            "chunk_id": row["chunk_id"],
            "source_revision_id": row["source_revision_id"],
            "clean_revision_id": row["clean_revision_id"],
            "scene_id": row["scene_id"],
            "parent_scene_id": row["parent_scene_id"],
            "previous_chunk_id": row["previous_chunk_id"],
            "next_chunk_id": row["next_chunk_id"],
            "text": row["text"],
            "text_sha256": row["text_sha256"],
            "start": row["start"],
            "end": row["end"],
            "offset_unit": "unicode_codepoint",
            "functions": json_loads(row["functions_json"], []),
            "pov": row["pov"],
            "narrator_distance": row["narrator_distance"],
            "tones": json_loads(row["tones_json"], []),
            "genre_tags": json_loads(row["genre_tags_json"], []),
            "story_era_tags": json_loads(row["story_era_tags_json"], []),
            "author_period": row["author_period"],
            "register": row["register"],
            "dialogue_characterized": bool(row["dialogue_characterized"]),
            "foreign_entities": json_loads(row["foreign_entities_json"], []),
            "retrieval_eligible": bool(row["retrieval_eligible"]),
            "substyle_ids": json_loads(row["substyle_ids_json"], []),
            "chunker_version": row["chunker_version"],
            "tagger_version": row["tagger_version"],
            "statistics": json_loads(row["statistics_json"], {}),
        })

    def test_provider_capabilities_contract(self) -> None:
        caps = probe_all(self.db)["generation"]
        caps.pop("mock", None)
        self._check("ProviderCapabilities", caps)


if __name__ == "__main__":
    unittest.main()
