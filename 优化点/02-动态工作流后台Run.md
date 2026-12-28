# 02：动态工作流（后台 Run）技术方案

- 日期：2026-12-09（v3，补动态入口；v2 经独立只读评审修订）
- 类型：L3 里程碑规格（M1–M4 均已实现并合入 `main`：M1 PR #6、M2 PR #9、M3 PR #12/#13、M4 PR #16）
- 依赖：`.workbuddy/memory/2026-12-08.md` 的能力摸底（v2）
- 参照物：Claude Code Dynamic Workflows（`code.claude.com/docs/en/workflows`，2026-05 上线）
- 一句话：**不新建运行时**。CLI 已跑着本地 Agent Server，后台 run 是它的原生能力；缺的是「脚本一等对象 + 专用 runner + 阶段契约」，外加三处必须先打通的服务端接缝。**脚本由人写还是模型写不影响执行器**，动态入口是增量，不是前置。

---

## 0. 结论

路线三可行，但**不是纯接线**。三个决定性事实与三个硬阻塞并存。

决定性事实：

1. CLI 本来就是 Agent Server 客户端：`client/launch/server_manager.py:1-20`「Starting the `langgraph dev` server」「Returning a `RemoteAgent` client」。
2. 后台 run 是服务端原生能力：`POST /threads/{thread_id}/runs` 立即返回 `run_id`，随后 `runs.get` 轮询、`runs.cancel` 取消。
3. 已有照抄范例：`AsyncSubAgentMiddleware` 走的就是 `threads.create` → `runs.create` → `runs.get` → `runs.cancel`（`async_subagents.py:868-936`、`:977`、`:1344`）。

必须先解决的三个阻塞（详见 §3.3）：

- **B1 多图注册**：`server.py` 写死 `{"graphs": {"agent": graph_ref}}`，且自定义 graph 会丢掉 `/offload` 的 `http` 段。
- **B2 `task()` 注入**：`_repl.py:373-377` 要求存在活的 `ToolRuntime.tools`，零模型节点拿不到。
- **B3 事件与成本桥**：后台 run 的事件与成本都不会自动进主会话（`textual_adapter.py:2648-2668`、`remote_client.py:623`）。

### 关于「动态」

「动态工作流」有两个独立的「动态」，不能混为一谈：

| 维度 | 含义 | 本方案态度 |
| --- | --- | --- |
| **入口动态** | 脚本由模型起草，还是人写 | **做**，作为 M4 增量。执行器只认脚本文本，两种入口共用同一套校验 |
| **触发动态** | 模型自行决定何时使用 workflow | **不做**。成本不可预期，且与「运行前一次批准」冲突 |

因此文档范围是：M1–M3 把静态入口做通并切后台，M4 补 `/workflow draft`。**M4 不改变 runner、不改变脚本契约**，只多一条产出脚本的路径和一道生成期闸门（§4.2）。

---

## 1. 外部事实与本地现状

### 1.1 外部一手事实

| 事实 | 出处 | 对方案的影响 |
| --- | --- | --- |
| 后台 run 立即返回 `run_id`，不等最终输出；`runs.get` 轮询、`runs.cancel` 取消 | `docs.langchain.com/langsmith/agent-server-api/thread-runs/create-background-run`、`.../background-run`（2026-12 核对） | 主对话不必等 workflow 结束 |
| SDK 签名是 `runs.create(thread_id, assistant_id, input=...)`，图由 `assistant_id` 选，**没有 graph 参数** | 同上 + `async_subagents.py:869-874` 实读 | 方案不得写 `runs.create(graph=...)` |
| `stream_mode` 含 `lifecycle`，会发子代理 `started/completed/failed/interrupted` 事件，带 `tool_call_id` | Create Background Run 接口文档 | 阶段进度可复用，不必自造协议 |
| Claude Code 的 workflow 是「脚本持有 loop/branch/中间结果」，运行前可批准计划 | `code.claude.com/docs/en/workflows` | 阶段必须事前声明 |

### 1.2 本地可复用基建（已逐条核对）

