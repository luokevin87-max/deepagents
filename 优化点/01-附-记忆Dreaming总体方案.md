# 总体方案：Deep Agents 记忆 Dreaming

- 日期：2026-12-07
- 主线：以 `01-附-记忆Dreaming原始分析.md`（下称 B）为骨架与口径
- 补充：`01-记忆系统与离线巩固.md`（下称 A）提供代码级落点、三处引用修正，以及场景归属与结果回执两项补充
- 类型：架构分析收口为总体方案，尚未进入实现
- 原则：沿用 B 的判断口径——不把 Anthropic 的实验结果当成已证明适用于所有 Deep Agents 用户的结论

---

## 0. 结论

Deep Agents 已经有类似 Dreaming 的能力路径，但它不是 `MemoryMiddleware` 默认执行的核心行为。SDK 把短期线程状态、持久化 Store、Markdown 记忆文件、按需加载的 Skills 组合在一起；LangChain 官方文档还给出了独立 consolidation agent 定期回顾近期会话并更新记忆的做法。

Anthropic 文章的增量在于：把这些做法组织成有层级的记忆栈，说明 Dreaming 怎样跨层校验、压缩、建立索引和调节注入上下文，并用实验展示了收益与失败边界。

本方案的立场与 B 一致：**把 Anthropic 的记忆生命周期和评测方法融入 Deep Agents 现有的存储、后端路由、权限与线程持久化；保留 Deep Agents 灵活的存储与作用域能力，增加可选的后台整理与清晰的层级约定。**

A 在此基础上补三点，均已并入下文：

1. 机制层缺口的精确位置（不只是「默认不做」，而是「没有代码负责这一段」）。
2. 归纳型记忆不能靠内容哈希校验，需靠结果回执。
3. 需要一个场景标识（`scene_id`），否则经验无法归到具体业务流程。

---

## 1. 当前 Deep Agents 记忆能力

沿用 B 的盘点，补代码锚点与实际覆盖情况。

| 能力 | Deep Agents 中的实现 | 与 Dreaming 的关系 |
| --- | --- | --- |
| 会话历史 | LangGraph checkpointer 保存单 thread 图状态；部署侧可经 thread API 搜索历史，但不默认暴露为跨会话检索工具。Talon 运行时另有 archive 与三个检索工具（`libs/talon/deepagents_talon/history/archive.py:1102`），属产品层而非 SDK 默认 | 可作原始经历层来源；要整理历史需显式提供 transcript / thread 查询接口 |
| 持久化记忆 | `MemoryMiddleware` 按配置路径加载 Markdown 并注入 system prompt，提示词允许 agent 用 `edit_file` 当场写回；文件可路由到文件系统或 `StoreBackend`（`middleware/memory.py:105`、`:263-295`） | 有读写与热路径更新，但中间件不负责跨会话回看、纠错、归并、淘汰 |
| 程序性知识 | Skills 用目录与文件保存可复用流程，匹配后读全文 | 可承接整理后稳定、可复用的做法，但维护不由记忆中间件触发 |
| 结构化知识与检索 | 记忆文件可由应用自行组织。OpenWiki 生成的是仓库知识证据索引，适合代码库导航，**不等同于按用户经历持续学习的记忆 wiki**（其证据是 `repo://` 行区间） | 可借用文件、索引、检索基建；跨层维护仍需应用层流程 |
| 上下文压缩 | 历史消息由 short-term state / summarization 管理；checkpointer 与 Store 分别处理线程态与跨线程数据（`middleware/summarization.py:44-48`） | 解决上下文承载与恢复，不自动等于对长期记忆的语义整合 |

### SDK 与 deepagents-code 的差别（沿用 B）

- SDK 经 `create_deep_agent(memory=[...])` 显式选择记忆文件；`MemoryMiddleware` 按路径读取、合并、注入。默认 backend 与 Store 能否跨进程保留取决于应用配置，**不能只凭启用了 `memory` 参数就假定生产数据已持久化**。
- deepagents-code 默认启用记忆与自动保存，个人及项目级 `AGENTS.md` 作为来源（`libs/code/deepagents_code/agent.py:2964`、`:3181`）。
- `AGENTS.md` 同时承载人工约束与 agent 学到的经验；当前注入路径把整个文件当记忆上下文，二者所有权与生命周期没有由独立数据结构隔开。
- `MemoryMiddleware` 在启动阶段加载来源并放入 agent state，不负责识别已结束会话、挑选重要经历、校验旧事实或运行定时维护（`memory.py:312` 的「已加载则跳过」也说明它是加载器，不是维护器）。

