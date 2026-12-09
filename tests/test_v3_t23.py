"""T23 完成报告与交接：CODE/DATA/EFFECT 矩阵、真实阻塞、用户入口。

build_delivery_report(task_results, evidence) -> Report
报告不得因测试数量或 DELIVERED 就宣称总 PASS，也不把 AI 评分写成作者认可；
真实文章、Key、推理内容不进入报告。
"""
from __future__ import annotations

import json
import re
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
REPORTS = ROOT / "reports"
RESULTS = REPORTS / "task-results.json"
REPORT_PATH = REPORTS / "v3-delivery-report.md"

SECRET_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"BEGIN [A-Z ]*PRIVATE KEY"),
    re.compile(r"Authorization:\s*\S+", re.I),
    re.compile(r"api[_-]?key\s*[:=]\s*\S+", re.I),
)
LAYERS = ("CODE", "DATA", "EFFECT")


@dataclass
class Report:
    markdown: str
    overall_status: str
    matrix: dict[str, dict[str, str]]
    path: str = ""

    def write(self, path: Path) -> "Report":
        path.write_text(self.markdown, encoding="utf-8")
        self.path = str(path)
        return self


def _status(value: str) -> str:
    return {"pass": "pass", "fail": "FAIL", "blocked": "BLOCKED"}.get(value, value or "—")


def _validate_passed_layers(results: list[dict[str, Any]], reports_dir: Path) -> list[str]:
    problems: list[str] = []
    for task in results:
        for layer, payload in (task.get("layers") or {}).items():
            if payload.get("status") != "pass":
                continue
            for item in payload.get("evidence") or []:
                if not item.get("command") or not item.get("artifact"):
                    problems.append(f"{task['task_id']}/{layer} 缺命令或产物")
                    continue
                artifact = reports_dir / item["artifact"]
                if not artifact.is_file():
                    problems.append(f"{task['task_id']}/{layer} 产物不存在：{item['artifact']}")
    return problems


