# Writing Agent · 小说创作与知识写作

面向长文本创作的个人项目，探索结构化记忆、文风版本、章节工作流和基于证据的检查。本仓库保存两套独立实现，请按目标选择分支与启动方式。

| 实现 | 源码入口 | 主要能力 |
| --- | --- | --- |
| 小说创作 Agent | [project-archive/novel-agent](https://github.com/Johnny-V-Alt/writing-agent/tree/project-archive/novel-agent) | 章节规划与生成、人物和剧情记忆、连续性检查、局部修订、任务检查点 |
| wagent 知识写作助手 | [main](https://github.com/Johnny-V-Alt/writing-agent/tree/main) | PDF/OCR、按页引用、本地混合检索、知识卡片、文风技能与写作工作台 |

## 小说项目看点

- **持久化工作流**：SQLite 保存作品、文风版本、任务状态与检查点，交付一章后等待作者下一条指引。
- **记忆与证据**：人物关系、剧情状态和记忆更新绑定正文依据；区分事实、否定、传闻、梦境与计划。
- **文风与修订**：导入 TXT、Markdown、DOCX 样文，维护文风版本，执行检查和有限的场景修订。
- **模型适配**：自研工作流与 Provider/Adapter，支持 Ollama 和 OpenAI 兼容服务；模拟模式单独标识。

[小说使用说明](https://github.com/Johnny-V-Alt/writing-agent/blob/project-archive/novel-agent/README.md) · [工作流源码](https://github.com/Johnny-V-Alt/writing-agent/blob/project-archive/novel-agent/app/story/workflow.py) · [记忆源码](https://github.com/Johnny-V-Alt/writing-agent/blob/project-archive/novel-agent/app/story/memory.py) · [历史实测与失败记录](https://github.com/Johnny-V-Alt/writing-agent/blob/project-archive/novel-agent/verification-report.md)

**验证范围**：仓库保留真实本地生成与工程测试的历史记录，其中曾出现跨章人物关系和章号错误。当前新版的连续多章效果、文风辨识度及作者确认仍需单独验证；不将生成完成或模拟测试通过表述为创作质量达标。

## 运行小说分支

Windows、Python 3.11+：

```powershell
git clone --branch project-archive/novel-agent https://github.com/Johnny-V-Alt/writing-agent.git writing-novel
cd writing-novel
python -X utf8 -B run.py --host 127.0.0.1 --port 8899 --data .\data --open
```

后续启动继续使用同一数据目录。模型和资格配置见该分支 README；默认模拟输出不代表真实模型效果。

---

## main 分支：wagent 知识写作助手

以下为本分支实际代码的安装与使用方式，与上方小说分支分别运行。

把几百上千页的 PDF 大部头解析、内化成结构化知识，检索后交给大模型写文章。解析与检索全在本地跑，只有生成文字这一步走 API（也可以指向 Ollama，做到完全本地）。

## 能力

- **解析大部头**：PyMuPDF 抽文字，扫描页 / 内嵌字体损坏页自动退回 RapidOCR，OCR 结果按页缓存，中断后重跑不重复消耗算力。
- **按目录切块**：读 PDF 书签生成「第四部分 > 第16章」这样的章节路径，每块都带章节和页码，引用时能落到页。
- **混合检索**：本地 ONNX 嵌入（bge-small-zh）向量检索 + jieba 分词的 FTS5 BM25，RRF 融合。
- **内化**：`distill` 按章节调用大模型生成知识卡片（核心论点 / 关键概念 / 论证与证据 / 可引用片段），存进 notes 表，写作时与原文一起进上下文。
- **写作**：挑 skill → 检索 → 拟大纲 → 逐节取材成文 → 汇总出处。
- **skill 决定怎么说话**：一个 skill = 一份 SKILL.md 手册 + 挂在它下面的风格来源 + 从来源提炼出的文风画像。设为当前技能后，问答、写作、正文都按它的语感来。

## 安装

```bash
uv sync
cp .env.example .env   # 填 WAGENT_API_KEY
```

## 事实归库，文风归 skill

- **事实库 I1**：《剑桥民国史》这类史料，是唯一的「库」。只有它参与检索，人物、时间线、职官、制度都以检索到的片段为准，正文末尾附「史实锚点」列出页码。
- **风格来源挂在 skill 上**：《百年孤独》、余华文本、我自己的文章，文件放在 `skills/<slug>/style/`，只用来提炼文风，**永远不进事实检索**（`retrieve.search` 固定 `kind='fact'`）。
- **权重**：勾了「我的文章」的来源合计占 80%，其余共 20%。权重决定风格示例的抽样名额，并在提示里把我的样本标为「主」、其余标为「次」，冲突时以主样本为准——只影响文风，不改变事实规则。

工作台上的技能按钮（Skill Registry，注册在 `wagent/registry.py`）：

| 按钮 | 做什么 | 输出去向 |
| --- | --- | --- |
| 索引 PDF | 导入 pdf/txt/md 建事实库 I1 | 右侧报告 |
| 添加风格来源 | 把文本挂到某个 skill，标「我的」自动 80% | 右侧报告 |
| 提炼文风 | 按权重抽样，提炼节奏/句式/视角/修辞 | 右侧报告 |
| 新建 skill | 让智能体自己写一份 SKILL.md | 右侧报告 |
| 生成章节大纲 | 依史料拟人物、时间线、章节锚点 | 替换编辑区 |
| 生成正文 | 史实取自 I1、文风取自当前 skill，附史实锚点 | 追加到编辑区 |
| 基于史料核对 | 抽取正文事实陈述，逐条比对 I1，标矛盾/存疑 | 右侧报告 |

## 图形界面

桌面的「写作智能体 wagent」图标，双击打开一个独立窗口（Edge/Chrome 的 app 模式，无地址栏），关掉窗口服务自动退出。也可以命令行 `wagent ui`。

界面左侧是事实库、技能、稿件；顶部切换问答 / 写作 / 检索 / 小说工作台；点书名即选为参考书；PDF 直接拖进窗口就能导入；书名右侧「⋯」里可以内化或删除。点技能名打开技能面板：改手册、挂风格来源与权重、提炼文风、设为当前技能。

## 命令行

```bash
wagent add "D:\某本书.pdf"            # 导入并建索引，可传目录批量导入
wagent add "D:\某本书.pdf" --force    # 重建
wagent books                          # 看已导入的书
wagent search "柯西序列"              # 只检索，不花 API，用来验索引质量
wagent distill 普林斯顿 --limit 3     # 内化：先试水 3 组，满意了再去掉 --limit
wagent ask "柯西序列和收敛的关系"      # 带出处问答
wagent write "实分析入门路径" --words 3000 --book 普林斯顿 --show
wagent skill list                                 # ★ 是当前技能
wagent skill new "写面向工程师的技术评测"
wagent skill source my-voice "D:\我的文章" --mine  # 挂风格来源，占 80%
wagent skill voice my-voice                       # 提炼文风
wagent skill use my-voice                         # 设为当前技能
wagent reindex                        # 重建向量缓存
wagent remove 书名关键词
```

## 目录

```
wagent/
  cli.py         命令行入口
  config.py      .env 与路径
  llm.py         OpenAI 兼容接口调用
  agent.py       导入 / 内化 / 问答 / 写作 四条主流程
  skills.py      skill：手册 + 风格来源 + 文风画像 + 当前技能
  novel.py       大纲 / 正文 / 史实核对
  registry.py    工作台上的可点击技能
  index/
    pdf.py       解析、OCR 兜底、按目录切块
    embed.py     本地嵌入
    store.py     sqlite（books / chunks / chunks_fts / notes）+ npy 向量缓存
    retrieve.py  向量 + BM25 混合检索
data/            索引、向量、OCR 缓存（不进 git）
skills/<slug>/   SKILL.md + style/（风格来源）+ skill.json（权重与画像）
out/             写好的稿子
.models/         嵌入模型权重
```

## 说明

- 换嵌入模型后必须 `--force` 重新 `add`，旧向量维度对不上会被直接忽略。
- `distill` 是唯一按书的体量批量烧 token 的命令，先用 `--limit` 试水。
- 书的 id 由「书名 + 文件路径哈希」生成，移动 PDF 位置会被当成新书。
