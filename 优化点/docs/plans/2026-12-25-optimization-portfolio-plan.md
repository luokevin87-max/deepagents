# 优化点整体落地计划（不含评测观测与意图识别）：L3 里程碑方案 v0.3

- 日期：2026-12-25
- 状态：v0.3（已按用户要求核对最新官方源码：桌面 worktree `fad3f748b` = deepagents 0.7.56 / langchain-quickjs 0.4.3 / langgraph>=1.3.6，对比当前 `pompano` 31d9c986 = 0.7.46 / 0.4.0；已同步修订 02 对齐结论与票；未改业务代码）
- 级别：L3 里程碑规格（跨 SDK 护栏/记忆、CLI 动态工作流、平台服务端、固定可视化工作流）
- 覆盖范围：01 记忆系统、02 动态工作流、03 Agent Server 平台骨架、05 死循环与异常拦截、可视化工作流编排（固定工作流，FlowGram 自由布局）
- 本期明确不处理：04 评测与可观测能力；06 意图识别与约束契约；03 第 11 章评测观测、03 的 eval_status 评测门禁与意图路由兜底；QwenPaw/Hermes 异构运行时；未编号的受限解码笔记仅作参考资料
- 关联文档：[可视化工作流子计划](2026-12-25-visual-workflow-platform-plan.md)、[02 动态工作流后台 Run](../../02-动态工作流后台Run.md)、[01 记忆系统](../../01-记忆系统与离线巩固.md)、[05 死循环与异常拦截](../../05-死循环与异常拦截.md)、[03 Agent Server 蓝图](../../03-Agent%20Server架构设计.html)

---

## 0. 总览与核心判断

### 0.1 四个优化点与可视化编排的关系

| 资产/能力 | 文档 | 当前状态 | 在整体计划中的位置 |
| --- | --- | --- | --- |
| 记忆系统 | 01（OP-01.1、01.9–01.16） | 已分析 v3，未实现 | 跨运行的经验沉淀：scene_id、计划留痕、结果回执、playbook、收尾蒸馏；与固定/动态工作流共享 scene_id 契约 |
| 动态工作流 | 02（M1–M4，入口收口为模型起草） | 已设计 v3，未实现 | CLI 优先的 JS 脚本工作流：QuickJS + task() 运行时派发；脚本由模型起草，经静态校验+干跑+人工批准后落盘运行，**不要求人写脚本**；不做模型自动触发 |
| Agent Server 平台 | 03 | 架构蓝图，未实现 | 统一执行与治理底座：Thread/Run/队列/Checkpoint/SSE/HITL/Registry；作为固定与动态工作流的共同运行时 |
| 死循环与异常拦截 | 05（OP-05.1–05.4） | 已立项，未实现 | 公共护栏：P0 调用限额与异常分层，P1 无进展检测；所有 agent、固定工作流内嵌 agent、动态工作流子 agent 共用 |
| 可视化工作流编排 | 12-23 调研 + 可视化子计划 | 已定路线 A，待实施 | 03 平台上的固定工作流资产：FlowGram 自由布局画布 → 扁平 DAG IR → 编译成 LangGraph StateGraph；业务人员使用 |

### 0.2 一个平台，两种工作流形态

| 维度 | 固定工作流（可视化编排） | 动态工作流（02） |
| --- | --- | --- |
| 作者与入口 | 业务人员在 Web 画布编辑 | 模型起草：用户主动发起 /workflow draft 生成 .deepagents/workflows/<name>.js 草稿，经静态校验+干跑+人工批准后保存并运行（不要求手写脚本） |
| 拓扑决定时机 | 编译期固定，画布显式连线 | 运行期由 JS 脚本控制循环、分支、fan-out；拓扑在脚本中 |
| 执行载体 | IR 编译成 StateGraph，按版本注册到平台 | workflow_runner 图（单工具 agent）+ QuickJS run_workflow 内核 + task() |
| 版本/发布 | 草稿存 DB，发布生成不可变版本快照（P2 已拍板） | 脚本文件在 Git，静态校验/干跑后登记为动态资产版本（快照 hash） |
| 审批 | 画布显式 approval 节点（interrupt_id） | 启动前批准 phases+子代理名册；运行中子代理 interrupt_on（嵌套冒泡需 Day-0 验证） |
| 观测展示 | 画布节点高亮 + node.* 事件 | 阶段时间线 + 子代理表格 + phase/subagent 事件（不伪装成固定画布） |
| 典型场景 | 发票审核、合同复核等业务固定流程 | 文件批量审计、数量运行期才定的 fan-out、模型辅助起草的复杂多步子代理任务 |
| 不做什么 | 不执行任意 JS 代码节点、不自动循环回边 | 不做模型自动触发、不做动态子代理定义、不做确定性重放 |

**共享底座**：Agent Server 的 Thread/Run/Checkpoint/队列、SSE 事件信封、HITL 审批待办、Registry 资产登记、模型/工具网关、05 护栏、01 场景记忆。**不共享**：固定工作流的 IR 编译器不编译 JS 脚本；动态工作流的 JS runner 不执行 IR 图；两者都不是模型自动触发的工作流。

### 0.3 推荐推进顺序

1. 先落 05 P0 护栏（配置级、成本低、所有后续 agent 受益）与平台/仓库基础体检（Day-0）。
2. 02 动态工作流：M1–M3 为执行器/后台/阶段契约，M4 为模型起草入口；因不要求人写脚本，**M4 起草入口纳入核心验收路径**（可先复用同一执行器在 CLI 侧跑通，再接入平台）。
3. 03 平台骨架 + 固定可视化工作流 MVP（FlowGram 自由布局）并行或随后推进。
4. 把 02 的 workflow_runner 接入平台（同一 Agent Server、Registry、SSE、审批、成本归集），再落 01 的 scene_id/回执/playbook 集成。
5. 01 的 P1/P2 记忆项与平台生产硬化收尾。

