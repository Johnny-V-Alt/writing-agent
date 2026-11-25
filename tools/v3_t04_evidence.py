"""T04 证据：授权正反例、错误码与恢复动作（真实脚本链路，不 mock 匹配逻辑）。

运行：python tools/v3_t04_evidence.py
输出：reports/v3-t04-authz.json
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.config import AppContext  # noqa: E402
from app.errors import ERRORS, AppError  # noqa: E402
from app.story.memory import StoryMemory, match_authorization  # noqa: E402
from app.story.verification import review_quality  # noqa: E402
from app.story.workflow import ChapterWorkflow  # noqa: E402
from app.util import sha256_text  # noqa: E402

BODY = "陈默把信交给老周，老周把信收进衣袋。"
PLAN_THREE = {"scenes": [{"scene_id": "sc-01", "target": "老周牺牲"},
                         {"scene_id": "sc-02", "target": "陈默死亡"},
                         {"scene_id": "sc-03", "target": "林薇死亡"}]}


def _review(report: object) -> dict:
    def call_json(stage: str, payload: dict) -> object:
        assert stage == "quality_review"
        return report

    try:
        out = review_quality(call_json, BODY, {})
        return {"ok": True, "findings": [f["finding_id"] + "/" + f["severity"] + "/" + f["status"]
                                         for f in out["findings"]]}
    except AppError as exc:
        data = exc.to_dict()
        return {"ok": False, "code": data["code"], "stage": data["stage"],
                "retryable": data["retryable"], "detail": data.get("detail")}


def main() -> int:
    root = tempfile.mkdtemp(prefix="novel-agent-t04-evidence-")
    ctx = AppContext(root)
    db = ctx.db
    memory = StoryMemory(ctx)
    workflow = ChapterWorkflow(ctx)
    cases: list[dict] = []

    def record(name: str, expected: str, actual: dict, passed: bool) -> None:
        cases.append({"case": name, "expected": expected, "actual": actual, "pass": passed})

    try:
        book_id = memory.create_book("现代悬疑长篇，主角陈默。", "T04 证据")["book"]["book_id"]
        for cid, name in (("chen", "陈默"), ("zhou", "老周")):
            db.execute(
                "INSERT INTO character_states(character_id,book_id,name,aliases_json,state_json,"
                "version,status,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (cid, book_id, name, "[]", "{}", 1, "active", "2026-01-01T12:00:00+08:00"))

        def auth(user_text: str, plan: dict, brief: dict | None = None) -> dict:
            return memory.authorization_check(memory.get_book(book_id), user_text, plan,
                                              brief or {"must_happen": [], "must_not_happen": []})

        def span(text: str, quote: str) -> dict:
            start = text.find(quote)
            return {"start": start, "end": start + len(quote)}

        text = "本章只允许老周牺牲。不能让陈默死。"
        out = auth(text, PLAN_THREE)
        record("only_zhou_may_die", "老周牺牲保留，陈默与新人物死亡降级",
               {"decision": out["decision"], "plan_text": out["plan_text"],
                "grants": out["grants"], "denied_subjects": out["denied_subjects"]},
               out["decision"] == "downgrade" and "老周牺牲" in out["plan_text"]
               and "陈默死亡" not in out["plan_text"] and "林薇死亡" not in out["plan_text"])

        good = auth("让老周在本章牺牲。", {"scenes": [{"scene_id": "sc-01", "target": "老周牺牲"}]},
                    {"must_happen": [], "must_not_happen": [],
                     "authorizations": [{"event_type": "death", "target_ids": ["老周"],
                                         "user_evidence": span("让老周在本章牺牲。", "让老周在本章牺牲"),
                                         "active": True}]})
        record("authorized_event_not_asked_again", "proceed 且无问题",
               {"decision": good["decision"], "authorized": good["authorized"],
                "question": good.get("question")},
               good["decision"] == "proceed" and "death" in good["authorized"]
               and good.get("question") is None)

        for label, user_text in (("question", "老周可以牺牲吗？"), ("withdrawal", "撤回让老周牺牲的授权。")):
            out = auth(user_text, {"scenes": [{"scene_id": "sc-01", "target": "老周牺牲"}]})
            record("question_withdrawal_no_grant_" + label, "downgrade 且无 death 授权",
                   {"decision": out["decision"], "authorized": out["authorized"],
                    "plan_text": out["plan_text"]},
                   out["decision"] == "downgrade" and "death" not in out["authorized"])

        widened = auth(text, {"scenes": [{"scene_id": "sc-01", "target": "陈默死亡"}]},
                       {"must_happen": [], "must_not_happen": [],
                        "authorizations": [{"event_type": "death", "target_ids": ["陈默"],
                                            "user_evidence": span(text, "本章只允许老周牺牲"),
                                            "active": True}]})
        record("model_widen_rejected", "rejected_grants 含陈默，计划不出现陈默死亡",
               {"decision": widened["decision"], "rejected_grants": widened["rejected_grants"],
                "plan_text": widened["plan_text"]},
               widened["decision"] == "downgrade" and widened["rejected_grants"]
               and "陈默死亡" not in widened["plan_text"])

        deny_grant = auth(text, {"scenes": [{"scene_id": "sc-01", "target": "陈默死亡"}]},
                          {"must_happen": [], "must_not_happen": [],
                           "authorizations": [{"event_type": "death", "target_ids": ["陈默"],
                                               "user_evidence": span(text, "不能让陈默死"),
                                               "active": True}]})
        record("model_grant_cannot_override_deny", "deny 优先，计划不出现陈默死亡",
               {"decision": deny_grant["decision"], "denied_subjects": deny_grant["denied_subjects"],
                "plan_text": deny_grant["plan_text"]},
               deny_grant["decision"] == "downgrade"
               and "陈默死亡" not in deny_grant["plan_text"])

        grant = {"event_type": "death", "subjects": ["zhou"], "source": "user_text",
                 "scope": "chapter", "expires_chapter": 2}
        expires = [match_authorization({"event_type": "death", "subject_id": "zhou",
                                        "chapter_no": n}, [grant], {}) for n in (2, 3)]
        record("grant_expires_after_chapter", "第2章 allow、第3章 unknown",
               {"chapter_2": expires[0], "chapter_3": expires[1]},
               expires == ["allow", "unknown"])

        normalized = workflow._normalize_authorizations(
            [{"event_type": "death", "target_ids": ["老周"],
              "user_evidence": {"text": "老周可以牺牲吗"}}],
            "老周可以牺牲吗？", "req-1", sha256_text("老周可以牺牲吗？"), book_id)
        record("question_evidence_rejected", "问句不产生 active grant",
               {"kept": normalized},
               normalized == [])

        major = _review({"findings": [{"finding_id": "qf-major", "category": "character",
                                        "severity": "major", "status": "open"}]})
        record("major_without_evidence_blocks", "EVIDENCE_INVALID/quality_review/带恢复动作",
               major, major.get("code") == "EVIDENCE_INVALID"
               and major.get("stage") == "quality_review"
               and bool((major.get("detail") or {}).get("recovery")))

        hard = _review({"findings": [{"finding_id": "qf-hard", "category": "format",
                                       "severity": "hard", "status": "open",
                                       "evidence": [{"text": "正文里没有这句话"}]}]})
        record("hard_unlocatable_quote_blocks", "EVIDENCE_INVALID/quality_review", hard,
               hard.get("code") == "EVIDENCE_INVALID" and hard.get("stage") == "quality_review")

        schema = _review({"findings": [{"category": "不存在维度", "severity": "major"}]})
        record("illegal_category_schema_invalid", "MODEL_SCHEMA_INVALID/quality_review", schema,
               schema.get("code") == "MODEL_SCHEMA_INVALID" and schema.get("stage") == "quality_review")

        minor = _review({"findings": [{"finding_id": "qf-minor", "category": "format",
                                        "severity": "minor", "status": "open"}]})
        record("minor_without_evidence_kept", "minor 保留，不阻断",
               minor, minor.get("ok") is True and minor.get("findings") == ["qf-minor/minor/open"])

        results = {
            "task": "T04",
            "run_kind": "stub",
            "provider": "stub",
            "command": "python tools/v3_t04_evidence.py",
            "cases": cases,
            "all_pass": all(c["pass"] for c in cases),
            "error_codes": {
                "EVIDENCE_INVALID": {"registered": "EVIDENCE_INVALID" in ERRORS,
                                     "retryable": ERRORS["EVIDENCE_INVALID"][0],
                                     "user_message": ERRORS["EVIDENCE_INVALID"][1]},
                "MODEL_SCHEMA_INVALID": {"registered": "MODEL_SCHEMA_INVALID" in ERRORS,
                                         "retryable": ERRORS["MODEL_SCHEMA_INVALID"][0]},
                "commit_failed_not_used": all(c["actual"].get("code") != "COMMIT_FAILED"
                                              for c in cases if isinstance(c["actual"], dict)),
            },
        }
        out_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "reports", "v3-t04-authz.json")
        with open(out_path, "w", encoding="utf-8") as fh:
            json.dump(results, fh, ensure_ascii=False, indent=2)
        print(json.dumps({"artifact": out_path, "cases": len(cases),
                          "all_pass": results["all_pass"]}, ensure_ascii=False))
        return 0 if results["all_pass"] else 1
    finally:
        db.close()
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
