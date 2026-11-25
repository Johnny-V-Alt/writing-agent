# 验证报告

日期：2026-10-31。工程：`D:\novel-agent`。环境：Windows、Python 3.11.9、SQLite 3.45.1、本机 Ollama `qwen2.5:7b`（无嵌入模型）。

## 结论摘要（只写实测结果）

- 自建测试 **110 项全部通过**（`python -m unittest discover -s tests -q`，14.4s）。
- 修复包历史回归 **31/31 通过**，`source_files_unchanged=true`。这只是审计回归，**不等于 96 条验收全过**。
- 96 条验收映射（`reports/acceptance-mapping.json`，每条形码到测试节点/命令/真实结果）：
  `PASS 87 / FAIL 2 / NOT_IMPLEMENTED 6 / NOT_RUN 1`。
- 真实 Ollama（非 Mock）：第 1 章 `DELIVERED`（837 字）；第 2 章 `DELIVERED`（1214 字）但正文与既定人物关系冲突，RUN-03 判 **FAIL**，不虚报通过。
- 真实嵌入：本机无嵌入模型，RUN-04 **FAIL**（不降级算通过）。
- 6 条验收无执行节点（DELETE-02、POV-03、POV-04、STYLE-02、STYLE-03、STYLE-07），如实标 `NOT_IMPLEMENTED`。
- RUN-08 长篇效果评估未执行，标 `NOT_RUN`。

## 本轮完成的三件核心事

### 1. `_value_supported` 三类反例有独立回归，且实现为真正的事实支持核查

`app/story/memory.py` 的 `_support_verdict`（`_value_supported` 调用它）现在区分：

- 正文有肯定证据 → 支持；
- 只有否定/modal（梦境/传闻/计划/未遂/条件/反事实）且断言是客观事实 → 拒绝；
- 主观差量（dream/hearsay 等）只接受 modal 证据，仍拒绝纯否定。

独立回归（`tests/test_repair_behaviours.py`，均通过）：

| 反例 | 用例 | 断言 |
|---|---|---|
| 没有死亡 → 死亡 | `test_negated_death_does_not_support_death_fact` | operations 空，拒绝原因含“否定” |
| 梦见死亡 → 现实死亡 | `test_dream_death_does_not_support_real_death_fact` | operations 空，拒绝原因含“模态” |
| 没有去北京 → 在北京 | `test_negated_presence_does_not_support_location_fact` | operations 空，拒绝原因含“否定” |
| 未遂/计划 → 已发生 | `test_attempt_and_plan_do_not_support_real_fact` | 两类正文均被拒 |
| 正向对照（防止一刀切拒绝） | `test_positive_death_and_location_evidence_still_accepted` | “老周死了”+“在北京”成立时接受 |

同时验证结果可通过 `validate_delta` 端到端复现（不是只测私有函数）。

### 2. 逐条剧情约束 met/unmet/unknown + 正文证据 span

`app/story/checks.py`：`evaluate_constraint` / `evaluate_forbidden` 使用极性感知命中（`affirmed`/`disaffirmed`），每个判定带 `evidence[{text,start,end}]`，偏移必须能在正文中切片还原。

- met：实体覆盖率 ≥ 0.75 且有肯定动作，证据为肯定 span；
- unmet：关键线索只以否定/模态/未遂出现，或禁止动作被肯定写出；
- unknown：线索部分出现但缺动作/对象，或完全无可核对词，写明缺失项。

回归：`test_constraint_met_with_located_evidence`、`test_constraint_unmet_when_only_negated`、`test_constraint_unknown_states_missing_clue`、`test_forbidden_action_negated_is_not_violation`，以及验收侧 `test_plot02_planned_mentioned_or_negated_trip_is_unmet`、`test_plot03_compound_requirements_are_checked_separately`。

direction 维度由逐约束结果聚合，模型报告不能把 unknown 覆盖成 pass；critical unknown 仍阻断交付（与 QA-03 契约一致）。

### 3. 96 条验收执行映射已补齐