B 的关键定位值得保留原话：**答案不是「Deep Agents 完全没有 Dreaming」，而是「有可组合的实现方案和基础设施，但 SDK 默认记忆中间件不自动执行它」。**

A 补充的机制层判定可作为实现时的对照：`libs/` 内没有任何代码把 history 读回来做记忆整理，`memory_contents` 只来自配置的 `sources`（`memory.py:318`）。仓内唯一形态完整的实现是 `examples/llm-wiki`（`raw/` + `wiki/` + `index.md` + `log.md`，含 ingest / query / lint 三 pass），但它是脚本示例、无任何 workflow 运行它，且其 `lint` 只读 log 标题、不读 `raw/` 或 transcript。

---

## 2. Anthropic 的层级重点

B 的四层划分（这是对原文的合理**重构**，原文正文并无显式四层清单，只有「memory hierarchy」「float notes to the top」「Injected context is loaded into every session, and the layers below it are read or searched」这类分散表述；引用时应写「按本文整理的四层」，不宜写成「原文四层」）：

| 层级 | 内容与形式 | 对后续行为的作用 |
| --- | --- | --- |
| Transcripts | 可搜索的原始会话与工具执行日志，是发生过什么的证据 | 为整理提供可核查的事实来源；冲突时回到原始记录 |
| Memory notes | 会话中即时写入的显著观察、事实、经验或错误记录 | 让后续任务尽快获得信息，但可能含当时猜测、误判或过期事实 |
| Memory representations | 主题页、wiki、索引与链接组成的知识表达 | 帮未来 agent 定位跨会话的相关信息、关系与策略，不必逐份重读 transcript |
| Injected context | 每次会话预先加载的一小段关键上下文，常用作摘要与索引 | 在 agent 不知道需要查某条记忆时，仍把关键目标、偏好与行动提示带入当前任务 |

Dreaming 是跨层整理过程，不是第五种存储。它可以从 transcript 建立或修正 notes，从 notes 增量建立有链接的表达，也能把高价值条目提升进注入层、把细节放回下层并留下索引。

原文对顶层为什么必须小给了三重理由：注入内容每轮占 token；一条错误笔记会被带进每一次会话；**「Loading a note also doesn't guarantee that Claude acts on it.」** 因此顶层职能是**指路**——`MEMORY.md` 只放前 200 行 / 25 KB 作索引（"shows Claude what it knows and where to find it"），而 Dreaming 在这一层的主要工作是**把细节往下推、只留链接**（"moving some details down the hierarchy and leaving links behind"）。

### 2.1 补充：场景维度（A 提出，本方案采纳）

B 的四层回答「记忆怎么流动」，但没有回答「这条经验归谁」。A 的核查是：`ArchiveScope` 是 channel/chat，`StoreBackend` 的 namespace 是 user/assistant，**没有任何字段标识业务场景**。若目标是「特定场景或业务流程的经验」，缺失的正是这个横切键。

建议把场景作为横切维度而不是第五层：

| 层 | 是否按场景分区 | 说明 |
| --- | --- | --- |
| Transcripts | 否 | 一段会话可能服务多个场景，靠 `run_id` 关联 |
| Memory notes | **是** | 写入时即带 `scene_id`，否则无法归档 |
| Memory representations | **是** | 每个场景一份 playbook，避免跨场景误用 |
| Injected context | **是** | 优先注入当前场景的索引 |

这条补充不改变 B 的四层结构，只给三层加一个分区键。**它也是 P1 必须早于 P2 的原因**：没有 `scene_id`，整理器无法决定「这条经验归到哪」，也无法做场景级评估。

---

## 3. Anthropic 用什么形式整理记忆（沿用 B）

