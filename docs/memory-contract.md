# 当前记忆、上下文与提交边界

用户确认设定是初始约束，来源为设置/修正指令；正文衍生记忆必须来自已通过核查并原子提交的章节。两类来源不混为同一种正文证据。

| 语义 | 当前表示 | 必须保留的信息 |
|---|---|---|
| 身份、关系、地点 | ClaimV3 + canon_facts / character_states | subject ID、relation 的施事/受事/物品、typed_value |
| 物品归属 | 以物品为主体的 owner/ownership 主张 | 物品ID与持有人，不靠人名共现推导 |
| 时间 | ClaimV3.effective_time / 操作 effective_at | 章末/场景/明确时间、章节、场次和故事时间标签 |
| 角色已知信息 | 带 holder_id 的 known_facts / knowledge_holder | 谁知道什么；参与事件本身不证明知情 |
| 未收伏笔 | foreshadows + 对应证据索引 | planted/resolved 章节、状态、作者真相与 known_by |
| 信念、传闻、梦境 | epistemic 分层的独立事实 | 内容及认知主体；不覆盖现实角色状态 |
| 计划、否定、反事实 | plan / negation / counterfactual | 不能转成已到达、现实死亡或肯定事实 |

运行时 `ClaimV3` 严格校验字段。JSON Schema 中的 `ClaimV3` 用于交接与契约测试；typed_value 的 kind/value 一致性仍由运行时检查。新增认知类别由抽取提示和严格适配器贯通，不通过补充几个人名的词表实现。

流水线是 prepare（定位证据及候选预检）→ 独立 memory_verify（逐项判断支持/矛盾/未知）→ finalize（检查覆盖和 receipt）→ 同一 SQLite 事务写章节、revision、memory_events、投影、memory_evidence、outbox。外部模型调用在事务外执行，事务内消费绑定最终正文哈希及当前依赖的证据凭证。单纯定位到某句话不签发 verified。

`memory_evidence` 为每个已核查主张保存正文哈希、章节版本、认知主体、时间、完整 ClaimV3 与 receipt 对应的字符跨度。没有跨度的旧操作标 unknown。它不能取代 receipt 的信任校验，也不能单靠 validation 字符串充当新的签名服务。

失败稿及局部修订保存在 candidate_revisions/checkpoint，不会进入上述正史提交。commit 的同 job 重放先检查已有 outbox，再检查旧版本 CAS；正文、标题或请求身份变化会报幂等冲突。

仅改标题不改变正文证据，更新引用版本和 outbox。改写正文则使本章及后续证据失效，登记 memory_rebuilds，阻止使用旧投影继续生成。当前没有自动可信语义重建命令；这是明确的剩余功能，不把旧正则投影重算称为可信重建。旧正文和新正文均由 chapter_revisions 保留。恢复旧版本正文同样走正文改写/失效边界。

每次真实请求在预算收敛后记录 context_manifest：实际记忆、剧情约束、文风规则/引用ID、消息哈希、上下文估算、输出预留和余量。估算不是 Provider 的精确 tokenizer。关键约束放不下就暂停；任何参考压缩需留审计记录。文风原文仍按独立授权和复用检查处理，不能因为塞进规则或记忆就解除外发边界。

当前规则与来源证据不保证通用自然语言判断绝对正确；模型资格及实际小说连续性需分别验证。

剧情核查另区分两种依据：事件发生的结论必须有可定位的正文引文；禁止事件未发生的结论可以由独立 `plot_verify` 通读全文后作出，记录 `full_text_absence`、约束ID、正文哈希与全文范围。这是模型核查范围记录，不是程序证明，也不伪造一句不存在的引文。空正文、缺少解释、无效引文、unknown 都不能据此通过。正文或约束身份变化即失效。它只适用于禁止事件的 met，不能支持正向事件或任何正史新增事实。原始模型结论及全文核查范围保存在审计账本。

恢复检查点随成功阶段原子推进：通过正文审校后，抽取失败只恢复 FINAL_VALIDATED，不重跑初稿和审校；修订轮数与已用调用不清零。模型调用的预算、网络、权限和结构异常以原 AppError 透传，不伪装成语义 unknown。正史基版本过期时清除恢复入口，要求新的剧情请求，不能静默重基。

抽取阶段使用 ExtractionProposal：narrative_open_questions 是有正文引文的未解悬念，不要求揭晓；critical_unknowns 必须标为 memory_evidence_ambiguity 并引用实际 character_state/canon_fact 写入。只有相关操作的全部命题获得独立核查支持和回执时，才解除该操作的证据歧义；未通过、未覆盖、无回执及旧无类型未知项继续阻断。该解除不回答剧情谜底。连续性旁注的事实和状态从已验证操作的正文证据生成，保留梦境/传闻等认知标签，不复用未核查的模型旁注；旁注总长有限，不注水。

命题ID由规范化完整 ClaimV3（排除ID本身）的内容哈希生成，不再用每次抽取从1开始的序号充当全局身份。初次提案和修复提案的不同命题不会覆盖彼此的 expected hash；相同命题稳定复用ID，同一操作内重复命题只核查一次。角色、值、类型或时间改变会改变命题ID和hash；回执仍须匹配正文、书、任务、请求、提示和依赖。

审校状态只做完整枚举映射，`unfixed`/`unresolved` 归为 open，不因含有 fixed/resolved 子串被判已解决。未知枚举仍为 unknown。如果关键维度判 fail，但其具体发现标为 unknown，合并报告保留能够定位的引文作为修订目标；这不把 unknown 改成通过。修订后仍需对完整候选重新检查，最多两轮，原始报告和版本均保留。

剧情词面预检即使返回unmet，也只是候选；合并层以逐项、可定位或有完整正文缺席范围的独立plot_verify结果判定。禁止剧情不会再重复成为impact_verify的候选，高影响事件单独逐事件核查。impact_verify.v2区分authorized（实际事件获许可/属于自主权）、denied（实际事件不获许可）、not_applicable（该候选事件明确未在现实发生）和unknown。未发生结论绑定候选ID、正文哈希及全文范围，要求非空正文和理由，错误引文不能转作未发生；它不生成授权，更不新增正史事实。正文变化或候选身份变化必须重验。缺覆盖的程序高影响候选不能被一个笼统authorization pass清除。

关键维度unknown会以check阶段CRITICAL_UNKNOWN暂停，保留候选、报告及DRAFTED恢复点，不消耗正文修订轮次；它不同于有证据的明确冲突。确定性格式错误仍由程序裁决；实际未满足的剧情约束和被禁止的事件都须带具体定位，进入有限修订。

Provider 在判定 finish_reason 失败前先归一化服务端用量；截断、过滤或空输出记录实际已发送上限、模型、终止原因和服务端返回的 token 用量。未返回用量的超时保留空值，不当作零。诊断不保存请求头、密钥或隐藏思考内容。更改输出上限需显式配置并重新取得相应资格，不能只改报告上的预算。
