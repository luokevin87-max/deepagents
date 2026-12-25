# 可视化工作流编排平台（路线 A + FlowGram 自由布局）：L3 里程碑方案 v0.3

- 日期：2026-12-25
- 状态：v0.3（已按用户拍板修订：P1 选自由布局、P2/P3 按推荐；本文件为总体优化点计划中的固定工作流子计划，未改业务代码）
- 级别：L3 里程碑规格（跨前端画布 / Workflow IR / LangGraph 编译器 / 轻量服务端与运行持久化 / 审批与事件流）
- 背景调研：[`2026-12-23 可视化工作流开源选型`](../research/2026-12-23-visual-workflow-builder-oss-options.md)、[`2026-12-23 双模式平台与异构运行时`](../research/2026-12-23-dual-mode-platform-and-heterogeneous-agent-runtimes.md)
- 前置蓝图：[`03-Agent Server架构设计.html`](../../03-Agent%20Server架构设计.html)（`03`）、[`05-死循环与异常拦截.md`](../../05-死循环与异常拦截.md)（`05`）
- 本版拍板输入：核心工作流走路线 A；画布编辑器用 FlowGram **自由布局**（`@flowgram.ai/free-layout-editor`）；使用者偏业务人员；执行底座仍是 LangGraph / `deepagents`；P2 草稿存 DB+发布不可变版本、P3 审批驳回走独立拒绝分支且禁止回边成环（按推荐）。
- 所属总体计划：[优化点整体落地计划](2026-12-25-optimization-portfolio-plan.md)（覆盖 01/02/03/05 + 本子计划，排除 04/06）

---

## 0. 已核实事实与 Day-0 验证假设（不拿猜测当地基）

### 0.1 仓库现状（已核实）

| 项 | 核实结果 | 对本方案的影响 |
| --- | --- | --- |
| 目录性质 | 当前 `pompano` 与桌面 `.../deepagents` 是同一仓库（`origin` = `luokevin87-max/deepagents`）的两个 worktree，代码 HEAD 均为 `31d9c986` | 本规格直接放在当前 worktree 的 `优化点/docs/plans/`，与两份调研报告同目录已跟踪位置，无需跨目录拷贝 |
| 自建服务端 | 仓库**没有**生产级 Agent Server。`libs/deepagents` 是纯 SDK；`libs/code` 带 `langgraph-cli[inmem]`；`examples/async-subagent-server` 是内存 SQLite 示例 | 不能假设已有 `03` 蓝图里的生产 Server；MVP 必须自建一个薄执行服务 |
| 图构造返回值 | `create_deep_agent(...)` 已返回 `CompiledStateGraph`（`libs/deepagents/deepagents/graph.py:296-316, 1069-1091`），没有 `.compile()` 方法 | 内嵌 deepagent 节点直接调用 `.ainvoke()` 或作为子图节点，禁止再调 `.compile()` |
| 递归限额 | `create_deep_agent` 默认 `.with_config(recursion_limit=9999)`，且子图 bound config 在冲突键上优先于外层（`graph.py:1084`、`middleware/subagents.py:956-960`） | 外层 `config={"recursion_limit": N}` 压不住内嵌 agent；必须在构造每个 agent 时用 `create_deep_agent` 后包 wrapper / 单独控步数，并在节点层加超时与预算 |
| 审批原语 | `create_deep_agent(interrupt_on=...)` 复用上游 `HumanInTheLoopMiddleware`，恢复值格式为 `Command(resume={"decisions": [{"type": "approve"|"edit"|"reject"|"respond", ...}]})`（`graph.py:1024-1029`、`tests/unit_tests/test_async_subagents.py:416-419`） | IR 审批节点与 agent 工具审批必须统一映射成平台 `interrupt_id` + 这份 resume 载荷；必须有 checkpointer |
| 限额中间件 | `ModelCallLimitMiddleware` / `ToolCallLimitMiddleware` 来自上游 `langchain.agents.middleware`，不在 `deepagents.middleware` 导出；`ToolCallLimitMiddleware` 默认 `exit_behavior="continue"` | 编译器注入限额时**显式指定 `exit_behavior="end"`（或 `"error"`）**，绝不用 `"continue"`；默认限额数值不在本方案拍死，先用保守默认 + 样例标定（遵循 `05` 的原则） |
| 包版本 | `langchain>=1.5.2,<2.0.0`、`langchain-core>=1.9.1,<2.0.0`、`langgraph>=1.2.25,<2.0.0`（`libs/deepagents/pyproject.toml:22-28`） | 编译器针对 LangGraph 1.x API 编写 |
| ACP 包方向 | `libs/acp` 的 `AgentServerACP` 是把 deepagent **暴露为 ACP server** 的适配器（`libs/acp/deepagents_acp/server.py:219-231`），不是调外部 ACP agent 的客户端 | 本期不接 QwenPaw / Hermes（不引入 ACP 客户端 sidecar），避免范围膨胀 |
| 测试与 lint | `asyncio_mode = "auto"`（禁加 `@pytest.mark.asyncio`），`filterwarnings = ["error", ...]`；`ruff` `line-length = 150`；`make test` 默认带 coverage（无 `fail_under`）；关 coverage 跑局部快测：在对应 Python 包目录执行 `make test TEST_FILE=... COV_ARGS=` | 所有 Python 单测离线（`--disable-socket`），用假模型/假工具；局部快测必须带 `COV_ARGS=` |
| CI 与目录映射 | `check_lockfiles_pre_commit.py` 与 `libs/Makefile` 会把 `libs/*/Makefile` 和 `examples/*/pyproject.toml` 都纳入 lock 检查；**`ci.yml` 的 lint/test job 列表是写死的固定包名**（`deepagents/code/talon/evals/acp/partners`），新建目录后 CI 默认只查锁文件、不跑测试。`pr-labeler-config.json` 已内置 `examples/` → `package:examples`（对应 scope `examples`），而 `sdk` → `package:deepagents` | **后端与前端统一放在 `examples/workflow-platform/` 下**：后端 `examples/workflow-platform/`（Python 包 `deepagents-workflow-platform`），前端 `examples/workflow-platform/web/`（Vite/React + `@flowgram.ai/free-layout-editor`）。业务 PR scope 统一用现成的 `examples`；第一张建包票集中修改 `ci.yml` 接入 lint/test job（单独 PR 跑全量，标题 scope 用 `examples,ci`） |
| 前端与 CI | `pr-labeler-config.json` 给 `libs/` 与 `examples/` 设了文件规则；`markdown_file_check.yml` 对非 `docs(...)` PR 新增 `.md` 文件默认报错（可用 `docs(...)` 标题或 `ci:ack-markdown` 标签通过） | 前端放在 `examples/workflow-platform/web/`（Python 的 `libs/` 与 lockfile 脚本都不会误扫它，`pr-labeler` 归属 `package:examples`）；本规格等文档 PR 用 `docs(repo): ...` |
| 上游门禁误伤风险 | 仓库继承了上游 `.github/workflows/require_issue_link.yml`（`ENFORCE_ISSUE_LINK: "true"`）与 `block_fork_main_prs.yml` | 因为 `origin` 是用户自己的 fork，PR 若打到 `origin/main`，`org:external` 标签逻辑可能误判；**MVP 先在本地分支合并或合到 `origin` 的非 `main` 集成分支，或把上游社区专用 workflow 禁用掉**，这点需用户确认 |

### 0.2 FlowGram 一手核实结论（npm `1.0.16` + 官方文档，2026-12-25 核对）

| 项 | 已核实事实 | 设计结论 |
| --- | --- | --- |
| 许可与版本 | MIT，`1.0.16`，peerDep `react >=16.8` | 包版本统一 pin 到 `1.0.16`（不混用 `0.x` alpha） |
| 运行时边界 | 官方文档明确：FlowGram Runtime 是"demo 而非 SDK"，基于 Node.js + Fastify + tRPC，不发布为 npm 包，无完善持久化与权限；`@flowgram.ai/free-layout-editor` 依赖里也没有 runtime | **坚决不用 FlowGram Runtime**；按用户拍板只引 `@flowgram.ai/free-layout-editor`（自由布局，pin `1.0.16`）做编辑器，不引入 fixed-layout-editor |
| 画布 JSON 结构 | 自由布局 `WorkflowJSON = { nodes: WorkflowNodeJSON[], edges: WorkflowEdgeJSON[] }`；节点含 `id / type / meta(position) / data / blocks[]`；边含 `sourceNodeID / targetNodeID / sourcePortID? / targetPortID?`；`document.toJSON()`、`ctx.operation.fromJSON()`、`linesManager.createLine()`、`node.lines.inputNodes/outputNodes`；`FreeLayoutProps` 提供 `canAddLine`、`canDeleteLine`、`canResetLine`、`onDragLineEnd`、`isErrorLine`、`isDisabledPort` 等连线钩子 | 后端 IR 存**扁平 `nodes` + `edges`**（含 `source_handle`），不照搬 `meta.position` 到语义字段；前端 adapter 负责自由布局 `WorkflowJSON` ↔ 扁平 DAG IR 的纯函数往返转换，坐标只进 `ir.ui.positions`（不参与逻辑 hash） |
| 节点表单与校验 | `nodeRegistries[].formMeta` 支持 `render`、`validate`（数据与渲染分离，不渲染节点也能校验）、`effect`、`formatOnInit`；支持 `ctx.document.validate()` 类能力（节点 `form.validateWithFeedbacks()`） | 业务人员看到的表单完全自定义（用中文文案、下拉选择、业务名词），不暴露原生 JSON 编辑框给普通用户 |
| 官方物料 | `@flowgram.ai/form-materials` 有 `InputsValues`、`JsonSchemaEditor`、`ConditionRow`、`PromptEditorWithVariables`、`validateFlowValue` 等，但**强依赖 `@douyinfe/semi-ui`** | 若现有业务前端不是 Semi Design，不要整包引 `form-materials`：只参考其数据协议（`IFlowValue`）或按需通过 CLI 拷源码改造，优先自写轻量 AntD/现有组件库表单控件 |
| 变量引擎 | `variableEngine.enable: true` 开启；作用域按块隔离：Condition 分支内的变量外部不可见，支持类型推导 | 变量引用统一用路径数组 `[nodeId, field]`（`ref`），显示给业务人员看的是"节点中文名.字段名"；编译器把 `[nodeId, field]` 直接映射为 LangGraph state 读取，**不依赖 FlowGram 运行态变量引擎** |
| 值协议（`IFlowValue`） | 官方 `IFlowValue` 有四种：`constant`（`content` 为字面量）、`ref`（`content` 为路径数组如 `['node_a','result']`）、`template`（字符串插值）、`expression`（JS 表达式） | IR 只开放前三种中的 `constant` + `ref` + 受限 `template`；**禁止 `expression`**（防任意 JS 注入，且 Python/LangGraph 侧无法直接执行 JS 表达式） |
| 自由布局（已拍板） | 任意摆点连线；条件/审批节点用自定义多端口（`sourcePortID` 区分 `approve`/`reject`/条件分支）；官方 `canAddLine` 可拒绝非法连线、`isErrorLine`/`isDisabledPort` 可视觉标红；自由布局没有固定布局的树状分支容器，需在画布上提供"条件/审批/并行"节点模板（带端口）并做防呆 | **P1 已定：自由布局**。用 `canAddLine` + 保存前校验器共同拦截成环/非法连接；条件分支用带命名输出端口的节点；并行用显式 `parallel_fork` + `parallel_join` 节点 |
| 协同与 i18n | 多人实时协同暂不支持（官方对比表标 `No`）；`EditorProps.i18n` 支持语言配置 | MVP **不做多人同时编辑同一草稿**（只做版本号乐观锁冲突提示）；界面文案用中文包 |

