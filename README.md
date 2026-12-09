# Novel Agent · 有状态小说创作工作台

单机小说创作应用：用户给出章节走向，系统执行规划、写作、检查与有限修订；SQLite 保存作品、文风版本、人物与剧情记忆及任务检查点。每章交付后停止，等待作者下一条指引。

[源码分支](https://github.com/Johnny-V-Alt/writing-agent/tree/project-archive/novel-agent) · [章节工作流](app/story/workflow.py) · [记忆实现](app/story/memory.py) · [历史验证与失败记录](verification-report.md)

## 技术与展示重点

| 能力 | 实现 |
| --- | --- |
| 长任务编排 | 自研持久化状态机、SQLite、检查点、有界修订与失败状态 |
| 结构化记忆 | 正文证据定位、记忆核查、事实与否定／模态区分、章节状态更新 |
| 文风管理 | TXT / Markdown / DOCX 样文、候选与已确认版本、场景文风映射 |
| 模型接入 | Ollama / OpenAI 兼容 Provider；writer、verifier、style_analyzer 角色配置 |
| 可观察性 | 阶段记录、模型资格与依赖指纹、工程回归及验收工具 |

这是自研工作流项目，未使用 PraisonAI 或 LangGraph。样文用于表达参考，与新小说的人物和剧情来源分开。

本系统位于 `project-archive/novel-agent`，不是 main 的轻量写作助手。当前版本完整五章验收仍未通过，实际结果见 [当前验证](docs/current-validation.md)。

## 干净环境启动

```powershell
git clone --single-branch --branch project-archive/novel-agent https://github.com/Johnny-V-Alt/writing-agent.git
cd writing-agent
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements-dev.txt
.venv\Scripts\python -B run.py --host 127.0.0.1 --port 8899 --data ./data --open
```

Linux/macOS 使用 `.venv/bin/python`。应用核心仅依赖 Python 3.11+ 标准库；测试使用 requirements-dev.txt。数据目录可通过 `--data` 或 `NOVEL_AGENT_DATA` 配置，不依赖开发机绝对路径。Windows 凭据管理器不是跨平台能力；其他系统请使用已有环境变量凭据引用。

未配置真实 Provider 时显示 Mock 模式，不能把模拟输出称作真实模型效果。配置引用与凭据、私人正文、样文、SQLite 和生成报告均不得提交。API Key 输入框清空不代表凭据被删除。

## 验证与实验

```powershell
python -B -m unittest discover -s tests -q
python -B tools/portfolio_experiment.py --private-config-db <仅含配置引用的私有SQLite路径>
python -B tools/portfolio_experiment.py --private-config-db <配置路径> --qualify --arms C --limit-chapters 1 --structured-thinking disabled --max-calls 40 --verifier-output-tokens 16384
python -B tools/portfolio_experiment.py --private-config-db <已合格隔离数据目录>/novel-agent.db --repeats 1 --structured-thinking disabled --max-calls 40 --verifier-output-tokens 16384
```

第二个命令检查当前门控；第三个先真实资格验证，再做单章预检。第四个复用匹配代码/配置的真实资格，运行 A/B/C 各5章；开发组三条链均完成才运行2章留出剧情。调用仅发送公开合成故事，样文原文不在此授权中。配置源数据库只读，实验写入忽略的 `_devtest/` 和 `reports/`。数据集为 `experiments/harbor.json`，包含许可、冻结角色、时间线与逐章要求。

每章调用上限由 chapter.max_calls 控制，与报告中的阶段预算分别记录。`--structured-thinking disabled` 只调整 extract/revise，核查阶段保持原配置。用 `tools/current_evidence.py <原运行报告>` 生成当前恢复快照与离线 HTML；它不会覆盖原失败报告，也不把单章恢复当成五章验收。

`--verifier-output-tokens 16384` 仅显式提高隔离实验的核查输出上限，写作配置保持不变；更换配置需重新取得资格。当前 harbor-v3 明确每章日期/时段和章末归属，旧v2及其失败运行保留，两个版本不合并统计。新报告附冻结数据及评价快照，不能用之后改动的数据静默重评旧稿。

A 去除跨章叙事记忆；B 仅保留近期摘要；C 使用结构化记忆。三组保留相同初始设定与关键安全检查、模型与调用预算。该实验隔离的是记忆输入，不宣称取消所有底层实体注册/版本检查。至少1次重复可用于探索，不能据此声称统计显著性；可增大 `--repeats`，随机种子仅在 Provider 真正支持时才可固定。

字面探针、模型报告、人工评价分别报告。没有触发字面探针不等于语义一致；成功写出5章不等于连续性通过。未执行留出实验或作者评价时保留 NOT_RUN。

生成运行结束后，运行 `python -B tools/continuity_eval.py <运行报告>` 检查预设事实锚点，再用 `python -B tools/continuity_review.py <运行报告>` 独立评审关系、时间线与物品状态矛盾；二者不替代人工阅读。结果只来自正式交付正文，事后评审不写正史。详细复现及演示命令见 docs/portfolio-demo.md。

## 数据与失败边界

- 正文、记忆事件、章节版本、outbox 在既有 SQLite 事务中提交；失败候选单独归档，不进入正史。
- `memory_evidence` 保存正文哈希、章节版本、证据跨度、认知主体及原操作。证据缺失标 unknown，不冒充 active。
- 已交付章节改写后，本章及下游派生证据失效；继续写作被显式阻断，直到可信重建。当前未提供一键自动语义重建命令。
- 每个实际请求记录 `context_manifest`、输入/输出预留、安全余量及实际内容哈希。预算不足时保留关键约束，不能容纳则暂停。
- 模型核查门控绑定代码、提示、配置与测试集。不得修改阈值、伪造资格或用 Mock 替换真实核查来取得成功结果。
- 自然语言事实支持、剧情约束和高影响事件由各自独立模型阶段核查；程序词面命中仅为候选，缺覆盖或证据不足仍暂停。明确未发生的事件不产生许可，计划和梦境不能冒充现实事件。确定性章号检查与模型判断分别留证。

历史 `verification-report.md` 保留原日期、版本和失败状态，不代表当前版本。当前结果见 `docs/current-validation.md`；架构、演示和求职材料见 `docs/portfolio-demo.md`。

## DeepSeek 配置和“Key 怎么没了”

首页 DeepSeek 设置区可保存本机 API Key、选择服务商实际提供的模型并查看状态。该向导把 Key 存入 **Windows 凭据管理器**；应用配置记录凭据引用，不应将 Key 粘贴到聊天、日志或报告中。

保存成功后密码输入框会清空，页面显示 **“✓ Key 已安全保存，输入框留空即可”**。这表示避免重复显示密码，**不表示删除 Key**。只有更换 Key 时才需再次填写。使用同一 Windows 账户和同一数据目录启动；更换账户或数据目录可能需要重新配置。凭据可用与模型资格通过是两个独立状态。

## 本地模型、云端模型与外发授权

- 文风索引、小说记忆、文件和数据库可以留在本机。未配置嵌入模型时，检索明确标为关键词/元数据降级，不冒充向量检索。
- 本地模型可用 Ollama 或兼容 OpenAI 协议的本地服务；硬件、模型及运行器由实际环境决定。不能仅依赖配置里的 `local` 标签判断远程地址是否本地。
- 生成角色分为 `writer`、`verifier`、`style_analyzer`，通过 Provider/Adapter 选择配置。写作模型与核查模型可分别配置；启用 DeepSeek 向导会为这三个角色建立 DeepSeek 配置，保留可用的旧本地配置供后续选择。
- 默认本地处理。启用云端后，仍需按端点、模型、阶段、数据类别和作品/样文版本授权，不能把“保存 Key”当作全部数据外发授权。
- 向导的外发预览列出本次样文来源、所需数据、有效期及调用/字符上限。文风校准可能发送必要样文选段、规则和引用；两章验收可能发送开发书设定、剧情指引、生成正文、相关记忆和文风参考。不上传原 DOCX 或无关文件。
- 撤回授权会阻止后续调用，无法收回已发给供应商的数据。失败、暂停和授权不足均应保留本地证据，不应静默换模型或扩大范围。

首页标记为模拟模式时，输出来自工程用 MockProvider，不能用于判断文风、可读性或模型效果。真实核查阶段需要当前配置通过资格评测；修改相关模型、提示、契约或测试集后，旧资格可能失效。

## 使用顺序与正式确认

1. 新建作品，用自然语言说明题材、主角、大方向和创作边界。
2. 导入自己的样文（支持 TXT、Markdown、DOCX），形成候选文风档案，查看证据和试写。样文增删、替换产生新版本，不应未经确认覆盖已确认主文风。
3. 作者对整体文风做一次确认。之后每章只需给剧情走向，不必逐句改写或批准内部提纲。
4. 提交本章指引，等待规划、生成、检查及有限修订。重大主线歧义需要你决定；失败稿不会因此自动成为正史。
5. 查看交付正文和连续性记录，按需导出 TXT/Markdown。系统不会自动写下一章。

**开发验收不等于作者确认。** 开发用快照、模拟确认、工程测试通过或文风对照评分，都不能替代作者本人对当前版本的整体确认。向导中的“等待作者确认”应在你看过候选档案和试写后处理。未正式确认时，不应宣传“已经模仿好你的文风”或“产品已交付”。


请始终使用同一数据目录；更换目录会打开另一套作品和配置。默认启动端口与显式 `--port` 可不同，请以启动日志为准。