| 能力 | 位置 | 复用方式 |
| --- | --- | --- |
| 本地 server + assistant | `client/launch/server_manager.py:1-20`、`:106-116`（`generate_langgraph_json`） | 复用，不新增进程 |
| run 生命周期封装 | `RemoteAgent`：`aget_state:996`、`acancel_active_runs:1052`、`aabandon_pending_work:1142`、`aensure_thread:1346` | **扩展它**，不新建客户端类 |
| 后台任务范例 | `async_subagents.py:868-936`、`:977`、`:1344`；thread 元数据 `:397-409` | 照抄调用序列与 `parent_thread_id` 约定 |
| 脚本执行器 | `libs/partners/quickjs`（REPL + `task()` + `responseSchema`） | runner 内核 |
| 成本回执 | `_js_cost.py:58`（`CostAwareCodeInterpreterMiddleware`） | 复用，但需补跨 thread 归集（B3） |
| 进度面板 | `subagent_panel.py:341` `on_subagent_event`，`:348` **已在读 `event["phase"]`** | 只补生产端字段，不改面板契约 |
| 命令注册 | `command_registry.py:78`（`COMMANDS`）、`app.py:18302`（`_handle_command`） | 新增命令 |
| 项目目录约定 | `project_utils.py:81-91`（`.deepagents/skills`、`.deepagents/agents`）、`:96-99`（`.agents/skills`） | 新增 `.deepagents/workflows` |

---

## 2. 外部可见变化

| 场景 | 改前 | 改后 |
| --- | --- | --- |
| 复用编排 | 脚本只在 `js_eval` 入参里，跑完即失 | `/workflow save audit` → `.deepagents/workflows/audit.js`，可提交可评审 |
| 跑长任务 | `js_eval` 占住整个 turn | `/workflow run audit` 起后台 run，立即拿 `run_id`，会话继续 |
| 看进度 | 面板按 `js_eval` 调用事后分批 | 按脚本声明的阶段分组，含「已声明未开始」 |
| 中断 | 只能整轮 Esc | `/workflow cancel audit`，沿用 10s 收敛预算（`remote_client.py:35-41`） |
| 失败续跑 | 重跑脚本，已完成结果不复用 | 从失败阶段续跑，已完成阶段结果留在 checkpoint |
| 批准 | 无法运行前审阅 | 启动前展示 `meta.phases` + 子代理名册，一次批准 |
| 起草脚本 | 每次从零想流程 | `/workflow draft audit <目标>` 产出脚本草稿 + 校验报告，批准后落盘（M4） |
| 草稿不可执行 | 无此环节 | 静态校验 + 干跑（不派发子代理）先挡住语法与阶段错误，再给人看（M4） |

---

## 3. 架构

```
/workflow run audit
   ├─ 静态解析 meta（name, phases）→ 展示计划，等一次批准
   ├─ threads.create(metadata={parent_thread_id, workflow_name})
   ├─ runs.create(thread_id, assistant_id="workflow_runner", input={script, budget})
   │     └─ 立即返回 run_id（后台）
   └─ 订阅该 thread 的 lifecycle 事件 + runs.get → 面板；runs.cancel 取消
                          │
                          ▼
              workflow_runner（服务端 graph）
                 └─ 单个 agent 节点，绑定唯一工具 run_workflow
                      └─ 工具体内（有真实 ToolRuntime）：
                           ├─ 建 REPL（mode="call"）
                           ├─ 注入 task(...)（复用 find_subagent_task_tool）
                           ├─ 注入 phase(title)（校验 meta 声明）
                           ├─ 执行脚本，中间结果留在 JS 变量
                           └─ 返回 {result, phases, cost, error}
```

### 3.1 为什么脚本必须由 runner 执行，而不是让模型再跑一遍

若做成「子线程发一条消息让模型自己调 `js_eval`」，脚本会被模型重新解释，等于把已定死的结构又交回推理。runner 直接执行脚本文本，模型只在**写脚本**时参与一次。

### 3.2 为什么单次 eval 就够

`mode="call"` 每次新建 Context（`middleware.py:479`、`:488`），worker 与 runtime 复用，变量在本次执行内有效。workflow 的中间结果只需活到本次运行结束，因此**不需要跨 turn 快照**，绕开 `middleware.py:743-755` 的快照超限丢弃。代价：不能跨进程重启续命，续跑以阶段为粒度（§6）。

补充：同一 slot 内并发 eval 不是排队而是**直接报错** `ConcurrentEval`（`_repl.py:565-579`）。独立 thread 天然有独立 slot，因此 runner 不会撞这个错。

### 3.3 三个必须先打通的阻塞

**B1 多图注册（服务端）**

