# 优化点

针对 `../deepagents` 仓库的改进提案集合。每个优化点一个文档，彼此独立可评审，但按 P0/P1/P2 排序。

## 收录标准

一个发现要成为「优化点」，必须同时满足：

1. **有代码证据** —— 能指到具体文件与行号，而不是"我觉得应该有"。
2. **有外部参照** —— 有论文/评测/成熟实现说明这件事值得做，避免自造需求。
3. **能落到扩展点** —— 现有架构里有明确的挂载位置（middleware / backend / hook / cron / eval），不需要重写核心。
4. **可验证** —— 能用仓库里已有的评测（`libs/evals/`）给出前后对比。

不满足第 3 条的想法记到「观察」而不是「优化点」。

## 清单

| 编号 | 主题 | 优先级 | 状态 | 核心结论 |
|---|---|---|---|---|
| 01 | [记忆系统与离线巩固](01-记忆系统与离线巩固.md) | P0 | 本期子项均已实现（OP-01.1、01.9~01.16 已合入 main：PR #19、#20、#23、#25、#28、#29） | deepagents 有两套成熟的**外部知识**整理机制（代码 wiki、文档知识 wiki），但**没有任何一处以业务场景为组织键沉淀智能体自己的运行时经验**。经验三要素（计划/过程/结果）分散三处且都不完整，场景键根本不存在。子项 OP-01.1、01.9 ~ 01.16 |
| 02 | [动态工作流后台 Run](02-动态工作流后台Run.md) | P1 | M1–M4 均已合入 main（PR #6、#9、#12/#13、#16） | 把 Claude Code 式动态工作流落到 deepagents：脚本一等对象 + 独立 thread 后台 run + 阶段契约。三个硬阻塞（多图注册 / `task` 依赖活 `ToolRuntime` / 事件与成本桥）与 M1–M4 落地顺序已定；M1 落脚本存储、meta 校验与 `run_workflow` 内核，M2 切后台运行并打通多图注册、`workflow_runner` 图与事件/成本桥，M3 落地运行前批准、面板按阶段分组（含未开始）与阶段级续跑，M4 已落地 `/workflow draft` 模型起草（名册注入 + 干跑 + 结构化回灌 + 人批准落盘） |
| 03 | [Agent Server 层架构设计](03-Agent Server架构设计.html) | — | 背景资料 | 业务智能体平台的 Agent Server 层设计：七职责域、数据面六层、控制面四件；内网私有化、FastAPI + langgraph + checkpoint-postgres、HITL 端到端透传。作为 04 的关联上下文 |
| 04 | [评测与可观测能力调研](04-评测与可观测能力调研.md) | P1 | 已调研 | `deep` 档一手调研：观测是数据面旁路，评测是控制面第五件；10–15 条 case 的「降幅 ≤5%」在统计上无分辨力；步骤级自动归因准确率仅 14.2%，不应写进设计 |
| 05 | [死循环与异常拦截](05-死循环与异常拦截.md) | P0/P1 | P0（PR #1）与 P1（PR #4）均已实现并合入 main（P1 默认阈值待 eval 标定） | `deep` 档调研（`docs/research/2026-12-21-...`）支撑：默认 `recursion_limit=9999` 等于无护栏、默认栈无任何调用限制。P0 用现成 Limit middleware 配置级补护栏 + 异常分层文档化；P1 新增无进展检测中间件。挂载位固定用户 `middleware=[...]`，不动核心 |
| 06 | [意图识别与约束契约](06-意图识别.md) | P1/P2 | 已设计 v1.1 | 主流 harness 默认路径都不做 LLM 意图分类；deepagents 真正的缺口是约束/契约的跨轮载体（摘要压缩 + 隔离子 Agent 丢约束）。P1 约束账本 + 入口规则层；P2 opt-in `IntentMiddleware`（单次结构化分类 + 校验 + 澄清/拒识）。不进核心默认栈。v1.1 增补 §7 业务型 Agent 单/多 Agent 落地细化 |

### 整体落地计划与纵向切片 Tickets