---

## 1. 要解决什么、外部可见变化与拍板项

### 1.1 用户视角的外部变化（Before → After）

- **业务人员（编排者）**：以前要改固定多 Agent 流程得找开发改代码、重新部署；现在打开 Web 工作台 → 从模板或空白新建"业务流程" → 在画布上放节点（AI 助手、业务工具、条件判断、并行处理、人工审批、子流程）→ 在右侧中文表单里选上游变量、填参数 → 点"校验"看到具体哪个节点缺了什么 → 点"试运行"立即看到每个节点转圈/变绿/变红、点节点看输入输出 → 提交"发布申请"（或直接发布为版本）→ 业务系统通过固定 API 运行已发布版本。
- **审批人（业务主管/复核岗）**：收到待办列表里的一条审批单（显示流程名、发起人或上游节点结论、要审的内容）→ 点"通过 / 驳回 / 修改后继续"→ 流程从暂停处继续往下走，不需要重新跑前面的节点。
- **接入方（前端模块 / 业务系统）**：按模块 ID 调用后端接口拿模块定义（输入表单 schema）→ 发起运行拿到 `run_id` → 订阅 SSE 看节点进度、收审批事件、拿最终产物。

### 1.2 核心架构闭环（唯一运行时）

```text
FlowGram 画布（只是编辑器视图，存坐标、端口、表单原始值）
   ↓ 前端 adapter: FlowGram JSON → 语义 Workflow IR（剔除画布坐标/插件内部字段）
Workflow IR（JSON，含 schema_version、节点类型与参数、变量引用 ref、审批策略、limits）
   ↓ 后端 validate（schema + 拓扑 + 变量类型 + 权限/审批 + 限额） → 存草稿（PG，带乐观锁 revision）
   ↓ 发布：编译成 LangGraph StateGraph + 不可变版本快照（pin workflow_version / agent_config / tool_schema / prompt / model）
LangGraph StateGraph（固定拓扑）+ Postgres Checkpointer
   ↓ 薄 FastAPI 执行服务（modules / runs / SSE / interrupts resume / cancel）
前端运行态画布（只读高亮当前节点、显示状态徽标）+ 统一待办审批页
```

### 1.3 已拍板的关键取舍（2026-12-25）

| 编号 | 问题 | 拍板结论 | 对设计的影响 |
| --- | --- | --- | --- |
| **P1** | FlowGram 用哪种布局？ | **自由布局（`@flowgram.ai/free-layout-editor`，pin `1.0.16`）** | IR 用扁平 DAG `nodes` + `edges`（条件/审批出边带 `source_handle`）；前端 adapter 在自由布局 `WorkflowJSON` 与 IR 之间往返；用 `FreeLayoutProps.canAddLine`/`canDeleteLine`/`isErrorLine`/`isDisabledPort` 做画布防呆，后端校验器做最终裁决；条件/审批/并行用显式节点+端口表达，不用固定布局的树状分支块 |
| **P2** | 发布与运行底座 | **薄 FastAPI 服务（`examples/workflow-platform`）+ Postgres 持久化 + 草稿存 DB + 发布生成不可变版本** | 草稿不走 Git PR；发布前跑完整校验（通过可选试运行成功记录）；发布后生成不可变 `version` + `ir_sha256`；旧 run 钉旧版本恢复；`/modules` 只跑已发布版本；`03` 的 Git Registry 投影留到后续硬化阶段 |
| **P3** | 审批"驳回"后怎么走？ | **审批节点有 `approve` / `reject` 两条命名出边；驳回分支通常接"驳回原因通知/结束"节点；本期禁止回边成环（不能把驳回线连回前序节点），驳回后由申请人修改重新发起新 run** | IR 中 `approval` 节点必须有且仅有 `approve`、`reject` 两条出边（可指向同一结束节点但边仍分开）；编译器对 `approval` 节点用条件边按决策路由；自由布局 `canAddLine` 阻止把 `reject` 连回上游形成环；有限次重审容器（`batch`/`retry_block`）作为后续增量 |

> 注：P2 选 DB 发布不推翻 `03` 蓝图"Git 为长期 Registry 写入口"的方向；Phase 4 硬化阶段再把已发布版本同步导出到 Git/Registry 投影并对接统一身份认证。P3 的"禁止回边"也是 `05` 防死循环护栏在固定工作流层的落地。

---

## 2. 本期范围、复用基建与"不做边界"

### 2.1 直接复用的现成基建（已核实存在）

| 复用对象 | 位置 | 怎么复用 |
| --- | --- | --- |
| deepagent 编译图 | `libs/deepagents/deepagents/graph.py` 的 `create_deep_agent` | 构造返回的 `CompiledStateGraph` 作为 `agent` 节点的执行体；用 wrapper 包一层做输入映射、输出抽取、超时与限额（不重复 `.compile()`） |
| HITL 中间件与 resume 协议 | `langchain.agents.middleware.HumanInTheLoopMiddleware`（由 `create_deep_agent(interrupt_on=...)` 挂载） | 工具级审批（如调"提交发票付款"工具前必须人工批）直接用 `interrupt_on`；工作流级审批用 LangGraph 原生 `interrupt()`；两者统一进平台 `interrupt_id` 待办表 |
| 模型/工具调用限额中间件 | 上游 `langchain.agents.middleware.ModelCallLimitMiddleware`、`ToolCallLimitMiddleware` | 编译 `agent` 节点时按 IR `limits` 注入 `middleware=[...]`，显式设置 `exit_behavior="end"`（或节点失败策略指定 `"error"`） |
| 文件系统权限 | `deepagents.middleware.filesystem.FilesystemPermission`（`middleware/filesystem.py:389-420`） | 内嵌 agent 默认关闭危险执行类工具或限制路径权限，不给业务编排出来的 agent 默认开放 `execute` 任意命令 |
| Postgres Checkpointer | `langgraph-checkpoint-postgres`（`libs/talon` 已有 `>=3.1.3,<3.2.0` 用法参考 `libs/talon/deepagents_talon/history/checkpoints.py:440`） | 给编译出的 `StateGraph` 配置 `AsyncPostgresSaver`（本地单测用 `MemorySaver`），支撑中断恢复、断点续跑与历史快照 |
| LangGraph 流式事件 | `graph.astream(..., stream_mode=["updates", "messages", "custom"], subgraphs=True)` | 转成平台统一 SSE 事件（带 `seq`、`run_id`、`node_id`、`type`、`data`），不重造内部事件总线 |

### 2.2 本期明确不做（硬边界，防止范围蔓延）

1. **不接 QwenPaw / Hermes 外部运行时**：`agent` 节点只支持本进程 deepagents（MVP 限定）与后续注册的已发布子工作流；不做 ACP 客户端 sidecar。
2. **不做自由循环回边与无限循环**：自由布局画布不提供通用"循环连线"，`canAddLine` 拒绝任何成环连线并给中文原因；编译器也拒绝一切非 `batch` 容器结构的回边。边界封闭的 `batch`（带 `max_iterations` 上限，超限直接失败或转人工）作为后续增量票，不进 MVP 关键路径。
3. **不做任意代码执行节点**：不提供 `code`（Python/JS 任意代码）节点；`tool` 节点只能调用后端工具注册表里**预先审核注册**的工具（带输入输出 JSON Schema、超时、只读/写副作用标记、幂等键能力）。
4. **不做多人实时协同编辑**：同一草稿用 `revision` 乐观锁，后保存的人提示"草稿已被他人修改，请刷新合并"。
5. **不做模型自主决定工作流跳转**：固定工作流路由只走显式边和 `condition` 规则条件（规则表达式用受限字段比较 DSL，不让大模型决定"下一步去哪个分支"，除非该 `condition` 明确引用上游 agent 已按结构化 schema 输出的枚举字段）。
6. **不实现 `02` 的 QuickJS `task()` 动态工作流 runner**，也不改 `libs/code` 的 `server.py` / `_repl.py` / TUI；不动 `01`–`06` 既有 SDK 默认行为（不改 `libs/deepagents` 默认 `recursion_limit`、不加破坏性公共 API 变更）。
7. **不做复杂多租户 SaaS、灰度按比例分流 UI、计费结算**：MVP 只做用户/角色（`editor` / `publisher` / `runner` / `approver` 四种权限点）与版本不可变 pin；灰度只预留 `version` 指定能力。
8. **不把新包加入 release-please 或发布 PyPI**：`examples/workflow-platform` 仅作本仓内部服务使用；README 保持不改（遵守根 `AGENTS.md`）。

---

## 3. Workflow IR 契约（自由布局扁平 DAG，`schema_version: "1.0"`）

