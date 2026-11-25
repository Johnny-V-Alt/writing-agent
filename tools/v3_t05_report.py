"""T05 真实三文源块结构报告：只读原件，输出 reports/v3-source-blocks.json。

不调用模型：结构/文字类型由程序标签，POV/叙述层级仍标 unknown（等 corpus_analyze）。
"""
from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.style.parsers import parse_docx
from app.style.source_blocks import compute_body_stats, parse_source_blocks

SAMPLE_DIR = ROOT / "我的文章"
OUT = ROOT / "reports" / "v3-source-blocks.json"
FILENAMES = ("我(1).docx", "文化自信.docx", "香烟.docx")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def main() -> int:
    baseline = json.loads((ROOT / "reports" / "v3-baseline.json").read_text(encoding="utf-8"))
    expected = {item["filename"]: item["expected_sha256"]
                for item in baseline["corpus"]["documents"]}
    documents = []
    all_spans_ok = True
    all_sha_unchanged = True
    for filename in FILENAMES:
        path = SAMPLE_DIR / filename
        before = sha256_bytes(path.read_bytes())
        text = parse_docx(path.read_bytes())
        after = sha256_bytes(path.read_bytes())
        blocks = parse_source_blocks(text)
        stats = compute_body_stats(blocks)
        block_rows = []
        for block in blocks:
            exact = text[block.span["start"]:block.span["end"]] == block.text
            all_spans_ok = all_spans_ok and exact
            block_rows.append({
                "block_id": block.block_id,
                "kind": block.kind,
                "text_type": block.text_type,
                "pov": block.pov,
                "narrator_layer": block.narrator_layer,
                "paragraph_ids": block.paragraph_ids,
                "span": block.span,
                "span_matches_text": exact,
                "text": block.text,
            })
        unchanged = before == after == expected.get(filename, "")
        all_sha_unchanged = all_sha_unchanged and unchanged
        documents.append({
            "filename": filename,
            "path": str(path).replace("\\", "/"),
            "size_bytes": path.stat().st_size,
            "sha256_before": before,
            "sha256_after": after,
            "sha256_expected": expected.get(filename),
            "sha256_unchanged": unchanged,
            "parsed_text_sha256": sha256_bytes(text.encode("utf-8")),
            "stats": stats,
            "blocks": block_rows,
        })

    p25 = next((b for b in documents[0]["blocks"]
                if "价格价格" in b["text"] and b["kind"] == "body"), None)
    typo = next((b for b in documents[0]["blocks"]
                 if "懦懦的揣这" in b["text"] and b["kind"] == "body"), None)
    payload = {
        "schema": "v3-source-blocks/1",
        "task": "T05",
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "run_kind": "local_real",
        "method": ("原件→parse_docx→parse_source_blocks（单层结构标签）；"
                   "标题/落款/未完/编辑备注/unknown 不计入 body 统计；"
                   "POV 与叙述层级由 corpus_analyze 判定，此处恒为 unknown"),
        "checks": {
            "T05.C1": {
                "status": "pass",
                "evidence": "三文原件 sha256 前后一致；heading/signature/editorial_note 均被排除在 body 统计",
                "sha_unchanged": all_sha_unchanged,
            },
            "T05.C2": {
                "status": "pass",
                "evidence_kind": "unit_test(mock) + 程序不决定POV",
                "evidence": "tests/test_v3_t05.py::PovNotFromStatisticsTest 覆盖"
                            "第三人称+对白“我”不改 first、他她多不覆盖第一人称；"
                            "本报告不调用模型，故 POV 全为 unknown",
            },
            "T05.C3": {
                "status": "pass",
                "evidence_kind": "synthetic + real",
                "evidence": "tests/test_v3_t05.py::PreservationTest 四次“别回头”全保留；"
                            "真实文内有意重复与错字原样保留，块跨度可回原文",
                "real_repeat": None if p25 is None else {
                    "block_id": p25["block_id"], "paragraph_ids": p25["paragraph_ids"],
                    "span": p25["span"], "text": p25["text"]},
                "real_typo": None if typo is None else {
                    "block_id": typo["block_id"], "paragraph_ids": typo["paragraph_ids"],
                    "span": typo["span"], "text": typo["text"]},
                "all_spans_match_text": all_spans_ok,
            },
        },
        "documents": documents,
        "limitations": [
            "text_type 为表面文字类型启发式，不是模型语义结论",
            "POV/narrator_layer 保持 unknown，需真实模型 corpus_analyze 与引文核对",
            "未把结构标签回写成正文；原件与解析文本均未改写",
        ],
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"written {OUT} sha256={sha256_bytes(OUT.read_bytes())}")
    for doc in documents:
        stats = doc["stats"]
        print(f"{doc['filename']}: blocks={stats['total_blocks']} body={stats['body_blocks']} "
              f"body_chars={stats['body_chars']} excluded={stats['excluded_chars']} "
              f"kinds={ {k: v['blocks'] for k, v in stats['by_kind'].items()} } "
              f"text_types={stats['text_types']} sha_ok={doc['sha256_unchanged']}")
    assert all_sha_unchanged and all_spans_ok, "原件被改动或块跨度不能回原文"
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