- [整体落地计划 v0.3](docs/plans/2026-12-25-optimization-portfolio-plan.md)：覆盖 01 记忆、02 动态工作流、03 平台底座、05 护栏与可视化固定工作流（本期明确排除 04 评测观测与 06 意图识别），拆为 Phase 0–4、共 22 张主票。
- [可视化工作流子计划 v0.3](docs/plans/2026-12-25-visual-workflow-platform-plan.md)：FlowGram 自由布局（pin `1.0.16`）→ 扁平 DAG IR → LangGraph StateGraph，薄 FastAPI + Postgres 底座。
- [Tickets 索引](tickets/optimization-portfolio/README.md)：22 张票的阻塞关系与实时状态（01–17 已合入 `main`；Day-0 实测报告见 `examples/workflow-platform/docs/day0/`）。

### 01 的附属文档

- [记忆 Dreaming 原始分析](01-附-记忆Dreaming原始分析.md)：01 的骨架与口径来源
- [记忆 Dreaming 总体方案](01-附-记忆Dreaming总体方案.md)：01 的架构分析收口

## 变更记录

- **01 v1**（初审）断言「无 wiki 表征、无触发时机、需新建 agent」。
- **01 v2**（经 oil-explore 全仓摸底 + Anthropic 原文核对）：承认 `examples/llm-wiki` 有 wiki 形态、hooks 有触发点、`RubricMiddleware` 是同构原语；新增 OP-01.8（`make bench-memory` 空跑）。
- **01 v3**（校正划界错误）：v2 把「代码/文档的知识 wiki」与「运行时经验记忆」混为一谈，据此错误主张把 `.claims` 行级哈希搬到记忆上。v3 明确——**哈希只校验描述型断言，校验不了归纳型断言**（Mt Moon 反例：证据不变、结论恒错）；归纳型记忆只能靠**结果回执**判失效。同时把「wiki 导航」改为「场景 playbook + 场景匹配」，并新增前置项 OP-01.9（场景键与计划留痕）。
- **目录整理**（2026-12-14）：把 `智能体相关/docs/` 下的架构设计与评测调研并入本目录，统一为 `NN-主题` 命名；01 的两份附属文档改为 `01-附-*`；README 清单补全 02/03/04。源文件备份在 `智能体相关/docs-备份-20261214/`，交叉引用已同步修正。
- **06 v1**（2026-12-21）：基于 learning-hub 意图识别教程评审（`docs/research/2026-12-21-intent-recognition-article-review.md`）立项；采纳契约/约束/校验/评估，否决三层级联与默认路径分类器；拆 OP-06.1 约束账本（P1）、OP-06.2 入口规则层（P1）、OP-06.3 可选 `IntentMiddleware`（P2）。
- **06 v1.1**（2026-12-22）：面向业务型 Agent 增补 §7：单 Agent（图内分类）/ 多 Agent（路由层分类，只做一次）两种形态；`awaiting` 与「取第一个 `missing_slots`」的判定顺序、多槽一次填满（抽取器 + 覆盖检查 + 重算 missing）、切换阈值；多意图三类与 `pending_intents` 队列；约束作用域语义与 `key` 覆盖；契约 vs 约束；域规则与多 Agent 路由五条差异。

- **整体落地归档（2026-12-25）**：补入两份 12-25 计划、`tickets/optimization-portfolio/`（22 张主票）与 `02` 的 §12 最新官方源码对齐备注；票 01（PR #2）、票 02（PR #1）已合入 `main`，05 状态更新为「P0 已实现并合入 main，P1 待实现」。
- **票 03 合入（2026-12-25）**：05 P1 `NoProgressMiddleware` 合入 `main`（PR #4）；票 03 状态回写（eval 标定与默认阈值校准留作后续可选项），05 更新为 P0+P1 均已实现，下一批推进票 04 与票 12。
- **票 04 合入（2026-12-28）**：02 动态工作流 M1 合入 `main`（PR #6）：`.deepagents/workflows` 存储（`workflow_store`）、`_workflow_meta` 静态解析与白名单校验、`langchain_quickjs` 的 `run_workflow`/`arun_workflow` 内核（复用 `_Slot` task 桥、`phase()` 前进校验与治理错误粘性、`max_tasks`/`max_wall_clock` 预算与 `dry_run`），以及 CLI `/workflow list|validate|save|run`（前台经服务端路由 `/dcode/threads/{thread_id}/workflows/run` 执行，M2 切后台）。注：fork 的 GitHub Actions 被 GitHub 按使用量规模自动停用，本 PR 以本地全量 ruff/ty 与单测验证。下一批推进票 05 与票 12。
- **票 05 合入（2026-12-28）**：02 动态工作流 M2 合入 `main`（PR #9）：B1 `generate_langgraph_json` 支持 `extra_graphs` 且保留含 `disable_mcp: True` 的 `http` 段（另修复 `langgraph dev` 默认 `N_JOBS_PER_WORKER=1` 串行阻塞主会话的问题，显式传 `--n-jobs-per-worker 10`）；B2 `workflow_runner` 单工具图工厂（结构化强制调用、真实 `ToolRuntime`、逐字脚本）并以 checkpoint receipts 结算子代理成本；`/workflow run` 切后台立即返回 `run_id`（原子流订阅防丢早期事件）、新增 `/workflow cancel` 与 `/workflows`、移除 M1 前台路由；B3 原生 `subagent` 事件进面板、成本按 `run_id` 幂等归入会话桶恰好一次。注：fork Actions 仍停用，本 PR 以本地全量 ruff/ty 与单测（11,808 passed，仅基线既有 13 个安装脚本沙箱失败）及真实服务端集成测试验证。下一批推进票 06 与票 12。