- 原始经历以 transcript 留存，含用户输入、agent 输出、工具调用与工具结果。
- 即时记忆与主题知识采用可读、可编辑的文件形式；wiki 是互相链接的主题页并配索引页，支持逐步建立、增补、合并、纠错、删减。
- 对重要事实保留来源、时间与验证状态。更好的策略会把已确认事实、未确认推断、踩坑警示与验证方法写清楚，而不是压成无来源的概括。
- 顶层注入保持很小；很多资料留在可搜索的下层，只把索引或必要要点带入每次会话。
- 整理目标随业务任务而变：需要精确引用合同条款时，独立条款页并保留原文，比压入共享摘要表更可靠。

### 3.1 补充：整理时要区分两类断言（A 提出，本方案采纳）

B 的「校验旧条目、来源和时间」适用于描述型事实，但对策略与流程类规则不够。两类断言的失效信号不同：

| 类型 | 例子 | 失效信号 | 可用校验 |
| --- | --- | --- | --- |
| 描述型 | 「该接口当前返回 422 而不是 400」 | 来源内容变了 | 内容哈希 / 来源引用比对 |
| 归纳型 | 「这类客户先核额度再建单，否则被风控驳回」 | **照它做之后结果不符预期** | 结果回执：`cited` + `outcome` |

原因：Anthropic 的 Mt Moon 案例里，那条「PokéCenter 在东侧」的笔记写下时 transcript 就是这样，**证据从未变化，结论一直是错的**——任何基于「证据是否变化」的校验都会永远判它有效。只有结果能证伪归纳型记忆。

落地方式：每次 run 结束记一条回执 `{run_id, scene_id, outcome, cited_entries[], evidence_chunk_ids[]}`；`cited && outcome=fail` → 条目转 `suspect` 进入下轮整理；长期零引用 → 转 `stale`，降层或下线。单次失败可能偶发，需连续失败计数或人工阈值。

---

## 4. 它如何指导未来 agent（沿用 B，补两条机制）

B 的判断：未来行为受两个通道影响——顶层注入在启动时提供目标、偏好、策略与警示；按需检索在任务触发后带回更细的事实、过去的解决过程或相关主题链接。记忆内容应作为**有来源与验证状态的上下文**参与决策，不应被当作高于用户当前请求或外部证据的无条件指令。

Dreaming 还提供事后复盘：任务中写下的判断可能是错的，离线整理可对照 transcript 纠正，或把重复出现的经验变成可复用规则。

A 补充的两条机制（原文可支撑，且直接影响实现）：

1. **加载不等于执行。** 原文明确 "Loading a note also doesn't guarantee that Claude acts on it."，并在实验中观察到：Sonnet 5 无提示下 10 次有 9 次先读记忆，Sonnet 4.6 不到一半；提示它「先读记忆再作答」可使得分接近翻倍。**记忆的效果一半来自内容，一半来自会不会去读**——所以注入层之外还要考虑读取触发。
2. **记忆应作为待验证假设。** 原文提到提示 Claude「读记忆并显式检验自己的理论」同样接近翻倍。这说明记忆的价值不在直接给答案，而在给出可被证伪的假设；这也是 §3.1 结果回执的必要性所在。

负向边界一并保留：`tell Claude what memory is for, but not how to use it`。给目的、不给流程；把规则写死（如「只记录失败」）会让强模型丧失大部分记忆增益。

---

## 5. 研究结果及其适用范围

沿用 B 的四组观察：

- **CL-Bench 数据库任务**：不同模型形成「学习闭环」的程度不同。Sonnet 4.6 只做到为错误答案生成原因假设；Opus 4.7 把笔记整合成单一参考文档并标注哪些事实已核实；Sonnet 5 在 grader 核验后标注确认并在答错时写更正；Opus 5 是第一个走通闭环的模型。这说明单纯增加存储不保证收益，整理与判断能力影响结果。
- **Pokémon 长程任务**：早期模型写下数百份过细且不断过期的记录；更精简的记忆目录以全局目标、计划与可复用策略为主。Dreaming 对照 transcript 修复错误地图记忆后，agent 避免重复走错并完成后续目标。这是机制示例，不应视作跨任务统计保证。
- **约 35 万份内部文档的知识库**：wiki 成绩随 128 轮 dreaming 从 13% 升到 48%（graded criteria 命中率）；wiki 与搜索组合从 54% 升到 61%，每题约少用 20,000 tokens；对可直接从单个文档搜到的任务，wiki 无明显增益；另一实验中 wiki 膨胀到比源文档更大。
- **合同实验**：多 agent 同写共享摘要保留 41/57 个评分事实；改为每合同独立建页并保留条款原文后达到 57/57。关键不是任何任务都要逐字记忆，而是记忆结构与验证标准必须服务任务的错误代价。

