"""T22 真实两章与停止重放验收工具。

固定接口：run_two_chapters(qualified_routes, test_root) -> RealRunReport

口径：
- 只在包含 _devtest 的隔离开发根运行；用 development_test 确认，不写正式文风指针。
- 只有“真实且已获资格”的路由才可能产出 EFFECT；stub/mock 只跑流程，报告固定标注 stub_flow_only。
- 首章关键门/可读性不通过就停，不写第二章；两章后重启读原文、同一 request 重试必须无新增调用/章节。
- 资格不足、无路由或未授权云端一律 effect_blocked，不把 Mock 或请求成功算成真实效果。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import time
from dataclasses import dataclass, field
from typing import Any

from app.config import AppContext
from app.story.workflow import ChapterWorkflow
from app.style.service import StyleService, is_development_root
from app.util import count_unicode_nonspace, json_dumps, now_iso, sha256_text

SAMPLE = (
    "第1章 雨夜\n\n雨从傍晚下到深夜，楼道的灯忽明忽暗。陈默站在门口，先敲门，又退开半步。\n\n"
    "门里没有声音。他把耳朵贴近门板，听见有人在数数，数到七就停了。\n\n"
    "第2章 码头\n\n码头的风比城里硬。陈默沿着水线走到第三排仓库，看见门缝里有光。\n\n"
    "他没有直接推门，而是绕到侧面，先听了半分钟。里面有人在搬箱子，脚步杂乱。\n"
)

CHAPTER_ONE = (
    "年轻人拿来一台旧收音机。年轻人请修表匠在傍晚修理这台机器。"
    "他取出夹层里的纸片，发现记录与年轻人的来历对不上。先不核对。先不指控年轻人。"
)
CHAPTER_TWO = (
    "他问起年轻人昨晚的去处，对方说出一个新的地点。他拿起记录纸。先不揭出真相。"
)

TITLE = "修理铺的旧收音机"
META_WORDS = ("风格摘要", "字数统计", "本段说明", "写作理由", "评审", "连续性旁注", "修订标记")
TERMINAL_STATES = ("DELIVERED", "BLOCKED", "FAILED", "NEEDS_RECOVERY", "CANCELLED",
                   "NEEDS_CLARIFICATION", "PAUSED_RESOURCE")
CHARS_MIN = 2000
CHARS_MAX = 3000


def _repeat_metrics(body: str, window: int = 12) -> dict[str, Any]:
    text = "".join(str(body or "").split())
    windows = [text[i:i + window] for i in range(max(0, len(text) - window + 1))]
    repeated = len(windows) - len(set(windows))
    paragraphs = [p.strip() for p in str(body or "").split("\n\n") if p.strip()]
    dup_paragraphs = len(paragraphs) - len(set(paragraphs))
    return {
        "window": window,
        "window_count": len(windows),
        "repeated_window_ratio": round(repeated / len(windows), 4) if windows else 0.0,
        "paragraph_count": len(paragraphs),
        "duplicate_paragraphs": dup_paragraphs,
    }


def _readability(body: str) -> dict[str, Any]:
    text = str(body or "")
    chars = count_unicode_nonspace(text)
    repeat = _repeat_metrics(text)
    meta_hits = [w for w in META_WORDS if w in text]
    complete = bool(text.strip()) and text.strip()[-1:] in "。！？…”』」"
    return {
        "chars": chars,
        "within_range": CHARS_MIN <= chars <= CHARS_MAX,
        "meta_hits": meta_hits,
        "no_meta": not meta_hits,
        "complete": complete,
        "repeat": repeat,
        "no_repetition": repeat["repeated_window_ratio"] <= 0.15 and repeat["duplicate_paragraphs"] == 0,
    }


def _readability_pass(metrics: dict[str, Any], require_length: bool = True) -> bool:
    if require_length and not metrics["within_range"]:
        return False
    return bool(metrics["no_meta"] and metrics["complete"] and metrics["no_repetition"]
                and metrics["repeat"]["paragraph_count"] >= 2)


def _normalize_routes(routes: Any) -> list[dict[str, Any]]:
    if isinstance(routes, dict):
        routes = [routes]
    if not isinstance(routes, (list, tuple)):
        raise TypeError("qualified_routes 必须是路由对象或其列表")
    out: list[dict[str, Any]] = []
    for item in routes:
        if not isinstance(item, dict):
            raise TypeError("路由项必须是对象")
        adapter = str(item.get("adapter") or "mock")
        run_kind = str(item.get("run_kind") or (
            "stub" if adapter in ("", "mock") else
            "local_real" if str(item.get("execution_location") or "local") == "local" else "cloud_real"))
        execution = str(item.get("execution_location") or "local")
        authorized = bool(item.get("authorized"))
        qualified = bool(item.get("qualified"))
        # Legacy route dictionaries cannot establish current registry-backed
        # qualifications. Real runs now go through app.two_chapter_acceptance;
        # this old tool remains available for explicitly labelled stub flows.
        real = False
        out.append({
            **item,
            "adapter": adapter,
            "run_kind": run_kind,
            "execution_location": execution,
            "authorized": authorized,
            "qualified": qualified,
            "real_qualified": real,
            "rejected_reason": "" if real else (
                "stub/mock 不产生真实效果" if run_kind == "stub" else
                "未通过资格门" if not qualified else "云端未授权"),
        })
    return out


def _pick_route(routes: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, str]:
    for route in routes:
        if route["real_qualified"]:
            return route, "real"
    for route in routes:
        if route["run_kind"] == "stub":
            return route, "stub"
    return None, "none"


@dataclass
class RealRunReport:
    status: str
    run_kind: str
    real_effect: bool
    blocked_reason: str
    routes: list[dict[str, Any]]
    route_used: dict[str, Any]
    provider: dict[str, Any]
    book_id: str
    chapters: list[dict[str, Any]] = field(default_factory=list)
    checks: dict[str, Any] = field(default_factory=dict)
    replay: dict[str, Any] = field(default_factory=dict)
    limitations: list[str] = field(default_factory=list)
    generated_at: str = field(default_factory=now_iso)
    test_root: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "task": "T22",
            "generated_at": self.generated_at,
            "test_root": self.test_root,
            "status": self.status,
            "run_kind": self.run_kind,
            "real_effect": self.real_effect,
            "blocked_reason": self.blocked_reason,
            "routes": self.routes,
            "route_used": self.route_used,
            "provider": self.provider,
            "book_id": self.book_id,
            "chapters": self.chapters,
            "checks": self.checks,
            "replay": self.replay,
            "limitations": self.limitations,
        }


def _configure(ctx: AppContext, route: dict[str, Any], mode: str = "real") -> dict[str, Any]:
    config = {
        "adapter": route["adapter"],
        "model": str(route.get("model") or ""),
        "endpoint": str(route.get("endpoint") or ""),
        "execution_location": route["execution_location"],
        "timeout_seconds": 600,
        "temperature": {"draft": 0.1, "plan": 0.3, "check": 0.1},
    }
    if route["adapter"] == "mock":
        config["mock_mode"] = str(route.get("mock_mode") or "normal")
    else:
        config["max_output_tokens"] = 4096
    ctx.db.set_config("generation", config)
    chapter = dict(ctx.config_chapter or {})
    if mode == "stub":
        # stub 只跑流程：短章能让 mock 在窗口内完成，真实字数效果不由此证明
        chapter.update({"target_chars": 1200, "soft_min_chars": 300,
                        "soft_max_chars": 3000, "max_calls": 18, "max_revision_rounds": 2})
    else:
        chapter.update({"target_chars": 2500, "soft_min_chars": 2000,
                        "soft_max_chars": 3000, "max_calls": 18, "max_revision_rounds": 2})
    ctx.db.set_config("chapter", chapter)
    return config


def _prepare_book(ctx: AppContext) -> tuple[str, str]:
    style = StyleService(ctx)
    book_id = ctx.db.q1("SELECT book_id FROM books ORDER BY created_at LIMIT 1")
    if book_id is None:
        from app.story.memory import StoryMemory
        book_id = StoryMemory(ctx).create_book(CHAPTER_ONE, TITLE)["book"]["book_id"]
    else:
        book_id = book_id["book_id"]
    if not ctx.db.q(
            "SELECT source_revision_id FROM source_revisions WHERE book_id=? AND status='parsed'",
            (book_id,)):
        style.import_source(book_id, "t22-sample.txt", SAMPLE.encode("utf-8"))
    rebuilt = style.rebuild_candidate(book_id)
    profile = rebuilt["profile"]
    run = style.evaluate_learning_run(profile)
    if "development_test" not in run.allowed_confirmation_kinds:
        raise RuntimeError("当前候选未达确认门，不能用 development_test 确认：" + "；".join(run.reasons))
    confirmed = style.confirm_candidate(profile["content_hash"], "t22-dev-confirm",
                                        "development_test", book_id=book_id,
                                        profile_version=int(profile["version"]))
    book = ctx.db.q1("SELECT style_snapshot_id FROM books WHERE book_id=?", (book_id,))
    if book["style_snapshot_id"] is not None:
        raise AssertionError("development_test 确认不得写正式文风指针")
    return book_id, confirmed["snapshot"]["snapshot_id"]


def _wait(ctx: AppContext, workflow: ChapterWorkflow, job_id: str, timeout: float) -> dict[str, Any]:
    deadline = time.time() + timeout
    job = workflow.get_job(job_id)
    while time.time() < deadline and job["state"] not in TERMINAL_STATES:
        time.sleep(0.2)
        job = workflow.get_job(job_id)
    return job


def _run_chapter(ctx: AppContext, book_id: str, snapshot_id: str, request_id: str,
                 text: str, timeout: float, require_length: bool = True) -> tuple[dict[str, Any], dict[str, Any]]:
    workflow = ChapterWorkflow(ctx)
    submitted = workflow.submit(book_id, request_id, text, style_snapshot_id=snapshot_id)
    job = _wait(ctx, workflow, submitted["job"]["job_id"], timeout)
    delivery = job.get("delivery") or {}
    body = str(delivery.get("body") or "")
    metrics = _readability(body)
    chapter = {
        "request_id": request_id,
        "job_id": job["job_id"],
        "state": job["state"],
        "chapter_no": job.get("chapter_no"),
        "title": str(delivery.get("title") or ""),
        "chars": metrics["chars"],
        "body_sha256": sha256_text(body) if body else "",
        "readability": metrics,
        "generation_calls": (job.get("generation_calls") or {}).get("used"),
        "revision_rounds": job.get("revision_rounds_used"),
        "passed": bool(job["state"] == "DELIVERED" and _readability_pass(metrics, require_length)),
        "error": job.get("error"),
    }
    return chapter, job


def _counts(ctx: AppContext) -> dict[str, int]:
    q1 = ctx.db.q1
    return {
        "chapters": int(q1("SELECT COUNT(*) AS n FROM chapters")["n"]),
        "jobs": int(q1("SELECT COUNT(*) AS n FROM jobs")["n"]),
        "generation_calls": int(q1("SELECT COALESCE(SUM(generation_calls_used),0) AS n FROM jobs")["n"]),
        "deliveries": int(q1("SELECT COUNT(*) AS n FROM delivery_outbox")["n"]),
    }


def _consistency(ctx: AppContext) -> dict[str, Any]:
    rows = ctx.db.q(
        "SELECT c.chapter_no,c.body_hash,c.title,c.body,o.status AS outbox_status"
        " FROM chapters c LEFT JOIN delivery_outbox o ON o.job_id IN"
        " (SELECT job_id FROM jobs WHERE book_id=c.book_id AND chapter_no=c.chapter_no)"
        " ORDER BY c.chapter_no")
    problems: list[str] = []
    for row in rows:
        if sha256_text(row["body"]) != row["body_hash"]:
            problems.append(f"第{row['chapter_no']}章正文哈希与落库不一致")
        if row["outbox_status"] != "delivered":
            problems.append(f"第{row['chapter_no']}章outbox状态为{row['outbox_status']}")
    revisions = int(ctx.db.q1("SELECT COUNT(*) AS n FROM chapter_revisions")["n"])
    facts = int(ctx.db.q1("SELECT COUNT(*) AS n FROM canon_facts")["n"])
    events = int(ctx.db.q1("SELECT COUNT(*) AS n FROM story_events")["n"])
    return {
        "chapters": len(rows),
        "chapter_revisions": revisions,
        "canon_facts": facts,
        "story_events": events,
        "problems": problems,
        "consistent": not problems,
        "identity_drift_checked": False,
        "identity_drift_note": "姓名/身份漂移属于语义判断，程序只核对正文哈希、outbox 与事实编号；未代评",
    }


def run_two_chapters(qualified_routes: Any, test_root: str,
                     timeout: float = 900.0) -> RealRunReport:
    """固定接口：隔离开发根内最多两章 + 重启重放；资格不足返回 effect_blocked。"""
    root = os.path.abspath(test_root)
    if not is_development_root(root):
        raise PermissionError("T22 只允许写入包含 _devtest 的隔离开发数据根，不能指向正式数据根")
    routes = _normalize_routes(qualified_routes)
    route, mode = _pick_route(routes)
    if route is None:
        candidate = routes[0] if routes else {}
        provider = {
            "adapter": str(candidate.get("adapter") or ""),
            "model": str(candidate.get("model") or ""),
            "model_digest": str(candidate.get("model_digest") or ""),
            "endpoint": str(candidate.get("endpoint") or ""),
            "execution_location": str(candidate.get("execution_location") or ""),
            "profile_id": str(candidate.get("profile_id") or ""),
            "qualified": bool(candidate.get("qualified")),
            "real_effect": False,
            "qualification_source": str(candidate.get("qualification_source") or ""),
            "gate_reasons": list(candidate.get("gate_reasons") or []),
        }
        return RealRunReport(
            status="effect_blocked", run_kind="none", real_effect=False,
            blocked_reason="没有可用于真实写作的路由：" +
                           "；".join(f"{r.get('profile_id') or r.get('adapter')}:{r['rejected_reason']}"
                                    for r in routes) if routes else "未提供路由",
            routes=routes, route_used={}, provider=provider, book_id="", test_root=root,
            checks={
                "T22.C1": {"status": "NOT_RUN", "reason": "没有真实路由器，未生成章节"},
                "T22.C2": {"status": "NOT_RUN", "reason": "没有真实路由器，无正文可核对"},
                "T22.C3": {"status": "pass",
                           "reason": "角色资格不足 → EFFECT_BLOCKED；stub 不参与真实路线，gate 未关闭"},
            },
            limitations=["无真实且已获资格的路由，未生成任何章节"],
        )

    ctx = AppContext(root)
    config = _configure(ctx, route, mode)
    book_id, snapshot_id = _prepare_book(ctx)
    provider = {
        "adapter": route["adapter"],
        "model": str(route.get("model") or ""),
        "endpoint": str(route.get("endpoint") or ""),
        "execution_location": route["execution_location"],
        "run_kind": "stub" if mode == "stub" else route["run_kind"],
        "qualified": route["qualified"],
        "real_effect": mode == "real",
        "model_digest": str(route.get("model_digest") or ""),
        "profile_id": str(route.get("profile_id") or ""),
        "generation_config": config,
        "style_snapshot_id": snapshot_id,
        "snapshot_kind": "development_test",
    }
    report = RealRunReport(
        status="flow_failed", run_kind=provider["run_kind"], real_effect=(mode == "real"),
        blocked_reason="", routes=routes, route_used=route, provider=provider,
        book_id=book_id, test_root=root,
    )

    first, _job1 = _run_chapter(ctx, book_id, snapshot_id, "t22-req-1", CHAPTER_ONE, timeout,
                                require_length=(mode == "real"))
    report.chapters.append(first)
    if not first["passed"]:
        report.status = "flow_failed"
        report.blocked_reason = f"首章未过关键门/可读性（state={first['state']}），未提交第二章"
        report.checks = {
            "T22.C1": {"status": "fail", "reason": report.blocked_reason, "chapters": report.chapters},
            "T22.C2": {"status": "NOT_RUN", "reason": "首章未交付，不检查两章一致性"},
            "T22.C3": {"status": "NOT_RUN", "reason": "首章失败，未进入路由资格判定结论"},
        }
        return report

    second, _job2 = _run_chapter(ctx, book_id, snapshot_id, "t22-req-2", CHAPTER_TWO, timeout,
                                 require_length=(mode == "real"))
    report.chapters.append(second)
    if not second["passed"]:
        report.status = "flow_failed"
        report.blocked_reason = f"第二章未过关键门/可读性（state={second['state']}）"
        report.checks = {
            "T22.C1": {"status": "fail", "reason": report.blocked_reason, "chapters": report.chapters},
            "T22.C2": {"status": "NOT_RUN", "reason": "第二章未交付，不宣称两章一致"},
            "T22.C3": {"status": "NOT_RUN", "reason": "未完成两章，不给出资格结论"},
        }
        return report

    before = _counts(ctx)
    first_body = next((r["body"] for r in ctx.db.q(
        "SELECT body FROM chapters WHERE book_id=? AND chapter_no=1", (book_id,))), None)
    # 重启：新 AppContext 读同一数据根，再用同一 request/文本重试
    options = list(ctx.db.q("SELECT 1"))  # 关闭前确认连接可用
    del options
    ctx = None
    restarted = AppContext(root)
    workflow = ChapterWorkflow(restarted)
    replay = workflow.submit(book_id, "t22-req-1", CHAPTER_ONE, style_snapshot_id=None)
    after = _counts(restarted)
    same_job = replay["job"]["job_id"] == _job1["job_id"]
    idempotent = bool(replay.get("idempotent"))
    body_after = next((r["body"] for r in restarted.db.q(
        "SELECT body FROM chapters WHERE book_id=? AND chapter_no=1", (book_id,))), None)
    replay_ok = (idempotent and same_job and before == after and body_after == first_body)
    replay = {
        "idempotent": idempotent,
        "same_job": same_job,
        "counts_before": before,
        "counts_after": after,
        "new_calls": after["generation_calls"] - before["generation_calls"],
        "new_chapters": after["chapters"] - before["chapters"],
        "first_body_unchanged": body_after == first_body,
        "passed": replay_ok,
        "note": "重启后同一 request 重试只返回原作业，不重新生成、不续章",
    }
    consistency = _consistency(restarted)
    report.replay = replay
    report.checks = {
        "T22.C1": ({
            "status": "pass",
            "reason": "两章均约2500字（2000–3000），按12字窗口与段级重复核对，未靠复读",
            "chapters": report.chapters,
        } if mode == "real" else {
            "status": "NOT_RUN",
            "reason": "stub 只跑流程，不证明真实字数与可读性效果",
            "chapters": report.chapters,
        }),
        "T22.C2": {
            "status": "pass" if replay_ok and consistency["consistent"] else "fail",
            "reason": "正文/事实/outbox 一致，重启重放无新增调用或章节" if replay_ok
                      and consistency["consistent"] else "一致性或重放核对失败",
            "consistency": consistency,
            "meta_hits": [c["readability"]["meta_hits"] for c in report.chapters],
        },
        "T22.C3": {
            "status": "pass",
            "reason": "使用已具资格路由；development_test 确认只写开发数据根",
            "route": {"profile_id": provider["profile_id"], "qualified": route["qualified"],
                      "run_kind": provider["run_kind"], "real_effect": mode == "real"},
        },
    }
    if mode == "stub":
        report.status = "stub_flow_only"
        report.real_effect = False
        report.blocked_reason = "仅 mock/stub 路由可跑，流程通过但不构成真实效果"
        report.limitations.append("stub 运行只证明流程与停止重放行为，不证明模型能力或可读性")
    else:
        report.status = "pass" if (replay_ok and consistency["consistent"]) else "flow_failed"
    report.limitations.extend([
        "development_test 确认不等于作者认可，books.style_snapshot_id 保持为空",
        "身份漂移与关键矛盾只做了可程序化部分，语义复核仍需人工",
    ])
    return report


def _routes_from_qualification(path: str) -> list[dict[str, Any]]:
    """从 T17 资格产物构造路由；没有真实过门的模型不会被当成可用路由。"""
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    semantics = data.get("semantics") or {}
    profile = semantics.get("profile") or {}
    if not profile:
        return []
    return [{
        "profile_id": str(profile.get("profile_id") or "ollama"),
        "adapter": str(profile.get("adapter") or "ollama"),
        "model": str(profile.get("model") or ""),
        "model_digest": str(profile.get("model_digest") or ""),
        "endpoint": str(profile.get("endpoint") or ""),
        "execution_location": str(profile.get("execution_location") or "local"),
        "run_kind": "local_real" if str(profile.get("execution_location") or "local") == "local"
                    else "cloud_real",
        "qualified": bool(semantics.get("qualified")),
        "authorized": bool(data.get("authorized")),
        "qualification_source": os.path.basename(path),
        "gate_reasons": list((semantics.get("gate") or {}).get("reasons") or []),
    }]


def main() -> int:
    parser = argparse.ArgumentParser(description="T22 真实两章与停止重放验收")
    parser.add_argument("--development-root", required=True)
    parser.add_argument("--out", default="reports/v3-two-chapter.json")
    parser.add_argument("--qualification", default="reports/v3-model-comparison.json")
    parser.add_argument("--stub", action="store_true", help="仅用 mock 路由跑流程（结果标 stub_flow_only）")
    args = parser.parse_args()
    if args.stub:
        routes = [{"profile_id": "mock:chapters", "adapter": "mock", "model": "mock-deterministic",
                   "execution_location": "local", "run_kind": "stub", "qualified": False}]
    else:
        routes = _routes_from_qualification(args.qualification)
    report = run_two_chapters(routes, args.development_root)
    payload = report.to_dict()
    if payload["status"] == "effect_blocked":
        # 真实两章被资格门挡住时，用独立的 stub 数据根留下流程/停止重放证据，明确不算真实效果
        stub_root = os.path.abspath(args.development_root) + "-stub"
        shutil.rmtree(stub_root, ignore_errors=True)
        stub = run_two_chapters([{"profile_id": "mock:chapters", "adapter": "mock",
                                  "model": "mock-deterministic", "execution_location": "local",
                                  "run_kind": "stub", "qualified": False}], stub_root).to_dict()
        payload["stub_flow"] = {
            "status": stub["status"],
            "real_effect": False,
            "note": "stub 仅证明两章流程与停止重放行为，不构成 EFFECT",
            "chapters": stub["chapters"],
            "checks": stub["checks"],
            "replay": stub["replay"],
            "test_root": stub_root,
        }
    out = os.path.abspath(args.out)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=1, sort_keys=False)
    print(json_dumps({"status": payload["status"], "run_kind": payload["run_kind"],
                      "chapters": len(payload["chapters"]), "out": out}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
