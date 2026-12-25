# Day-0 报告 2：调用限额护栏与子图中断冒泡（实测）

- 日期：2026-12-25
- 任务：小任务 01-BE Part B（票 01 的 Day-0 实测报告之二）
- 环境：`examples/workflow-platform/` 独立 `.venv`（`uv sync --group test --python 3.12`），全部离线假模型、内存 checkpointer
- 复现代码：`tests/unit_tests/test_day0_report2_limits_and_interrupts.py`（17 个用例，单文件实测 0.31s 跑完）
- 本报告所有版本号、异常类名、消息文本、计数与 checkpoint 状态均为 2026-12-25 在本 worktree（分支 `luokevin87-max/examples/workflow-platform-backend`，基线 `fad3f748b`）实际运行输出，未抄任何既有结论。

## 0. 环境版本表

实测命令（在 `examples/workflow-platform/` 下）：

```bash
uv sync --group test --python 3.12
uv run --no-sync python -c "import importlib.metadata as md, sys; print('python', sys.version.split()[0]); [print(p, md.version(p)) for p in ('langchain', 'langchain-core', 'langgraph', 'langgraph-checkpoint', 'deepagents', 'langgraph-checkpoint-postgres', 'psycopg', 'fastapi', 'uvicorn', 'jsonschema', 'pytest', 'pytest-asyncio', 'ruff', 'ty')]"
```

实测输出：

| 组件 | 版本 | 备注 |
| --- | --- | --- |
| CPython | 3.12.13 | uv 管理的解释器（`uv lock --python 3.12` 同版本） |
| uv | 0.11.15 | |
| langchain | **1.7.1** | 满足子计划 `>=1.5.2` 下限（`test_langchain_version_meets_day0_floor` 断言） |
| langchain-core | 1.9.6 | |
| langgraph | 1.3.6 | |
| langgraph-checkpoint | 4.4.2 | |
| deepagents | 0.7.56 | 本地 editable：`../../libs/deepagents`（实测模块路径解析到仓库内） |
| langgraph-checkpoint-postgres | 3.3.0 | 对齐 talon，见 §4.1 差异记录 |
| psycopg | 3.3.11 | `psycopg[binary]>=3.3.9`，对齐 talon |
| fastapi / uvicorn | 0.168.4 / 0.58.0 | |
| jsonschema | 4.26.0 | |
| pytest / pytest-asyncio | 9.2.0 / 1.5.0 | pytest-asyncio 1.5.0 触发一个必须显式配置的弃用警告，见 §4.3 |
| ruff / ty | 0.15.22 / 0.0.115 | |

复现用例：`test_langchain_version_meets_day0_floor`。

## 1. 调用限额中间件实测

通用复现方式：`LoopingToolModel`（假模型，每轮固定发 1 个或 2 个 `loop_tool` 调用、id 唯一、永不停止）+ `create_agent(model, [loop_tool], middleware=[...])`。`loop_tool` 把执行记录追加进模块级 `EXECUTIONS` 列表。复现命令：

```bash
uv run --no-sync pytest -q --disable-socket --allow-unix-socket tests/unit_tests/test_day0_report2_limits_and_interrupts.py
```

一个对理解全部边界至关重要的机制事实（读 `langchain/agents/factory.py` 核实）：**langchain 1.7.1 把每个 middleware 钩子编译成独立的图节点**（`{middleware名}.before_model`、`{middleware名}.after_model`）。因此钩子里抛异常时，**上一个节点（model 节点）的输出已经提交进 checkpoint**，而钩子所在节点自己的 super-step 不落盘。下面每组实验的 checkpoint 状态差异都源于此。

### 1.1 `ModelCallLimitMiddleware(run_limit=3, exit_behavior="error")` 的触发边界

- 假设：`run_limit=3` 应在第 3 次或第 4 次模型调用处抛异常；需实测精确边界与异常类名。
- 复现代码位置：`test_model_call_limit_error_fires_on_fourth_attempt`。
- 实测输出摘要：
  - 异常类：`langchain.agents.middleware.model_call_limit.ModelCallLimitExceededError`
  - 异常消息：`Model call limits exceeded: run limit (3/3)`
  - 模型实际执行 **3 次**（`model.call_count == 3`），工具执行 3 次（`EXECUTIONS == [1, 2, 3]`）