### 3.1 顶层结构与语义模型

**核心决策（按 P1 自由布局拍板）：IR 存扁平 DAG 的 `nodes` + `edges`，不存画布坐标语义。** 画布是 FlowGram 自由布局的任意摆点连线；IR 只描述"有哪些节点、节点参数、边与端口（`source_handle`）"，坐标存 `ir.ui.positions`（仅 UI，不进逻辑 hash、不参与编译）。FlowGram `WorkflowJSON` 与 IR 的映射由前端 adapter 负责，确保拖动节点/调整位置不改变逻辑 hash。

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `schema_version` | `"1.0"` | IR 版本，不兼容变更递增并保留迁移器 |
| `workflow_id` / `title` / `description` | string | 资产唯一 ID 与中文展示名 |
| `input_schema` / `output_schema` | JSON Schema | 工作流入口参数与最终返回结构（对应业务模块表单） |
| `nodes` | `Node[]` | 节点列表；每个节点有全局唯一 `id`、`type`、`config`、可选 `output_schema`（供下游变量选择）、可选 `ui`（仅画布坐标） |
| `edges` | `Edge[]` | `{ id, source, target, source_handle? }`；`condition` 出边必须带 `source_handle`（分支 handle 或 `default`）；`approval` 出边必须带 `source_handle`（`approve` / `reject`）；普通节点出边无 handle（默认端口）；`parallel_fork` 的出边可无 handle（扇出）或带分支 handle；`parallel_join` 的入边无 handle |
| `limits` | object | `run_timeout_seconds`、`max_node_executions`、`max_parallelism`；`batch` 节点另有 `max_iterations` |
| `on_error_default` | `"fail"` | MVP 默认任何节点未处理失败即终止 run |

**自由布局的硬性拓扑约束（后端校验器裁决，画布 `canAddLine` 尽量前置拦截）**：
1. 全图无环（DAG），`start` 恰好 1 个且入度 0；`end` 至少 1 个且出度 0；所有非 `end` 节点出度 ≥1；所有节点从 `start` 可达。
2. `condition` 节点：出边按 `source_handle` 分组，必须包含 `default` handle（对应"其他情况"分支），且 `default` 分支在评估顺序中最后；同节点不允许重复 handle；所有 handle 都有出边。
3. `approval` 节点：出边必须恰好包含 `approve` 与 `reject` 两个 handle，各至少一条；不允许回边连回上游（无环约束天然覆盖，校验器给出中文提示"审批驳回不能连回前面的节点形成死循环，请连到驳回结束/通知节点"）。
4. `parallel_fork` 节点：必须出度 ≥2 且每条出边最终到达同一个 `parallel_join`（该 join 是 fork 的直接后支配节点），中间分支不得提前连到 join 之外的其他 `end`/外部节点（保证 LangGraph 汇合计数不出现"只走一条分支但另一分支前驱仍触发下游"的歧义，见 §7 R4）；`parallel_join` 节点：入度 ≥2，所有入边必须来自同一个 fork 的分支，join 之后才继续主流程。
5. 普通节点不允许出边到 `start`、不允许 `start` 有入边、不允许 `end` 有出边；不允许 `condition`/`approval`/`parallel_fork`/`parallel_join` 用静态边绕开其端口（编译时拒绝）。

### 3.2 节点类型（MVP 收敛为 9 种，含起止）

| IR `type` | 中文名（业务看到的） | 核心配置（`config`） | 编译到 LangGraph 的方式 |
| --- | --- | --- | --- |
| `start` | 开始 | 引用 `input_schema` | `START` 的唯一下游 |
| `end` | 结束 | `outputs: Record<string, IFlowValue>` 声明最终返回字段 | 连到 `END`（多条入边可合并；LangGraph 的 `END` 语义允许） |
| `agent` | AI 助手 | `agent_ref`（从后端预注册 agent 模板下拉选，如"发票要素提取员"，**不让业务从零拼 prompt**；MVP 只允许改"任务说明补充"与模型档位）+ `inputs`（变量映射）+ `output_schema`（结构化输出字段，供下游引用）+ `limits`（`model_call_run_limit`、`tool_call_run_limit`、超时） | **子图挂载**：把预注册 `create_deep_agent(...)` 返回的 `CompiledStateGraph` 作为子图节点原生挂载（`builder.add_node(name, compiled_agent)`，子 agent 编译时 `checkpointer=False` 共享外层 checkpointer，实测内层 `interrupt` 会冒泡到外层并在 `Command(resume=...)` 时精确恢复）；输入/输出用前后薄 adapter 节点映射到 `WorkflowState`；**禁止**在普通 Python 函数里 `.invoke()` 调内嵌 agent（实测内层中断会变成普通返回字段而不会暂停外层） |
| `tool` | 业务操作 / 工具 | `tool_id` + `tool_version`（后端白名单注册表）+ `inputs: Record<string, IFlowValue>` + `timeout_seconds` | async wrapper node：按工具 JSON Schema 校验解析后输入 → 调已注册 `BaseTool`（写操作工具须标 `side_effect: "write"` 且强制审批或幂等键）→ 写 `node_outputs.<node_id>` |
| `assign` | 结果汇总 / 变量赋值 | `values: Record<string, IFlowValue>` | 同步纯函数节点，写入 `node_outputs.<node_id>`（不产生外部副作用） |
| `condition` | 条件分支（路由节点） | `branches: [{ handle: "if_1", label: "金额≥10万", conditions: [{ left: IFlowValue, op: "eq"\|"neq"\|"gt"\|"gte"\|"lt"\|"lte"\|"in"\|"contains"\|"is_empty"\|"not_empty", right: IFlowValue }], combinator: "and"\|"or" }, ...]` + 隐式内置 `default`（其他情况） | 路由节点用 `add_conditional_edges(source, router_fn, mapping)`：`router_fn` 纯函数按序匹配第一个命中的 branch handle，都不中返回 `default`；**所有出边只经 `add_conditional_edges`，绝不混用静态 `add_edge` 指向同一下游**（实测混用会导致未选中的静态边对应前驱完成后仍触发汇合下游） |
| `approval` | 人工审批（路由节点） | `title`、`approver_role`（角色编码，如 `finance_lead`）、`payload_fields`（展示给审批人看的字段引用列表）、`timeout_hours`（仅记录 SLA 提醒，MVP 不自动驳回）、`allowed_decisions: ["approve","reject"]` | 节点内调 `interrupt({ kind: "approval", node_id, title, approver_role, payload })`；恢复值写回 `node_outputs[node_id] = {"decision": ..., "comment": ...}`；节点后用 `add_conditional_edges` 按 `approve`/`reject` 路由到对应出边（两条命名出边必填；`reject` 可连到结束/驳回通知节点，禁止连回上游） |
| `parallel_fork` | 并行开始（路由节点） | 无业务配置；出度 ≥2 | `add_conditional_edges(fork, fn_returning_list_of_targets, mapping)` 返回所有分支首节点列表（LangGraph 同一超步并行调度）；各分支独立写自己的 `node_outputs[node_id]` key；**分支内部禁止写别的分支 key** |
| `parallel_join` | 并行汇合（汇合节点） | 无业务配置；入度 ≥2，入边必须来自同一 fork 的分支 | 普通节点 `add_edge(branch_tail, join)`，各分支都连普通静态边到 join；LangGraph 在 join 处等齐所有被激活分支后执行一次（实测两路并行都激活时正常汇合一次）；join 只做汇总/空操作，不在 join 上做业务副作用 |
| `subgraph`（Phase 4 / 后续票） | 子流程 | `target_workflow_id` + `target_version`（**必须 pin 到具体已发布版本号**，不允许"跟随最新"）+ `input_mapping` | 引用目标版本编译产物作为子图节点原生挂载（`checkpointer=False` 共享外层 checkpointer），子图内审批中断冒泡到外层；编译期校验引用深度 ≤3 且无循环引用 |
| `batch`（后续增量，不进关键路径） | 批量处理 | `items: IFlowValue`（数组引用）+ `body: IFlowValue[]` 子步骤模板 + `max_iterations`（硬上限 `1..100`）+ `concurrency`（`1..10`） | 受限循环子图，强制 `max_iterations`；如用 `Send`，必须由 `add_conditional_edges` router 返回或节点返回 `Command(update=..., goto=[Send(...)])`（实测直接 `return [Send(...)]` 在普通 dict state 下抛 `InvalidUpdateError`） |

### 3.3 值与变量引用协议（对齐 FlowGram `IFlowValue` 但收紧）

只支持 3 种 JSON 形态（存进 IR `inputs` / `outputs`）：

- 常量：`{ "type": "constant", "content": 100000 }`
- 引用上游：`{ "type": "ref", "content": ["node_extract", "amount"] }` —— 引用的节点必须是当前节点的**支配上游（dominator）**：即从 `start` 到当前节点的所有路径都必须经过被引用节点（不能引用另一条互斥分支或未汇合并行分支内部的节点）。在自由布局下，画布 `canAddLine` 只做连线合法性检查，变量选择器与后端校验器都用支配关系过滤/校验。
- 文本模板：`{ "type": "template", "content": "发票金额：{{node_extract.amount}} 元" }` —— 编译为受限模板渲染函数，只允许 `{{ <node_id>.<field_path> }}` 占位符，**不支持任何函数调用或属性穿透魔法方法**（白名单正则，不用 `eval`）；引用的节点同样必须支配当前节点。

**状态存储约定**：编译出的 `StateGraph` 使用单一 `WorkflowState` TypedDict：

```text
WorkflowState:
  inputs: dict                       # 入口 input（来自 start）
  node_outputs: Annotated[dict[str, Any], merge_node_outputs_reducer]  # key = node_id，各节点只写自己的 key
  meta: dict                         # run_id, workflow_version 等只读元信息
```

并行分支各自写 `node_outputs[branch_node_id]`（不同分支节点 ID 不同），reducer 做字典浅合并，编译期静态校验同一节点 ID 不重复，避免 LangGraph 并行节点写同一个 state key 报 `InvalidUpdateError`。`approval` 节点结果存在 `node_outputs[approval_node_id]`（含 `decision`/`comment`），下游用 `ref` 引用。