现状：`server.py` 生成 `config = {"dependencies": ["."], "graphs": {"agent": graph_ref}}`；且 `if graph_ref == _DCODE_GRAPH_REF` 才写 `http` 段（offload 路由），换自定义 graph 会丢 `/offload`。

改法：`generate_langgraph_json` 增加 `extra_graphs: Mapping[str, str] | None`，合并进 `graphs`；`http` 段按「是否包含 dcode graph」判断，而不是按 `graph_ref` 相等。`server_manager.py:106-116` 传入 `{"workflow_runner": "deepagents_code.workflow_runner:make_graph"}`。`wait_for_graph_ready("agent")`（`server_manager.py:510/519`）保持不变。

**B2 `task()` 注入（runner 内部）**

现状：`_repl.py:373-377` 从 `state.outer_runtime` 取 `runtime.tools`，找不到 `task` 工具就抛 `RuntimeError("task tool not configured for this eval")`；`call_subagent_task_tool(task_tool, ..., runtime)` 还要用 `runtime.tool_call_id` 生成派发 id。

结论：**runner 不能是零模型节点**。推荐做成「单工具 agent」：graph 里一个 agent 节点，绑定唯一工具 `run_workflow(script)`，用 `tool_choice` 强制调用。这样工具体内拿到的是真实 `ToolRuntime`，`task()` 全部能力（含 `responseSchema`、派发事件、成本回执）零改动可用。

备选（不推荐）：合成一个最小 runtime 对象喂给 `call_subagent_task_tool`。少一次模型调用，但依赖内部字段（`tools`/`tool_call_id`/`config`），升级即碎。

**B3 事件与成本桥（CLI 侧）**

- 事件：`textual_adapter.py:2648-2668` 只把**主命名空间**的 `subagent` 事件转给面板，后台 run 在独立 thread，事件进不去。需要在 `RemoteAgent` 上新增「订阅指定 thread 的 lifecycle 流」并用 `workflow_name + phase` 转成面板可吃的载荷（面板已支持 `phase` 字段，`subagent_panel.py:348`）。
- 成本：`remote_client.py:623` 的 `_session_costs` 按 `thread_id` 分桶，独立 thread 的成本不进主会话回执。需要 run 结束时把 `cost_receipt` 写回主 thread 的会话成本（或在 `/workflows` 单独展示，见 §11 待拍板）。

---

## 4. 脚本契约

文件 `.deepagents/workflows/<name>.js`，首部声明 `meta`：

```js
// 静态解析：只接受字符串数组，不执行脚本
const meta = { name: "audit-api", phases: ["scan", "verify", "report"] };

phase("scan");
const hits = await Promise.all(files.map((f) => task({
  description: `检查 ${f} 的鉴权缺失，引用行号`,
  subagentType: "reviewer",
  responseSchema: { type: "object", properties: { risk: { type: "string" } }, required: ["risk"] },
})));

phase("verify");
const confirmed = await Promise.all(
  hits.filter((h) => h.risk === "high")
      .map((h) => task({ description: `复核 ${h.file}`, subagentType: "verifier" }))
);

phase("report");
return { total: hits.length, confirmed: confirmed.length };
```

确定性校验（不靠模型自觉）：

1. `meta.name` 与文件名一致；`meta.phases` 为非空字符串数组，顺序即展示顺序。
2. `phase(title)` 必须命中 `meta.phases`，否则立即报错终止。
3. `phase` 只能前进不能回退；重复进入视为续跑，不重复计数。
4. `task()` 的 `subagentType` 必须是已注册子代理，未注册立即报错。
5. `return` 值按 `max_result_chars` 截断（`middleware.py:178-181`），大结果须自行聚合。

### 4.1 脚本来源无关，校验同一套

三个入口，一个执行器，一套校验：

| 入口 | 来源 | 是否可信 | 走的闸门 |
| --- | --- | --- | --- |
| `/workflow save` | 人写 | 可信 | 静态校验 |
| `/workflow draft` | 模型起草 | **不可信** | 静态校验 + 干跑 + 人批（§4.2） |
| 外部导入 | 其他仓库 / CI 产物 | **不可信** | 静态校验 + 干跑 |

静态校验器是 M1 的产物（`_workflow_meta.py`），M4 直接复用，不新增第二套规则。校验项：