- **票 06 合入（2026-12-28）**：02 动态工作流 M3 合入 `main`（按单包发布门禁拆为 `langchain-quickjs` PR #12 与 `deepagents-code` PR #13 串行合入，CI 48 / 50 个 check-runs 全绿——fork GitHub Actions 已恢复运行）：运行前展示 `meta.phases` 与子代理名册并经模态弹窗（或显式 `--yes`）一次批准，未批准在 CLI 与 runner 工具双层拦截（0 派发）；修复 runner 随机 `tool_call_id` 使 `_derive_dispatch_id` 在上游 checkpoint 重放下稳定（`test_subagent_replay` 模式实测已完成子代理不重跑），每 attempt 独立成本 receipt owner 与 `workflow_cost_usd` 保持成本恰好一次；`SubagentPanel` 预建声明阶段行显示「未开始」并按 workflow 阶段分组子代理；`/workflow resume` 基于 checkpoint receipt 缓存只复用已完成阶段的 `task()` 结果（已完成阶段 0 新子代理派发且 JS 变量完整还原）；失败 envelope 带 `failed_phase`/`stage`/`subagent_type`，`/workflows` 展示阶段完整率与序列一致率（集成实测均 100%）。下一批推进票 07（M4）与票 13。
- **票 12 合入（2026-12-28）**：平台薄服务端 + FlowGram 自由布局最小固定工作流端到端合入 `main`（PR #14，CI 48 个 check-runs 全绿）：`examples/workflow-platform` 新增 5 类节点（`start`/`agent`/`tool`/`assign`/`end`）与 `constant`/`ref`/`template` 扁平 DAG IR 及中文校验报告、`MemorySaver`（可切 `AsyncPostgresSaver`）编译与薄 FastAPI 运行服务（内存/Postgres 草稿与运行表可切换，SSE `run.*`/`node.*` 支持 `Last-Event-ID` 重放），前端首屏加载「发票要素提取→查验→汇总」模板，支持拖动位置、右侧面板编辑输入映射、检查流程中文报告与试运行节点蓝→绿和输出展示。后端 64 单测与前端 26 vitest/typecheck/build 全过，`libs/deepagents` 与依赖清单零改动。平台轨下一批推进票 13。
- **票 07 合入（2026-12-28）**：02 动态工作流 M4 `/workflow draft` 模型起草合入 `main`（PR #16，CI 50 个 check-runs 全绿）：新增 `workflow_draft.py`（子代理名册与原语签名注入、静态 `validate_workflow_script` + `dry_run=True` 干跑 + `DraftIssue` 结构化回灌最多 3 轮重写）与服务端路由 `POST /dcode/threads/{thread_id}/workflows/draft`（取当前线程模型与工具名册，服务端不写 `.deepagents/workflows/`）；CLI `/workflow draft <goal>`（及 `<name> <goal>`，`--yes` 仅跳过确认弹窗不跳过校验也不自动运行）三步全过并人批准后才写盘。至此 02 的 M1–M4 全部落地。
- **票 13 合入（2026-12-28）**：平台条件分支、变量支配作用域与防环端到端合入 `main`（PR #17，CI 48 个 check-runs 全绿）：后端 IR/校验器/编译器支持 `condition`（命名分支 handle + 强制 `default`，只走 `add_conditional_edges` 不混静态边），变量校验与 `variable_catalog` 改用支配上游过滤，新增 `invoice_condition` 条件模板与 `/api/v1/templates/condition`（`validate.py` 491 行保持 ≤500 约束）；前端注册条件多端口节点与中文端口标签，`canAddLine`/`isErrorLine`/`isDisabledPort` 拦截成环、绕过端口、非法端口方向、重复占用分支端口与非法并行连接，变量选择器与右侧条件分支编辑器只列支配上游，校验面板点击定位节点并高亮字段行，试运行只高亮实际产生 `node.*` 事件的路径（拖动位置不改逻辑 hash）。后端 99 单测与前端 35 vitest/typecheck/build 全过。下一批 frontier：票 08、09（记忆轨）与票 14（审批 + Postgres，依赖票 13 已解）。