---

## 4. 编译期校验（CI / 发布闸门）与运行时规则

### 4.1 校验器分层（给业务人员的错误提示必须"说人话"）

每条校验错误返回结构化 `{ code, severity: "error"|"warning", node_id?, field_path?, message_zh, suggestion_zh }`。示例：`"【条件判断：金额分级】还缺少'其他情况'默认分支，流程遇到不满足条件的发票会无路可走"`，而不是 `missing default_handle`。

1. **结构校验**：JSON Schema 校验 IR 本身；所有节点 ID 全局唯一；引用的 `tool_id` / `agent_ref` / `target_workflow_id` 存在且用户有权限使用；`nodes` 非空且 `start` 恰好 1 个。
2. **拓扑与端口校验**（自由布局扁平 DAG）：全图无环；从 `start` 出发所有节点可达且 `END` 可达；每个非 `end` 节点出度 ≥1；`condition` 出边必须包含 `default` handle（"其他情况"）且其余 handle 不重复；`approval` 出边必须恰好有 `approve` 和 `reject` 两个 handle 各至少一条；`parallel_fork` 出度 ≥2 且所有分支经其内部节点最终到达同一个直接后支配 `parallel_join`，分支不得提前连到外部节点；`parallel_join` 入边均来自同一 fork；普通节点不得用静态边绕开路由节点端口。
3. **变量与类型校验**：
  - 每个 `ref` 引用的节点必须是当前节点的**支配上游（dominator）**：从 `start` 到当前节点的所有路径都必须经过被引用节点；不能引用另一条互斥分支或未汇合并行分支内部的节点。条件分支想导出统一结论，可在各分支内用 `assign` 节点写同名字段，再由汇合后的 `condition`/`assign` 或统一 `end` 的 `outputs` 引用（若引用分支内节点，则必须保证所有路径都有该节点或改在汇合节点统一读取；MVP 推荐在 `end.outputs` 里用分支内结果经汇合后的 `assign` 汇总）。
   - 引用字段存在于上游节点的 `output_schema`（`start` 则为 `input_schema`）；类型兼容（`integer` 可给 `number`，反之需显式提示；`string` 模板插值只接受标量）。
   - 必填输入字段全部已绑定或填了常量，不能留空。
4. **安全与合规校验**：
   - 所有带写副作用标记（`side_effect: "write"`）的 `tool` 节点：要么工作流配置声明 `idempotency: true` 且输入里能映射唯一业务键，要么上游路径上强制存在 `approval` 节点（可配置严格策略，MVP 默认对高风险工具强制此规则）。
   - `approval` 节点必须指定有效 `approver_role`，且该角色在当前空间内至少有一名可分配用户（防流程发出后无人可批卡死）。
5. **限额与预算校验**：
   - `agent` 节点必须有 `model_call_run_limit`（默认保守值如 8，配置上限如 30）和 `timeout_seconds`（默认如 120s）；`tool` 节点有 `timeout_seconds`。
   - 全图 `max_node_executions` 上限（如默认 200）与 `run_timeout_seconds`（默认 1800s）；编译时把 `WorkflowGraph` 的 `recursion_limit` 设为基于节点数的安全上界（如 `max(50, 节点数 * 10)`），同时在内嵌 agent 构造参数/包装层限制其内部循环（**不依赖外层 config 覆盖子图 9999 的限制**，而是构造 agent 时用不带 `9999` bound config 的 `create_agent` 或在 wrapper 内独立 `.invoke` 并传入受控 `recursion_limit`——Day-0 验证具体覆盖方式，见 §7 风险 R2）。
6. **子流程版本 pin 校验**：`subgraph` 节点的 `target_version` 必须已发布且状态正常；递归展开引用图深度 ≤3，禁止子流程引用自己或形成循环引用。

### 4.2 草稿、版本与权限规则（面向业务人员）

- **三个动作权限分开**（权限点可对应到同一后端用户的角色集合，测试/内网早期可一个管理员身兼多角色，但接口层必须分开校验）：
  - `workflow:edit`：保存草稿、删除草稿（不能删别人已发布版本）、发起试运行。
  - `workflow:publish`：点"发布"→ 后端跑完整校验器 → 若配置要求，必须先有至少一次同版本内容的"试运行成功记录" → 生成单调递增的 `version`（如 `v1`, `v2`）与不可变 `ir_snapshot` + 内容 SHA256 → 更新模块对外可用的版本指针。
  - `workflow:run`：运行某个 `workflow_id` 的已发布版本（默认跑最新发布版，显式传 `version` 可复现旧版）。
- **草稿存储**：Postgres 表 `workflow_drafts`（`workflow_id` PK，`title`，`draft_ir` JSONB，`revision` int，`updated_by`，`updated_at`），更新必须带 `expected_revision`，不一致返回 `409 Conflict`（前端提示"他人已修改"）。
- **发布快照**：`workflow_versions`（`workflow_id`, `version` 联合主键，`ir_snapshot` JSONB，`ir_sha256`，`published_by`, `published_at`，`validation_report` JSONB）。**发布后永不修改、永不物理删除**（下线只做标记 `deprecated`）。
  - **`ir_sha256` 计算口径（防"拖一下节点就要重跑测试"）**：规范化时剔除每个节点上的 `ui` 子对象（坐标等纯展示字段）以及 `workflow_id`/`version`；对象 key 按字典序排序；`nodes` 按 `id` 排序、`edges` 按 `(source, target, source_handle)` 排序（自由布局下画布数组顺序无业务语义）；`condition` 的 `branches` 数组顺序保留（评估顺序有语义）；`title` 等业务字段保留；JSON 紧凑序列化后取 SHA256。
- **运行记录**：`runs`（`run_id` PK，`thread_id`，`workflow_id`，`version`（或 `draft` 试运行标记 + 草稿快照 hash），`status`，`input_json`，`output_json`，`error`，`started_at`, `finished_at`）+ `run_events`（`(run_id, seq)` 联合主键，`event_type`，`payload` JSONB，`ts`）。
  - **试运行（debug run）钉住"发起那一刻的草稿快照"**：业务同学点"试运行"后就算继续改画布，也不影响正在跑的这次试运行。

### 4.3 审批与恢复（HITL）细节

- 审批主键是平台生成的 `interrupt_id`（UUID），**不是** `run_id` 或 LangGraph 内部 checkpoint id。
- 收到审批单的人不一定是发起人：按 `approver_role` 查可审批人列表；`GET /api/v1/interrupts?status=pending` 只返回当前用户有权限处理的待办。
- 恢复接口：`POST /api/v1/runs/{run_id}/interrupts/{interrupt_id}/resume`，body `{ decision: "approve" | "reject", comment?: string, request_id: string }`（前端每次打开审批弹窗生成一个 `request_id`，重试/防双击复用同一个）。
  - **原子抢占 + 失败可恢复状态机**（内审修订：绝不能先把 DB 置 `resolved` 再去跑图，否则图中途崩溃就永远卡在"已审批但 run 未推进"）：
    1. 开启 DB 事务 `SELECT ... FOR UPDATE` 锁该行，校验状态与 `approver_role`：若已是 `resolved` → 直接返回已保存的首次处理结果（200，幂等）；若是 `resuming` 且 `resume_started_at` 在 60s 租约内 → 返回 `202/409` 提示"正在恢复执行中，请稍候"；否则执行原子状态迁移 `pending`（或超时未完成的 `resuming`）→ `resuming`，记录 `decision/comment/resume_started_at` 后提交事务。
    2. 在事务外调用 `graph.ainvoke(Command(resume=...))`（同 `thread_id`）。
    3. 图成功返回后，第二个事务把 `interrupts` 置 `resolved` 并写入结果；**若 `ainvoke` 抛异常或超时，把状态回退为 `pending`**（或标记 `resume_error` 但允许用相同 `request_id` 重试——LangGraph `interrupt` 恢复在失败回滚到 checkpoint 后可安全重试，前提是下游工具副作用做好幂等）；服务启动时把卡在 `resuming` 超过租约的行重置回 `pending`，保证审批不会永久卡死。
  - 对 `approval` 节点：调 `graph.ainvoke(Command(resume={"interrupt_id":..., "decision":..., "comment":...}), config={"configurable":{"thread_id":...}})`。
  - 对内嵌 `agent` 节点工具审批（`interrupt_on` 透传，**Phase 3 才开启节点内部工具审批，MVP 工作流级只用显式 `approval` 步骤**）：子图原生挂载时中断会冒泡到外层，`__interrupt__` 值里带 `action_requests`（含工具调用参数），把每项 `action` 翻译成同一 `interrupts` 表记录（一次 run 可能一次冒泡多个并发工具的待批项，外层 `interrupts` 表需支持一个 run 下多条 pending 记录或聚合为一个批次 `interrupt_batch_id`——MVP 规避此复杂度：预注册的 workflow agent 模板**关闭 `interrupt_on` 内部工具审批**，统一由工作流里的显式 `approval` 步骤把关，子 agent 只跑非交互只读或幂等工具）。
- **取消**：`POST /api/v1/runs/{run_id}/cancel` 取消正在执行或等待审批的 run；已进入 pending 的 `interrupts` 标记为 `cancelled`，后续 resume 返回 `409`。

### 4.4 对前端模块的 API 与 SSE 契约（MVP 范围）

前缀统一 `/api/v1`（对齐交接文档前端约定，收敛为薄服务必需的接口）：

