"""v3.0 T05：源块结构标签与统计排除。

覆盖：标题/落款/未完/编辑备注不进 body 统计且原件不改；POV 不由代词统计决定；
有意重复与错字保留；块跨度可回原文。
"""
from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from app.config import AppContext
from app.style.parsers import parse_docx
from app.style.source_blocks import build_paragraph_map, compute_body_stats, parse_source_blocks

ROOT = Path(__file__).resolve().parents[1]
SAMPLE_DIR = ROOT / "我的文章"
BASELINE = json.loads((ROOT / "reports" / "v3-baseline.json").read_text(encoding="utf-8")) if (ROOT/"reports/v3-baseline.json").exists() else {"corpus":{"documents":[]}}
EXPECTED_SHA = {item["filename"]: item["expected_sha256"]
                for item in BASELINE["corpus"]["documents"]}

REPEAT_TEXT = (
    "别回头。他把伞压低。\n\n"
    "别回头。他放慢脚步。\n\n"
    "别回头。他停了一下。\n\n"
    "别回头。他推门进去。\n\n"
    "我懦懦的揣这口袋里剩下的东西。\n"
)
STRUCTURED_TEXT = (
    "幼儿园\n\n"
    "我小时候开智得晚些，我不爱吃饭、分不清左右。\n\n"
    "2026.5.24 5:45\n\n"
    "于北京海淀\n\n"
    "（未完）\n"
)
# 第三人称叙述，但首段对白里全是“我”：代词统计会误判为 first
THIRD_PERSON_WITH_FIRST_DIALOGUE = (
    "“我昨天没来，我一直在等，我以为你会来。”摊主说。\n\n"
    "他把烟盒放回桌上，推远了一点。\n\n"
    "“我没看见你，我也不知道。”摊主说。\n\n"
    "他把烟盒塞回兜里，走了。\n"
)
# 第一人称叙述，但“他/她”出现更多：代词统计会误判为 third_limited
FIRST_PERSON_WITH_MANY_THIRD = (
    "我记得那天她站在门口，他也在。\n\n"
    "她说了什么，他先点头，她后来才笑。\n\n"
    "我回头看自己的影子，我又想起她说的那句，他后来真的走了。\n"
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class StructureLabelTest(unittest.TestCase):
    """T05.C1 的合成部分：结构行不进 body 统计，unknown 保留不删。"""

    def test_headers_signature_note_are_excluded_from_body_stats(self) -> None:
        blocks = parse_source_blocks(STRUCTURED_TEXT)
        kinds = {b.text: b.kind for b in blocks}
        self.assertEqual(kinds["幼儿园"], "heading")
        self.assertEqual(kinds["2026.5.24 5:45"], "signature")
        self.assertEqual(kinds["于北京海淀"], "signature")
        self.assertEqual(kinds["（未完）"], "editorial_note")
        stats = compute_body_stats(blocks)
        body = "".join(b.text for b in blocks if b.kind == "body")
        self.assertEqual(stats["body_chars"], len([c for c in body if not c.isspace()]))
        self.assertEqual(stats["excluded_blocks"], 4)
        self.assertGreater(stats["excluded_chars"], 0)
        self.assertEqual(stats["pov"], "unknown")
        self.assertEqual(stats["pov_source"], "semantic_required")
        # 结构标签不改原文：每块文本仍是解析文本的原样子串
        for block in blocks:
            self.assertEqual(STRUCTURED_TEXT[block.span["start"]:block.span["end"]], block.text)

    def test_uncertain_short_line_is_retained_as_unknown(self) -> None:
        blocks = parse_source_blocks("他来了\n\n他把门推开，屋里没有人。\n")
        self.assertEqual(blocks[0].kind, "unknown")
        stats = compute_body_stats(blocks)
        self.assertIn(blocks[0].block_id, stats["unknown_retained"])
        self.assertEqual(stats["body_chars"],
                         len([c for c in blocks[1].text if not c.isspace()]))


@unittest.skipUnless(EXPECTED_SHA and SAMPLE_DIR.is_dir(),"历史私有样文未提供；合成结构测试仍执行")
class RealSampleStructureTest(unittest.TestCase):
    """T05.C1：当前三文标题/落款不进 body 统计，原件哈希不变。"""

    def test_real_documents_keep_original_bytes(self) -> None:
        for filename, expected in EXPECTED_SHA.items():
            path = SAMPLE_DIR / filename
            self.assertTrue(path.exists(), filename)
            before = _sha256(path)
            self.assertEqual(before, expected, filename)
            data = path.read_bytes()
            text = parse_docx(data)
            blocks = parse_source_blocks(text)
            compute_body_stats(blocks)
            self.assertEqual(_sha256(path), before, f"{filename} 原件被改动")

    def test_title_and_signature_are_not_counted_as_style_evidence(self) -> None:
        text = parse_docx((SAMPLE_DIR / "我(1).docx").read_bytes())
        blocks = parse_source_blocks(text)
        kinds = {b.text: b.kind for b in blocks}
        for heading in ("幼儿园", "牙签", "费列罗", "值日班长", "幼儿园后记"):
            self.assertEqual(kinds[heading], "heading", heading)
        self.assertEqual(kinds["2026.5.24 5:45"], "signature")
        self.assertEqual(kinds["于北京海淀"], "signature")
        self.assertEqual(kinds["（未完）"], "editorial_note")
        stats = compute_body_stats(blocks)
        self.assertEqual(stats["by_kind"]["heading"]["blocks"], 5)
        self.assertEqual(stats["by_kind"]["signature"]["blocks"], 2)
        self.assertEqual(stats["by_kind"]["editorial_note"]["blocks"], 1)
        body_text = "\n".join(b.text for b in blocks if b.kind == "body")
        for line in ("幼儿园后记", "2026.5.24 5:45", "于北京海淀", "（未完）"):
            self.assertNotIn(line, body_text)

    def test_markdown_title_in_second_document_is_heading(self) -> None:
        text = parse_docx((SAMPLE_DIR / "文化自信.docx").read_bytes())
        blocks = parse_source_blocks(text)
        self.assertEqual(blocks[0].kind, "heading")
        self.assertIn("谈传统文化及文化自信", blocks[0].text)
        stats = compute_body_stats(blocks)
        self.assertEqual(stats["by_kind"]["heading"]["blocks"], 1)
        body_text = "\n".join(b.text for b in blocks if b.kind == "body")
        self.assertNotIn("谈传统文化及文化自信", body_text)


class PreservationTest(unittest.TestCase):
    """T05.C3：有意重复保留、错字不改写、子片段可回原文。"""

    def test_four_intentional_repeats_are_kept(self) -> None:
        blocks = parse_source_blocks(REPEAT_TEXT)
        self.assertEqual(len(blocks), 5)
        self.assertEqual(REPEAT_TEXT.count("别回头"), 4)
        body = "\n".join(b.text for b in blocks if b.kind == "body")
        self.assertEqual(body.count("别回头"), 4)  # 次数>=4 也没被当成页眉删掉
        self.assertIn("我懦懦的揣这口袋里剩下的东西。", body)  # 错字原样保留
        for block in blocks:
            self.assertEqual(REPEAT_TEXT[block.span["start"]:block.span["end"]], block.text)
            self.assertEqual(block.span["offset_unit"], "unicode_codepoint")

    def test_real_repetition_and_typo_survive_parsing(self) -> None:
        if not (SAMPLE_DIR / "我(1).docx").exists():
            self.skipTest("历史私人样文不在公开仓库；合成重复与错字测试仍执行")
        text = parse_docx((SAMPLE_DIR / "我(1).docx").read_bytes())
        blocks = parse_source_blocks(text)
        body = "\n".join(b.text for b in blocks if b.kind == "body")
        self.assertIn("价格价格", body)
        self.assertIn("懦懦的揣这", body)
        entries = {e["paragraph_id"]: e for e in build_paragraph_map(text)}
        for block in blocks:
            self.assertEqual(text[block.span["start"]:block.span["end"]], block.text)
            self.assertIn(block.paragraph_ids[0], entries)


class _BookBase(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.mkdtemp(prefix="novel-agent-t05-")
        self.ctx = AppContext(self.root)
        self.db = self.ctx.db
        self.db.set_config("generation", {**self.ctx.config_generation, "adapter": "mock",
                                          "mock_mode": "normal", "tested_context_tokens": 8192,
                                          "max_output_tokens": 2048})

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def _import(self, sample: str, title: str):
        from app.story.memory import StoryMemory
        from app.style.service import StyleService
        memory = StoryMemory(self.ctx)
        self.style = StyleService(self.ctx)
        book = memory.create_book("现代悬疑长篇。", title)
        book_id = book["book"]["book_id"]
        self.style.import_source(book_id, "sample.txt", sample.encode("utf-8"))
        return book_id


class PovNotFromStatisticsTest(_BookBase):
    """T05.C2：代词统计不能决定 POV，大量对白“我”不改第三人称。"""

    def test_first_person_dialogue_does_not_turn_third_person_into_first(self) -> None:
        book_id = self._import(THIRD_PERSON_WITH_FIRST_DIALOGUE, "第三人称")
        candidate = self.style.rebuild_candidate(book_id)
        self.assertEqual(candidate["stats"]["pov"], "third_limited")
        self.assertEqual(candidate["stats"]["pov_source"], "corpus_analyze")
        rows = self.db.q("SELECT pov,statistics_json FROM chunks WHERE book_id=?", (book_id,))
        self.assertTrue(rows)
        self.assertTrue(all(r["pov"] == "third_limited" for r in rows), [r["pov"] for r in rows])
        diagnostics = [json.loads(r["statistics_json"])["pov_statistical"] for r in rows]
        self.assertIn("first", diagnostics)  # 统计会误判，但结论没跟着走

    def test_many_third_pronouns_do_not_override_first_person_narration(self) -> None:
        book_id = self._import(FIRST_PERSON_WITH_MANY_THIRD, "第一人称")
        candidate = self.style.rebuild_candidate(book_id)
        self.assertEqual(candidate["stats"]["pov"], "first")
        self.assertEqual(candidate["stats"]["pov_source"], "corpus_analyze")
        rows = self.db.q("SELECT pov,statistics_json FROM chunks WHERE book_id=?", (book_id,))
        self.assertTrue(all(r["pov"] == "first" for r in rows), [r["pov"] for r in rows])
        diagnostics = [json.loads(r["statistics_json"])["pov_statistical"] for r in rows]
        self.assertIn("third_limited", diagnostics)

    def test_chunk_tagging_marks_pov_as_semantic_required(self) -> None:
        from app.style.service import StyleService
        tags = StyleService(self.ctx)._tag_chunk("第1章 香烟\n\n他把烟盒放回桌上。")
        self.assertEqual(tags["pov"], "unknown")
        self.assertEqual(tags["pov_source"], "semantic_required")
        self.assertEqual(tags["narrator_distance"], "unknown")
        stats = tags["statistics"]
        self.assertEqual(stats["char_count"], len("他把烟盒放回桌上。"))  # 标题不计入
        self.assertEqual(stats["pov_source"], "semantic_required")


if __name__ == "__main__":
    unittest.main()