> 04 评测观测与 06 意图识别留到后续独立阶段：本期所有优化点的单测、集成验收、功能正确性测试仍必须做，只是不建设独立的评测/观测平台、不做意图分类与约束账本。03 的 Registry 保留，但 eval_status 门禁和意图兜底路由暂缓。

---

## 1. 动态工作流（02）如何并入优化点

### 1.0 先对齐：Dynamic Subagents 是 deepagents 现有能力，02 是治理层

**概念对齐（对照 Datawhale《Deep Agents 实战》第 16 章与最新官方源码）**：Deep Agents 的 Dynamic Subagents 是 `deepagents` + `langchain-quickjs`（`CodeInterpreterMiddleware`）组合出的现有能力（Beta）：主模型写 JavaScript，在 QuickJS 中多次调用注入的全局 `task({description, subagentType, responseSchema})`，由代码控制循环/分支/并发/两阶段依赖，子代理角色在 `create_deep_agent(subagents=[...])` 中预先声明。它不是新的子 Agent 类型，也不是 Claude Code 的专属特性；普通 `task` 工具、Dynamic Subagents、`AsyncSubagent` 是同一子代理体系的三种调度方式（章节明确区分：后台持续运行、稍后查询的是 Async Subagents）。

**02 动态工作流与它的关系**：02 不重造 Dynamic Subagents，而是以它为执行内核，在外围补一套可治理的工作流资产层：脚本落盘资产化、独立 thread 后台执行、`meta.phases` 阶段契约与运行前批准、阶段级续跑、成本/限额护栏、静态校验+干跑+人批（模型起草入口）。仓库中对应实现为 `libs/partners/quickjs/langchain_quickjs/middleware.py`（`CodeInterpreterMiddleware`，`@beta()`）、`_repl.py`（`task()` 注入与并发限制）、`_subagent.py`（`call_subagent_task_tool` / 子代理事件 / 中断透传）、`libs/code/deepagents_code/_js_cost.py`（`CostAwareCodeInterpreterMiddleware` / `record_cost_receipt`）。

**与最新官方源码的差异（桌面 worktree `fad3f748b` = deepagents 0.7.56 / langchain-quickjs 0.4.3 / langgraph>=1.3.6，对比当前 `pompano` 31d9c986 = 0.7.46 / 0.4.0）**：

| 02 原设计里的假设 / 待验证项 | 最新官方源码事实（已核实） | 对 02 / 票的修正 |
| --- | --- | --- |
| “子 agent 的 `interrupt_on` 是否冒泡成父图 interrupt 未经实测” | `langchain_quickjs/_subagent.py:343` 已 `except GraphInterrupt: raise`；CHANGELOG 0.3.3 记录“Propagate JS `task()` subagent interrupts”，0.3.8 记录“Preserve subagent identity when replaying interrupts”；新增测试 `test_subagent_replay.py` 覆盖 checkpointed fan-out 下子代理中断恢复且不重启已完成工作；`_prompt.py` 说明声明式子代理的审批中间件仍生效 | 不再是“未验证风险”，而是**已有官方支持的能力**；票 01 的 Day-0 验证改为“在选定版本上跑通/回归确认”；票 20 的运行中子代理审批可直接依赖该机制 |
| 02 将“续跑以阶段为粒度，不做逐条子代理结果重放”作为边界 | 最新 `langchain-quickjs 0.4.3` 已内置“checkpointed JavaScript fan-out 中断恢复时按 dispatch id 恢复逻辑子代理，已完成工作不重启”；`_subagent.py` 用 `_derive_dispatch_id` 派生稳定 id；`_repl.py` 保留 `dispatch_ordinal` | 02 的**阶段级续跑**仍是 workflow_runner 层的产品契约（避免重启整个 workflow 阶段），但**不必自己造子代理级恢复**，直接复用 QuickJS 的 checkpoint 恢复；成本/事件按稳定 dispatch id 去重 |
| `_repl.py:373-377` 硬编码行号与 `call_subagent_task_tool` 签名 | 最新 `_repl.py` 为 425-440 行附近；`call_subagent_task_tool` 新增 `dispatch_ordinal` 参数；`_subagent.py` 拆出 `_subagent.py` 模块（含 `SubagentStartEvent`/`Complete`/`Error`、`_derive_dispatch_id`） | 实施时以最新 `_repl.py` / `_subagent.py` 为准，不照抄 02 原行号；事件桥可直接消费 `_subagent.py` 产出的 `subagent` 自定义流事件（type=`subagent`, phase=`start/complete/error`, id, eval_id, duration_ms） |
| 并发上限写死在 `_repl.py:211` 的 `asyncio.Semaphore(32)` | `CodeInterpreterMiddleware(max_subagent_concurrency=...)` 已可配置（CHANGELOG 0.3.9，默认仍 32，超限排队） | runner 通过构造参数设置 `max_subagent_concurrency`，不需要改 `_repl.py` 内部信号量 |
| `generate_langgraph_json` 只写 `graphs: {"agent": graph_ref}`、自定义 graph 丢 `http/offload` | 最新 `server.py:220-285` 仍然如此（且 `http` 段新增 `disable_mcp: True`，仅 `graph_ref == _DCODE_GRAPH_REF` 时写入）；`server_manager.py:116-119` 仍只传 dcode graph | B1 仍然必须做：`extra_graphs` 合并进 `graphs`，`http` 段按是否包含 dcode graph 判定，并保留 `disable_mcp: True`；`wait_for_graph_ready("agent")` 不变 |
| 子代理事件与进度面板需自造 | 最新 `_subagent.py` 已发 `subagent` 自定义流事件（start/complete/error，含 id/eval_id/label/duration_ms），有 `test_subagent_events.py` 覆盖；`subagent_panel` 继续消费 | B3 只需订阅后台 thread 的 lifecycle/custom 流并按 `workflow_name+phase` 转发/归集，不再自己造子代理事件结构 |
| `_js_cost.py` 仅 `CostAwareCodeInterpreterMiddleware` | 最新 `_js_cost.py` 另有 `record_cost_receipt`、`_cost_task`；`remote_client.py` 的 `_session_costs`/`_cost_tracker(thread_id)` 仍按 thread 分桶 | B3 成本桥仍需把后台 thread 的 `cost_receipt` 写回主 thread 成本桶（或 `/workflows` 单列），并在平台按 `root_run_id` 恰好计一次 |
| `timeout` 只计 VM 时间、`max_result_chars` 默认 4000 | 最新 `middleware.py` 仍保留 `timeout`（注释说明不覆盖子代理等待）、`max_result_chars` 默认已提高到 40,000（CHANGELOG 0.4.1）；`@beta()` 仍在 | 02 的 `max_wall_clock`（默认 2h）仍需要；结果截断契约按新默认 40,000 更新（契约要求 JS 内聚合） |
| 当前仓库/章节版本基线 | 章节基于 deepagents 0.7.8 / langchain-quickjs 0.3.5；当前 `pompano` 是 0.7.46 / 0.4.0；最新官方是 0.7.56 / 0.4.3（`langchain>=1.7.1`、`langgraph>=1.3.6`） | 开工前先把实现分支同步到最新官方（`fad3f748b` 或更新）再按最新 API 编码；总计划估算与依赖版本以最新为准 |