| 接口 | 说明 |
| --- | --- |
| `GET /api/v1/modules` | 返回当前用户可见、已发布的模块清单：`{ module_id, title, workflow_id, version, mode: "workflow", input_schema, ui_schema?, acl }` |
| `GET /api/v1/workflows` / `POST /api/v1/workflows` | 工作流草稿列表 / 新建草稿（可基于内置"发票审核"模板） |
| `GET /api/v1/workflows/{id}/draft` / `PUT /api/v1/workflows/{id}/draft` | 读草稿（返回 `draft_ir` + `revision`）/ 带 `expected_revision` 乐观锁保存草稿（存的是**语义 IR**，前端 adapter 负责 FlowGram JSON ↔ IR） |
| `POST /api/v1/workflows/{id}/validate` | body `{ ir }` 或省略（用已存草稿）→ 返回结构化中文校验报告 + 解析后的节点变量目录（供前端变量选择器兜底） |
| `POST /api/v1/workflows/{id}/publish` | body `{ expected_revision?, change_note? }` → 发布不可变版本，返回 `{ version, ir_sha256 }` |
| `POST /api/v1/workflows/{id}/runs` | body `{ mode: "draft"\|"published", version?, input }` → 校验输入 schema 后异步启动 run（`asyncio` 后台任务，进程内执行器 MVP），返回 `{ run_id, thread_id, status }` |
| `POST /api/v1/modules/{module_id}/runs` | 业务模块正式运行入口（只跑已发布版本） |
| `GET /api/v1/runs/{run_id}` | run 状态、当前 `node_states`（各节点 `pending/running/waiting/succeeded/failed/skipped`）、输出、错误摘要 |
| `GET /api/v1/runs/{run_id}/stream` | SSE；支持 `Last-Event-ID` 请求头重放 `seq > Last-Event-ID` 的历史事件后再推实时事件 |
| `POST /api/v1/runs/{run_id}/cancel` | 取消 run |
| `GET /api/v1/runs/{run_id}/interrupts` + 上述 `resume` | 查看与恢复审批 |

SSE 事件信封：`{ "seq": 12, "run_id": "...", "ts": "2026-12-25T...Z", "type": "node.completed", "data": { "node_id": "...", ... } }`。

事件类型（只发这 8 种 MVP 事件）：`run.started`、`node.started`、`node.completed`、`node.failed`、`interrupt`（含 `interrupt_id`、`node_id`、`title`、`approver_role`、`payload`）、`run.resumed`、`run.completed`、`run.failed`、`run.cancelled`（外加 15s `heartbeat` 注释帧 `: ping`，不带 `seq` 或复用不推进业务 seq——推荐 SSE comment 帧 `: heartbeat`，避免干扰 `Last-Event-ID`）。`token delta` **不进 `run_events` 表**，MVP 画布只展示节点级状态与节点完成摘要，不刷 token 流。

---

## 5. 前端设计（FlowGram + 业务人员友好）

### 5.1 前端工程落位

- 位置：`examples/workflow-platform/web/`（React 18 + TypeScript + Vite；放在后端包 `web/` 子目录，Python 的 `pyproject.toml` 与 lockfile 检查都不会误扫它，前后端 PR 共用 scope `examples`；`web/dist` 作为独立前端静态产物部署，不打包进 Python wheel）。
- FlowGram 依赖（pin `1.0.16`）：按 P1 拍板引 **`@flowgram.ai/free-layout-editor`**（自由布局），共用 `@flowgram.ai/editor`（导出插件 `@flowgram.ai/export-plugin` 可选，用于导出流程图 PNG 给业务评审看）。
- **布局与节点形态（自由布局）**：
  - 左侧：精简节点面板（AI 助手、业务工具、条件分支、并行开始/并行汇合、人工审批、子流程、结果汇总），点击或拖拽到画布插入；「条件分支」「人工审批」「并行开始/汇合」用预配置端口的节点模板（如审批节点带 `approve`、`reject` 两个输出端口；条件节点带各分支 + `default` 输出端口；`parallel_fork` 带多个输出端口；`parallel_join` 带多输入端口）。
  - 中间：自由布局流程画布（任意拖拽位置与连线、缩放/适应屏幕、撤销重做、复制节点；只读运行态时禁用编辑按钮；拖动节点位置不改逻辑 hash）。
  - 右侧：节点配置抽屉/面板（中文表单，分"基本设置 / 输入数据 / 输出字段 / 高级限制"四个 tab）。
- **组件库决策**：不在不了解现有业务前端组件库的情况下强引 Semi Design 全家桶。画布外壳用无样式容器 + 自有轻量 CSS（或现有业务 UI 库），`formMeta.render` 里用业务前端已有的 React 组件渲染表单。Day-0 用 1 天确认 FlowGram `free-layout-editor` 在未装 Semi UI 时能独立渲染基础画布与自定义多端口节点（已核实 `free-layout-editor` 依赖列表不含 `semi-ui`；但官方 `form-materials` 含 `semi-ui`，我们不整包引）。

### 5.2 前端 ↔ 语义 IR 双向转换（防双源真相的关键）

- **事实源**：后端保存和编译的永远是**语义 Workflow IR**（不含像素坐标，坐标放 IR 的 `ui` 扩展字段或独立 `layout_hint` 里允许透传但不参与编译与 hash 语义比对——推荐：`ir.ui.positions` 存放坐标但**计算发布 hash 时剔除 `ui` 字段**，避免拖动一下节点就被当成逻辑变更要重新跑试运行）。
- `toCanvasJSON(ir, nodeCatalog)` 与 `fromCanvasJSON(docJSON, nodeCatalog)` 两个纯函数放在 `examples/workflow-platform/web/src/workflow-adapter/`：
  - **自由布局 `WorkflowJSON` ↔ 扁平 DAG IR**：画布节点 `id/type/data` 直接对应 IR `nodes[].id/type/config`；画布边 `{sourceNodeID, targetNodeID, sourcePortID, targetPortID}` 对应 IR `edges[].{source, target, source_handle}`（`sourcePortID` 即 `source_handle`；条件/审批节点在 `nodeRegistries` 中声明多输出端口，端口 ID 与 handle 一一对应）；节点 `meta.position` 写入 `ir.ui.positions[nodeId]`（仅 UI，不进逻辑 hash）。
  - **adapter 只保留在前端一份**：后端只认扁平 DAG IR，不再写第二套 IR 转换器；自由布局拖动/重排只改 `meta.position`，保存时不影响 `ir_sha256`。
  - `ref` 变量在画布节点 `data.inputsValues` 里直接存 `{ type: "ref", content: ["<node_id>", "<field>"] }`（与 FlowGram `IFlowValue` 同构），adapter 只做结构映射与端口规范化，逻辑 diff 最小化。

### 5.3 业务人员防错体验（验收必查）

1. **只能加允许的节点与连线**：节点库只展示当前环境已启用的节点类型；用 `FreeLayoutProps.canAddLine` 在拖线时拒绝成环、拒绝 `start` 入边、`end` 出边、拒绝绕过条件/审批端口等非法连接，并给出中文原因（`isErrorLine`/`isDisabledPort` 配合视觉标红）；保存前后端校验器再次兜底。
2. **变量选择器只列合法上游**：点输入框旁的"选变量"，弹出的树只包含 `start` 和当前节点拓扑上游节点的已声明输出字段（带中文标签，如"发票提取.价税合计（数字）"），不让业务手敲 `node_8f3a.result[0]`。
3. **条件分支图形化**：`condition` 节点显示为"如果 [变量] [大于等于] [常量] … 否则 …"，新增/删除分支按钮直接在分支头操作；删掉某条分支时弹确认"这条分支下的 3 个节点会一起删除还是移到分支外？"（MVP 简化为：不允许删除非空分支，先清空分支内节点）。
4. **一键中文体检**：点"检查流程"，把后端 `/validate` 返回的错误聚合成左侧面板列表，点击某条自动选中并滚动到问题节点、高亮对应表单字段。
5. **画布内试运行与运行态高亮**：试运行时用表单填 `input_schema`（用 JSON Schema 自动生成表单，不给业务看 JSON）；SSE 连上后在节点右上角显示状态圆点/图标与耗时；遇到审批，节点显示"等待 XX 角色审批"徽标 + 弹出/跳转审批卡片；完成后点击任意已完成节点可看"输入 / 输出 / 报错原因"。

---

## 6. 示例业务流："发票审核"（贯穿开发与验收的样例）

为什么选它：覆盖 `start` + `agent`（发票要素提取）+ `tool`（调用内部发票台账查验/落库）+ `condition`（金额与查验结果分级）+ `parallel`（税务合规检查 ∥ 预算额度检查）+ `approval`（大额财务主管审批）+ 驳回/通过两个 `end` 分支，且业务方能一眼看懂，不涉密（用本地 fixture 假数据）。

流程骨架（自由布局扁平 DAG IR）：

1. `start`：输入 `{ invoice_image_ref: string, applicant_id: string, department: string }`。
2. `agent` `extract_invoice`（"发票要素提取"）：输出 `{ invoice_no, amount: number, seller_tax_id, category }`（用本地假模型 `FakeChatModel` 返回固定结构化 JSON 做单测和本地演示，无需真实 API Key）。
3. `tool` `verify_invoice`（"查验发票真伪"）：输入引用 `extract_invoice.invoice_no`；本地注册表提供一个内存 fixture 工具模拟返回 `{ verified: true, risk_level: "low" }`。
4. `parallel_fork` `reviews_fork`：扇出两条并行分支——分支 A `agent` 合规初审、分支 B `tool` 预算查询；两条分支尾部都连到 `parallel_join` `reviews_join`（join 后放一个 `assign` 汇总两个分支结果，供后续引用；满足 fork/join 直接后支配约束）。
5. `condition` `amount_check`：分支 `high`（`extract_invoice.amount >= 50000`）→ `approval` `finance_approval`（`approve` → `assign` 写 `result="approved"`；`reject` → `assign` 写 `result="rejected"` 并带 `finance_approval.comment`）；分支 `default`（其他情况）→ `assign` 写 `result="approved"`（或高风险复核）。
6. `end`：汇总各路径的 `assign` 输出，返回 `{ result, invoice_no, amount, reason }`。

> 注：上面为了表达"通过 vs 拒绝"和"不同路径结果汇总"用了轻量 `assign` 节点（把一组 `key: IFlowValue` 写入 `node_outputs.<node_id>`）。自由布局下 `approval` 的 `approve`/`reject` 是显式命名端口，`condition` 的 `high`/`default` 也是显式命名端口；`end` 可接多条入边，`outputs` 按需引用汇合后的结果（MVP 推荐经汇合后的 `assign` 统一汇总，避免引用未走到的分支内节点）。

---

## 7. 风险、安全与并发边界