- **票 14 合入（2026-12-28）**：平台人工审批、Postgres 持久化与画布待办面板合入 `main`（PR #21，CI 48 项 check 全绿）：IR 加 `approval` 节点（固定 `approve`/`reject` 两个 `source_handle` 与 `approver_role`/`payload_fields` 校验，只走 `add_conditional_edges` 按 `node_outputs` 的 `decision` 路由），`PlatformSettings(checkpointer_mode="postgres")` 在 lifespan 挂载 `AsyncPostgresSaver` 并落库 `workflow_drafts`/`runs`（含启动时 `ir_snapshot`）/`run_events`（跨恢复单调 `seq`）/`interrupts` 表；新增 SSE `interrupt` 与 `run.resumed` 事件、`GET /api/v1/interrupts` 与 `resume`（`request_id` 幂等、异常回滚 `pending`）及草稿读写路由；前端支持添加/加载审批模板、右侧面板编辑角色与支配上游展示字段、`canAddLine`/`isErrorLine` 拦截重复出线与驳回回边、节点"等待审批"徽标、内嵌审批待办面板（payload 摘要、防双击 `request_id`）与保存/加载草稿。离线 125 单测、Docker Postgres 真实重启恢复集成测试（0 skip）、前端 41 vitest/typecheck/build 全过，前序节点与 approval 节点恢复后执行次数均为 1。
- **票 08 合入（2026-12-28）**：01 OP-01.9/01.10 `scene_id`、计划留痕与结果回执合入 `main`（PR #20，CI 75 项 check 全绿）：`libs/deepagents` 新增 opt-in `SceneMemoryMiddleware`/`SceneMemoryStore`（经 `middleware=[...]` 挂载，`create_deep_agent` 与 `MemoryMiddleware` 零改动），`scene_id` 随 invocation 落进 state（未传按 `default_scene_id` → `agent_id` → `lc_agent_name` → `default` 解析，路径段防穿越校验）；run 结束写 `/memory/scenes/<scene_id>/cases/<run_id>.md`（todos 快照 + 有序工具调用序列 + 规范 JSON 块）与 `index.json`/`entries.json`，挂 `{run_id, outcome, cited, evidence_chunk_ids}` 回执；被引用失败按可配连续阈值（默认 2，单次失败不误杀、未引用不计）转 `suspect` 入待重评队列，长期零引用（默认 20 run 可配）转 `stale`，提供人工标记与 `revise_entry` 修订恢复闭环。公开召回/计划精确回放 API 与显式外部回执接口保留 `run_id`/`outcome` 供后续工作流接入；20 正确条目 × 150 run 误标率实测 0.0%，全量单测 4,210 passed。
- **票 09 合入（2026-12-28）**：01 OP-01.15 提示词 A/B 与 OP-01.1 预算索引化注入合入 `main`（PR #19，CI 75 项 check 全绿）：`MemoryMiddleware` 仅新增 keyword-only `max_lines=200`/`max_bytes=25_000`（均传 `None` 恢复旧全量），`before_agent` 仍把全文载入 `memory_contents`，超限时注入有硬上界、对非标题正文编辑不变的章节索引（源路径 + 精确行号，供 `read_file` 按需读取）；默认 `MEMORY_SYSTEM_PROMPT` 换为"目的 + 反例"两段精简版（`LEGACY_MEMORY_SYSTEM_PROMPT` 保留旧文本），同步更新 `libs/deepagents` 快照、`libs/code` 交互式提示词快照（`feat(deepagents,code)`）及 A/B 数据报告 `libs/deepagents/docs/memory-prompt-ab.md`（按门禁打 `ci:ack-markdown`）。离线 tiktoken 实测 ~138KB 正文 token 降 97.84%（全块降 96.30%）、guidelines token 降 61.2%，24 个跨章节事实经索引取回正确率 100% 不降；关键安全规则 6/6 保留（沙箱无外部 LLM API key，线上 CL-Bench 标定留作后续在线验证）。01 记忆轨下一批 frontier：票 10（依赖 08、09 均已解）与平台轨票 15（依赖 14 已解）。
- **票 15 合入（2026-12-29）**：平台并行/汇合、SSE 断线重放与运行取消合入 `main`（PR #22，CI 48 项 check 全绿，含 23 项通过、25 项按路径跳过、0 失败）：IR/校验器/编译器支持 `parallel_fork`（`add_conditional_edges` 命名 handle 扇出 ≥2 分支）与 `parallel_join`（立即后支配与分支闭包校验，禁止绕过 join 外连、跨 fork 汇合与嵌套重叠 fork；编译用 LangGraph list-form barrier 等齐所有分支尾部恰好执行一次），各分支独立写 `node_outputs` key，`variable_catalog` 与前端变量选择器在汇合前排除兄弟分支输出；`limits` 与节点 `timeout_seconds` 校验和运行时超时/`max_node_executions`/`run_timeout_seconds` 限额生效，含编译后 DAG 无环校验。SSE 业务事件落库 `run_events`（内存锁与 Postgres `FOR UPDATE` 事务分配单调 `seq`，`(run_id, seq)` 主键），采用先订阅缓冲再重放 `seq > Last-Event-ID` 并按 `last_sent` 去重的无间隙衔接，支持 `Last-Event-ID` 请求头（优先）与 `last_event_id` 查询参数、不带 `seq` 的 `: heartbeat` 注释帧；前端断线自动带最后业务 `seq` 重连并去重。`POST /api/v1/runs/{run_id}/cancel` 取消运行中任务并将挂起/恢复中审批置 `cancelled`（后续 resume 返回 `409`，重复取消幂等），前端画布支持并行节点/端口/防呆模板（`/api/v1/templates/parallel`）、分支实时蓝→绿状态与取消按钮。后端 175 单测与 5 个真实 Docker Postgres 集成测试（0 skip）、前端 57 vitest/typecheck/build 全过；A7 实测 9 节点流程收到前 4 条事件断开后带 `Last-Event-ID` 重连（运行中）收到完整 `1..18` 无丢无重，50ms/200ms 分支并行后 join 恰好一次，运行取消约 0.001s 收敛。平台轨下一批 frontier：票 16（发布 pin 与模块接口，依赖 15 已解）。
- **票 10 合入（2026-12-29）**：01 OP-01.12 轻/重收尾蒸馏与 OP-01.11 场景 playbook 合入 `main`（PR #23，CI 75 项 check 全绿，含 69 项通过、6 项按路径跳过、0 失败）：`SceneMemoryMiddleware`/`SceneMemoryStore` 新增默认关闭的 keyword-only `enable_distill`/`enable_playbook` 等参数（`MemoryMiddleware` 与 `create_deep_agent` 零改动）。轻档经 deepagents 自有 `SummarizationMiddleware`/`SummarizationToolMiddleware` 新增的公开 `register_pre_compact_hook`/`register_async_pre_compact_hook`（覆盖自动摘要与 `compact_conversation` 工具）在摘要前把命令、路径、失败原因与被否决方案等追加进 append-only `/memory/inbox/`，`wrap_model_call` 压缩检测兜底覆盖默认内部摘要器，原始消息同步归档到场景 `archive/` 供重档对照原话；重档在 run 结束回执与 case 落盘后读取原始 archive + inbox + todos + 回执归并生成 `/memory/scenes/<scene_id>/playbook.md`（固定七节：触发条件/前置检查/步骤序列/已知坑/验证方式/适用边界/最近 N 次结果摘要，默认确定性离线提取，可选 `distill_model`/`distiller`），消费状态独立记录使 inbox 内容保持 append-only 且重复归并幂等。检索严格按 `scene_id` + 标签重叠匹配（不做主题链接图遍历、不跨场景兜底），注入受字节/行数预算约束；默认仅显式引用的 `pb-` 条目进入回执 `cited`，仅注入未引用不计入 `cited`（`injected_playbook_ids` 独立留痕），保持 suspect/stale 判定语义。离线实测 inbox 归并率 100%、同场景后续 run 成功率 100% vs 无记忆基线 0%（平均步数 5.0→3.0 探索步降 40%）、跨场景误用率 0.0%（0/20），全量单测 4,283 passed。下一批 frontier：记忆轨票 11（依赖 10 已解）与平台轨票 16（依赖 15 已解）。
- **票 10 模式演进合入（2026-12-29）**：场景记忆默认对齐 Claude Auto Memory 的短索引 + 自由主题笔记模式（PR #25，CI 75 项 check 全绿，含 69 项通过、6 项按路径跳过、0 失败）：`SceneMemoryMiddleware` 新增 keyword-only `playbook_format="index"`（默认）及 `max_note_chars=4000`/`max_note_read_chars=8000`，传 `playbook_format="sections"` 可完整切回七栏 `playbook.md`；`enable_distill`/`enable_playbook` 默认仍全 `False`（关闭时行为与票 08 一致）。`index` 模式重档归并写 `/memory/scenes/<scene_id>/notes/<note_id>.md`（YAML frontmatter `id`/`type`/`tags`/`summary`/`source_run_ids` + 自由正文，`type` 支持 `user`/`feedback`/`project`/`reference` 与 `procedure` 等）与派生短索引 `MEMORY.md`（一行一条、仅列 `active` 笔记，随回执/`mark_suspect`/`revise_entry` 自动重建；`entries.json` 记 note 回执与状态，`cases/` 与原始 archive 照旧保留）。运行时只注入受预算约束的短索引与一句目的提示，并通过中间件挂载的 `read_scene_note` 工具（同步/异步）从 store 自身 backend 按需读取当前场景笔记（严格限制在当前 `scene_id` 的 `notes/` 下，拒绝 `..` 与跨场景路径），实际读过的笔记才并入 `cited_memory_ids` 计 `cited=True`（仅展示索引不计引用，`count_injected_as_cited=False`）。离线实测注入索引仅为笔记正文 5.24% 字节、同场景成功率 100% vs 基线 0%（步数 5.0→3.0）、跨场景索引误用率 0.0%，全量单测 4,306 passed。
- **票 16 合入（2026-12-29）**：平台发布不可变版本 pin、草稿乐观锁与模块对外接口端到端合入 `main`（PR #27，CI 48 项 check 全绿，含 23 项通过、25 项按路径跳过、0 失败）：`workflow_versions` 不可变快照（内存与 Postgres `pg_advisory_xact_lock` 事务内分配单调整数版本 `1,2,…` 与 `version_label: "v1"`，相同 `ir_sha256` 幂等返回已发布版本，只支持 `deprecated` 标记不修改/删除快照），修正 `compute_ir_sha256` 剔除顶层 `ui`/`workflow_id`/`version` 与各节点 `ui` 并按规范排序（A2）。`publish`/`versions`/`deprecate`/`modules`/`modules/{id}/runs` API 与 `POST /workflows/{id}/runs` 的 `mode="draft"|"published"` 落地；`X-Permissions`/`X-User-Role` 请求头权限门禁（缺省全权限向后兼容），无 `edit` 存草稿 403、无 `publish` 发布 403、乐观锁冲突 409（A6、C3）。run 记录固化 `ir_snapshot` 并在启动与 resume 时只按该快照编译图，旧版本审批 run 跨 v2 发布仍按 v1 恢复（C4），`/modules/{id}/runs` 只跑已发布版本不受未发布草稿影响（C6），仅经 `GET /modules`→`POST /modules/{id}/runs`→SSE→`resume` 四接口完成带审批发票审核闭环（C5，`module_id == workflow_id`）。前端顶栏新增保存草稿（409 冲突提示与加载最新草稿）、检查流程中文报告弹窗点击定位、发布上线独立确认弹窗与绿色按钮（与蓝色试运行区分）、版本下拉只读预览与返回草稿，试运行点击即深拷贝快照。后端 190 单测、6 个真实 Postgres 集成测试、前端 70 vitest/typecheck/build 全过。平台轨下一批 frontier：票 17（节点表单与防错）与票 20（平台接入动态工作流，依赖 07、16 均已解）。
- **票 11 合入（2026-12-29）**：01 OP-01.13/14/16 幂等/所有权、可观测与 bench-memory 工具债按单包门禁拆为 `deepagents` PR #28 与 `code` PR #29 两张串行 PR 合入 `main`（PR #28 CI 81 项 check 含 71 项通过 10 项跳过、PR #29 CI 50 项 check 含 25 项通过 25 项跳过，均 0 失败）。`SceneMemoryStore` 多文件变更经 redo journal（`scenes/<scene_id>/redo.journal` 记录全量目标字节、写锁内重放后清除）+ `revision.json` 与确定性 `op_id` 去重实现崩溃恢复与幂等（同输入 consolidate 1 次与 3 次结果字节一致）；`SceneMemoryMiddleware` 默认 `protect_machine_files=True` 拦截并还原 agent 对 `playbook.md`/`MEMORY.md`/`notes/` 等机器文件的 `write_file`/`edit_file` 改动并返回 error `ToolMessage`（`delete` 前置拒绝，inbox 与 `AGENTS.md` 不受影响）；新增公开 `SceneMemoryStore.entry_stats`/`aentry_stats`（导出 `MemoryEntryStats`，含引用次数、`last_outcome`/`last_cited_outcome`、`suspect`/`status`、`last_modified_by` 来源、`injected`/`zero_hit`）；`memory_benchmark` marker 注册并补 4 个真实基准用例（`make bench-memory` 实测 4 个用例通过，告别空跑）。`libs/code` 侧扩展 `ManagedMemoryGuardMiddleware` 守卫场景机器文件并在 `context_doctor` 报告与 `/context-doctor` 渲染条目级明细与零命中注入清单。至此 01 本期子项 OP-01.1、01.9~01.16 全部落地，22 票已合入 16 票（01–16）。
- **票 17 合入（2026-12-29）**：节点中文配置表单、模板选择与业务防错完善合入 `main`（PR #32，CI 48 项 check 全绿）：右侧属性面板补齐全部节点类型的中文配置表单——AI 助手下拉选预注册模板（来自 `/api/v1/registries`，离线回退内置目录）+ 补充要求 + 模型/工具调用限额与超时，业务工具按注册工具 JSON Schema 渲染入参（中文标题、必填标识、类型标签），条件分支按字段比较行编辑且左值变量过滤掉 object/array，审批角色下拉使用目录角色并勾选支配上游展示字段；节点库与绑定下拉不提供 expression/代码节点，加载含 `expression` 的非法 IR 时内联提示禁止并给出服务端校验兜底（`validate_agent_node_config` 校验可选 `instructions` 与 `limits.model_call_run_limit` 1–30、`tool_call_run_limit` 1–50）。变量选择器在支配作用域基础上按目标字段期望类型过滤（与后端 `TYPE_COMPAT` 一致）并提示过滤数量；属性面板内联红框展示字段错误，点击内联错误反向高亮"检查流程"报告条目（支持 `branches[0].conditions[0].left` 与 `values.amount` 路径），完成双向定位。撤销/重做基于应用层 IR 快照支持节点结构、拖动与表单字段编辑（Ctrl/Cmd+Z、Shift+Ctrl/Cmd+Z 与工具栏按钮，输入框内快捷键不劫持）；添加/复制/删除节点直接作用于自由布局画布并同步 IR；试运行进行中画布与编辑入口整体只读。后端 205 单测、6 个真实 Postgres 集成测试、前端 93 vitest/typecheck/build 全过。下一批 frontier：票 18（审批中心与权限）与票 20（平台接入动态工作流）。

## 优先级口径

- **P0**：不改会影响长期运行质量或成本，且改动局限在单个 middleware / 配置。
- **P1**：需要新增组件（agent 或工具），收益明确但有集成成本。
- **P2**：优化性质，或有前置依赖。

## 状态口径

`已分析` → `已设计` → `已实现` → `已验证`；被否决的写 `已否决` 并保留理由，避免重复讨论。

## 待确认

- 是否在 fork 上直接开发（当前 `main` 为官方镜像 `d3040ba`，无私有改动）。若上游不接受，需长期维护 rebase。