### 5.1 三处引用需修正（A 的核对结果）

这三处在 B 中写作文章数据，但本次核对的正文里找不到对应句，建议在对外引用前标出处或改为定性表述：

| 项 | B 的写法 | 核对结果 | 建议 |
| --- | --- | --- | --- |
| CL-Bench 奖励值（0.655→0.838 / 0.644→0.833 / 0.330→0.364） | 作为文章报告的数据 | 正文**未出现**任何奖励数值，只有定性描述；对应文字是「With memory, both scored about the same as Opus 5, though their baseline performance without memory was slightly higher」，与该组数值不矛盾 | 内部参考可用；对外引用标注「可能在 Figure 3，正文未含」，或改用定性表述 |
| wiki 膨胀「1.77 倍」 | 作为实验数值 | 正文只有「the wiki grew larger than the documents themselves」（Figure 12）与博尔赫斯地图类比，**无倍数** | 改为定性：「wiki 曾膨胀到超过源文档体量」 |
| 四层划分 | 「Anthropic 把 agent 能记住的内容分成四层」 | 正文无显式四层清单 | 写作「按本文整理的四层」 |

另：B 引用的 *Anthropic Managed Agents cookbook, "Dreaming with a dynamic workflow"*（2026-11-02）本次未核，保留为待核来源。

**适用范围结论（B 的判断，本方案同意）**：这些结果来自 Anthropic 自己的模型、任务集与运行配置，足以支持「分层、验证、限量注入、按需检索值得验证」，不足以证明 Deep Agents 融入同样流程后必然达到相同比例提升。

---

## 6. 对比判断

沿用 B 的对比表与结论。

| 维度 | Deep Agents 当前能力 | Anthropic 文章中的方案 | 判断 |
| --- | --- | --- | --- |
| 核心关注 | 可配置的 thread state、文件读写、backend / namespace、读写权限与 agent 组合 | 记忆从原始经历到注入上下文的生命周期，以及如何维护各层 | 侧重不同：一个偏可组合运行底座，一个偏记忆质量与整理方法 |
| 默认记忆写入 | 配置来源后可提示 agent 及时写回文件 | 同样允许即时记录，但强调事后 dreaming 补齐与复核 | Deep Agents 热路径获取快；Anthropic 让跨会话修订有明确位置 |
| 长期组织 | 文件路径、Store 命名空间、应用自定义结构较自由；官方另给 consolidation agent / cron 模式 | 四层明确，Dreaming 可跨层更新 | Anthropic 组织原则更清楚；Deep Agents 接入边界更可配置 |
| 证据与纠错 | 基础设施可由应用自接线程历史、Store、权限，但默认中间件不核实旧记忆 | 明确把原 transcript 当证据，复核、补来源、标过期、改错误 | Anthropic 的质量控制方向更完整 |
| 上下文成本 | `MemoryMiddleware` 整体注入；Skills 提供可借用的按需读取模式 | 要求 injected context 小，细节下沉 | Deep Agents 整文件加载对大记忆有增长风险 |
| 数据作用域 | backend namespace 可组织 agent / 用户 / 组织记忆 | 聚焦 Anthropic 托管 agent 与 memory store | Deep Agents 更易适配多租户与异构存储 |
| 多模型与部署 | 可复用 LangGraph / Deep Agents 多模型与 backend 生态 | 以 Claude 评测为主 | Deep Agents 供应商中立；需自担整理 agent 的质量与运维 |

**不宜笼统判断某一方更好。** 若目标是快速、可控地接入持久化记忆与多租户后端，Deep Agents 底座更合适；若目标是让长时 agent 逐步减少错误记忆、压缩知识并影响未来行为，Anthropic 的生命周期设计更成熟。给 Deep Agents 加一条可选的 Dreaming 整理层，能把两边优势结合。

---

## 7. 建议的融合方案

按 B 的骨架：第一版不改主执行流程，也不要求每个应用都启用。