- `meta` 结构、`name` 与文件名一致；
- `phase` 调用点是否都在 `meta.phases` 内、是否只前进；
- `subagentType` 是否在已注册名册内；
- **全局白名单**：脚本只能调用 `task` / `phase` / `log` / `JSON` / `Math` / `Promise` 等声明的原语。`fs`、`tools.*`、`eval` 一律不可见（即便 host 开了 PTC 也不暴露给 workflow）。

### 4.2 生成期闸门（M4）

模型起草脚本的失败模式很集中：编造 `subagentType`、引用未声明的阶段、写出跑不通的语法。所以生成侧要三步，缺一不可：

1. **注入可用面**：起草时把「已注册子代理名册 + 可用原语签名」放进 prompt（与 skills 的披露机制同一思路）。不给名册，模型必然编造。
2. **静态校验 + 干跑**：静态校验挡住结构与白名单；干跑把 `task()` 换成 stub（返回 `{ok: true}`）跑通整条控制流，验证语法、阶段顺序、分支与聚合，**不派发任何子代理、不产生模型成本**。
3. **结构化回灌**：校验或干跑失败时，把错误（行号 + 规则名 + 期望值）回灌给模型重写，最多 3 轮；仍失败则落盘为草稿并标注失败原因，交人改。

只有三步全过，才把草稿呈现给人批准。**批准之后才写进 `.deepagents/workflows/`**，未批准的草稿不进项目目录。

干跑复用同一执行器：runner 增加一个 `dry_run=True` 参数，`task` 注入 stub 实现，其余路径不变。这样干跑与真跑共享控制流语义，不会出现「干跑能过、真跑报错」的分叉。

---

## 5. 关键取舍

| 决策点 | 方案 A（推荐） | 方案 B | 方案 C |
| --- | --- | --- | --- |
| 后台载体 | 独立 thread + `workflow_runner` graph | 同 thread 子 run | 进程内 `asyncio.create_task` |
| 评价 | 隔离干净、可取消、可查 checkpoint、复用服务端 | 与主对话 run 队列/中断语义冲突（`multitask_strategy`） | 最简单，但状态不进 checkpoint，TUI 重启即丢；且同 slot 并发 eval 直接 `ConcurrentEval` 失败（`_repl.py:565-579`） |
| 脚本执行 | 单次 eval 跑完 | 分批 eval + 文件交接 | — |
| 评价 | 变量天然隔离，绕开快照丢弃 | 仅当单次超过进程寿命才需要 | — |
| 阶段来源 | `meta` 静态声明 + `phase()` 运行期校验 | 仅按 run 事件事后分组 | — |
| 评价 | 运行前可审阅可批准，对齐 CC | 启动前无法展示结构 | — |
| runner 形态 | 单工具 agent（真 ToolRuntime） | 合成 runtime（省一次模型调用，依赖内部字段） | 零模型节点（不可行，B2） |

---

## 6. 异常、安全与资源边界

| 风险 | 现状证据 | 处置 |
| --- | --- | --- |
| `task()` 绕过 HITL | `middleware.py:190-220` | 启动前一次性批准 `meta.phases` + 子代理名册；子代理规格强制 `interrupt_on` |
| `fs=True` 绕过文件权限 | `middleware.py:239-246` | runner 默认不开 `fs` |
| `timeout` 只计 VM 时间 | `middleware.py:149-156` | runner 自加 `max_wall_clock`（默认 2h），到点 `runs.cancel` |
| 快照超限被丢弃 | `middleware.py:743-755` | 单次 eval 不产生跨 turn 快照；改分批前必须先修这条 |
| 并发上限 32 | `_repl.py:211`（`asyncio.Semaphore`） | 暴露 `max_subagent_concurrency`，调高需显式声明 |
| 结果截断 4000 | `middleware.py:178-181` | 契约要求 JS 内聚合 |
| thread 归属 | `async_subagents.py:397-409` 用 `subagent_name` / `parent_thread_id` / `parent_assistant_id` 元数据；`server.py:260-263` 有 `OWNER_KEY` 头 | 新建 thread 必须带同类元数据（`workflow_name` / `parent_thread_id`），避免与 ownership 校验冲突 |
| 续跑 | 无现成实现 | 以阶段为粒度：`aget_state`（`remote_client.py:996`）+ 独立 thread；已完成阶段跳过，**不做逐条子代理结果重放** |
| 兼容 | quickjs 中间件 `@beta`（`middleware.py:124`） | 命令与存储可选；无 workflows 目录显示空态 |
| 打包 | 脚本属项目资产 | 随项目目录走，不进 wheel；`langgraph.json` 由脚手架生成，新增 graph 走 B1 |
| 生成脚本不可信 | 模型起草的脚本等同外部输入 | 按不可信代码处理：全局白名单只放 `task`/`phase`/`log`，`fs`/`tools.*`/`eval` 不可见；干跑通过才呈现；未批准不落盘（§4.2） |