> 结论：02 的**核心缺口没有变**（脚本资产化、独立 thread 后台执行、阶段契约、运行前批准、成本归集、平台接入），但原稿里两项“待验证/自造”已被官方源码补上（`task()` 子代理中断透传与 checkpoint 重放、可配置 `max_subagent_concurrency`、子代理流事件），实施时直接复用，不重复造轮子。

### 1.1 先明确 02 的两种“动态”

- **入口动态**：**只由模型起草**（用户主动发起，如 /workflow draft），经静态校验+干跑+人工批准后落盘。**做，且是主要入口**；人写脚本仅保留为调试/高级兜底（同一套校验，不作为用户前置要求）。
- **触发动态**：模型自行决定何时使用 workflow。**不做**，成本不可预期，且与“运行前一次批准”冲突。
- 因此，02 并入计划后仍保持：用户显式发起起草或运行（不自动触发），执行器只认脚本文本；模型起草的脚本视为**不可信外部输入**，静态校验+干跑+人批缺一不可。

### 1.2 与 03 Agent Server 的结合

| 02 元素 | 在 03 平台中的落法 | 备注 |
| --- | --- | --- |
| workflow_runner 图 | 平台图注册表中的内置 graph_id；执行走平台 RunService/Postgres 队列 | CLI 仍可用本地 langgraph dev；平台不依赖本地 CLI 进程 |
| B1 多图注册 | CLI 侧给 generate_langgraph_json 增加 extra_graphs 并保留 http 段；平台侧由 Loader 按 graph_id 从图工厂加载 | 两处实现不同但共用“graph_id → 工厂”的注册契约；平台同时注册 workflow_runner 与固定工作流编译图 |
| B2 task() 注入 | 保留 02 的“单工具 agent runner”方案，工具体内拿真实 ToolRuntime；平台侧复用 langchain_quickjs.workflow.run_workflow 内核与 _workflow_meta 校验器，在平台包内写薄 graph factory | 不让平台依赖整个 deepagents_code CLI 包，避免耦合 |
| B3 事件桥 | 动态 run 作为独立 thread/run，平台 run_events 记录 phase/subagent 事件并转 SSE；前端用阶段时间线+子代理表展示 | 事件信封统一 {seq, run_id, ts, type, data}；可映射为 phase.started/completed、subagent.started/completed |
| B3 成本桥 | 平台每条 run 记录 parent_run_id / root_run_id；动态子线程的成本按 root_run_id 归集到根 run，只计一次 | CLI 侧按 02 默认把 cost_receipt 写回主会话成本桶，并在 /workflows 展示明细 |
| 动态资产版本 | 脚本快照（内容 sha256）+ meta（name、phases、子代理名册、limits、owner/risk）登记为 Registry 资产；运行只接受已登记版本 | 02 的脚本在 Git；平台 Registry 做只读投影；固定工作流走 DB 草稿/发布（P2），两种发布路径按资产类型分开 |
| 审批 | 启动前批准 phases+子代理名册（workflow_launch 类记录）；运行中子代理 interrupt_on 映射为平台 interrupts 表（interrupt_id 主键） | 03 已指出“一个 run 可能同时有多个待审批项”；并行 task 需支持多条 pending |
| 取消/超时 | 平台 cancel 调 runs.cancel，02 的 10s 收敛预算与 max_wall_clock（默认 2h）共同生效 | 审批挂起的动态 run 取消时，待办同步作废 |
| 路由 | 不启用 06 意图识别；动态工作流由显式命令或显式 workflow_id/version 调用 | 03 的意图兜底路由暂缓 |