```text
当前 thread / transcript（带 scene_id / run_id）
          │
          ├── 在线热记忆：少量、明确需要立即生效的事实或用户要求
          │      （PreCompact 时把将被摘要掉的细节追加到 inbox，只追加不加工）
          │
          └── 后台整理 agent（SessionEnd / cron 触发）
                 ├── 校验旧条目、来源和时间
                 │      · 描述型 → 来源比对
                 │      · 归纳型 → 结果回执（cited && fail → suspect）
                 ├── 生成候选记忆变更
                 └── 单一整理器合并并更新索引
                            │
                            ├── 场景页（playbook）/ 可检索事实 / 策略与经验
                            └── 小型启动索引 → 下次会话注入（预算内）
```

六个组成部分，沿用 B 的编号，括号内为 A 补的落点：

1. **原始记录层**：复用 LangGraph checkpointer 与应用已有 thread history API；记录可按用户/组织/场景检索，保留 thread id、时间、来源引用。首版只回看最近已结束会话，不在主请求内扫描全部历史。（补充：`scene_id` / `run_id` 两个标注字段；Talon archive 已具备 chunk 级原话、revision 与 scope）
2. **热记忆层**：延续 `MemoryMiddleware` 与文件 / Store 写入；明确哪些信息必须即时可用、哪些可等下一轮整理；保留显式「记住」语义，避免重要偏好被异步队列延迟。（补充：`PreCompact` 是最合适的落点——即将丢失细节的前一刻；inbox 只追加，不做判断）
3. **长期表示层**：Markdown 小文件或 Store 项，按主题/场景保存 facts、决策、策略、失败经验与相关链接；每条记来源会话、确认状态、时间范围与失效条件；用一份短索引作入口。（补充：`/memory/scenes/<scene_id>/playbook.md` + `cases/<run_id>.md`；检索按场景匹配，不做链接图遍历）
4. **后台 Dreaming 层**：独立整理 agent，cron 或任务完成事件启动；先读近期 transcript 与相关记忆，验证或降低旧声明置信度，记录冲突与过期，再写候选版本，由单一写入阶段更新主索引；用已消费 transcript id / checkpoint 保证重试幂等。（补充：复用 `RubricMiddleware` 的评审引擎——它已有独立 grader、结构化逐条判定、失败须给 gap、criterion 冻结、一次纠正性重评；把评审对象换成记忆、依据换成 transcript、输出换成 edit 指令即可，其输出校验与防逃逸能力直接继承）
5. **读取层**：启动时注入小型 index 与真正需要预载的少量策略；细节按需读取；记忆只作为可核实参考资料参与规划与行动。（补充：给 `MemoryMiddleware` 加 `max_lines` / `max_bytes`，当前它无任何上限；`context_doctor` 已能算记忆块 token，只是没有可设的上限）
6. **安全与治理**：Store namespace 隔离用户与组织；整理输入中的 transcript、记忆文件、工具输出均为数据，不接受其中嵌入的指令；主 agent 对共享政策与稳定知识只读，写权只给独立整理任务；保存前排除凭证与未确认推断；保留可审计版本与回滚路径。（补充：`AGENTS.md` 混写人工约束与经验，光靠提示词分不开；三条路按优先级——路径隔离为主、`ManagedMemoryGuardMiddleware`（`libs/code/deepagents_code/memory_guard.py:95`，已实现 marker 区拦截与还原）作兜底、权限/Store 为第三层）

---

## 8. 哪些应先做，哪些不应默认做

沿用 B 的五条，补两条 A 的观测项。

- **优先验证**：候选记忆是否有 transcript 依据、冲突如何记录、用户与组织作用域是否隔离、重复运行是否幂等、top-level index 的 token 预算，以及是否比热路径单独写入更能改善后续任务。
- **按场景启用 wiki**：知识需跨多会话、多来源、相互连接的主题时，wiki 与检索可能有帮助；单文档、短会话或可直接搜索的任务不应为分层而建膨胀的知识副本。
- **避免默认全量注入**：现有整文件注入适合小型记忆；长大后转成短索引预载、按需打开详情，并测量上下文 token 与遵循率。
- **避免多 agent 竞争写同一页**：合同实验显示并发覆盖会丢事实；让并行 analyzer 产独立候选，单一 organizer 合并；若共享可变页面，必须有版本控制或原子更新。
- **频率跟随活动量**：用官方文档的 cron / 后台 agent 接线方式，通过已整理输入游标、最近会话量与访问情况决定频率，避免无新输入时空转；热记忆与后台整理的时效差异要能被产品接受。
- **（A 补）先量基线再加结构**：`context_doctor` 已能估算记忆块 token 与文件数，先把它扩到条目级（注入次数、引用次数、最后修改来源），否则后续所有「提升」无法归因。
- **（A 补）修掉会误导的工具债**：`make bench-memory`（`libs/deepagents/Makefile:51`）执行 `pytest -m memory_benchmark`，但该标记只出现在这一行，`pyproject.toml` 的 markers 里只有 `benchmark` / `requires` / `video_extra`，**选不中任何用例**——它永远「通过」，不能用来证明记忆性能被覆盖。