---

## 7. 改动面

**新增**

- `libs/partners/quickjs/langchain_quickjs/_workflow_meta.py`：`meta` 静态解析与校验（纯函数）
- `libs/partners/quickjs/langchain_quickjs/workflow.py`：`run_workflow(script, *, runtime, budget)`，注入 `task`/`phase` 后执行
- `libs/code/deepagents_code/workflow_store.py`：`.deepagents/workflows` 读写与命名校验
- `libs/code/deepagents_code/workflow_runner.py`：graph 工厂（单工具 agent + `run_workflow` 工具）
- `libs/code/deepagents_code/tui/widgets/workflow_panel.py`：阶段视图（≤200 行，`libs/code/AGENTS.md:77`）
- `libs/code/deepagents_code/workflow_draft.py`（M4）：起草 prompt 组装、结构化错误回灌、重写上限

**修改**

- `client/launch/server.py`：`generate_langgraph_json` 支持 `extra_graphs`，`http` 段判定改为按 graph 集合（B1）
- `client/launch/server_manager.py:106-116`：传入 `workflow_runner` graph
- `client/remote_client.py`：新增 `astart_workflow` / `awatch_workflow` / `acancel_workflow`（扩展 `RemoteAgent`，不新建客户端类）；成本回写（B3）
- `command_registry.py:78`、`app.py:18302`：`/workflow`、`/workflows`、`/workflow draft` 命令
- `tui/widgets/subagent_panel.py:341`：按 `workflow_name` 分组（`phase` 字段已支持，不改契约）

**不改**

- `libs/deepagents/deepagents/**`（主包零改动）
- `task` 工具契约、子代理规格
- 现有 `js_eval` 行为

---

## 8. 分层验证

| 层级 | 内容 | 命令 |
| --- | --- | --- |
| 单元 | `meta` 解析（缺字段/非数组/重复阶段）、`phase` 越界、路径命名 | `uv run pytest libs/partners/quickjs/tests -k workflow` |
| 单元 | 命令注册、存储读写 | `uv run pytest libs/code/tests/unit_tests -k workflow` |
| 单元 | `generate_langgraph_json` 多图 + `http` 段保留（B1 回归） | `uv run pytest libs/code/tests/unit_tests -k langgraph_json` |
| 集成 | 起本地 server → `runs.create` → 后台 → 轮询终态 → 结果与成本回写 | `uv run pytest libs/code/tests/integration_tests -k workflow` |
| 端到端 | ① fan-out 聚合；② 中途 cancel 10s 内收敛；③ 失败阶段续跑不重复派发 | 手工脚本 + `make evals` 既有框架 |
| 单元（M4） | 干跑：stub `task` 下整条控制流跑通；编造 `subagentType` / 越界 `phase` / 白名单外调用均被拒 | `uv run pytest libs/partners/quickjs/tests -k dry_run` |
| 端到端（M4） | 起草 → 校验失败 → 回灌重写 → 干跑通过 → 未批准不落盘 | `uv run pytest libs/code/tests/integration_tests -k workflow_draft` |
| 门禁 | 提交前 | `make lint && make test`、`make commands-catalog`（`libs/code/AGENTS.md:184`） |

过程不变量（不只测终态）：

- 启动到返回 `run_id` 期间主会话仍可接收输入；
- cancel 后不再产生新的 `task()` 派发；
- 续跑时已完成阶段的派发次数为 0；
- 后台 run 的成本在主会话或 `/workflows` 中**恰好出现一次**（防重复计入）。

### 8.1 效果评估（怎么量化「有用」）

上面测的是「功能坏没坏」。这一节测「值不值得做」，两者不能混。

仓库现成的评测基建够用：`libs/evals` 的用例会捕获完整轨迹（工具调用、文件变更、最终回答），用 `TrajectoryScorer` 断言，`llm_judge` 做质量打分，`pytest_reporter.py` 汇总，`make evals-trials` 做多次采样。新增 `eval_category("workflow")` 即可。

