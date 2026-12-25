# Deep Agents 记忆 Dreaming 优化点

- 日期：2026-12-07
- 范围：当前仓库中的 Deep Agents SDK、deepagents-code，以及 LangChain 官方记忆文档；对照 Anthropic 于 2026-11-06 发布的《The components of agent memory》
- 类型：架构分析与候选优化方向，尚未进入实现

## 结论

Deep Agents 已经有类似 Dreaming 的能力路径，但它不是 `MemoryMiddleware` 默认执行的核心行为。SDK 将短期线程状态、持久化 Store、Markdown 记忆文件、按需加载的 Skills 等能力组合起来；LangChain 官方文档还给出了独立 consolidation agent 定期回顾近期会话并更新记忆的做法。Anthropic 文章的增量在于把这些做法明确组织成四层记忆栈，解释 Dreaming 怎样跨层校验、压缩、建立索引和调节注入上下文，并用实验展示了收益与失败边界。

建议把 Anthropic 的记忆生命周期和评测方法融入 Deep Agents 现有的存储、后端路由、权限及线程持久化中。保留 Deep Agents 灵活的存储和作用域能力，增加可选的后台整理与清晰的层级约定；不要把 Anthropic 的结果当成已经证明适用于所有 Deep Agents 用户的结论。

## 当前 Deep Agents 记忆能力

本地代码和官方文档体现出以下几类能力。

| 能力 | Deep Agents 中的实现 | 与 Dreaming 的关系 |
| --- | --- | --- |
| 会话历史 | LangGraph checkpointer 保存单个 thread 的图状态。部署侧也可通过 thread API 搜索历史会话，但 SDK 并未默认把所有历史线程暴露为跨会话检索工具。 | 可作为原始经历层的来源；若想整理历史，需要显式提供 transcript / thread 查询接口。 |
| 持久化记忆 | `MemoryMiddleware` 从配置的文件路径加载 Markdown 内容，并注入 system prompt；提示词允许 agent 通过 `edit_file` 当场保存持久经验。SDK 支持将文件路由到文件系统或 `StoreBackend`。 | 有记忆读写和热路径更新，但中间件本身没有负责跨会话回看、纠错、归并和淘汰的后台整理循环。 |
| 程序性知识 | Skills 使用目录和文件保存可复用的任务流程，匹配后再读取完整内容。 | 可承接整理后稳定、可复用的做法，但 Skill 的维护不是默认由记忆中间件触发。 |
| 结构化知识与检索 | 记忆文件可以由应用自行组织。OpenWiki 生成的是仓库知识证据索引，适合代码库导航，不等同于按用户经历持续学习的个人记忆 wiki。 | 可借用文件、索引和检索基建；会话记忆的跨层维护仍需要应用层流程。 |
| 上下文压缩 | 对话状态中的历史消息由短期 state / summarization 管理；LangGraph checkpointer 与 Store 分别处理线程状态和跨线程数据。 | 解决上下文承载和恢复问题，不自动等同于对长期记忆进行语义整合。 |

### SDK 与 deepagents-code 的差别

- SDK 通过 `create_deep_agent(memory=[...])` 显式选择记忆文件。`MemoryMiddleware` 按配置路径读取内容、合并后注入 system prompt，提示词指导 agent 尽早把可复用经验写回文件。默认 `backend` 和持久化 Store 是否能跨进程保留，取决于应用如何配置，不能只凭启用了 `memory` 参数就假定生产数据已持久化。
- deepagents-code 默认启用记忆和自动保存，个人及项目级 `AGENTS.md` 会作为记忆来源。自动保存提示在交互模式下生效，也有无自动保存的只读提示路径。
- `AGENTS.md` 可以同时承载人为编写的项目约束和 agent 学到的偏好、纠错经验。当前注入路径将配置文件整体作为记忆上下文，二者的所有权和生命周期没有由独立数据结构天然隔开。
- `MemoryMiddleware` 在启动阶段加载来源，并把加载结果放入 agent state。它不负责识别已结束的会话、选取跨会话的重要经历、校验旧事实或运行定时维护任务。