**关键风险（Day-0 回归确认）**：02 依赖子代理规格强制 interrupt_on，而最新官方 `langchain-quickjs 0.4.3` 已在 `_subagent.py:343` 透传 `GraphInterrupt`，CHANGELOG 0.3.3/0.3.8 与 `test_subagent_replay.py` 证明 `task()` 子代理中断可冒泡并在 checkpoint 重放中保留逻辑子代理身份（旧版 0.7.46 / 0.4.0 也已包含该能力）。因此风险从“未知能力”降为“版本回归确认”：票 01 在选定基线上跑通最小用例并记录；若升级到 0.7.56 / 0.4.3 后行为有差异，仍保留回退方案（子代理名册只开放只读/幂等工具，审批放阶段边界）。

### 1.3 与固定可视化工作流的结合

- **不合并成一种 IR**：固定工作流用扁平 DAG IR（FlowGram 自由布局画布），动态工作流用 JS 脚本；各自版本、各自校验器，但都注册到同一 Registry，共享执行/审批/事件/成本。
- **画布不执行 JS**：固定工作流的 agent 节点内嵌 deepagents；动态工作流是单独的脚本资产（模型起草、人工批准），不在画布节点类型里开放任意脚本节点。
- **不自动触发**：固定工作流的 agent 节点不得让模型自行决定调用动态工作流；如未来需要组合，必须是显式节点 + 固定版本 pin + 预算/深度限制，且排在核心闭环之后。
- **两套发布路径并存**：业务编排的固定工作流按 P2 推荐走 DB 草稿+发布；动态脚本由模型起草、批准后落盘，走脚本快照+静态校验+干跑后登记为不可变动态资产版本。二者在 Registry 读模型中统一为可运行资产，避免把业务人员拖进 Git PR 流程，也避免把动态脚本塞进画布数据库失去校验与审计。

### 1.4 与 05 死循环/异常拦截的结合

- **05 P0 对动态工作流同样必要**：每个动态子代理（task() 派发的 subagent）必须注入 ModelCallLimitMiddleware / ToolCallLimitMiddleware，且显式设置 exit_behavior（工具限额 error，禁止默认 continue；模型限额默认 end，可配置 error，按 05 建议先拍板再落默认值）。
- **JS 循环不受 LangGraph recursion_limit 保护**：02 的脚本循环、Promise.all fan-out 由 QuickJS 执行，recursion_limit=9999 管不到。必须在 workflow_runner 层增加：max_tasks（单次 run 最大 task 派发数）、max_wall_clock（02 默认 2h）、max_subagent_concurrency（复用 _repl 的信号量，默认 32 可显式调高）、budget（token/成本上限）；到限时记录明确错误并停止派发。
- **异常分层**：05 OP-05.3 的“interrupt 不是异常、禁止 try/except 吞”必须写进 runner 与子代理规格；GraphInterrupt / GraphBubbleUp 不能被重试中间件吞掉。工具/模型暂态失败可按 05 官方示例重试，但写操作必须幂等。
- **OP-05.4 无进展检测**：先作用于每个子代理的 ReAct 循环；可选在 runner 层检测重复 task 签名（subagentType + description 规范化），避免脚本死循环重复派发同一任务。
- **两种审批不要混淆**：05 的 interrupt() 是图级控制流；02 的“启动前批准 meta.phases+子代理名册”是运行前批准（尚无 thread/run）。平台审批中心可统一展示，但数据模型要区分 workflow_launch 与 interrupt。

### 1.5 与 01 记忆系统的结合

| 01 契约 | 固定工作流 | 动态工作流 | 开放 agent |
| --- | --- | --- | --- |
| scene_id | workflow_id + node_id（节点级）；workflow_id（流程级） | workflow_name + phase（阶段级）；可选 meta.scene_id 覆盖 | 调用方传入或 agent_id 默认 |
| 计划留痕（OP-01.9） | 节点执行序列 + checkpoint | meta.phases 声明 + phase() 实际调用序列（02 天然给出计划） | todos 快照 + 工具调用序列 |
| 结果回执（OP-01.10） | 节点/流程 outcome（成功/失败/引用记忆） | 阶段 outcome + task 成败 + 返回的 phases/cost/error | run 结束回执 |
| 场景 playbook（OP-01.11） | 按 workflow_id+node_id 注入对应节点 | 按 workflow_name+phase 注入对应阶段子代理 | 按 scene_id 注入 |
| 收尾蒸馏（OP-01.12） | run 结束按节点回执归并 | run 结束按阶段回执归并（phase 是天然边界） | PreCompact/SessionEnd |

**落地顺序**：02 的 M1–M4 不依赖 01 实现，只需在 runner 返回结果与事件中保留 run_id、workflow_name、phases、outcome、cost 这些字段；01 的 OP-01.9/01.10 先定义 scene_id 与回执契约（可先服务开放 agent），到平台/动态工作流集成阶段再把阶段/节点 outcome 接入回执与 playbook。不要把 01 的全套 dreaming 实现作为 02 的前置阻塞。

### 1.6 与 03 Registry/CI 的结合

- 动态工作流：脚本放项目 .deepagents/workflows/（CLI）或 Registry 的 dynamic workflows 目录（平台），登记/发布前跑 02 的静态校验（meta、phases、子代理名册、全局白名单）、干跑（stub task，不派发不产生模型成本）、owner/risk 元数据检查；graph_id workflow_runner 必须存在；不启用 eval_status 门禁（本期排除评测）。
- 固定工作流：IR 走画布发布前的编译器校验（DAG、条件默认分支、并行汇合、变量作用域、审批、限额）；发布生成不可变版本；Registry 投影提供 module_id/version/input_schema。
- 统一读模型：模块清单/运行入口只暴露已发布版本；动态与固定工作流各有 kind 字段；不把两套校验器混成一套。