- 结论：`before_model` 钩子在计数 `>= run_limit` 时拦截，即**第 4 次模型调用尝试**（`run_count=3 >= 3`）抛异常；前 3 次正常执行。计数在 `after_model` 节点递增。
- 对票 12/19 与 05 护栏的约束：`CallLimitConfig(model_run_limit=N, ...)` 的语义是"允许 N 次、第 N+1 次尝试即失败"，平台侧文档与中文报错文案应按此口径写；护栏确实能拦住死循环假模型（本实验即死循环模型）。

### 1.2 `ToolCallLimitMiddleware(run_limit=3, exit_behavior="error")` 的触发边界

- 假设：`run_limit=3` 应在第 3 或第 4 个工具调用处抛异常。
- 复现代码位置：`test_tool_call_limit_error_fires_on_fourth_tool_call`。
- 实测输出摘要：
  - 异常类：`langchain.agents.middleware.tool_call_limit.ToolCallLimitExceededError`
  - 异常消息：`Tool call limit reached: run limit exceeded (4/3 calls).`（注意分子 4 含被拦截的那次尝试）
  - 工具实际执行 **3 次**，模型调用 **4 次**；异常抛在第 4 轮模型输出的 `after_model` 节点（第 4 个 tool_call 被判定 blocked）
- 结论：工具限额在 `after_model` 钩子按"本轮 AIMessage 的 tool_calls 逐个计数"拦截，**第 4 个工具调用尝试**抛异常；被拦的调用不会执行。
- 对票 12/19 与 05 护栏的约束：`tool_run_limit=N` 语义为"允许执行 N 次、第 N+1 次尝试即失败"；05 文档要求的"超限后不残留半执行工具"在 error 语义下成立（被拦调用从未执行），但 checkpoint 里会留下**未兑现的 tool_calls**，见 §1.3。

### 1.3 `MemorySaver` 中的 checkpoint 状态与恢复方式

- 假设：限额异常后 checkpoint 应可恢复、不残留半执行工具（票 02 验收项）。
- 复现代码位置：`test_model_limit_error_leaves_clean_checkpoint`、`test_tool_limit_error_checkpoint_dangles_and_recovers_on_same_thread`。
- 实测输出摘要：
  - **模型限额 error**：checkpoint 共 7 条消息，尾部是 `ToolMessage(status=success)`，**悬空 AIMessage（tool_calls 无对应 ToolMessage）= 0**。因为异常抛在 `before_model` 独立节点，model 节点本轮根本没跑。
  - **工具限额 error**：checkpoint 共 8 条消息，尾部是带未兑现 tool_calls 的 `AIMessage`，**悬空 AIMessage = 1**（第 4 轮 model 节点已提交，随后 `after_model` 节点抛异常）。
  - **恢复方式**：对同一 `thread_id` 再次 `invoke`（可换模型）即从最后 checkpoint 继续对话；实测悬空的 tool_calls **不会被重新执行**（恢复运行中 `EXECUTIONS == []`），新模型只需 1 次调用即给出 final answer。
- 结论：两种 error 的 checkpoint 干净程度不同：模型限额 error 留下干净尾部；工具限额 error 留下 1 条悬空 AIMessage。恢复在 langgraph 层面可行，但悬空 tool_calls 对严格的消息协议（真实 provider 要求 assistant tool_calls 后必须跟 ToolMessage）是隐患。
- 对票 12/19 与 05 护栏的约束：平台收到 `ToolCallLimitExceededError` 后应把 run 标记为 **failed/终态**，不要自动用同一 agent 恢复该 thread；若业务要恢复，平台层需先修剪/补全消息历史。这条要写进票 12 的运行状态机设计。

### 1.4 run 级与 thread 级计数的持久化语义

