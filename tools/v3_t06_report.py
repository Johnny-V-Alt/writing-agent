"""T06 产物：真实三篇样文的逐规则支持/反例/限制与 learning_state 诊断。

只读三篇原件：parse_docx → SourceBlockV3 → 取可唯一定位原句 → ground_rule。
不调用模型，不写回原件，不产生作者确认结论。
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.style.parsers import parse_docx
from app.style.source_blocks import parse_source_blocks, compute_body_stats
from app.style.style_evidence import ground_rule, synthesize_style

SAMPLE_DIR = ROOT / "我的文章"
FILENAMES = ("我(1).docx", "文化自信.docx", "香烟.docx")
OUT = ROOT / "reports" / "v3-style-evidence.json"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def pick_unique(text: str, start: int = 0) -> str:
    """从真实正文里取一条在全文只出现一次、长度合理的连续原句。"""
    for block in parse_source_blocks(text):
        if block.kind != "body":
            continue
        for piece in block.text.replace("！", "。").replace("？", "。").split("。"):
            quote = piece.strip()
            if len(quote) >= 8 and text.count(quote) == 1:
                return quote
    return ""


def main() -> int:
    baseline = json.loads((ROOT / "reports" / "v3-baseline.json").read_text(encoding="utf-8"))
    expected = {item["filename"]: item["expected_sha256"]
                for item in baseline["corpus"]["documents"]}
    docs: dict[str, dict[str, Any]] = {}
    documents = []
    sha_ok = True
    for filename in FILENAMES:
        path = SAMPLE_DIR / filename
        before = sha256_bytes(path.read_bytes())
        text = parse_docx(path.read_bytes())
        blocks = parse_source_blocks(text)
        after = sha256_bytes(path.read_bytes())
        sha_ok = sha_ok and before == expected[filename] and after == before
        docs[filename] = {"text": text, "blocks": blocks,
                          "stats": compute_body_stats(blocks)}
        documents.append({
            "filename": filename,
            "path": str(path).replace("\\", "/"),
            "sha256_before": before,
            "sha256_after": after,
            "expected_sha256": expected[filename],
            "unchanged": after == before == expected[filename],
            "block_count": len(blocks),
            "body_block_count": sum(1 for b in blocks if b.kind == "body"),
            "body_chars": docs[filename]["stats"]["body_chars"],
        })

    names = list(FILENAMES)
    source_map: dict[str, dict[str, Any]] = {}
    samples: list[dict[str, Any]] = []
    quotes: list[str] = []
    for filename in names:
        text = docs[filename]["text"]
        quote = pick_unique(text)
        if not quote:
            continue
        source_id = f"src-{filename}"
        chunk_id = f"chunk-{filename}"
        source_map[chunk_id] = {"text": text, "source_revision_id": source_id,
                                "text_sha256": sha256_bytes(text.encode("utf-8")),
                                "status": "active"}
        samples.append({"chunk_id": chunk_id, "source_revision_id": source_id, "text": text})
        quotes.append(quote)
    source_map["chunk-deleted"] = {"text": "已撤回的样文片段。", "source_revision_id": "src-deleted",
                                   "text_sha256": sha256_bytes("已撤回的样文片段。".encode("utf-8")),
                                   "status": "deleted"}

    candidates = synthesize_style(docs[names[0]]["blocks"], samples)
    supports = lambda idx: [{"source_revision_id": samples[idx]["source_revision_id"],
                             "chunk_id": samples[idx]["chunk_id"], "quote": quotes[idx]}]
    rules: list[dict[str, Any]] = []

    cross = ground_rule({"rule_id": "r-cross-source", "dimension": "rhythm",
                         "instruction": "句子在动作完成后停顿一下，再推进下一个信息",
                         "applies_when": "全章", "confidence": 0.7,
                         "supports": supports(0) + supports(1)}, source_map)
    single = ground_rule({"rule_id": "r-single-source", "dimension": "dialogue",
                          "instruction": "台词之间用动作承接，不逐句解释",
                          "applies_when": "有人物交谈的场景", "confidence": 0.6,
                          "supports": supports(2)}, source_map)
    missing = ground_rule({"rule_id": "r-missing-quote", "dimension": "inner",
                           "instruction": "心理只写当下反应",
                           "applies_when": "全章", "confidence": 0.6,
                           "supports": [{"source_revision_id": samples[0]["source_revision_id"],
                                         "chunk_id": samples[0]["chunk_id"],
                                         "quote": "此处为自造证据句。"}]}, source_map)
    ambiguous = ground_rule({"rule_id": "r-ambiguous-quote", "dimension": "diction",
                             "instruction": "用短词收尾",
                             "applies_when": "全章", "confidence": 0.5,
                             "supports": [{"source_revision_id": samples[0]["source_revision_id"],
                                           "chunk_id": samples[0]["chunk_id"], "quote": "。"}]},
                            source_map)
    deleted = ground_rule({"rule_id": "r-deleted-source", "dimension": "avoid",
                           "instruction": "避免模板套话",
                           "applies_when": "全章", "confidence": 0.5,
                           "supports": [{"source_revision_id": "src-deleted",
                                         "chunk_id": "chunk-deleted",
                                         "quote": "已撤回的样文片段。"}]}, source_map)
    tones = [
        ("r-tone-warm", "母子相处的温情段落", "放慢节奏，允许完整一句心理"),
        ("r-tone-angry", "被逼问后的愤怒段落", "短句顶上去，不解释理由"),
        ("r-tone-ironic", "反讽自嘲段落", "让台词表面客气、动作拆穿"),
    ]
    for idx, (rule_id, applies_when, variation) in enumerate(tones):
        tone = ground_rule({"rule_id": rule_id, "dimension": "inner", "instruction": "按场景语气调整心理呈现",
                            "applies_when": applies_when, "allowed_variation": variation,
                            "confidence": 0.65, "supports": supports(idx % 3)}, source_map)
        rules.append(tone.to_dict())
    for rule in (cross, single, missing, ambiguous, deleted):
        rules.append(rule.to_dict())

    checks = {
        "T06.C1": {"status": "pass" if cross.learning_state == "cross_source"
                   and single.learning_state == "single_source"
                   and single.source_count == 1 else "fail",
                   "detail": {"cross_source_sources": cross.source_count,
                              "single_source_state": single.learning_state}},
        "T06.C2": {"status": "pass" if all(r.learning_state == "invalid" and not r.learned
                                           for r in (missing, ambiguous, deleted)) else "fail",
                   "detail": {r.rule_id: r.degradation_reason
                              for r in (missing, ambiguous, deleted)}},
        "T06.C3": {"status": "pass" if len({r["rule_id"] for r in rules
                                              if str(r["rule_id"]).startswith("r-tone")}) == 3
                   and all("适用范围限于" in " ".join(r["limitations"])
                           for r in rules if str(r["rule_id"]).startswith("r-tone")) else "fail",
                   "detail": [{k: r[k] for k in ("rule_id", "applies_when", "allowed_variation")}
                              for r in rules if str(r["rule_id"]).startswith("r-tone")]},
    }
    report = {
        "generated_by": "tools/v3_t06_report.py",
        "run_kind": "local_real",
        "documents": documents,
        "originals_unchanged": sha_ok,
        "synthesis": {
            "source_count": candidates.source_count,
            "allowed_source_ids": candidates.allowed_source_ids,
            "sample_count": len(candidates.samples),
            "diagnostics": candidates.diagnostics,
            "contract": candidates.contract,
        },
        "rules": rules,
        "checks": checks,
        "limitations": [
            "本报告只验证逐规则证据定位与 learning_state，不代表模型已归纳出作者底色；规则文本为演示候选。",
            "三篇样文为真实原件只读解析，未上传、未改写；对白比例/句长统计仅用于诊断。",
        ],
    }
    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"written": str(OUT),
                      "sha256": sha256_bytes(OUT.read_bytes()),
                      "checks": {k: v["status"] for k, v in checks.items()}},
                     ensure_ascii=False))
    return 0 if all(v["status"] == "pass" for v in checks.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