---

## 2. 统一阶段计划与工作量估算

> 以下人日为估算，假设 1 名 Python 后端 + 1 名前端 + 0.3 名业务验收并行；1 人全栈串行时日历时间约翻倍。估算包含自建薄服务端、Postgres 持久化、审批、权限和测试；不含 04/06 与异构运行时。

| 阶段 | 目标 | 包含票 | 估算人日 | 阶段出口（摘要，详细见 §3） |
| --- | --- | --- | --- | --- |
| **Phase 0：基线、护栏与 Day-0** | 确认技术可行、CI 可测、公共护栏先落地 | 票 01、02 | 6–10 | Day-0 报告；平台骨架/CI 通过；05 P0 单测通过；确定 scene_id/run 事件等共享契约 |
| **Phase 1：动态工作流 CLI（02 M1–M4）+ 05 P1** | 用户可让模型起草动态脚本（不要求人写），批准后在 CLI 保存、前台/后台运行、看阶段进度 | 票 03、04、05、06、07 | 20–30 | 02 M1–M4 验收全部通过（M4 模型起草为主入口）；05 P1 无进展检测通过；CLI 可独立演示 |
| **Phase 2：平台骨架 + 固定可视化工作流 MVP（自由布局）** | 业务人员可在 FlowGram 自由布局画布上编排、试运行、审批、发布，业务模块可调用 | 票 12–18 | 35–48 | 可视化子计划 A1–A8、B1–B8、C1–C7（自由布局版）全部通过 |
| **Phase 3：动态工作流接入平台 + 01 记忆 P0/P1** | 动态脚本作为平台资产运行，SSE/审批/成本/版本统一；scene_id/回执/playbook 接入 | 票 20、08、09、10 | 20–30 | 动态工作流平台集成验收；01 OP-01.9/01.10/01.15/01.12/01.1/01.11 验收 |
| **Phase 4：跨轨集成与生产硬化** | 子流程、审计、负载、模板、记忆 P2、全流程回归 | 票 11、19、21、22 | 15–22 | 跨轨 E2E 全绿；审计/负载基线；01 P2；生产裁剪验收 |
| **合计** | 完整优化点（不含 04/06） | 22 张票 | **约 96–140 人日** | 可按团队规模并行压缩日历时间；建议先做 Phase 0–2 的“核心闭环” |

**建议的最小可交付组合**：Phase 0 + Phase 1（含 M4 模型起草入口）+ Phase 2（固定可视化 MVP）约 **60–85 人日**；平台动态工作流集成、01 全套记忆和 Phase 4 硬化随后增量。若团队只有 1–2 人，不要同时铺开 01/02/03 三条线。

---

## 3. 验收标准（按工作流）

### 3.1 05 护栏验收

- **OP-05.1/05.2**：配置 ModelCallLimitMiddleware / ToolCallLimitMiddleware 后，假模型连续调工具在 run_limit 处按 exit_behavior 干净停止或抛明确异常；ToolCallLimit 绝不使用默认 continue；超限终止后 checkpoint 可恢复、不残留半执行工具。
- **OP-05.3**：fault-tolerance 文档覆盖工具/模型调用包装、节点/图级容错、调用外层、控制流信号四层；interrupt 不被重试吞掉；写操作工具幂等要求写明。
- **OP-05.4**：同一工具+相同参数连续 N 次触发无进展检测并终止；正常收敛不误杀；阈值可配置，eval 标定后填默认值。
- 局部快测：新增 middleware 单测（离线、假模型）+ libs/code 相关既有测试不回退；合并前跑对应包 make test/lint（详细命令见各子计划）。

### 3.2 02 动态工作流验收（M1–M4）

- **M1**：脚本存储 .deepagents/workflows/<name>.js；meta 解析与校验（name 与文件名一致、phases 非空字符串数组、重复阶段/缺字段拒绝）；run_workflow 内核可执行脚本；/workflow save|run 前台可运行；同一脚本两次运行结果一致；subagentType 未注册立即报错；白名单外调用被拒。
- **M2**：B1 多图注册后 langgraph.json 含 workflow_runner 且保留 http/offload 段（回归测试）；B2 单工具 agent runner 拿到真实 ToolRuntime；后台 runs.create 立即返回 run_id，主会话不阻塞；runs.cancel 10s 内收敛；B3 后台阶段/子代理事件进入面板、成本恰好计入一次（主会话或 /workflows）。
- **M3**：meta.phases 声明 + phase() 只能命中声明且只能前进，越界立即报错终止；运行前展示 phases+子代理名册并需一次批准；面板按 workflow 分组；续跑以阶段为粒度，已完成阶段 task 派发次数为 0。
- **M4（主入口，不要求手写）**：用户发起 /workflow draft 后模型起草脚本；注入可用子代理名册+原语签名；静态校验+干跑（stub task，不派发子代理、不产生模型成本）；失败时错误（行号+规则+期望）回灌重写最多 3 轮；批准后才保存并允许运行，未批准草稿不写入项目目录；编造 subagentType/越界 phase/白名单外调用均被拒。验收以“模型起草→校验/干跑→人批准→运行”为主线。
- **机制指标**（02 §8.1）：启动延迟 P95 < 1s、会话可用性 100%、取消收敛 P95 < 10s、续跑派发数=0、成本唯一性=1、阶段事件完整率=100%；执行质量与价值 A/B 对照按 02 §8.1 报 P50/P95/方差，不以单点均值替代。