def build_delivery_report(task_results: dict[str, Any], evidence: dict[str, Any],
                          out_path: Path | None = None) -> Report:
    if task_results.get("version") != "3.0" or not isinstance(task_results.get("results"), list):
        raise ValueError("task_results 不是 3.0 结构")
    results = task_results["results"]
    problems = _validate_passed_layers(results, REPORTS)
    if problems:
        raise ValueError("pass 卡缺可复现证据：" + "；".join(problems))

    matrix: dict[str, dict[str, str]] = {}
    for task in sorted(results, key=lambda r: r["task_id"]):
        row = {layer: _status((task.get("layers") or {}).get(layer, {}).get("status", ""))
               for layer in LAYERS}
        row["整体"] = _status(task.get("status", ""))
        matrix[task["task_id"]] = row
    matrix["T23"] = {"CODE": "本卡", "DATA": "—", "EFFECT": "—", "整体": "报告生成"}

    failed = [t["task_id"] for t in results
              if t.get("status") != "pass" or
              any((t.get("layers") or {}).get(k, {}).get("status") != "pass"
                  for k in ("CODE", "DATA", "EFFECT")
                  if (t.get("layers") or {}).get(k))]
    overall = "not_delivered" if failed else "delivered"

    qual = evidence.get("model_qualification") or {}
    lines: list[str] = [
        "# Novel Agent v3 完成报告与交接",
        "",
        f"生成时间：{evidence.get('generated_at') or '（由运行环境写入）'}",
        "",
        "## 1. 结论口径",
        "",
        "- 本报告按 CODE / DATA / EFFECT 分层列示，不把测试数量、DELIVERED 状态或 AI 评分当成整体通过。",
        "- 作者确认：未确认。AI 评分与自动检查只作为候选证据，不构成作者认可。",
        f"- 整体状态：{('未完成交付验收' if overall == 'not_delivered' else '全部列明层通过')}"
        f"（{overall}）。",
        "",
        "## 2. 分层矩阵",
        "",
        "| 任务 | CODE | DATA | EFFECT | 整体 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for task_id, row in matrix.items():
        lines.append(f"| {task_id} | {row['CODE']} | {row['DATA']} | {row['EFFECT']} | {row['整体']} |")

    lines += [
        "",
        "## 3. 真实失败与阻塞（不隐藏）",
        "",
    ]
    for item in evidence.get("blockers") or []:
        lines.append(f"- [{item.get('kind', '内部')}] {item.get('task')}：{item.get('detail')}")
    lines += [
        "",
        "## 4. 模型资格与可读性",
        "",
        f"- 路由：{qual.get('profile_id', '未配置')}（{qual.get('execution_location', '未知')}）",
        f"- 语义资格：{'通过' if qual.get('qualified') else '未通过'}",
    ]
    for reason in qual.get("gate_reasons") or []:
        lines.append(f"- 未过门原因：{reason}")
    lines += [
        f"- 真实两章可读性：{evidence.get('readability', '未测')}",
        "- 结论：在资格未通过前，真实章节效果不成立；stub 只证明流程，不计入 EFFECT。",
        "",
        "## 5. 已修文件与旧规则替代",
        "",
    ]
    for item in evidence.get("changed_files") or []:
        lines.append(f"- `{item.get('file')}`：{item.get('note')}")
    lines += ["", "旧规则替代："]
    for item in evidence.get("rule_replacements") or []:
        lines.append(f"- {item}")
    lines += ["", "## 6. 新候选证据", ""]
    for item in evidence.get("artifacts") or []:
        lines.append(f"- `{item.get('path')}`：{item.get('note')}")
    lines += ["", "## 7. 正常使用入口", ""]
    for step in evidence.get("user_entrypoints") or []:
        lines.append(f"{step}")
    lines += [
        "",
        "说明：正式环境只有作者本人确认才会绑定正式文风；开发模拟确认只写 development_test，",
        "不会覆盖正式文风，也不代表作者认可。",
        "",
    ]

    markdown = "\n".join(lines)
    for pattern in SECRET_PATTERNS:
        if pattern.search(markdown):
            raise ValueError("报告疑似包含 Key/私钥/认证信息，已拒绝生成")
    for excerpt in evidence.get("private_excerpts") or []:
        if excerpt and excerpt in markdown:
            raise ValueError("报告包含作者原文片段，已拒绝生成")
    report = Report(markdown=markdown, overall_status=overall, matrix=matrix)
    if out_path is not None:
        report.write(out_path)
    return report


def _load_evidence() -> dict[str, Any]:
    comparison = json.loads((REPORTS / "v3-model-comparison.json").read_text(encoding="utf-8"))
    semantics = comparison.get("semantics") or {}
    profile = semantics.get("profile") or {}
    gate = semantics.get("gate") or {}
    two_chapter = json.loads((REPORTS / "v3-two-chapter.json").read_text(encoding="utf-8"))
    learning = json.loads((REPORTS / "v3-author-learning.json").read_text(encoding="utf-8"))
    learned = learning.get("learning") or {}
    confirmation = learning.get("confirmation") or {}
    return {
        "generated_at": str(two_chapter.get("generated_at") or ""),
        "model_qualification": {
            "profile_id": profile.get("profile_id"),
            "execution_location": profile.get("execution_location"),
            "qualified": bool(semantics.get("qualified")),
            "gate_reasons": list(gate.get("reasons") or []),
        },
        "readability": ("未测：T22 真实两章被资格门挡住，返回 "
                        f"{two_chapter.get('status')}"),
        "blockers": [
            {"kind": "外部", "task": "T17:EFFECT",
             "detail": "本地 ollama qwen2.5:7b 未过语义门（" + "；".join(gate.get("reasons") or []) +
                       "）；需换用已获资格的本地模型或已授权 API，或先修模型侧问题。"},
            {"kind": "内部", "task": "T22:EFFECT",
             "detail": "两章工具与 stopping/replay 流程已实现并有测试，但真实两章依赖 T17:EFFECT，"
                       "当前按 C3 返回 effect_blocked，未生成真实章节。"},
            {"kind": "外部", "task": "作者确认",
             "detail": "整体文风确认仍需作者本人完成；开发模拟确认不等于作者认可。"},
        ],
        "changed_files": [
            {"file": "app/story/workflow.py",
             "note": "submit 增加仅开发根可用的显式 development_test 快照参数；正式根仍拒绝，book 指针不变。"},
            {"file": "app/style/service.py",
             "note": "validate_snapshot/retrieve_style 只在 _devtest 数据根接受 development_test 快照。"},
            {"file": "app/style/style_evidence.py",
             "note": "规则置信度兼容中文“高/中/低”，避免整批规则被静默丢弃。"},
            {"file": "app/prompts.py",
             "note": "文风归纳/试写提示改为强约束：维度枚举、supports 必填、禁止样文专有名词、四段约600字。"},
            {"file": "tools/v3_run_two_chapters.py",
             "note": "T22 两章与停止重放工具：资格判定、首章失败即停、重启同 request 重放核对。"},
        ],
        "rule_replacements": [
            "旧规则“字符数固定 \u22652500”改为软区间 2000–3000，并要求重复检测，避免靠复读凑字数。",
            "旧规则“逐句/提纲批准”已废弃：只保留一次整体确认（作者或开发模拟）。",
            "旧规则“开发确认可写正式章”已撤销：dev 确认不写 books.style_snapshot_id，写章需显式模拟快照。",
        ],
        "artifacts": [
            {"path": "reports/v3-author-learning.json",
             "note": f"T20 候选学习：{learning.get('status')}，状态 {learned.get('learning_state')}，"
                     f"规则 {learned.get('evidenced_rule_count')} 条、{len(learned.get('dimensions') or [])} 个维度，"
                     f"作者确认 {confirmation.get('author_confirmation')}，未写正式快照。"},
            {"path": "reports/v3-model-comparison.json",
             "note": f"T17 模型比较：qualified={semantics.get('qualified')}，reasons={gate.get('reasons')}。"},
            {"path": "reports/v3-two-chapter.json",
             "note": f"T22 两章：{two_chapter.get('status')}，real_effect={two_chapter.get('real_effect')}，"
                     f"stub_flow={'有' if two_chapter.get('stub_flow') else '无'}。"},
        ],
        "user_entrypoints": [
            "1. 启动：在项目目录运行 `python -m app.server`，浏览器打开 http://127.0.0.1:8765/。",
            "2. 导入样文并构建候选档案（文风页），查看候选规则与一次试写结果。",
            "3. 作者本人在正式环境点一次“确认”；开发环境的“模拟确认”只用于流程验证。",
            "4. 写作页填写下章指引（场景、必须发生、避免发生），提交后等待交付；导出章节或整书不含内部 meta。",
        ],
        "private_excerpts": [],
    }


class DeliveryReportTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not RESULTS.exists():
            raise unittest.SkipTest("历史交付报告输入未包含在公开仓库，不能伪造历史验收结果")
        global REPORT_PATH
        original_report_path = REPORT_PATH
        temporary_report = tempfile.TemporaryDirectory(prefix="novel-agent-t23-")
        cls.addClassCleanup(temporary_report.cleanup)
        cls.addClassCleanup(globals().__setitem__, "REPORT_PATH", original_report_path)
        REPORT_PATH = Path(temporary_report.name) / "v3-delivery-report.md"
        cls.data = json.loads(RESULTS.read_text(encoding="utf-8"))
        cls.evidence = _load_evidence()
        cls.report = build_delivery_report(cls.data, cls.evidence, REPORT_PATH)

    def test_no_overall_pass_and_real_failures_listed(self) -> None:
        self.assertEqual(self.report.overall_status, "not_delivered")
        self.assertIn("未完成交付验收", self.report.markdown)
        self.assertIn("| T17 | pass | — | FAIL | FAIL |", self.report.markdown)
        self.assertIn("| T22 | pass | — | BLOCKED | BLOCKED |", self.report.markdown)
        self.assertNotIn("（delivered）", self.report.markdown)

    def test_ai_scores_are_not_author_confirmation(self) -> None:
        self.assertIn("作者确认：未确认", self.report.markdown)
        self.assertIn("不构成作者认可", self.report.markdown)
        self.assertNotIn("作者认可：已", self.report.markdown)

    def test_report_has_entrypoints_and_artifact(self) -> None:
        self.assertTrue(REPORT_PATH.is_file())
        text = REPORT_PATH.read_text(encoding="utf-8")
        self.assertIn("python -m app.server", text)
        self.assertIn("http://127.0.0.1:8765/", text)
        self.assertIn("一次“确认”", text)
        self.assertIn("下章指引", text)
        self.assertIn("## 2. 分层矩阵", text)
        self.assertEqual(text, self.report.markdown)

    def test_pass_layers_have_reproducible_evidence(self) -> None:
        problems = _validate_passed_layers(self.data["results"], REPORTS)
        self.assertEqual(problems, [])
        for task in self.data["results"]:
            for layer, payload in (task.get("layers") or {}).items():
                if payload.get("status") == "pass":
                    self.assertTrue(payload.get("evidence"), f"{task['task_id']}/{layer}")

    def test_private_content_is_rejected(self) -> None:
        bad = dict(self.evidence)
        bad["blockers"] = [{"kind": "内部", "task": "X", "detail": "key sk-live-abcdefgh1234"}]
        with self.assertRaises(ValueError):
            build_delivery_report(self.data, bad)
        leaked = dict(self.evidence)
        leaked["private_excerpts"] = ["费列罗"]
        leaked["blockers"] = [{"kind": "内部", "task": "X", "detail": "样文里有费列罗"}]
        with self.assertRaises(ValueError):
            build_delivery_report(self.data, leaked)
        self.assertNotIn("sk-live", self.report.markdown)


if __name__ == "__main__":
    unittest.main()