`tools/build_acceptance_map.py` 为每个 case 指定测试节点或真实运行来源，实时执行并记录结果，输出 `reports/acceptance-mapping.json`。未覆盖项明确标 `NOT_IMPLEMENTED`/`NOT_RUN` 并写原因，不用 31 项回归冒充。

## 真实生成结果（`reports/real-ollama.json`）

探测：`qwen2.5:7b`，`health=ready`，`tested_context_tokens=16384`，`max_output_tokens=4096`，支持 JSON/schema；嵌入 `available=false`。

| 阶段 | 第 1 章 | 第 2 章 |
|---|---|---|
| 状态 | DELIVERED | DELIVERED |
| 字数 | 837 | 1214 |
| 标题 | 《寻踪》 | 《第一章：码头的等待》 |
| 耗时 | 48.0s | 65.1s |
| 阶段 usage | brief 932 / plan 1854 / draft 4110(reserve 4096) / check 4794 / extract 2019 | 正常记录 |

第 1 章逐阶段链路完整（brief→plan→draft→check→extract→commit→deliver），无 mock。

第 2 章暴露两个真实缺陷，均记录为 RUN-03 FAIL：

1. 标题章号错写为“第一章”（应为第二章）；
2. 正文写“老周是陈默的哥哥”，与既定人物关系冲突。

这些是“正文与状态承接”的缺陷，程序当前没有对应检查，报告不掩饰、也不归咎模型能力。

## 浏览器 UI 反馈复测

正常界面操作（非直接调 API）：

- 在文风反馈框输入“这一章雨声描写不错，下一章继续保持”并提交；
- 页面 toast：`反馈已记录，仅作用于当前文本…`；
- 反馈列表新增 `general · recorded`；
- 复核接口返回 `scope=chapter, chapter_no=1, status=recorded`。

对应映射 RUN-05 = PASS，证据写入 `acceptance-mapping.json`。

## 映射未通过/未覆盖明细

| 状态 | case | 原因 |
|---|---|---|
| FAIL | RUN-03 | 真实两章虽交付，但标题章号与人物关系承接错误 |
| FAIL | RUN-04 | 本机无嵌入模型，真实向量检索无法验证 |
| NOT_IMPLEMENTED | DELETE-02 | 删除中断后重试的故障注入用例未实现 |
| NOT_IMPLEMENTED | POV-03 | 样文视角与用户视角冲突裁决用例未实现 |
| NOT_IMPLEMENTED | POV-04 | 视角修改作用域用例未实现 |
| NOT_IMPLEMENTED | STYLE-02 | 自动子风格启用用例未实现 |
| NOT_IMPLEMENTED | STYLE-03 | 不兼容/无匹配样本用例未实现 |
| NOT_IMPLEMENTED | STYLE-07 | 样文版本“被实际使用”断言用例未实现 |
| NOT_RUN | RUN-08 | 长篇效果评估未执行 |

## 本轮定位并处理的测试缺陷

IDEM-05 偶发失败（40 连跑复现 1 次，`AssertionError: 2 != 1`）：同 request_id 的并发提交允许幂等重放，原有断言“恰好 1 个 ok”过严，并非并发认领缺陷。已修正断言为“库中只能有一条作业，结果只能是 ok/JOB_BUSY”，保留不同 key 并发最多一个 lease 的校验。修正后 50 连跑 0 失败。

## 复现命令

```
cd D:\novel-agent
python -m unittest discover -s tests -q          # 110 tests OK
python tools\build_acceptance_map.py             # 96 条映射
python _verify\real_ollama.py                    # 真实两章 + 嵌入探测
python -B <pack>\regression\run_regressions.py --project "D:/novel-agent"   # 31/31
```

## 明确声明

- 31 项历史回归全绿 **不代表** 96 条验收全过；本报告以 87/2/6/1 为准。
- 真实单章可交付（837 字）；两章交付成功但内容承接未达预期，已判 FAIL。
- 真实嵌入、长篇评估、6 条样式/视角/删除场景未验证，均为明确缺口，不折算为通过。