### 3.3 03 平台 + 固定可视化工作流验收（FlowGram 自由布局）

详细 A1–A8、B1–B8、C1–C7、D1–D5 见 [可视化工作流子计划](2026-12-25-visual-workflow-platform-plan.md)。关键口径：
- 自由布局画布：节点/边 round-trip 不丢逻辑；仅拖动位置/折叠不改 ir_sha256；canAddLine 阻止成环与非法连接；变量选择器只列支配上游（dominators）字段；条件/审批节点仅允许条件出边且必须有默认/两条分支；parallel fork 与 join 必须满足后支配约束；编译后无环。
- 运行：节点级状态 SSE、Last-Event-ID 断线重放、Postgres checkpoint、重启后审批 run 可恢复、取消运行/挂起审批。
- 审批：interrupt_id 主键；按 approver_role 隔离、防自批、resuming 租约、异常回退 pending、并发 resume 只执行一次。
- 发布：草稿 revision 乐观锁 409；发布不可变版本与逻辑 hash；旧版本 run 跨新版本发布仍按旧图恢复；/modules 只跑已发布版本；试运行钉住发起时草稿快照。
- 权限：edit/publish/run/approve 权限点；敏感字段在 SSE/摘要中掩码；审计记录保存/发布/审批/取消。

### 3.4 01 记忆系统验收（按 OP 项）

- **OP-01.9**：给定 scene_id 能召回该场景全部历史 run；任一 run 的计划可回放（步骤与顺序可复原）；固定工作流按节点序列、动态工作流按 meta.phases+phase() 序列留痕。
- **OP-01.10**：场景记忆条目挂 runs 回执（run_id、outcome、cited、evidence）；被引用且失败 → suspect；连续失败/人工阈值防误杀；正确条目误标率 < 5%。
- **OP-01.15**：提示词 A/B 对比，若精简版不劣于现状则以精简版为准。
- **OP-01.12 + OP-01.1**：PreCompact 轻档写入 inbox（append-only）；SessionEnd/run 结束重档蒸馏归并到 scene playbook；记忆块 token 降 ≥60% 且正确率不降；截断点稳定不破坏前缀缓存；inbox ≥50% 被后续归并。
- **OP-01.11**：/memory/scenes/<scene_id>/ 下 playbook.md + cases/<run_id>.md；按 scene_id+标签匹配；同场景后续 run 成功率或步数改善；跨场景误用率低于阈值。
- **OP-01.13/14/16**：重复跑 1 次与 3 次内容一致；agent 误改机器区被还原并报错；可观测报告识别零命中条目；bench-memory 能列出真实用例数。

### 3.5 跨轨集成验收（本期最终门禁）

1. 动态工作流脚本作为不可变版本登记到 Registry，经平台 RunService 运行；SSE 可见 phase/subagent 进度；取消 10s 内收敛；成本按 root_run_id 恰好归集一次。
2. 固定工作流（自由布局）与动态工作流都输出 scene_id 与 outcome；01 能按场景写回执、注入对应 playbook；05 护栏对两类工作流内嵌/派发 agent 全部生效。
3. 动态工作流启动前批准与运行中 interrupt 在审批中心可区分、可审计；嵌套子代理 interrupt_on 冒泡的 Day-0 结论已落地（通过则正常接入，不通过则执行回退方案并记录限制）。
4. 全仓 CI/门禁（含新包 CI job、锁文件、scope 检查）通过；Playwright headless E2E 覆盖“固定画布编排→发布→模块调用→审批”与“模型起草动态脚本→校验/干跑→人批准→登记/运行→阶段进度→审批/取消→成本”两条链路。
5. 后续开发 PR 统一提到个人 `origin`（`luokevin87-max/deepagents`）的功能分支/集成分支，不向 `upstream`（`langchain-ai/deepagents`）提 PR；Day-0 票需处理继承自上游的社区门禁在个人 fork 上的误伤（详见 §5 备注）。

---

## 4. 纵向切片 Ticket 拆分（供 to-tickets 使用）

遵循 to-tickets：每张票是一条端到端可独立演示/验收的垂直切片；每张票控制在一个新上下文窗口内；除 Day-0 技术验证外不造一次性临时 UI。下表共 22 张主票，延后票另列。