#### 三层指标

| 层 | 指标 | 测法 | 目标 |
| --- | --- | --- | --- |
| **机制**（不含 LLM，可确定性测） | 后台启动延迟 P50/P95 | `/workflow run` 到 `run_id` 返回打点 | P95 < 1s |
| | 会话可用性 | run 期间发一条消息并拿到响应 | 100% |
| | 取消收敛 P95 | `cancel` 到终态 | < 10s（沿用 `remote_client.py:35-41`） |
| | 续跑派发数 | 续跑时已完成阶段的 `task` 调用次数 | = 0 |
| | 成本唯一性 | 主会话桶 + 明细去重后计数 | = 1 |
| | 阶段事件完整率 | phase 事件数 / 声明阶段数 | = 100% |
| **执行质量** | 完成率 | 到达 `return` 且结果非空 / 总 run | ≥ 95% |
| | 阶段序列一致率 | 实际进入顺序 vs `meta.phases` | = 100% |
| | 覆盖率 | 实际处理条目 / 应处理条目 | ≥ 98% |
| | 派发效率 | 同任务的 `task` 调用次数 vs 基线 agent | 不高于基线 |
| | 失败可定位率 | 错误可归到 stage + subagent 的比例 | ≥ 90% |
| **价值**（A/B 对照） | 成本 | 同任务 token 与美元，取 `_js_cost` 回执 | 不劣于基线 20% |
| | 结果方差 | 同一脚本 5 次运行的关键字段一致率 | ≥ 0.95 |
| | 墙钟（第 2 次起） | 从提出到拿到结果 | 显著低于重写脚本 |
| | 质量 | `llm_judge` 的 satisfied 率 | 不低于基线 |

#### A/B 怎么跑

- 同一批任务（≥ 10 个，覆盖 fan-out / 串行依赖 / 条件分支三类），同模型，各跑 5 trials（`make evals-trials`）。
- 基线两条：① 纯对话 agent；② 现有 `js_eval` 手工编排（代表「今天的能力」）。
- **报 P50 / P95 / 方差，不报单点均值**。单次最好成绩不能证明稳定性，而这个功能的价值恰恰在稳定性。

#### 核心判断：价值不在通过率

Workflow 的收益是三件事，都不体现在「单次通过率」上：

1. **方差小**：结构写死，同一脚本多次运行结果一致率高。纯 agent 每次重想流程，长尾抖动大。
2. **不偷懒**：覆盖率是硬指标。Claude Code 官方把「50 项审计只做了 20 项就宣布完成」列为 agentic laziness，workflow 用固定循环从结构上堵住。
3. **便宜**：中间结果留在 JS 变量，不进上下文，token 随子代理数近似线性而非平方增长。

所以验收口径是：机制指标全达标 = 可发布；**方差与覆盖率显著优于基线 = 有价值**；成本不劣于基线 20% = 可接受。

#### 反指标（防负收益）

- 子代理数 < 3 且单阶段的小任务，workflow 的时延与成本应**劣于**基线。据此定「推荐阈值」，并在 `/workflow draft` 时提示「这个任务不需要 workflow」。
- 中等任务上若 token 或 P95 时延劣于基线 > 20%，视为负收益，不上线。

---

## 9. 本期不做

1. 动态子代理定义（`agent()` 式现写 prompt/model）——要改派发契约。
2. 脚本分享与市场。
3. 确定性重放（逐条子代理结果回放）。
4. 自动触发（`ultracode` 式关键词，模型自行决定何时用 workflow）——与「运行前一次批准」冲突，且成本不可预期。
5. 动态入口本身不在「不做」之列：`/workflow draft` 是 M4 的显式入口，用户主动发起，不是自动触发。

---

## 10. 落地顺序

| 里程碑 | 内容 | 可独立验收 | 实现状态 |
| --- | --- | --- | --- |
| M1 | 脚本存储 + `meta` 解析 + `run_workflow` 内核 + `/workflow save\|run`（先前台） | 同一脚本两次运行结果一致 | 已合入 `main`（PR #6） |
| M2 | B1 多图注册 + B2 runner + 切后台（`runs.create`/轮询/取消）+ B3 事件与成本桥 | 启动即返回、会话不阻塞、取消收敛、成本恰好一次 | 已合入 `main`（PR #9） |
| M3 | 阶段声明与进度：`meta.phases` + `phase()` 校验 + 面板按 workflow 分组 + 运行前批准 | 运行前可见阶段结构，越界即报错；续跑已完成阶段 0 派发 | 已合入 `main`（PR #12、#13） |
| M4 | 动态入口：`/workflow draft` + 名册注入 + 干跑（`dry_run`）+ 结构化回灌 + 批准后落盘 | 草稿能通过干跑；编造 `subagentType` 被拦下；未批准不写入项目目录 | 已合入 `main`（PR #16） |