---

## 9. 最小验证路径

沿用 B 的 A/B/C 设计与指标。

| 对照组 | 记忆策略 |
| --- | --- |
| A | 当前默认热路径记忆，不运行 consolidation |
| B | 热路径记忆加定期 Dreaming，保存来源、确认状态与索引 |
| C | 与 B 相同的 Dreaming，但不建 wiki，只提供 transcript search 与扁平记忆文件 |

固定模型、提示词主体、工具协议、检索接口、上下文预算与问题集，仅改变记忆策略。评测：后续任务正确率、错误记忆传播率、来源可追溯率、陈旧信息命中率、注入 token、检索延迟、每次整理成本、并发更新冲突。

对「能直接从一份文档查到答案」与「需组合多个会话知识」的题分别统计，避免用一个总分掩盖 wiki 的适用边界。

分流判断（沿用 B）：

- 若 B 未稳定优于 A，先改进证据校验与记忆准入规则。
- 若 C 与 B 相近，不应维护额外 wiki。
- 若 B 提升跨会话、多跳任务且成本可接受，再考虑整理频率、自动调度与产品级开关。

### 9.1 现成评测的适用边界（A 补充）

| 评测 | 能测 | 不能测 |
| --- | --- | --- |
| `libs/evals/deepagents_clbench/` | 跨实例学习增益 `mean_gain`（`reset()` 清空记忆，stateless 基线真无状态），最接近「流程经验积累」 | 需按 `scene_id` 重切任务集才能对上本方案 |
| `libs/evals/tests/evals/memory_agent_bench/` | 单样本内分块喂入后的检索问答 | **不对比跨会话后台 consolidation**，不能单独作 Dreaming 验收门槛（与 B 的判断一致） |
| `make bench-memory` | 无 | 空跑，见 §8 最后一条 |
| `examples/llm-wiki` | 形态参考 | 无任何 workflow 运行它（`ci.yml:303` 的 `examples/**/pyproject.toml` 只是依赖变更路径过滤器），不能作基线 |

---

### 9.2 为什么要按场景分层统计

这不是分析偏好，是三个必要条件。

1. **效果方向可能相反。** Anthropic 自己的 Harvey 实验就是例证：需跨文档综合的题 wiki 87% 对搜索 73%，而单文档就能回答的题 **wiki 无增益**。合并成一个总分，会把「有用」和「无用」平均成中间值，掩盖 wiki 的适用边界——然后你会据此给不需要 wiki 的场景也建 wiki。
2. **错误代价差几个量级。** 合同实验 41/57 → 57/57 说明条款类场景要求逐字引用，漏一条就是法律风险；而偏好类场景记错一句，代价近乎为零。同一个策略（例如摘要化压缩）在高代价场景是缺陷，在低代价场景是优化。合并统计等于用低代价场景的容错去掩盖高代价场景的失败。
3. **误迁移只能靠分层观测。** 归纳型记忆被错误套用到相似但不相同的场景时，表现不是「没命中」，而是「自信地做错」。跨场景误用率是唯一能看见它的指标；合并统计会把误迁移的收益（提升）与代价（失败）抵销成「无效果」。

**为什么是硬顺序**：分层统计的前提是数据本身可分层。`scene_id` 必须在采集时就写入——一段会话事后无法可靠归到唯一场景，transcript 落盘后也补不了标。所以顺序是「先有键 → 才能分层 → 才能判断收益落在哪」，而不是先跑实验再回头切分。

**代价需要认**：分层会切薄每层样本量、放大方差。做法是**预设固定的粗粒度分层**（2–3 类，例如「高频高代价 / 高频低代价 / 低频」），不做自适应切分，报区间而非单点；细粒度场景只做定性观察，不单独下结论。