| # | 标题 | Blocked by | 端到端交付 |
| --- | --- | --- | --- |
| 01 | Day-0 技术体检、工程骨架与 CI 接入 | None | ① examples/workflow-platform（Python 包+uv.lock+Makefile）与 web/（React+Vite+FlowGram 1.0.16 自由布局）可构建跑测；② CI 接入并通过全量门禁（单独 PR，scope examples,ci）；③ Day-0 报告：FlowGram 自由布局脱离 Semi UI/Runtime 渲染+表单校验+toJSON/fromJSON；langchain>=1.5.2 下限额中间件 error 模式拦住死循环；子图挂载中断冒泡正常；嵌套 task() 子代理 interrupt_on 冒泡实测结论；④ 确认私有 origin 上游社区门禁策略 |
| 02 | 05 P0 调用护栏与异常分层 | None | 在用户 middleware 挂载位提供配置级 ModelCallLimit/ToolCallLimit（显式数值、exit_behavior 禁止 continue）及 fault-tolerance 文档；单测覆盖超限终止、异常分层、interrupt 不被吞；不动默认 middleware 栈与 recursion_limit |
| 03 | 05 P1 无进展检测中间件 | 02 | 新增“同一工具+相同参数连续 N 次”检测 middleware；可配置阈值/窗口；单测覆盖触发终止与正常收敛不误杀；给出 eval 标定后的默认值 |
| 04 | 02 M1：脚本存储、meta 校验、run_workflow 内核与前台 /workflow save/run | None | .deepagents/workflows 读写；_workflow_meta 静态校验（name/phases/白名单/子代理名册）；run_workflow 在 QuickJS 中注入 task/phase；/workflow save/run 前台运行；同一脚本两次运行结果一致；未注册 subagentType/越界 phase 被拒 |
| 05 | 02 M2：多图注册 B1 + workflow_runner B2 + 后台 run + B3 事件/成本桥 | 04 | generate_langgraph_json 支持 extra_graphs 且保留 http/offload（回归测试）；workflow_runner 单工具 agent 工厂；/workflow run 切后台 runs.create，立即返回 run_id、主会话不阻塞；cancel 10s 内收敛；后台阶段/子代理事件进面板；成本恰好一次 |
| 06 | 02 M3：阶段声明、phase() 校验、面板分组与运行前批准 | 05 | meta.phases 展示与运行前一次批准；phase() 命中声明且只能前进，越界立即终止；面板按 workflow 分组；续跑已完成阶段 task 派发次数=0 |
| 07 | 02 M4：模型起草主入口（/workflow draft + 名册注入 + 干跑 + 结构化回灌） | 06 | 用户无需手写脚本：发起 /workflow draft 后模型生成草稿；prompt 注入可用子代理名册与原语签名；静态校验+干跑（stub task，不派发不产生模型成本）；失败回灌重写最多 3 轮；批准后才保存并允许运行（未批准不落盘）；编造 subagentType/越界 phase/白名单外调用被拒 |
| 08 | 01 OP-01.9/01.10：scene_id、计划留痕与结果回执 | None | 引入 scene_id 契约与 state/记忆路径；SessionEnd 写入 cases/<run_id>.md 计划快照；场景记忆条目挂 runs 回执（outcome/cited/evidence）；被引用且失败转 suspect；给定 scene_id 可召回历史 run、计划可回放；误标率<5% |
| 09 | 01 OP-01.15 提示词 A/B + OP-01.1 预算与索引化注入 | None | MEMORY_SYSTEM_PROMPT 精简版 A/B 对比；MemoryMiddleware 增加 max_lines/max_bytes，超限注入索引段，截断稳定不破缓存；记忆块 token 降≥60%且正确率不降；补溢出用例 |
| 10 | 01 OP-01.12 收尾蒸馏（轻/重）+ OP-01.11 场景 playbook 与匹配 | 08, 09 | PreCompact 轻档追加 /memory/inbox/；SessionEnd/run 结束重档蒸馏归并；/memory/scenes/<scene_id>/playbook.md+cases/<run_id>.md；按 scene_id+标签匹配；inbox≥50%归并；跨场景误用率达标 |
| 11 | 01 OP-01.13/14/16：幂等/所有权、可观测、bench-memory 工具债 | 10 | 复用 redo journal/revision 去重与 ManagedMemoryGuardMiddleware 分区；context_doctor 增加条目级统计并识别零命中条目；bench-memory 注册 marker 与真实用例或删除空 target |
| 12 | 平台薄服务端 + FlowGram 自由布局最小固定工作流端到端 | 01 | examples/workflow-platform FastAPI+Postgres Checkpointer 最小运行服务（内存/Postgres 可切换）；扁平 DAG IR 最小实现（start/agent/tool/assign/end + constant/ref/template）；FlowGram 自由布局画布加载“发票要素提取→查验→汇总”模板、编辑输入映射、点试运行看到节点蓝→绿与输出；SSE run.*/node.* 事件 |
| 13 | 条件分支、变量作用域与防环端到端（自由布局） | 12 | 自由布局 condition 节点（多分支端口+强制默认分支）；canAddLine 阻止成环与非法连接；编译器只对 condition 用条件边且不与静态边混用；dominator 变量作用域；中文校验面板可点击定位；试运行高亮实际路径；round-trip 仅拖动不改逻辑 hash |
| 14 | 人工审批、Postgres 持久化与画布待办面板端到端 | 13 | approval 节点 approve/reject 出边；Postgres checkpointer 与 workflow_drafts/runs/run_events 落库；画布等待审批徽标+待办面板；通过/驳回后从断点恢复、前序节点调用次数=1、按审批结果走条件边；重启后端仍可恢复；草稿保存读取 |
| 15 | 并行/汇合、SSE 断线重放与取消端到端 | 14 | parallel fork + join（后支配校验）；节点超时与 max_node_executions 限额；run_events 事务内单调 seq；Last-Event-ID 重连不丢不重、: heartbeat；取消运行/作废待审批；画布并行节点状态实时显示 |
| 16 | 发布不可变版本 pin、草稿乐观锁与模块接口端到端 | 15 | workflows/drafts（revision 409）/versions（不可变快照、剔除 ui 的 ir_sha256）/publish/modules/modules/{id}/runs API；画布保存草稿/检查流程/发布上线/版本下拉；第三方脚本只调 /modules→/modules/{id}/runs→SSE→resume 完成全流程；旧版本审批 run 跨新版本发布仍按旧图恢复 |
| 17 | 节点中文表单、模板选择与业务防错完善 | 16 | 全部节点类型 formMeta 中文表单（agent 选预注册模板+补充要求+限额；tool 按 JSON Schema 生成入参表单；condition 字段比较行；approval 角色与展示字段）；禁 expression/代码节点；变量选择器类型/作用域过滤；属性面板错误内联标红；撤销重做不与输入框快捷键冲突 |
| 18 | 审批中心独立页、权限隔离与原子恢复加固 | 17 | 拆出流程编排/审批中心；edit/publish/run/approve 权限点（请求头/JWT 映射，预留 SSO）；approver_role 过滤待办、防自批；resuming 租约与异常回退 pending；并发 resume 只执行一次；无权限编辑 403、画布只读；sensitive 字段脱敏 |
| 19 | 子流程 subgraph 固定版本引用端到端 | 18 | 自由布局插入已发布子流程节点并 pin target_version；input_mapping；子图原生挂载（checkpointer=False）共享外层 checkpointer，子图内 approval 中断冒泡到外层待办；引用深度≤3、无循环引用校验 |
| 20 | 平台接入动态工作流（模型起草入口 + workflow_runner/Registry/SSE/成本/审批） | 07, 16 | 平台工作台提供“用自然语言描述目标→模型起草动态脚本→校验/干跑→人批准→保存”入口（复用 07 的起草管线，不要求手写）；平台图注册表注册 workflow_runner（平台侧薄 graph factory 复用 langchain_quickjs.workflow.run_workflow）；动态脚本作为不可变资产登记（sha256+meta+roster+owner/risk）；通过平台 RunService 队列运行，run 记录 parent_run_id/root_run_id；SSE 输出 phase/subagent 事件（复用 `_subagent.py` 的 start/complete/error 事件）；成本按 root_run_id 恰好一次；启动前批准与运行中 interrupt 接入审批中心（复用 `GraphInterrupt` 透传与 checkpoint 重放）；不自动触发 |
| 21 | 跨轨集成：01 scene_id/回执/playbook 与 05 护栏注入验收 | 10, 19, 20 | 固定工作流（workflow_id+node_id）与动态工作流（workflow_name+phase）都写 scene_id 计划/回执；01 按场景注入 playbook；05 限额中间件注入所有固定节点内嵌 agent 与动态子代理；动态嵌套 interrupt_on Day-0 结论落实；跨轨集成测试与 headless E2E 两条链路全绿 |
| 22 | 生产硬化收尾：审计、负载基线、模板库与 E2E | 21 | 操作审计（草稿保存/发布/审批/取消/动态脚本登记）；重启恢复策略（卡死 running 清理、resuming 租约回收）；单机 Postgres+单实例 20 并发挂起审批+20 并发运行基线压测；≥3 个中文固定模板；Playwright headless 全流程回归；部署/单副本边界文档 |