- 假设：`run_limit` 与 `thread_limit` 跨 invoke 的行为应不同（源码提示 run 计数是 `UntrackedValue`）。
- 复现代码位置：`test_run_limit_resets_but_thread_limit_persists`。
- 实测输出摘要：
  - `run_limit=3`：第 1 次 invoke 执行 3 次工具后抛异常；**同 thread 第 2 次 invoke 又允许 3 次工具执行**后才再抛（run 计数重置）。
  - `thread_limit=3`：第 1 次 invoke 执行 3 次后抛异常；**同 thread 第 2 次 invoke 立即被拦、0 次执行**（thread 计数随 checkpoint 持久化）。
- 结论：run 级限额**每次 invoke 重置**；thread 级限额跨 invoke 累计。审批恢复（`Command(resume=...)`）就是一次新 invoke，会拿到全新的 run 预算。
- 对票 12/19 与 05 护栏的约束：若平台需要"一次 run（含多次审批恢复）的总预算"，必须用 thread 级限额或平台层自行计数；只配 run 级限额时，恢复次数不限则总调用量不限。票 14/19 的审批恢复设计必须考虑这一点。

### 1.5 `"end"` 行为：单工具 vs 同轮多 pending tool calls

- 假设：05 文档与子计划称 ToolCall `'end'` 仅单工具场景干净、多 pending tool calls 可能抛 `NotImplementedError`。需实测。
- 复现代码位置：`test_model_limit_end_stops_cleanly_with_explanatory_message`、`test_tool_limit_end_single_tool_call_per_turn`、`test_tool_limit_end_multiple_pending_tool_calls_do_not_raise`、`test_tool_limit_end_all_calls_of_batch_blocked`。
- 实测输出摘要（langchain 1.7.1）：
  - **模型限额 `'end'`**（run_limit=3）：无异常，干净结束；尾部注入 `AIMessage(content="Model call limits exceeded: run limit (3/3)")`；模型 3 次、工具 3 次。
  - **工具限额 `'end'`、每轮单工具调用**（run_limit=3）：无异常；模型 4 次、工具 3 次；尾部依次注入 `ToolMessage(status="error", content="Tool call limit exceeded. Do not make additional tool calls.")` 与 `AIMessage(content="Tool call limit reached: run limit exceeded (4/3 calls).")`。
  - **工具限额 `'end'`、同轮 2 个 pending tool calls**（per_turn=2, run_limit=3）：**不抛 `NotImplementedError`**；模型 2 次、工具 2 次（第 1 轮两个调用执行；第 2 轮 split 判定第 1 个 allowed、第 2 个 blocked，但 `jump_to="end"` 跳过整个 tools 节点，故第 2 轮两个调用都未执行）；第 2 轮 AIMessage 的两个 tool_calls 各得到一条 ToolMessage：blocked 的是 `Tool call limit exceeded. Do not make additional tool calls.`，同批 pending 的是 `Execution stopped before this tool call could run because another tool call in the same batch exceeded the limit.`；最终 `AIMessage(content="Tool call limit reached: run limit exceeded (4/3 calls).")`。
  - **工具限额 `'end'`、整批全 blocked**（per_turn=2, run_limit=1）：模型 1 次、工具 0 次，干净结束，消息为 `(2/1 calls)`。
- 结论：**在当前 pin 的版本（langchain 1.7.1）里，`'end'` 对单工具与多 pending tool calls 都不抛 `NotImplementedError`**；05 文档"'end' 仅单工具场景"的说法已过时（1.7.1 源码显式处理并行调用并为每个 pending call 注入解释性 ToolMessage）。另一个必须记录的语义：`'end'` 是**跳过整个 tools 节点**，同批中本来 allowed 的调用也不会执行。
- 对票 12/19 与 05 护栏的约束：平台的 `exit_behavior` 选项可以安全地提供 `'end'`（含并行工具流）；但画布/SSE 上"干净停止"的语义要如实呈现为"当轮工具全部未执行 + 注入解释消息"，而不是"已 allowed 的调用照常执行"。

### 1.6 `"continue"` 行为（默认值，危险）

