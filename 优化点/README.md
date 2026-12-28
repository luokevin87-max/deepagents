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
| 01 | [记忆系统与离线巩固](01-记忆系统与离线巩固.md) | P0 | 已分析 v3 | deepagents 有两套成熟的**外部知识**整理机制（代码 wiki、文档知识 wiki），但**没有任何一处以业务场景为组织键沉淀智能体自己的运行时经验**。经验三要素（计划/过程/结果）分散三处且都不完整，场景键根本不存在。子项 OP-01.1、01.9 ~ 01.16 |
| 02 | [动态工作流后台 Run](02-动态工作流后台Run.md) | P1 | M1–M4 均已合入 main（PR #6、#9、#12/#13、#16） | 把 Claude Code 式动态工作流落到 deepagents：脚本一等对象 + 独立 thread 后台 run + 阶段契约。三个硬阻塞（多图注册 / `task` 依赖活 `ToolRuntime` / 事件与成本桥）与 M1–M4 落地顺序已定；M1 落脚本存储、meta 校验与 `run_workflow` 内核，M2 切后台运行并打通多图注册、`workflow_runner` 图与事件/成本桥，M3 落地运行前批准、面板按阶段分组（含未开始）与阶段级续跑，M4 已落地 `/workflow draft` 模型起草（名册注入 + 干跑 + 结构化回灌 + 人批准落盘） |
| 03 | [Agent Server 层架构设计](03-Agent Server架构设计.html) | — | 背景资料 | 业务智能体平台的 Agent Server 层设计：七职责域、数据面六层、控制面四件；内网私有化、FastAPI + langgraph + checkpoint-postgres、HITL 端到端透传。作为 04 的关联上下文 |
| 04 | [评测与可观测能力调研](04-评测与可观测能力调研.md) | P1 | 已调研 | `deep` 档一手调研：观测是数据面旁路，评测是控制面第五件；10–15 条 case 的「降幅 ≤5%」在统计上无分辨力；步骤级自动归因准确率仅 14.2%，不应写进设计 |
| 05 | [死循环与异常拦截](05-死循环与异常拦截.md) | P0/P1 | P0（PR #1）与 P1（PR #4）均已实现并合入 main（P1 默认阈值待 eval 标定） | `deep` 档调研（`docs/research/2026-12-21-...`）支撑：默认 `recursion_limit=9999` 等于无护栏、默认栈无任何调用限制。P0 用现成 Limit middleware 配置级补护栏 + 异常分层文档化；P1 新增无进展检测中间件。挂载位固定用户 `middleware=[...]`，不动核心 |
| 06 | [意图识别与约束契约](06-意图识别.md) | P1/P2 | 已设计 v1.1 | 主流 harness 默认路径都不做 LLM 意图分类；deepagents 真正的缺口是约束/契约的跨轮载体（摘要压缩 + 隔离子 Agent 丢约束）。P1 约束账本 + 入口规则层；P2 opt-in `IntentMiddleware`（单次结构化分类 + 校验 + 澄清/拒识）。不进核心默认栈。v1.1 增补 §7 业务型 Agent 单/多 Agent 落地细化 |

### 整体落地计划与纵向切片 Tickets

- [整体落地计划 v0.3](docs/plans/2026-12-25-optimization-portfolio-plan.md)：覆盖 01 记忆、02 动态工作流、03 平台底座、05 护栏与可视化固定工作流（本期明确排除 04 评测观测与 06 意图识别），拆为 Phase 0–4、共 22 张主票。
- [可视化工作流子计划 v0.3](docs/plans/2026-12-25-visual-workflow-platform-plan.md)：FlowGram 自由布局（pin `1.0.16`）→ 扁平 DAG IR → LangGraph StateGraph，薄 FastAPI + Postgres 底座。
- [Tickets 索引](tickets/optimization-portfolio/README.md)：22 张票的阻塞关系与实时状态（01–07、12 与 13 已合入 `main`；Day-0 实测报告见 `examples/workflow-platform/docs/day0/`）。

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

## 优先级口径

- **P0**：不改会影响长期运行质量或成本，且改动局限在单个 middleware / 配置。
- **P1**：需要新增组件（agent 或工具），收益明确但有集成成本。
- **P2**：优化性质，或有前置依赖。

## 状态口径

`已分析` → `已设计` → `已实现` → `已验证`；被否决的写 `已否决` 并保留理由，避免重复讨论。

## 待确认

- 是否在 fork 上直接开发（当前 `main` 为官方镜像 `d3040ba`，无私有改动）。若上游不接受，需长期维护 rebase。