**延后票（不占本期关键路径）**：
- **批量循环块 batch**：受限循环子图 + max_iterations 硬上界 + 自由布局容器表单；Block by 15。
- **内嵌 agent 工具级审批（interrupt_on）的完整批次协议**：固定工作流内嵌 agent 的工具审批；Block by 18；需先有 Day-0 冒泡结论。
- **固定工作流显式调用动态工作流（组合）**：必须显式节点+版本 pin+预算/深度限制；Block by 21，需另行设计。
- **QwenPaw/Hermes ACP 适配**：不在本期范围。

---

## 5. 已核实代码锚点与文档引用

- 02 代码锚点（当前仓库核实存在）：libs/code/deepagents_code/client/launch/server.py（generate_langgraph_json、_DCODE_GRAPH_REF、graphs 写死与 http 段条件）、client/launch/server_manager.py、client/remote_client.py（_session_costs）、tui/widgets/subagent_panel.py、libs/partners/quickjs/langchain_quickjs/_repl.py（task() 需 active ToolRuntime）、middleware.py（QuickJS 快照/结果截断）、_js_cost.py；workflow_runner/workflow_store/_workflow_meta/workflow_panel/workflow_draft 尚未存在（02 待新增）。
- 03/05/01 代码锚点：libs/deepagents/deepagents/graph.py（create_deep_agent、recursion_limit=9999、interrupt_on）、middleware/subagents.py、middleware/filesystem.py、libs/talon/deepagents_talon/history/checkpoints.py、libs/code/deepagents_code/memory_guard.py、model_retry.py、libs/deepagents/deepagents/middleware/memory.py。
- 文档：01/02/03/05 原文；2026-12-23 双模式与异构运行时调研、可视化工作流开源选型调研；可视化子计划 v0.3。
- 注意：本计划基于 2026-12-25 当前仓库（pompano HEAD 31d9c986 = deepagents 0.7.46 / langchain-quickjs 0.4.0）与最新官方源码（桌面 worktree 合并 upstream/main 后 fad3f748b = deepagents 0.7.56 / langchain-quickjs 0.4.3 / langgraph>=1.3.6）；02 文档中的部分行号与当前文件略有偏移，实施前以代码实际位置为准；01/02/03/05 均未实现，所有“已实现”判断必须经过代码与测试验证。
- 个人 fork 门禁备注（PR 提到 `origin` 时）：
  - `block_fork_main_prs.yml` 会拦截 `head.ref == main/master` 的 PR——开发分支务必用功能分支（如 `luokevin/xxx/yyy`），不要从 `origin:main` 提 PR。
  - `pr_labeler.yml` 检查 `langchain-ai` 组织成员（通过 GitHub App 凭据）；个人 fork 若未配置该 App，会在 opened 事件失败/跳过，随后 `require_issue_link.yml` 可能因缺 `org:external` 标签不触发，或配置后触发要求关联 issue 的社区规则。Day-0 票 01 需决定：在 fork 内关闭/限定这些上游社区 workflow，或仅依赖 `ci.yml` 核心检查 + 本地门禁。
  - `ci.yml` 的 `changes.filters` 与 job 列表写死现有包名，新建 `examples/workflow-platform` 后需在票 01 中显式接入 lint/test job。