| 编号 | 风险 | 应对方案 |
| --- | --- | --- |
| R1 | 内嵌 `create_deep_agent` 带 `recursion_limit=9999` bound config，外层 config 压不住；且限额中间件 `exit_behavior="end"` 只注入提示结束模型循环、不抛异常，外层容易把超限当成"正常完成" | ① 预注册的 agent 模板在构造时显式注入 `ModelCallLimitMiddleware`/`ToolCallLimitMiddleware` 且 **`exit_behavior="error"`**（抛 `ModelCallLimitExceededError`/`ToolCallLimitExceededError`，编译节点捕获后把该步骤标记为 `failed` 并给出"AI 助手调用次数超限"中文错误）；② agent 节点挂载用 `add_node` 子图原生挂载以保留 checkpointer 继承与中断冒泡，节点内部步数硬兜底由 `ToolCallLimit`/`ModelCallLimit` middleware 保证（比递归步数更准，不依赖被 `9999` 盖住的 `recursion_limit`）；Day-0 用 `uv sync` 后的项目环境再实测一遍 `langchain>=1.5.2` 下该行为 |
| R2 | 进程内 `asyncio.create_task` 跑后台 run，服务重启后正在跑的 run 卡在 `running` | MVP 接受单实例执行器：启动时把 DB 里状态为 `running`（或卡在 `resuming` 超租约）但无活跃任务的 run 标记为 `failed`（`error_code: "server_restarted"`，提示用户重跑），或标记 `interrupted` 的不受影响（重启后仍能从 Postgres checkpointer resume）；后台 task 持有强引用集合防 GC，task 异常必须回调更新 `runs.status` |
| R3 | SSE 断线重连丢事件或重复推送 | `run_events` 表 `(run_id, seq)` 唯一约束（事务内用 PG sequence 或 per-run 计数器 `SELECT ... FOR UPDATE` 分配 `seq`）；SSE 先查表补 `seq > Last-Event-ID` 的事件再订阅内存 pub/sub（订阅在查表之前先建立缓冲，防查表与订阅间隙丢事件） |
| R4 | 前端自由布局画布 JSON 与扁平 DAG IR 转换丢信息（端口 `source_handle`、条件分支评估顺序、变量引用 `ref`、坐标） | adapter 纯函数 round-trip 测试（`fromCanvas(toCanvas(ir)) == ir`，忽略 `ui` 坐标）；`condition` 的 `branches` 评估顺序存入节点 `config` 而不依赖画布端口渲染顺序；`canAddLine` + 后端校验器双重拦截非法连接/成环/非法并行汇合 |
| R5 | 模板注入 / 表达式注入 / SSRF | 禁 `expression` 类型；模板只做字面占位替换；`tool` 节点只调后端白名单注册表中的 Python callable，不开放自由 HTTP URL 请求节点（业务要调接口由开发封装成带鉴权与固定域名的 `tool`） |
| R6 | 多人同时改草稿互相覆盖、多人同时点审批导致重复执行 | 草稿 `revision` 乐观锁（409）；`interrupts` 行用 `UPDATE ... WHERE status='pending'` 原子状态迁移（或 PG `FOR UPDATE SKIP LOCKED` / 事务唯一约束）保证只有一个 resume 请求能把 `pending → resolved` |
| R7 | 上游 fork 仓库 CI 门禁在私有 origin 上误伤 PR（issue link、markdown、scope、curated-apply 等） | 开工 Day-0 确认协作模式：若是纯内部私有开发，在集成 PR 里单独关闭或限定 `github.repository == 'langchain-ai/deepagents'` 的上游治理类 workflow（单独一个 `ci(repo): ...` 提交，绝不混进业务代码 PR），否则所有开发 PR 都会卡在标签和 issue 检查上 |
| R8 | 业务误解"试运行过 = 已上线" | 试运行跑草稿快照且模块接口 `/modules/{id}/runs` **只接受已发布版本**；UI 上"试运行"和"发布上线"按钮颜色、位置、确认弹窗明确区分 |

---

## 8. 阶段计划（Phase 0–4）与验收标准

人力与工期为**估算**（假设 1 名 Python 后端 + 1 名 React 前端 + 0.3 名熟悉业务方验收，全职投入；若 1 人全栈串行做，总人日不变、日历时间约乘 1.8）。

| 阶段 | 目标（业务视角里程碑） | 估算人日 | 阶段出口验收标准（全部可测/可演示） |
| --- | --- | --- | --- |
| **Phase 0：Day-0 技术体检与仓库门禁清理** | 确认 FlowGram 在无 Semi UI 环境下能渲染固定/自由布局并做表单校验；确认 `recursion_limit` 合并行为；确认本仓分支与 CI 策略 | 2–3 人日 | ① 空 React demo 页能渲染含 `start/agent/condition/end` 的画布并输出 `toJSON()`；② 实测脚本证明内嵌 agent 内部步数上限确实被压住（跑一个必循环的假模型，在设定步数内停下）；③ 确定分支命名（符合 `<github-username>/<scope>/<desc>`，scope 用 `infra`/`sdk`/`examples`/`docs`）与 PR 合入目标 |
| **Phase 1：IR 契约 + 编译器骨架 + 薄运行服务（命令行/测试直接驱动，不做一次性临时 UI）** | 后端能校验自由布局扁平 DAG IR、编译成 LangGraph `StateGraph`，存 Postgres checkpoint，跑"发票审核"全链路，审批可暂停恢复，SSE 可订阅重放 | 10–14 人日 | 见 §8.1 A1–A8 |
| **Phase 2：FlowGram 自由布局画布 MVP + 发布版本 + 审批待办（业务人员能画、试跑、审批、发布并被模块调用）** | 一次性把工作台直接建在 FlowGram 自由布局画布上：中文节点表单、合法变量选择器、中文校验面板、草稿乐观锁与发布版本、画布内试运行状态高亮、独立审批待办页与 `/modules` 接口 | 20–26 人日 | 见 §8.1 B1–B8、C1–C7 |
| **Phase 3：权限分离、审批隔离与多节点组合加固** | 编辑/发布/运行/审批角色隔离、防自批与双击原子恢复、敏感字段脱敏、并发审批稳定性、更多业务模板沉淀 | 6–9 人日 | 见 §8.1 C1–C7 权限与隔离项 |
| **Phase 4：生产硬化与交付回归（按内网试点需要裁剪）** | 多实例执行队列或明确的单实例运维边界、正式 SSO/RBAC 对接、审计导出、压测基线、子流程 `subgraph`（`batch` 按需另排） | 8–12 人日 | 见 §8.1 D1–D5 |

> **合计估算**：MVP 核心闭环（Phase 0 + 1 + 2 + 3）约 **38–52 人日**（按后端 1 人 + 前端 1 人并行约 **6–7 周日历时间**；若 1 人全栈串行约 9–11 周）。Phase 4 按生产裁剪范围另计约 8–12 人日。

### 8.1 分层验收标准明细

#### Phase 1（后端核心闭环）

- **A1（IR 校验）**：给定合法"发票审核"自由布局扁平 DAG IR 通过校验；注入以下错误时校验报告 `valid=false` 且中文错误精确定位 `node_id`（API 返回 422 与报告体）：① 节点 ID 重复；② 引用不存在的工具或 agent 模板；③ `condition` 缺 `default` handle 或重复 handle；④ `approval` 缺 `approve`/`reject` 任一 handle；⑤ `parallel_fork` 少于 2 条分支、分支提前连到外部节点或未汇到同一 `parallel_join`；⑥ 图中存在环（如把驳回连回上游）；⑦ `ref` 引用非支配上游节点或后续节点（作用域穿透）；⑧ `ref` 字段类型不匹配（如字符串传给数字参数）；⑨ 模板含函数调用/属性穿透等非法占位符；⑩ `approval` 无审批角色或角色下无可审批人；⑪ `limits` 缺失或数值超过允许上限。
- **A2（编译确定性与逻辑 hash）**：同一份语义 IR 仅 `ui.positions`（节点坐标）不同或 `nodes`/`edges` 数组顺序不同时，`ir_sha256`（按 §4.2 规范化规则剔除 `ui`、按 id 排序后计算）完全一致；而修改条件阈值、调整 `condition.branches` 评估顺序、增删边或改变审批角色时 `ir_sha256` 必须改变。
- **A3（编译执行正确性）**：使用 `MemorySaver` + 离线 `FakeChatModel`/fixture 工具，编译后的 `StateGraph` 运行"发票审核"小额分支输出 `approved` 结果，`node_outputs` 含各节点产出且无并行 state key 冲突。
- **A4（审批暂停与恢复）**：大额分支进入 `approval` 节点后 run 状态变 `interrupted`，产生唯一 `interrupt_id` 和 `interrupt` 事件，payload 只含配置声明的 `payload_fields`；用 `Command(resume=...)` 恢复后按 `approve`/`reject` 走随后的 `condition` 块到对应结果；两个分支下，前面的 `extract_invoice` 与并行块节点调用次数都**恰好 1 次**（不重跑）。额外测一个内嵌 `agent` 子图原生挂载场景：确认子 agent 作为子图节点挂载时配置的工具中断语义符合预期（MVP 默认关闭子 agent `interrupt_on`）。
- **A5（限额护栏）**：在项目 `uv sync --all-groups` 安装的实际依赖版本（`langchain>=1.5.2`）下，构造一个会连续发起工具调用的假模型 agent 节点，配置 `tool_call_run_limit=3` 且 `exit_behavior="error"`（严禁 `"continue"`），第 3 次调用后节点以明确失败状态结束（节点失败原因含"工具调用次数超限"中文提示），且整个 `pytest` 单测 5 秒内完成。
- **A6（API 与权限）**：无权限角色调 `PUT /draft` 返回 403、调 `POST /publish` 返回 403；正常角色可保存和发布；错误 `expected_revision` 返回 409；`/modules` 只返回已发布模块，`POST /modules/{id}/runs` 只接受已发布版本。
- **A7（SSE 断线重放）**：跑一个 6+ 节点的流程，客户端收到前 4 个事件后断开，带 `Last-Event-ID: <第4条seq>` 重连，收到的事件序列与一次性读完的事件序列 `seq` 严格递增连续、无丢失无重复业务事件。
- **A8（重启后审批可恢复）**：run 进入审批暂停后，重启 FastAPI 应用实例（复用同一个 Postgres 数据库），查询 run 仍为 `interrupted`，调 `resume` 能从原审批节点继续成功走到终态。