- 假设：`'continue'` 把超限错误回灌给模型后，死循环模型应一直撞墙直到递归上限。
- 复现代码位置：`test_tool_limit_continue_feeds_errors_back_until_recursion_limit`。
- 实测输出摘要：
  - `ToolCallLimitMiddleware(run_limit=3, exit_behavior="continue")` + 死循环模型 + `recursion_limit=15`：最终抛 `langgraph.errors.GraphRecursionError`，完整消息：`Recursion limit of 15 reached without hitting a stop condition. You can increase the limit by setting the `recursion_limit` config key. For troubleshooting, visit: https://docs.langchain.com/oss/python/langgraph/errors/GRAPH_RECURSION_LIMIT`
  - 模型被调用 **6 次**，工具只执行 **3 次**；checkpoint 中累计 **3 条** `ToolMessage(status="error", content="Tool call limit exceeded. Do not make additional tool calls.")` 回灌给模型。
- 结论：`'continue'` 本身**永远不会停止循环**——它只把工具调用转成错误消息喂回模型，模型继续调用，直到 `recursion_limit` 才停。deepagents 默认 `recursion_limit=9999`，意味着默认配置下 `'continue'` 会烧掉近万个 super-step。
- 对票 12/19 与 05 护栏的约束：平台**绝不暴露 `'continue'` 选项**（`CallLimitConfig` 已在构造期拒绝）；05 的 OP-05.2"关闭错误回灌型止损"成立且必要。

### 1.7 构造函数校验（`CallLimitConfig` 的依据）

- 假设：两个限额中间件自身对非法配置有校验，`CallLimitConfig` 应与其对齐并更严。
- 复现代码位置：`test_limit_middleware_constructors_reject_or_default_continue`、`tests/unit_tests/test_limits.py`。
- 实测输出摘要：
  - `ModelCallLimitMiddleware(run_limit=3, exit_behavior="continue")` → `ValueError: Invalid exit_behavior: continue. Must be 'end' or 'error'`（1.7.1 的模型限额中间件**根本没有** `'continue'` 选项）。
  - `ToolCallLimitMiddleware(run_limit=3).exit_behavior == "continue"`（**默认就是危险值**）。
  - 两者在 `thread_limit` 与 `run_limit` 都为 `None` 时构造即抛 `ValueError`（"At least one limit must be specified"）。
- 结论：`workflow_platform/limits.py` 的 `CallLimitConfig` 设计成立：强制显式正整数（拒绝 `None`/`bool`/非整数/非正数）、`model_exit_behavior` 只允许 `"end"`/`"error"`、工具限额固定 `"error"`、`to_middleware()` 显式传 `run_limit`。
- 对票 12/19 与 05 护栏的约束：这就是 OP-05.1"配置级调用护栏"的落地形态；票 12 的 IR `limits` 字段直接映射到该 dataclass，校验失败在编译期（发布闸门）即报中文错误。

## 2. 子图中断冒泡与恢复实测

通用设置：内层图 `prepare`（追加副作用 `inner-prepare`）→ `ask`（`interrupt({"question": "approve inner?"})`）；内层 `compile()` **不带 checkpointer**（即任务书所说 `checkpointer=False`；当前 API 的取值是 `None`/缺省，见 §4.4）；外层 `StateGraph` 带 `MemorySaver`；恢复用 `Command(resume=...)`。

### 2.1 原生挂载：`builder.add_node("sub", inner_compiled)`

- 假设：子计划 §3.2 声称内层 `interrupt` 冒泡到外层、`Command(resume=...)` 精确恢复、前序副作用计数 = 1。
- 复现代码位置：`test_native_subgraph_mount_bubbles_interrupt_and_resumes_exactly`。
- 实测输出摘要：
  - 第 1 次 invoke：结果含 `__interrupt__`，值为 `[Interrupt(value={'question': 'approve inner?'}, id='80400bdc-...', response_schema=None)]`；副作用 `['inner-prepare']`。
  - 外层 checkpoint 通道 `['branch:to:sub', 'input']`；内层进度落在外层 checkpointer 的 `sub:<uuid>` 命名空间（storage 中可见 `""` 与 `sub:7ba6741d-...` 两个命名空间）。
  - `Command(resume="yes")`：结果 `{'input': 'x', 'result': 'got:yes'}`；副作用 `['inner-prepare', 'inner-after-resume']`，**`inner-prepare` 计数 = 1**。