关键实现可从以下位置追溯：`libs/deepagents/deepagents/middleware/memory.py` 中的 `MEMORY_SYSTEM_PROMPT`、`MemoryMiddleware.before_agent` / `abefore_agent` 和 `modify_request`；`libs/deepagents/deepagents/graph.py` 中的 `memory` 参数、`MemoryMiddleware` 组装及向 `create_agent` 转交 `checkpointer` / `store`；`libs/code/deepagents_code/agent.py` 中的 `enable_memory`、`memory_auto_save` 和用户 / 项目 `AGENTS.md` 来源配置。

LangChain 当前官方 Deep Agents 记忆指南已经将“background consolidation”列为可用架构模式：用另一个 Deep Agent 获取近期历史、抽取并合并记忆，再由 cron 按使用频率调度。这意味着答案不是“Deep Agents 完全没有 Dreaming”，而是“有可组合的实现方案和基础设施，但 SDK 默认记忆中间件不自动执行它”。[Deep Agents Memory 文档](https://docs.langchain.com/oss/python/deepagents/memory) [LangGraph Persistence 文档](https://docs.langchain.com/oss/python/langgraph/persistence)

## Anthropic 的层级重点

Anthropic 把 agent 能记住的内容分成四层。它们是功能和信息流的层次，不要求每层都对应一种单独的数据库产品。

| 层级 | 内容与形式 | 对后续行为的作用 |
| --- | --- | --- |
| Transcripts | 可搜索的原始会话和工具执行日志，是发生过什么的证据。 | 为未来整理提供可核查的事实来源；遇到不确定或冲突时可以回到原始记录。 |
| Memory notes | 会话中即时写入的显著观察、事实、经验或错误记录。 | 尽快让后续任务获得有用信息，但也可能包含当时猜测、误判或过期事实。 |
| Memory representations | 由主题页、wiki、索引和链接组成的知识表达。 | 帮助未来 agent 定位跨会话的相关信息、关系和策略，而不必逐份重读 transcript。 |
| Injected context | 每次会话预先加载的一小段关键上下文，常用作摘要和索引。 | 在 agent 不知道需要查找某条记忆时，仍能把关键目标、偏好和行动提示带入当前任务。 |

Dreaming 是跨层整理过程，不是第五种存储。它可以从 transcript 建立或修正 notes，从 notes 增量建立有链接的知识表达，也能把高价值条目提升进注入层、把细节放回下层并留下索引。原始记录提供回看证据，memory 提供快速可用性，representation 提供可扩展检索，injected context 则是在 token 预算内主动影响下一次行为。[Anthropic 原文](https://www.anthropic.com/research/components-of-agent-memory)

这里的记忆不是模型参数更新，也不只是单轮对话摘要。一个被验证的规则会隐含预测“未来 agent 还会用到它”。因此，好的记忆不在于记录得多，而在于记录能改变未来任务表现、可以定位来源并能及时修正的内容。

### Anthropic 用什么形式整理记忆

- 原始经历以 transcript 留存，包含用户输入、agent 输出、工具调用和工具结果。
- 即时记忆和主题知识采用可读、可编辑的文件形式。文中 wiki 是互相链接的主题页面，并配有索引页，支持按主题逐步建立、增补、合并、纠错和删减。
- 对重要事实保留来源、时间和验证状态。实验中更好的策略会把已确认事实、未确认推断、踩坑警示和如何验证写清楚，而不是把所有内容压缩成无来源的概括。
- 顶层注入内容保持很小。Anthropic 指出长指令文件会降低遵循度；很多资料应留在可搜索的下层，只把索引或确有必要的要点带进每次会话。
- 整理目标随业务任务而变。对于需要精确引用合同条款的任务，独立条款页和保留原文比把所有条款压入共享摘要表更可靠。

### 它如何指导未来 agent

未来行为受到两个通道影响。顶层注入在启动时提供目标、偏好、策略和必要的警示；按需检索则在特定任务触发后带回更详细的事实、过去的解决过程或相关主题链接。记忆里的内容应作为有来源和验证状态的上下文，帮助 agent 决策、计划和选择工具，不应被当作高于用户当前请求或外部可验证证据的无条件指令。

Dreaming 还提供“事后复盘”的机会。任务中写下的判断可能是错的，离线整理可以对照当时的 transcript 纠正错误，或将重复出现的经验变成未来任务可复用的规则。这样未来行为的改变建立在反思后的知识上，而不是单次对话里未经检验的猜测。

## 研究结果及其适用范围

Anthropic 在文章中报告了几类实验结果。

- 在 CL-Bench 数据库任务里，存储记忆后的奖励随模型和记忆质量变化。文章报告 Opus 5.5 从 0.655 到 0.838，Sonnet 5.5 从 0.644 到 0.833；Sonnet 4.6 只从 0.330 到 0.364。作者观察到，更强模型更能形成“发现错误、验证原因、写出未来规则”的闭环。这说明单纯增加存储不保证收益，整理和模型判断能力会影响结果。
- 在 Pokémon 长程任务的示例中，早期模型写下数百份过细且不断过期的记录；较精简的记忆目录以全局目标、计划和可复用策略为主。Dreaming 对照 transcript 修复错误地图记忆后，agent 避免重复走错并完成后续目标。这是机制示例，不应视作跨任务的统计保证。
- 在约 35 万份内部文档的知识库实验中，wiki 的评测成绩随着 128 轮 dreaming 增长，从 13% 提升到 48% 的评分标准命中率。wiki 与搜索组合后从 54% 提升到 61%，并报告每题约少用 20,000 tokens。对答案可直接从单个文档搜索到的任务，wiki 没有明显增益；另一个实验的 wiki 膨胀到源语料的 1.77 倍，说明结构化表示也可能变成重复副本。
- 在合同实验里，多个 agent 同写共享合同摘要时保留了 41/57 个评分事实。调整整理规则后，每个合同独立建页并保留条款原文，评分事实达到 57/57。这里的关键不是任何任务都要逐字记忆，而是记忆结构和验证标准必须服务于任务的错误代价。

这些结果来自 Anthropic 自己的模型、任务集和运行配置。它们足以支持“分层、验证、限量注入、按需检索值得验证”，不足以证明 Deep Agents 融入同样流程后必然达到相同比例的提升。[Anthropic 原文](https://www.anthropic.com/research/components-of-agent-memory)

## 对比：哪种更好

| 维度 | Deep Agents 当前能力 | Anthropic 文章中的方案 | 判断 |
| --- | --- | --- | --- |
| 核心关注 | 可配置的 thread state、文件读写、backend / namespace、读写权限和 agent 组合。 | 记忆信息从原始经历到注入上下文的生命周期，以及如何维护各层。 | 侧重点不同，一个偏可组合运行底座，一个偏记忆质量和整理方法。 |
| 默认记忆写入 | 配置来源后，可提示 agent 在任务中及时写回文件。 | 同样允许即时记录，但强调事后 dreaming 补齐和复核。 | Deep Agents 的热路径获取快；Anthropic 让跨会话修订有明确位置。 |
| 长期组织 | 文件路径、Store 命名空间和应用定义的数据结构较自由；官方文档另给 consolidation agent / cron 模式。 | Transcript、notes、linked wiki、注入索引四层明确，Dreaming 可跨层更新。 | Anthropic 的组织原则更清楚；Deep Agents 的接入边界更可配置。 |
| 证据和纠错 | 基础设施可由应用自行接入线程历史、Store 和权限，但默认 middleware 不负责核实旧记忆。 | 明确把原 transcript 当证据，复核、补充来源、标示过期、修正错误。 | Anthropic 文章给出的质量控制方向更完整。 |
| 上下文成本 | MemoryMiddleware 将来源内容整体注入；Skills 提供可借用的按需读取模式。 | 要求保持 injected context 小，详细知识下沉到可搜索页面。 | Deep Agents 当前整文件加载对大记忆有增长风险；按需 retrieval 可改善。 |
| 数据作用域 | 可用 backend namespace 组织 agent、用户或组织记忆，LangGraph checkpointer 与 store 分工明确。 | 文章和 Managed Agents cookbook 聚焦 Anthropic 托管 agent 与 memory store。 | Deep Agents 更容易适配多租户和不同存储基础设施。 |
| 多模型与部署 | 能复用 LangGraph / Deep Agents 的多模型和 backend 生态；后台整理由应用组装、触发和监控。 | 文章以 Claude 评测为主，cookbook 提供 Managed Agents dreaming 示例。 | Deep Agents 更具供应商中立性；需要自行承担整理 agent 的质量与运维。 |

不宜笼统判断某一方“更好”。若目标是快速、可控地接入持久化记忆和多租户后端，Deep Agents 底座更合适；若目标是让长时间运行的 agent 逐步减少错误记忆、压缩知识并影响未来行为，Anthropic 的生命周期设计更成熟。对 Deep Agents 做一条可选的 Dreaming 整理层，能把两边优势结合起来。

## 建议的融合方案

按现有 Deep Agents 基础设施增加一条可选择的记忆生命周期。第一版不需要改 agent 的主执行流程，也不要求每个应用都启用。

```text
当前 thread / transcript
          │
          ├── 在线热记忆：少量、明确需要立即生效的事实或用户要求
          │
          └── 后台整理 agent
                 ├── 校验旧条目、来源和时间
                 ├── 生成候选记忆变更
                 └── 单一整理器合并并更新索引
                            │
                            ├── 主题页 / 可检索事实 / 策略与经验
                            └── 小型启动索引 → 下次会话注入
```

建议拆成以下组成部分。

1. **原始记录层**：复用 LangGraph checkpointer 与应用已有 thread history API。记录可被整理任务按用户或组织作用域检索，并保留 thread id、时间和来源引用。首版可以只读回顾最近已结束的会话，不在主请求内扫描全部历史。
2. **热记忆层**：延续 `MemoryMiddleware` 和文件 / Store 写入。明确哪些信息必须即时可用，哪些可以等待下一轮 consolidation。保留显式“记住”语义，避免重要偏好被异步队列延迟。
3. **长期表示层**：使用 Markdown 小文件或 Store 项保存按主题分组的 facts、决策、策略、失败经验与相关链接。事实应记录来源会话、确认状态、时间范围和可能的失效条件。使用一份短索引作为入口，避免把完整知识库塞进每次 system prompt。
4. **后台 Dreaming 层**：提供一个独立整理 agent，通过 cron 或任务完成事件启动。先读取近期 transcript 和相关已有记忆，验证或降低旧声明的置信度，记录冲突和过期信息，之后写入候选版本并由单一写入阶段更新主索引。处理记录采用已消费 transcript id 或 checkpoint，保证重试不会重复应用同一批输入。
5. **读取层**：启动时注入小型 index 和真正需要预载的少量策略。细节通过文件检索、memory 工具或现有 retrieval 能力按需读取。记忆只作为可核实的参考资料参与规划和行动。
6. **安全与治理**：使用 Store namespace 隔离用户和组织范围。Dreaming 输入中的 transcript、记忆文件、工具输出均是数据，不接受其中嵌入的指令。主 agent 对共享政策和整理出的稳定知识可以只读，写权限只交给独立整理任务；保存前排除凭证、敏感信息和未经确认的用户推断。保留可审计版本与回滚路径。

### 哪些应先做，哪些不应默认做

- **优先验证**：候选记忆是否有 transcript 依据、冲突如何记录、用户和组织作用域是否隔离、重复运行是否幂等、top-level index 的 token 预算，以及是否比热路径单独写入更能改善后续任务。
- **按场景启用 wiki**：知识需要跨多个会话、多个来源和相互连接的主题时，wiki 与检索可能有帮助。单文档、短会话或可直接搜索的任务不应为了分层而建立膨胀的知识副本。
- **避免默认全量注入**：现有整文件注入适合小型记忆。长大后应转成短索引预载、按需打开详情，并测量上下文 token 和遵循率。
- **避免多 agent 竞争写同一页**：Anthropic 的合同实验显示并发覆盖会导致事实丢失。可让并行 analyzer 产生独立候选，再由单一 organizer 合并；若共享可变页面，则必须有版本控制或原子更新。
- **频率跟随活动量**：使用官方文档提供的 cron / 后台 agent 接线方式，并通过已整理输入游标、最近会话量和访问情况决定运行频率，避免无新输入时空转。热记忆与后台整理的时效差异要能被产品接受。

## 最小验证路径

先在现有 `libs/evals` 评测路径或一个受控记忆任务集构造同一批问题，比较三种配置：

| 对照组 | 记忆策略 |
| --- | --- |
| A | 当前默认热路径记忆，不运行 consolidation。 |
| B | 热路径记忆加定期 Dreaming，保存来源、确认状态与索引。 |
| C | 与 B 一样的 Dreaming，但不建 wiki，只提供 transcript search 和扁平记忆文件，用于识别结构化表示是否真的带来增量收益。 |

固定模型、提示词主体、工具协议、检索接口、上下文预算和问题集，仅改变记忆策略。评测后续任务的正确率、错误记忆传播率、来源可追溯率、陈旧信息命中率、注入 token、检索延迟、每次 consolidation 成本和并发更新冲突。对能直接从一份文档查到答案的题和需要组合多个会话知识的题分别统计，避免用一个总分掩盖 wiki 的适用边界。

若 B 未稳定优于 A，先改进证据校验和记忆准入规则；若 C 与 B 相近，不应维护额外 wiki；若 B 提升跨会话、多跳任务且成本可接受，再考虑整理频率、自动调度及产品级开关。现有 `libs/evals/tests/evals/memory_agent_bench/` 会在一个 benchmark 样本内先给 agent 上下文分块，再提问或通过文件工具检索，适合复用作记忆检索评测起点；它当前不对比跨会话后台 consolidation，因此不能单独作为 Dreaming 的验收门槛。

## 风险与待验证问题

- **错误固化**：单轮推断若未经来源校验就进入长期记忆，顶层预载会让错误更频繁地影响后续任务。Dreaming 同样可能产生幻觉，因此要保留来源和验证状态。
- **知识过时**：策略、代码命令、用户偏好都可能改变。记忆需要时间戳、适用范围、冲突处理和删除 / 失效机制。
- **写入边界**：当前 `AGENTS.md` 可同时包含项目作者约束与 agent 学到的经验。只靠提示词让 agent 保留文件里的特定区域并不足以保证所有权隔离；如要区分，应使用不同路径、权限或显式受控 Store。
- **异步一致性**：Dreaming 可能晚于新会话运行，下一轮是否看到整理结果取决于后台任务完成时机。需要定义并验证可接受的陈旧窗口。
- **并发与费用**：多个 analyzer 会消耗模型调用并产生共享文件更新竞争。官方 cookbook 报告的成本依赖 Anthropic 托管模型、输入规模和采样参数，不能直接当作其他模型或流量的成本估计。
- **基准代表性**：Anthropic 实验与 Deep Agents 的 SDK、数据、模型和工作负载不相同。需要自己的固定 benchmark，并分别报告短会话 / 长程任务、个人偏好 / 项目知识、直接检索 / 多跳综合结果。

## 结论与落地优先级

1. 第一优先级是把记忆层级、来源校验、过期管理、注入预算和写入作用域做成可验证的约定。这些不依赖任何供应商的特殊 API。
2. 第二优先级是基于现有 LangGraph 历史查询、Deep Agents Store / backend 和 cron 能力实现 opt-in 的 background consolidation。保留直接可用的热路径，同时允许用户或应用配置只读与独立整理写入。
3. 第三优先级才是自动构建和维护 wiki。对跨文档、跨会话、多跳任务先做 A/B/C 对照，收益成立再加结构化知识表示。

## 来源

- Anthropic, “The components of agent memory”, 2026-11-06. [原文](https://www.anthropic.com/research/components-of-agent-memory)
- Anthropic Managed Agents cookbook, “Dreaming with a dynamic workflow”, 2026-11-02. 说明 transcript analyzer、organizer、read-only memory store 与 nightly cron 示例。 [Cookbook](https://platform.claude.com/cookbook/managed-agents-cma-dreaming-with-a-dynamic-workflow)
- LangChain, “Memory”. Deep Agents 记忆文件、作用域、thread history 搜索与 background consolidation / cron 示例。 [官方文档](https://docs.langchain.com/oss/python/deepagents/memory)
- LangChain, “Persistence”. LangGraph checkpointer 与 store 的持久化边界。 [官方文档](https://docs.langchain.com/oss/python/langgraph/persistence)
- 仓库源码。`libs/deepagents/deepagents/middleware/memory.py`、`libs/deepagents/deepagents/graph.py`、`libs/code/deepagents_code/agent.py`。源码定位以本次检查的本地 checkout 为准。