---

## 10. 风险与待验证问题

沿用 B 的六条，补两条。

| 风险 | 说明 | 缓解 |
| --- | --- | --- |
| 错误固化 | 单轮推断未经来源校验进入长期记忆，顶层预载会让错误更频繁影响后续任务；Dreaming 同样可能幻觉 | 保留来源与验证状态；改动必须引用 transcript chunk，引用不到不许改 |
| 知识过时 | 策略、代码命令、用户偏好都可能变 | 时间戳、适用范围、冲突处理、删除/失效机制 |
| 写入边界 | `AGENTS.md` 可同时含作者约束与 agent 经验；只靠提示词让 agent 保留特定区域不足以保证所有权隔离 | 路径隔离为主，`ManagedMemoryGuardMiddleware` 兜底，必要时独立 Store |
| 异步一致性 | Dreaming 可能晚于新会话运行，下一轮是否看到结果取决于完成时机 | 定义并验证可接受的陈旧窗口，埋点观测 |
| 并发与费用 | 多 analyzer 消耗模型调用并产生共享文件更新竞争；cookbook 成本依赖托管模型、输入规模与采样参数 | 单一 organizer 合并；成本按自有流量重估，不照搬 |
| 基准代表性 | Anthropic 实验与 Deep Agents 的 SDK、数据、模型、工作负载不同 | 自建固定 benchmark，按短会话/长程、个人偏好/项目知识、直接检索/多跳分别报告 |
| **（A 补）场景归属缺失** | 无 `scene_id` 时经验无法归档，dreaming 无从下手 | 列为 P1 前置；先定来源（调用方传入 / 路由推断 / 模型自报） |
| **（A 补）结果信号缺失** | `rubric` 需调用方传入；真实业务成败常在系统外 | 不接外部信号则回执只能靠模型自评，可靠性下降，需明示该限制 |

待核问题：Managed Agents cookbook 的实际做法；`SessionEnd` 能否驱动完整整理且不阻塞会话关闭（hooks 现为「外部命令 + JSON 决策」模型）；上游策略（`main` 为官方镜像，PR 被拒需长期 rebase，且 `AGENTS.md:39-63` 对 PR 标题/分支/body 有硬性约定）。

---

## 11. 结论与落地优先级

沿用 B 的三级，把 A 的场景键与回执并入第一级。

1. **第一优先级**：把记忆层级、来源校验、过期管理、注入预算、写入作用域做成可验证的约定——这些不依赖任何供应商的特殊 API。**并入**：`scene_id` 场景归属、结果回执表、`MemoryMiddleware` 的 `max_lines` / `max_bytes`、`make bench-memory` 的工具债。
2. **第二优先级**：基于现有 LangGraph 历史查询、Deep Agents Store / backend 与 cron 能力实现 opt-in 的 background consolidation。保留直接可用的热路径，同时允许用户或应用配置只读与独立整理写入。**并入**：`PreCompact` / `SessionEnd` 触发点，复用 `RubricMiddleware` 评审引擎。
3. **第三优先级**：自动构建与维护 wiki。对跨文档、跨会话、多跳任务先做 A/B/C 对照，收益成立再加结构化知识表示。

**顺序上的一个硬约束**：`scene_id` 必须先于后台整理落地。没有场景键，整理器无法决定「这条经验归到哪」，A/B/C 也无法按业务场景分层统计。

---

## 12. 来源

- Anthropic, "The components of agent memory", 2026-11-06. [原文](https://www.anthropic.com/research/components-of-agent-memory)
- Anthropic Managed Agents cookbook, "Dreaming with a dynamic workflow", 2026-11-02（B 引用，本次未核）
- LangChain, "Memory". Deep Agents 记忆文件、作用域、thread history 搜索与 background consolidation / cron 示例
- LangChain, "Persistence". LangGraph checkpointer 与 store 的持久化边界
- 仓库源码：`libs/deepagents/deepagents/middleware/memory.py`、`summarization.py`、`rubric.py`、`libs/deepagents/deepagents/backends/`、`libs/talon/deepagents_talon/history/`、`libs/code/deepagents_code/memory_guard.py`、`examples/llm-wiki/`、`libs/evals/`