- 结论：子计划声称的行为在 langgraph 1.3.6 **成立**：中断冒泡、恢复精确、前序节点不重跑。
- 对票 12/19 与 05 护栏的约束：票 19 的子流程挂载方案（原生挂载 + 共享外层 checkpointer）可行，验收断言"前序节点调用次数仍为 1"有实测依据。

### 2.2 普通 Python 函数节点里 `inner_compiled.invoke(...)`——子计划 §3.2 禁令声称的实测验证

- 假设：子计划 §3.2 声称"禁止在普通 Python 函数里 `.invoke()` 调内嵌 agent（实测内层中断会变成普通返回字段而不会暂停外层）"。**需在当前 langgraph 版本验证这句话是否成立。**
- 复现代码位置：`test_function_node_invoke_also_bubbles_and_resumes_exactly`。
- 实测输出摘要（langgraph 1.3.6）：
  - 内层无 checkpointer 时，`inner_compiled.invoke()` 在内层 pregel **不捕获** `GraphInterrupt`，异常**直接穿过节点函数**抛出；外层 pregel 捕获后**暂停外层图**——第 1 次 invoke 的结果同样含 `__interrupt__`（值与原生挂载一致）。
  - 关键机制：尽管内层编译时无 checkpointer，其执行进度仍被写进**外层 checkpointer 的 `sub:<uuid>` 命名空间**（节点函数运行在外层任务的 contextvars 上下文里，内层 pregel 继承了父级的 config/checkpointer；storage 实测出现 `sub:7ba6741d-...` 命名空间，含 prepare 完成后的 step checkpoint）。
  - `Command(resume="yes")`：节点函数重跑 → 再次 `inner.invoke()` → 内层从 `sub:` 命名空间 checkpoint 继续，**跳过 `prepare`**，`ask` 里的 `interrupt()` 直接返回 `"yes"`；结果 `{'input': 'x', 'result': 'got:yes'}`，**`inner-prepare` 计数 = 1**。
- 结论：**子计划 §3.2 的这句话在当前版本不成立**。函数节点 `.invoke()` 与原生挂载在中断冒泡与精确恢复上行为一致（前提：外层有 checkpointer）。"中断变普通返回字段而不暂停外层"的现象在本版本无法复现——内层无 checkpointer 时异常必然上抛；内层自带 checkpointer 时（补充实验，见 §2.4）第 1 次 invoke 同样上抛 `GraphInterrupt`、外层同样暂停。该声称可能基于旧版 langgraph 或不同搭法，但**在 pin 的 1.3.6 上是错的**。
- 对票 12/19 与 05 护栏的约束：禁令的**结论可以保留、理由必须改写**——继续推荐原生挂载，但理由不再是"函数挂载会丢中断"，而是"函数挂载依赖 contextvars 继承父级 checkpointer 这一实现细节（命名空间 `sub:<uuid>` 的生成规则未承诺稳定），原生挂载才是公开承诺的支持方式"。票 19 编译器的子流程节点一律走 `add_node(name, compiled)`。

### 2.3 `create_deep_agent`（无 checkpointer）作为外层节点，内部触发 `interrupt`