#### Phase 2（FlowGram 业务画布）

- **B1（模板开箱）**：业务人员打开"发票审核"模板，画布自动渲染中文节点名与分支，不需要配置任何环境变量即可在 mock 模式下看到完整图。
- **B2（round-trip 不丢数据）**：模板 IR 加载进自由布局画布 → 拖动节点位置（不改逻辑）→ 保存草稿 → 重新加载，逻辑 IR（剔除 `ui`、规范排序后）diff 为空，且后端 `ir_sha256` 与保存前一致（**仅移动位置不触发"逻辑已变更需重新试运行"标记**）；条件/审批多端口与并行 fork/join 边在 round-trip 后端口 handle 不变。
- **B3（变量选择器约束）**：在"常规线"的条件或工具节点里打开变量选择器，列表中**不出现**后续节点和另一并行分支未汇聚节点的输出变量；只出现 `start` 和上游节点按 `output_schema` 声明的字段，且显示中文标题和类型。
- **B4（中文校验面板）**：故意删掉条件默认分支、断开必填参数，点击"检查流程"在 1 秒内（后端本地计算）看到中文提示列表；点击错误项画布自动聚焦到对应节点并在右侧表单标红对应字段。
- **B5（试运行状态与节点详情）**：点"试运行"弹出由 `input_schema` 渲染的中文表单（含必填校验）；提交后画布节点按实际执行顺序依次变蓝（运行中）→绿（成功）→等待审批图标→绿；失败节点变红且点击查看错误摘要；审批通过后页面无需手动刷新，SSE 自动驱动状态更新。
- **B6（乐观锁冲突）**：两个浏览器标签页打开同一草稿，A 保存成功，B 再保存弹出明确冲突提示而不是静默覆盖 A 的修改。
- **B7（撤销/重做与快捷键）**：添加、移动、删除节点与编辑表单字段支持 `Ctrl/Cmd+Z` / `Shift+Cmd+Z`，且在画布外输入框打字时快捷键不误删画布节点。
- **B8（节点禁用与防呆）**：画布上无法创建环（尝试连回上游被禁止并给出中文原因）；非编辑权限用户进入画布时所有拖拽、删除、表单编辑入口禁用或隐藏。

#### Phase 3（审批工作台、发布与版本 pin）

- **C1（统一待办隔离）**：用户甲是 `finance_lead`、用户乙不是；同一笔待审批 run 只有甲在 `GET /interrupts?status=pending` 里看得到且能 resume，乙调用 resume 返回 403/404；发起人若不是 `finance_lead` 也不能自审（防自批）。
- **C2（防双击与失败可恢复）**：对同一 `interrupt_id` 并发发送 2 个 `approve` 请求，后端只让图恢复执行 1 次（下游写工具调用次数 = 1），数据库 `interrupts` 状态为 `resolved` 且记录首个处理人；额外用 monkeypatch 模拟第一次恢复时图抛临时网络异常 → 该 `interrupt` 自动回退为 `pending` 并记录 `resume_error`，用户重试同一 `request_id` 能成功恢复执行。
- **C3（发布权限与版本不可变）**：只有 `edit` 权限无 `publish` 权限的账号点发布收到 403；发布后修改草稿并再次发布产生新版本 `v2`，`v1` 的 `ir_snapshot` 和 `ir_sha256` 完全不变。
- **C4（旧 run 钉旧版本恢复）**：用 `v1` 发起大额 run 并停在审批 → 修改 `approval` 后续节点逻辑并发布 `v2` → 恢复旧 run，旧 run 依然按 `v1` 图走到 `v1` 的终点结构；新发起的 run 按 `v2` 执行。
- **C5（模块接入闭环）**：模拟业务前端只调 4 个接口（`GET /modules` → `POST /modules/{id}/runs` → `GET /runs/{id}/stream` → `resume`）即可完成一次带审批的发票审核全流程，不接触 FlowGram 画布内部结构。
- **C6（试运行与正式运行隔离）**：业务模块调 `POST /modules/{id}/runs` 时，即使该 workflow 有未发布草稿变更，执行的仍是上一次发布的版本。
- **C7（数据最小化与脱敏）**：SSE 与 `run_events` 中**不出现**模型完整 system prompt、API Key、完整工具密钥参数（工具 `node.completed` 事件默认只携带摘要/状态，完整输出需权限查 run detail，MVP 对标记 `sensitive: true` 的工具字段在 SSE payload 中做掩码）。

#### Phase 4（硬化，内网试点前按裁剪范围验收）

- **D1（审计可查）**：每次草稿保存、发布、审批（通过/驳回/意见）、取消均记录操作人、时间、对象与版本号。
- **D2（超时与取消穿透）**：工具执行超过节点 `timeout_seconds` 自动失败且不占死 worker；取消运行中的 run 后状态在限定时间内（如 5s）变为 `cancelled`，SSE 收到 `run.cancelled`。
- **D3（负载基线）**：在单机 Postgres + 单后端实例下，模拟 20 个并发审批挂起 + 20 个并发运行工作流，API（草稿保存/查询待办）P95 ≤ 500ms（不含 LLM 节点本身的推理耗时），SSE 事件从落库到推送延迟 P95 ≤ 1s（**待 Day-0 环境确认机器规格后校准此数字**）。
- **D4（多实例恢复或明确部署约束）**：若上多实例，后台任务队列改为 Postgres 队列（参考 `03` L309 `FOR UPDATE SKIP LOCKED`）且同一 run 不会被两个 worker 同时执行；若维持单实例，部署文档明确单副本并配置健康检查自动拉起。
- **D5（子流程/批量上界）**：若纳入本期收尾，`subgraph` 深度 >3 编译拒绝、版本 pin 生效；`batch` 超过 `max_iterations` 被截断并给出明确提示。

---

## 9. 测试与构建控频红线（写入后续执行契约）

### 9.1 Python 后端（`examples/workflow-platform/`）

- 包布局：`pyproject.toml`（项目名 `deepagents-workflow-platform`，`requires-python = ">=3.11,<4.0"`，`[tool.uv.sources]` 将 `deepagents` 指向 `../../libs/deepagents` editable path；依赖 `fastapi`、`uvicorn`、`langgraph-checkpoint-postgres>=3.1.3,<3.2.0`、`psycopg[binary]` 或 `asyncpg`、`jsonschema` 等，新增依赖在 PR 中写明维护与许可理由）、`Makefile`（仿照 `libs/deepagents/Makefile`：`UV_FROZEN = true`、`test` 带 `--disable-socket --allow-unix-socket` 与可清空的 `COV_ARGS`）、`workflow_platform/`（按 `ir/`、`compiler/`、`executor/`、`server/`、`storage/` 拆子模块，单文件 ≤500 行）、`tests/unit_tests/`（离线单测）与 `tests/integration_tests/`（本地 Postgres，单独命令跑）。**不加入** `release-please-config.json`（与 `examples/async-subagent-server` 一致，不对外发布 PyPI）。
- `pyproject.toml` 自带 `[tool.ruff]`（`line-length = 150`）与 `[tool.pytest.ini_options]`（`asyncio_mode = "auto"`、`filterwarnings = ["error"]`、`addopts = "-m 'not benchmark'"`），仓库根没有 `pyproject.toml` 不会继承。打包配置须排除 `web/`。
- **CI 接入（第 01 票集中做，单独提 PR 跑全量）**：在 `.github/workflows/ci.yml` 的 `changes.filters` 加 `workflow-platform`（匹配 `examples/workflow-platform/**`），新增 `lint-workflow-platform` / `test-workflow-platform` job 调用 `_lint.yml` / `_test.yml`（`python-version: "3.12"`，working-directory `examples/workflow-platform`），纳入 `CI Success` 汇总；前端对应跑 `typecheck`/单测/`build`。因为 `ci.yml` 的 filter 配置让 `.github/workflows/` 改动触发全部包测试，CI 改动必须集中在第 01 票单独 PR 跑，后续业务票不再动 `ci.yml`。标题 scope 用 `examples,ci`（`ci` 是非包 scope 不会触发 `find_offenders`，`examples` 覆盖本包与前端路径），动手前用 `check_pr_scope_files.py` 本地验一次输出为 `[]`。
- 开发依赖用 `uv sync --all-groups` 显式安装（禁止裸跑 `uv run` 隐式改依赖）；首次生成并提交 `examples/workflow-platform/uv.lock`（CI `check_lockfiles` 会查）。
- **本机环境提醒**：本机 conda `deepagents` 环境的 `langchain` 是旧版 `1.2.15`，而仓库要求 `>=1.5.2`（直接 `import deepagents` 报 `ImportError: ModelRefusalMiddleware`）。必须在 `examples/workflow-platform/` 下 `uv sync --all-groups` 建独立 `.venv`，不复用全局 conda 环境。
- 编码途中只做秒级检查：`uv run --no-sync ruff check workflow_platform tests` 与 `uv run --no-sync ty check workflow_platform`。
- **局部快测命令**（不跑全量、不联外网）：
  `cd examples/workflow-platform && make test TEST_FILE=tests/unit_tests/test_compiler.py COV_ARGS= PYTEST_EXTRA="-q"`（或换成 `test_ir.py` / `test_service.py`）。
- **合并门禁**（每个 Phase 收尾各跑一次）：
  `cd examples/workflow-platform && make test COV_ARGS= PYTEST_EXTRA="-q" && make lint`；数据库迁移/并发锁逻辑改动额外跑一次本地 Postgres 集成测试；在仓库根跑 `python3 .github/scripts/checks/check_lockfiles_pre_commit.py` 确认 `uv.lock` 最新。
- 代码规范：遵守根 `AGENTS.md`（Google docstring、类型标注、避免 `Any`、函数约 20 行、错误文本先赋 `msg` 再 raise、不加 `@pytest.mark.asyncio`、warning 视为 error、新文件 ≤500 行）。

### 9.2 前端（`examples/workflow-platform/web/`）

