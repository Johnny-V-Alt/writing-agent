# 开发记录与关键决定

任务包：`novel-agent-direct-build-v1.2.zip`；产品规格：`novel-agent-workflow-spec-v1.1.zip`。以下记录实现时做的决定、与规格的偏差及理由，便于复核。

## 技术决定

1. **不引入 FastAPI/uvicorn**：用标准库 `ThreadingHTTPServer` + `sqlite3`。规格允许“环境不适合时等价实现”，标准库保证离线可启动、零安装成本。前端原生 HTML/CSS/JS，无 CDN、无构建。
2. **SQLite 真源**：WAL + 外键 + FTS5 trigram。正文、记忆事件、outbox 在同一事务提交；提交前校验 `memory_version`（CAS）；`request_id` 幂等；每本书单写作锁（活动任务存在则 `JOB_BUSY`）。
3. **章节号在提交事务内分配**，提交前展示的章号只是预览，避免并发跳号。
4. **备份恢复排队 + 重启生效**：运行中直接替换库文件会产生半恢复状态，因此写入 `restore-pending.json`（含 SHA256），下次启动时校验并替换，失败则保留原库。已提前生成 `novel-agent.db.pre-restore`。
5. **outbox 重放**：`ChapterWorkflow` 启动时扫描 `delivery_outbox` 的 `pending` 记录并幂等标记交付，覆盖“提交后、标记交付前断电”的窗口。
6. **非法模型输出不交付**：规划/审校/抽取 JSON 每阶段最多一次结构修复；仍失败进入 `NEEDS_RECOVERY` 或 `PAUSED_RESOURCE`，正文不写入正史。brief 阶段失败时保守退化：把用户原话整体作为一条 `must_happen`，不补写用户意思。
7. **未授权高影响自动降级**：模型规划里出现死亡/揭密/叛变/失能等未授权事件时，把规划文本降级（如“死亡”→“重伤”）并记录假设，而不是照写；已死亡角色无说明登场转 `NEEDS_CLARIFICATION`。
8. **契约证据统一为 EvidenceSpan**：`ChapterBrief.user_evidence`、`CheckReport.findings.evidence`、`MemoryOperation.evidence` 都产出契约要求的 `artifact_type/artifact_id/artifact_hash/start/end/offset_unit`（Unicode code point 半开区间）。规划/审校内部仍保留可读文本，契约出口在 `build_report_payload` 与 `validate_delta` 统一转换。
9. **`effective_at` 归一化**为契约 `NarrativeTime`（`chapter_no/scene_order/sequence/story_time_label`），模型缺失时填空值，不用内部字段名。
10. **MockProvider 明示**：首页固定显示“模拟模式 · 非真实模型输出”；支持 normal/invalid_json/truncate/timeout 四种注入，仅用于工程与故障测试。
11. **嵌入不可用即降级**：不生成零向量/随机向量；文风包 `status=degraded` 且 `degradation_reasons` 写清原因。
12. **云端授权按阶段与数据类别**：`EgressGate` 同时校验 provider/模型/端点/阶段/数据类别/是否允许原文片段；`local_only` 下 remote/unknown 一律拒绝并写外发日志。

## 与规格的偏差

- 服务端不使用框架，接口路径、字段与状态机按规格实现；不提供 OpenAPI 文档（规格未要求）。
- 备份恢复不在运行中执行，改为重启生效（安全性优先，见上）。
- 未接真实模型/嵌入服务做质量评测；交付的验证报告明确区分“静态/模拟/真实模型”。

## 后续可做（未在本轮实现）

- 真实 Ollama / OpenAI 兼容端点的端到端实测与质量评测。
- 多用户与远程访问（当前仅本机单用户）。
- 更细的段落级风格反馈学习（`style_feedback` 表已建，UI 只暴露“故事修正”）。