- 假设：deep agent 的工具内部调用 `interrupt()`，原生挂载时应冒泡到外层并可恢复。
- 复现代码位置：`test_deep_agent_node_interrupt_bubbles_and_resumes`、`test_deep_agent_inside_function_node_also_bubbles_and_resumes`。
- 实测输出摘要：
  - `create_deep_agent(model=ScriptedApprovalModel(), tools=[ask_human])`（`checkpointer` 缺省 = `None`），`ask_human` 工具内先追加副作用再 `interrupt({"kind": "approval", "question": question})`。
  - 原生挂载：第 1 次 invoke 结果含 `__interrupt__`，值 `{'kind': 'approval', 'question': 'deploy?'}`；副作用 `['ask-human-before-interrupt']`。
  - `Command(resume="approved")` 后：**模型总调用次数 = 2**（第 1 轮模型调用没有重跑——deep agent 内部进度已 checkpoint）；副作用 `['ask-human-before-interrupt', 'ask-human-before-interrupt', 'ask-human-after-resume']`——**interrupt() 之前的代码在恢复时重跑了**（langgraph 标准 interrupt 语义：只有包含 interrupt 的节点整体重放，interrupt() 直接返回恢复值）。
  - 外层状态带 `messages: Annotated[list, add_messages]` 通道时，agent 的完整对话可观测：`[AIMessage(tool_calls), ToolMessage('human said: approved'), AIMessage('all done')]`；若外层状态没有同名通道，agent 内部消息对外层**不可见**（实测外层结果只剩 `{'input': ...}`）。
  - 函数节点 `.invoke()` 挂载 deep agent：行为与 §2.2 一致（外层暂停、恢复精确、模型 2 次、interrupt 前副作用 ×2）。
- 结论：deep agent 作为子图节点的中断冒泡与恢复正常；但**工具内 interrupt 之前的副作用会被重放**，且 deep agent 的输出通道需要与外层状态对齐。
- 对票 12/19 与 05 护栏的约束：
  1. 审批工具/节点在 `interrupt()` 之前的任何写操作必须**幂等**（05 文档"写操作工具幂等要求"由此得到实测支撑）；平台文档要写明"恢复时节点从头重放"。
  2. 票 12 编译器的 `WorkflowState` 必须为 agent 节点预留同名 `messages` 通道（`add_messages` reducer）或按计划用前后薄 adapter 节点映射，否则审批结果与 agent 输出对外层不可见。

### 2.4 补充变体（为报告完整性加测）

- **内层图自带 checkpointer、函数节点 `.invoke()`**（复现用例 `test_inner_with_own_checkpointer_in_function_node_still_bubbles`）：第 1 次 invoke 时 `inner.invoke()` 仍然**上抛** `GraphInterrupt`、外层暂停；恢复时 `inner.invoke()` 正常返回完整结果 `{'input': 'x', 'result': 'got:yes'}`，`inner-prepare` 计数 = 1。即"内层自带 checkpointer 会让中断变成普通返回字段"的猜测也不成立。
- **外层无 checkpointer**（原生挂载与函数挂载各测一次）：invoke **不抛异常**、结果含 `__interrupt__`，但没有任何 checkpoint 可供 `Command(resume=...)` 恢复——恢复能力完全依赖外层 checkpointer。
- 对票 12/19 与 05 护栏的约束：平台运行服务必须为每个 run 配置 checkpointer（MemorySaver 或 Postgres），"无 checkpointer 也能暂停"是假象（暂停了但恢复不了）。

## 3. 对票 12/19 与 05 护栏的约束汇总

1. **IR `limits` 字段**直接映射 `CallLimitConfig`：显式正整数、`model_exit_behavior ∈ {"end", "error"}`、工具限额恒 `"error"`；编译期校验（票 12 的中文校验报告）拒绝 `None`/0/负数/`"continue"`。
2. **run 级限额每次 invoke 重置**：审批恢复是新 invoke、拿新 run 预算；需要跨恢复总预算时用 thread 级限额或平台层计数（影响票 12 运行状态机与票 14/19 审批设计）。
3. **工具限额 error 会在 checkpoint 留下悬空 tool_calls**：平台应把该类异常映射为 run 失败终态，不自动恢复；恢复路径需先修剪消息历史。
4. **`'end'` 可安全用于并行工具流**（1.7.1 无 `NotImplementedError`），但语义是"当轮工具全部跳过 + 注入解释消息"，UI/SSE 文案要如实。
5. **`'continue'` 绝不暴露**：它只会把错误回灌给模型直到 `recursion_limit`（deepagents 默认 9999）。
6. **子流程/agent 节点一律原生挂载**（`add_node(name, compiled)`，内层不带 checkpointer）；§3.2 禁令理由改写为"避免依赖 contextvars 继承的实现细节"。
7. **interrupt 前副作用会被重放**：审批工具与写操作节点必须幂等；平台文档明确"恢复时节点从头重放"。
8. **外层状态需为 agent 节点预留 `messages` 通道**（`add_messages`）或走 adapter 节点，否则 agent 输出对外层不可见。
9. **每个 run 必须有 checkpointer**；无 checkpointer 时中断不可恢复。