- 命令放在 `examples/workflow-platform/web/package.json` scripts：`typecheck`（`tsc --noEmit`）、`test:unit`（`vitest run`）、`build`（`vite build`）。
- 编码途中只跑 `tsc --noEmit` 与改动单文件的 `vitest run src/workflow-adapter/xxx.test.ts`；**禁止**每改一行全量 `vite build`。
- 合并门禁：在 `examples/workflow-platform/web/` 下跑一次 `npm run typecheck && npm run test:unit && npm run build`。
- E2E（Playwright）只在第 10 票收尾跑一次核心用例（模板加载→校验→发布→模块调用→审批→输出），用本地假模型/假工具后端，**headless 运行不弹窗抢用户桌面焦点**，不访问外部网络。

---

## 10. 建议的纵向切片 Ticket 划分（供 `to-tickets` 使用）

遵循 `to-tickets` 规则：**每张票是一条端到端可独立演示/验收的垂直切片**（后端契约 + API + 能直接看到结果的操作界面 + 测试，而不是先堆一堆纯后端接口再做 UI）；每张票大小控制在单个新上下文窗口内可完成；除 Day-0 技术 spike（只能交付验证性 demo 与实测报告）外，**不造用完即弃的临时前端页面**——前端从第 02 票开始就在最终工作台工程里生长。

| # | Ticket 标题 | Blocked by | 端到端交付（做完能演示什么） |
| --- | --- | --- | --- |
| 01 | Day-0 技术体检、工程骨架与 CI 接入 | None | ① `examples/workflow-platform/`（Python 包 + `uv.lock` + `Makefile` + 测试骨架）与 `examples/workflow-platform/web/`（React+Vite+TS，FlowGram `@flowgram.ai/free-layout-editor` pin `1.0.16`）可独立构建与跑测；② CI 接入并跑过全量门禁（单独 PR，scope `examples,ci`）；③ Day-0 实测报告：FlowGram 自由布局在不引 Semi UI 下渲染自定义多端口节点/中文表单与校验、`toJSON/fromJSON` 与 `canAddLine` 拒绝成环连线正常；在 `langchain>=1.5.2` 独立 venv 下验证限额中间件 `exit_behavior="error"` 拦住死循环假模型、子图挂载 `checkpointer=False` 时中断冒泡与恢复正常；④ 确认私有 `origin` 上是否关闭上游社区门禁（如 `require_issue_link.yml`） |
| 02 | 线性最小工作流端到端：IR 契约 + 编译器 + 运行 API + FlowGram 自由布局试跑 | 01 | 定义 `schema_version: "1.0"` 扁平 DAG IR 基础（`start` + `agent` + `tool` + `assign` + `end` + `nodes/edges` + `IFlowValue` 的 `constant/ref/template`），后端校验（中文错误报告）、编译成带 `MemorySaver` 的 `StateGraph`、内存版 `runs` API 与 SSE；前端首屏用 FlowGram 自由布局加载"发票要素提取 → 查验 → 汇总"模板、能拖动节点位置与编辑输入映射、点"试运行"在画布上看到节点变蓝→绿并看到输出 |
| 03 | 条件分支（`condition`）与变量作用域端到端（自由布局） | 02 | IR/编译器支持 `condition` 多端口路由节点（多分支 handle + 强制 `default` handle，只走 `add_conditional_edges` 不混静态边）；`canAddLine` 拒绝成环与非法连线、`isErrorLine`/`isDisabledPort` 标红；变量选择器与后端用支配关系过滤/校验（只列合法支配上游）；中文校验面板可点击定位；试运行小额与大额流程，画布只高亮实际走到的路径；round-trip 拖动位置不改逻辑 hash |
| 04 | 人工审批与 Postgres 持久化恢复端到端（`approval` + checkpointer + 待办面板 + 草稿保存） | 03 | IR 加 `approval` 多端口路由节点（`approve`/`reject` 两条命名出边）与 `approver_role`；切换 Postgres Checkpointer 与 `workflow_drafts`/`runs`/`run_events` 表落库；画布可加审批节点、试运行触发 `interrupt` 后节点变"等待审批"并推 SSE `interrupt`；工作台内嵌**审批待办面板**列出待办（显示 payload 摘要），点"通过/驳回"后 run 从 checkpoint 恢复继续执行且前序节点调用次数仍为 1，并按决策走对应出边；重启后端后待审批 run 仍能恢复；草稿可保存读取 |
| 05 | 并行/汇合、SSE 断线重放与运行取消端到端 | 04 | IR/编译器加 `parallel_fork`（路由节点，扇出 ≥2 分支）与 `parallel_join`（汇合节点，后支配校验），分支独立写 state key 避免冲突；`limits` 限额校验（节点超时、`max_node_executions`）；SSE 持久化到 `run_events`（事务内单调 `seq`），支持 `Last-Event-ID` 断线重连不丢不重与 `: heartbeat` 心跳；`POST /runs/{id}/cancel` 取消运行或取消挂起审批；画布并行节点渲染与状态实时显示、断线自动重连 |
| 06 | 发布不可变版本 pin、草稿乐观锁与模块对外接口端到端 | 05 | `workflows` / `drafts`（`revision` 乐观锁 409 冲突提示）/ `versions`（不可变快照、剔除 `ui` 的规范 `ir_sha256`）/ `publish` / `modules` / `modules/{id}/runs` API 落地；画布顶栏加"保存草稿""发布上线"（校验报告弹窗）与版本下拉框；第三方脚本只调 `/modules` → `/modules/{id}/runs` → SSE → `resume` 完成全流程，改草稿不影响已发布运行、旧版本审批 run 跨新版本发布仍按旧图恢复 |
| 07 | 节点中文配置表单、模板选择与业务防错完善 | 06 | 为全部节点补齐 `formMeta` 中文表单（AI 助手只能下拉选预注册模板+填补充要求+限额参数、业务工具按注册工具 JSON Schema 渲染入参表单、条件行用字段比较组件、审批配置角色下拉与展示字段勾选；禁 `expression`/代码节点）；变量选择器完整支持类型与作用域过滤；属性面板错误内联标红并与"检查流程"报告双向定位；支持撤销/重做且不与输入框快捷键冲突 |
| 08 | 审批工作台独立页、权限角色隔离与原子恢复加固 | 07 | 工作台分出"流程编排"和"审批中心"两个业务视图；引入 `edit / publish / run / approve` 权限点与用户角色上下文（MVP 先接请求头/JWT 声明映射，预留 SSO）：`approver_role` 过滤待办、非审批角色不可自审、审批 `resuming` 租约与异常回退 `pending`、并发 resume 只执行一次、无权限角色编辑返回 403 且画布只读、`sensitive` 字段在 SSE/摘要中掩码 |
| 09 | 子流程（`subgraph`）固定版本引用端到端 | 08 | IR 加 `subgraph` 步骤（引用已发布 `target_version` + `input_mapping`，编译期校验引用深度 ≤3 且无循环引用），子图作为 LangGraph 子图节点挂载（`checkpointer=False` 共享外层 checkpointer，子图内 `approval` 中断冒泡到外层统一待办并可恢复）；画布支持从已发布子流程列表插入子流程节点并查看 pin 住的版本号 |
| 10 | 生产硬化收尾：审计、负载基线、业务模板库与 E2E 验收 | 09 | 操作审计表（草稿保存、发布、审批、取消记录操作人与版本）；服务重启恢复策略（卡死 `running` 清理、`resuming` 租约回收）；本地 Postgres + 单实例 20 并发挂起审批 + 20 并发运行基线压测报告；预置 ≥3 个中文业务模板（发票审核、合同条款复核、费用报销审批）与业务操作说明；Playwright headless 全流程回归全绿 |

**延后或按需插入的票（不占 MVP 关键路径）**：
- **批量循环块 `batch`**：业务明确提"一批单据逐张/并行审"需求时再排，1 张纵向票（受限循环子图 + `max_iterations` 硬上界 + 画布批量容器表单），Block by `05`。
- **内嵌 agent 自身的工具级审批（`interrupt_on`）**：MVP 统一用工作流显式 `approval` 步骤把关，等有复杂工具内审批或异构 ACP 接入需求时再单独设计批次中断协议。

---

## 11. 本规格引用的代码与外部事实索引（均已实地核对）

- 仓库内文件：
  - `libs/deepagents/pyproject.toml`、`libs/deepagents/Makefile`、`libs/deepagents/deepagents/graph.py`、`libs/deepagents/deepagents/middleware/subagents.py`、`libs/deepagents/deepagents/middleware/filesystem.py`、`libs/deepagents/deepagents/middleware/async_subagents.py`
  - `libs/acp/deepagents_acp/server.py`、`libs/acp/pyproject.toml`
  - `libs/talon/deepagents_talon/history/checkpoints.py`、`libs/Makefile`
  - `examples/async-subagent-server/server.py`（Agent Protocol 最小 FastAPI 端点参考）
  - `.github/scripts/labeling/pr-labeler-config.json`、`.github/scripts/labeling/check_pr_scope_files.py`、`.github/scripts/checks/check_lockfiles_pre_commit.py`、`.github/scripts/checks/markdown_file_check.js`、`.github/workflows/pr_lint.yml`、`require_issue_link.yml`
  - `优化点/03-Agent Server架构设计.html`、`优化点/02-动态工作流后台Run.md`、`优化点/05-死循环与异常拦截.md`
- FlowGram 一手来源（访问日期 2026-12-25）：
  - npm registry `@flowgram.ai/free-layout-editor`、`editor`、`form-materials`、`variable-plugin` 版本 `1.0.16` 及 tarball `.d.ts`（`WorkflowJSON`、`WorkflowNodeJSON`、`formMeta`、`EditorProps.i18n`、`FreeLayoutProps` 的 `canAddLine`/`canDeleteLine`/`canResetLine`/`onDragLineEnd`/`isErrorLine`/`isDisabledPort`）
  - 官方文档：`https://flowgram.ai/guide/getting-started/introduction.html`、`/guide/concepts/reactflow.html`、`/guide/free-layout/load.html`、`/guide/free-layout/line.html`（线条与连线校验钩子）、`/guide/variable/basic.html`、`/guide/plugin/export-plugin.html`、`/materials/introduction.html`、`/guide/runtime/introduction.html`、`/guide/runtime/schema.html`