M2 是路线三主体；M1 是它必需的输入契约；M4 是入口增量，不改执行器与契约。

---

## 11. 待拍板

1. **runner 形态**：单工具 agent（真 `ToolRuntime`，多一次模型调用）vs 合成最小 runtime（省一次调用，依赖内部字段）。默认取前者。
2. **成本归属**：写回主会话成本桶（用户看到一次总账）vs 只在 `/workflows` 单独展示（不污染主会话数字）。默认取前者 + `/workflows` 显示明细。


---

## 12. 最新官方源码对齐备注（2026-12-25，v3 修订参考）

> 本节只记录对照最新官方源码后的勘误与新增能力，不改变上文 v3 设计主体。

- **基线版本**：本文 v3 基于约 deepagents 0.7.46 / langchain-quickjs 0.4.0（章节引用 0.7.8 / 0.3.5）；桌面 worktree 合并 upstream/main 后的 `fad3f748b` 为 **deepagents 0.7.56 / langchain-quickjs 0.4.3 / langgraph>=1.3.6 / langchain>=1.7.1**。实施前先同步到最新基线。
- **Dynamic Subagents 是现有能力**：`CodeInterpreterMiddleware`（`@beta()`）+ 全局 `task({description, subagentType, responseSchema})` 即 Datawhale 第 16 章所称 Dynamic Subagents；本文不是发明它，而是在其上补脚本资产化、独立 thread 后台执行、阶段契约、运行前批准、成本归集与平台治理。
- **官方已补齐、无需自造或"待验证"的能力**：
  1. `_subagent.py` 已 `except GraphInterrupt: raise` 透传子代理中断（CHANGELOG 0.3.3），0.3.8 起"Preserve subagent identity when replaying interrupts"，新增 `test_subagent_replay.py` 覆盖 checkpointed JS fan-out 恢复且不重启已完成工作。**§3.3 / §6 / §8 中"子代理 interrupt_on 冒泡未经实测"不再是未知风险，改为在选定版本上回归确认。**
  2. `CodeInterpreterMiddleware(max_subagent_concurrency=...)` 可配置并发（CHANGELOG 0.3.9，默认仍 32 排队），不需要改 `_repl.py` 内部信号量。
  3. `_subagent.py` 已发 `subagent` 自定义流事件（`type/phase=start|complete|error/id/eval_id/label/duration_ms`）并有 `test_subagent_events.py`；B3 事件桥直接消费，不自造子代理事件结构。
  4. `_js_cost.py` 已有 `CostAwareCodeInterpreterMiddleware` 与 `record_cost_receipt`；B3 只需做跨 thread 归集。
  5. `max_result_chars` 默认已提高到 40,000（CHANGELOG 0.4.1）；§4 的 4000 截断说明按最新默认更新。
- **仍未变化、B1–B3 仍需做**：`generate_langgraph_json`（`client/launch/server.py:220-285`）仍只写 `graphs: {"agent": graph_ref}`，且仅 `graph_ref == _DCODE_GRAPH_REF` 才写 `http` 段；最新 `http` 段新增 `disable_mcp: True`，改多图注册时须一并保留。`server_manager.py:116-119` 仍只传 dcode graph。`remote_client.py` 的 `_session_costs` 仍按 thread 分桶，成本跨 thread 回写仍要做。`_repl.py` 中 `task()` 注入逻辑仍在（最新在 425-440 行附近，原 373-377 行号已偏移），`call_subagent_task_tool` 新增 `dispatch_ordinal` 参数。
- **阶段级续跑仍保留**：官方补的是 QuickJS 子代理级 checkpoint 重放；workflow_runner 仍以 `meta.phases` 为阶段契约做阶段级续跑与事件归集，二者叠加不冲突。
- 详细对照与修订后的票见 [`docs/plans/2026-12-25-optimization-portfolio-plan.md`](docs/plans/2026-12-25-optimization-portfolio-plan.md) §1.0。