## 4. 与子计划的差异及沿途决策（需派发方知悉）

### 4.1 `langgraph-checkpoint-postgres` 版本（任务书要求记录）

子计划 §9.1 写 `>=3.1.3,<3.2.0`；但 `libs/talon/pyproject.toml` 当前是 `>=3.3.0,<3.4.0`（其注释说明：talon 的 history 驱动了 `store.VECTOR_MIGRATIONS` 等内部 API，故 pin 单个 minor）。本包**对齐 talon 取 `>=3.3.0,<3.4.0`**，`psycopg[binary]>=3.3.9` 同样对齐 talon；lock 实解 `langgraph-checkpoint-postgres 3.3.0`、`psycopg 3.3.11`，与 `langgraph 1.3.6`/`langgraph-checkpoint 4.4.2` 同锁共存无冲突。子计划文字视为过时。

### 4.2 依赖组命名

CI `_lint.yml` 写死 `uv sync --group test`，故开发依赖组命名 `test`（子计划 §9.1 另提到 `uv sync --all-groups`，两者不冲突：`test` 组即可满足 CI 与本地 `make` 目标）。

### 4.3 pytest-asyncio 1.5.0 的强制配置

`filterwarnings = ["error"]` 下，pytest-asyncio 1.5.0 在 `asyncio_default_fixture_loop_scope` 未设置时会于 `pytest_configure` 阶段抛 `PytestDeprecationWarning` 直接 INTERNALERROR。已按 talon 的做法显式设置 `asyncio_default_fixture_loop_scope = "function"` 并加注释。这是除 `"error"` 外唯一保留的 pytest 配置项；`filterwarnings` 本身未加任何第三方豁免（实测全部用例零警告通过）。

### 4.4 `to_middleware()` 返回类型

任务书示例为 `list[AgentMiddleware]`；实测裸泛型通不过仓库类型检查器 `ty`（`AgentMiddleware` 的 `StateT` 是不变型，`ModelCallLimitState`/`ToolCallLimitState` 无法统一到一个参数化基类，ty 报 `invalid-explicit-return`）。已改为具体并集 `list[ModelCallLimitMiddleware | ToolCallLimitMiddleware]` 并在 docstring 说明原因。运行期行为与任务书要求完全一致。

### 4.5 其他

- 任务书所称 `checkpointer=False`：当前 langgraph/deepagents API 中"不带 checkpointer"的取值是 `None`（缺省）或省略参数；`False` 不是公开取值。实验与代码均按 `None`/缺省执行，行为即"共享外层 checkpointer"。
- `MemorySaver` 即 `langgraph.checkpoint.memory.InMemorySaver` 的别名，实验直接用 `MemorySaver`。

## 5. 验证命令清单（本报告与骨架共用的门禁）

在 `examples/workflow-platform/` 下（退出码均为 0）：

```bash
uv sync --group test --python 3.12
uv run --no-sync pytest -q --disable-socket --allow-unix-socket tests/unit_tests/test_day0_report2_limits_and_interrupts.py   # 17 passed
make test COV_ARGS= PYTEST_EXTRA="-q"    # 36 passed
make lint                                # ruff check / ruff format --diff / ty check 全过
```

在仓库根：

```bash
python3.12 .github/scripts/checks/check_lockfiles_pre_commit.py examples/workflow-platform/pyproject.toml   # exit 0
uv build --wheel --out-dir /tmp/wfplat-dist examples/workflow-platform   # wheel 内仅 workflow_platform/，无 web/、tests/、docs/
```
