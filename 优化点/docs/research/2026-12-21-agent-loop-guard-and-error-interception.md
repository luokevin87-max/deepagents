# 智能体死循环与异常拦截：机制、分层与 deepagents 落点

- 日期：2026-12-21
- 调研档位：`deep`（3 路并行取证 + 1 轮定向补探）
- 时效窗口：2025–2026 官方文档/源码为主，跨框架官方页为当前版
- 关联上下文：`langchain-ai/deepagents` 优化点提案集；核心决策是"循环护栏与异常拦截挂在哪一层、哪个扩展点"

## 顶层结论

**死循环不是靠"检测出来再打断"根治的，而是三层叠加：调用次数上限（主）→ 错误回灌策略（决定是否加剧循环）→ 无进展检测（兜底，官方无内置）。** 对 deepagents 而言最关键的一手事实是：`create_deep_agent` 默认把 `recursion_limit` 设为 **9999**，等于把 LangGraph 的步数安全阀抬到几乎不会触发；且默认 middleware 栈里**不含任何调用次数限制或重试中间件**——护栏必须显式加。

**异常拦截的位置由"错误能否回灌给模型自行修正"决定，而不是统一包一层 try/except。** 可修正的工具/模型错误应在 `wrap_tool_call` / `wrap_model_call` 层转成 `ToolMessage` 回灌；暂态失败用节点级 `RetryPolicy` / `error_handler`；资源清理与最终状态映射放 `graph.invoke` 外层；provider 错误与 fallback 放网关层。`interrupt()` 是控制流信号不是异常，禁止用 `except` 吞掉。

推荐落点：**用户 middleware（`middleware=[...]`，插在 core 栈之后、tail 栈之前）是 deepagents 里唯一无需改核心的挂载位**；先加 `ModelCallLimitMiddleware`（`exit_behavior="end"`）与 `ToolCallLimitMiddleware`，再叠一个自定义无进展检测 middleware；对应优化点可作为 05 号候选。

## 非显而易见的发现

- **`recursion_limit` 数的是 Pregel super-steps，不是 LLM 调用次数，也不等于工具调用次数。** 源码里是 `while loop.tick()` + `if loop.status == "out_of_steps": raise GraphRecursionError(...)`，一次 super-step 内可以发生多次 LLM/tool 调用，channel 更新在下一步才可见（[pregel/main.py](https://raw.githubusercontent.com/langchain-ai/langgraph/main/libs/langgraph/langgraph/pregel/main.py)，main 分支）。拿它当"最多问几轮模型"会严重误判。
- **`GraphRecursionError` 继承 Python 内置 `RecursionError`，不是 `GraphBubbleUp`。** 用 `except GraphBubbleUp` 兜不住循环超限（[errors.py](https://raw.githubusercontent.com/langchain-ai/langgraph/main/libs/langgraph/langgraph/errors.py)）。这是捕获写法上最容易错的一点。
- **DeepAgents 默认把步数上限设为 9999**（`create_deep_agent` 末尾 `.with_config({"recursion_limit": 9_999, ...})`），而 LangGraph 官方文档把触发递归限制称作图的"design flaw"——即深 agent 默认放弃了这道防线，靠调用次数限制来兜更合适（[graph.py](https://raw.githubusercontent.com/langchain-ai/deepagents/main/libs/deepagents/deepagents/graph.py)，main 分支，2026-12-21 读取）。
- **`ToolCallLimitMiddleware` 默认的 `exit_behavior='continue'` 反而可能加剧死循环**：超限额的调用被拦下后，错误信息被回灌给模型，"由模型根据错误信息决定何时结束"——模型完全可能换个参数继续撞同一个循环。要真正止损必须显式选 `'end'`（干净停）或 `'error'`（抛 `ToolCallLimitExceededError`）。`ModelCallLimitMiddleware` 默认 `'end'`，但 `thread_limit`/`run_limit` 默认都是 no limit——**只把中间件塞进列表、不设限额，等于什么都没做**（[built-in middleware](https://docs.langchain.com/oss/python/langchain/middleware/built-in)，当前版）。
- **社区真实案例里，官方给的答案不是"调大 recursion_limit"而是"加调用次数限制/自定义 middleware"。** langgraph#6731（2026-01-30）中 text-to-SQL agent 反复重试同一条报错 SQL 直到 `recursion_limit=20`；维护者 eyurtsev 于 2026-02-20 回复可用 tool call limit 或自定义 middleware，并以 not_planned 关闭（[issue #6731](https://github.com/langchain-ai/langgraph/issues/6731)）。
- **`interrupt()` 是特殊信号不是错误**：禁止 `try/except` 吞；不进 retry/error handler；恢复用 `Command(resume=...)`，且节点会从头重跑（[Interrupts](https://docs.langchain.com/oss/python/langgraph/interrupts/)）。把 HITL 暂停当异常捕获，会导致恢复后状态重复执行。
- **`RetryPolicy` 是"节点失败重试"不是"循环控制"**：默认不重试 `ValueError/TypeError/RuntimeError/OSError` 等，HTTP 只重试 5xx；语义是 at-least-once，带外部副作用的工具必须自己保证幂等（[Fault tolerance](https://docs.langchain.com/oss/python/langgraph/fault-tolerance)，需 langgraph ≥ 1.2）。
- **"无进展检测"在主流框架里几乎没有内置。** 最接近的是 AutoGen 的 `max_stalls=3`；OpenAI Agents SDK 官方明确警告轮次耗尽前工具副作用可能已经发生；Claude Agent SDK 的 `max_turns`/`max_budget_usd` 默认都是 No limit。所以"检测循环但不依靠上限"这一层基本要自己写（见跨框架表）。

## 核心对比与一手证据

### 死循环的三种防线

| 手段 | 挡什么 | 默认状态（deepagents） | 生产陷阱 | 依据 |
| --- | --- | --- | --- | --- |
| `recursion_limit` 步数安全阀 | 图超步无限增长 | 被显式设为 **9999**，形同关闭 | 数的是 super-step；异常继承 `RecursionError` 而非 `GraphBubbleUp` | [错误页](https://docs.langchain.com/oss/python/langgraph/errors/GRAPH_RECURSION_LIMIT)、[graph.py](https://raw.githubusercontent.com/langchain-ai/deepagents/main/libs/deepagents/deepagents/graph.py) |
| `ModelCallLimitMiddleware` / `ToolCallLimitMiddleware` | 模型/工具调用次数、成本 | **默认栈不含**，需用户显式传入 | 限额默认 `None`；Tool 默认 `continue` 会回灌错误、可能加剧循环 | [built-in middleware](https://docs.langchain.com/oss/python/langchain/middleware/built-in) |
| 无进展检测（重复 tool call / 相同参数） | "在动但没进展"的循环 | **官方无内置能力** | 需自定义 middleware；阈值无权威出处，须用 eval 标定 | [issue #6731](https://github.com/langchain-ai/langgraph/issues/6731) |

### 异常拦截分层：挡什么、漏什么、放哪

| 层 | 挡什么 | 漏什么 | deepagents 挂载点 |
| --- | --- | --- | --- |
| 工具/模型调用包装层 | 可修正的执行错误、参数 schema 不匹配；转成 `ToolMessage` 回灌让模型自我修正 | 实现 bug、无进展的反复报错 | `wrap_tool_call` / `wrap_model_call`；或 `ToolErrorMiddleware`（内置"Tool error"） |
| 节点/图级容错 | 暂态网络失败、补偿、改道 | LLM 语义纠错；循环控制 | `retry_policy` / `error_handler(state, error: NodeError)`（返回 `Command` 可改道）；需在裸图上配 |
| 调用外层 | 资源清理、最终 HTTP 状态映射、超时兜底 | 已提交状态、上下文细节 | `graph.invoke` 的 `try/finally` |
| 平台网关层 | provider 错误、模型 fallback、统一预算 | 工具/业务异常 | Model fallback middleware / Agent Server 网关 |
| 控制流信号（非异常） | HITL 审批暂停 | —— | `interrupt()` + `Command(resume=...)`；不要捕获 |

一手依据：[custom middleware](https://docs.langchain.com/oss/python/langchain/middleware/custom)、[LangChain v1 迁移指南](https://docs.langchain.com/oss/python/migrate/langchain-v1)（官方明确：网络错误用重试、实现错误应冒泡、schema 不匹配已自动处理）、[Deep Agents customization](https://docs.langchain.com/oss/python/deepagents/customization)（同名 middleware 的 `.name` 可覆盖内置，≥0.7；可直接传 `@wrap_tool_call`）。

### 跨框架对照：循环上限是不是行业共识

| 框架 | 循环上限机制 | 异常拦截位置 | 出处 |
| --- | --- | --- | --- |
| LangChain / deepagents | `recursion_limit`（deepagents=9999）+ 需自加 Limit middleware | agent loop 层 middleware；图级 retry/error_handler | [built-in middleware](https://docs.langchain.com/oss/python/langchain/middleware/built-in) |
| OpenAI Agents SDK | `max_turns` → `MaxTurnsExceeded`，可设 `None` 禁用 | Runner 层；`error_handlers={"max_turns": ...}` | [running_agents](https://openai.github.io/openai-agents-python/running_agents/) |
| Claude Agent SDK | `max_turns` / `max_budget_usd`，**默认均 No limit** | agent loop；`error_max_turns` / `error_max_budget_usd` | [agent-loop](https://code.claude.com/docs/en/agent-sdk/agent-loop) |
| AutoGen | `max_turns=20`、`max_stalls=3` | team 层 `TerminationCondition`（MaxMessage / TokenUsage） | [源码](https://microsoft.github.io/autogen/0.4.0/_modules/autogen_agentchat/teams/_group_chat/_magentic_one/_magentic_one_group_chat.html) |
| CrewAI | `max_iter` 默认 20 | agent 层，另有 `max_execution_time` / `max_rpm` / `max_retry_limit` | [agents](https://docs.crewai.com/en/concepts/agents) |

**结论**：把循环上限内置在 agent loop / team 层是行业共识，但"防住无进展循环"不是——各家都只给计数/预算上限，没有通用的 no-progress 检测。

## 落到 deepagents 的具体建议（可直接转 `oil-plan`）

1. **挂载位置**：`create_deep_agent(middleware=[...])`。文档明确"Additional middleware to apply after the base stack but before the tail middleware"，即用户 middleware 插在 core 栈（`Filesystem`/`SubAgent`/`_ParentNotifier`/`Summarization`/`PatchToolCalls`/`AsyncSubAgent`）之后、tail 栈（profile `extra_middleware`/`Skills`/prompt caching/`Memory`/`HumanInTheLoop`/`UnsupportedContent`/`ModelRefusal`/`_ToolExclusion`）之前。同名 `.name` 可原地覆盖内置 middleware，新 middleware 插在最后一个 core 之后。
2. **护栏组合**：`ModelCallLimitMiddleware(thread_limit=…, run_limit=…, exit_behavior="end")` + `ToolCallLimitMiddleware(...)`（**别用默认 `continue` 做止损**）+ 自建无进展检测（`before_model` 比对最近 N 次 tool call 签名，重复则 `jump_to="end"` 或直接终止）。
3. **异常策略**：工具参数/可修正错误交给 `wrap_tool_call` 回灌；网络暂态错误加 `ToolErrorMiddleware` + `ToolRetryMiddleware`（指数退避，注意幂等）；不可修正的实现 bug 让它冒泡，别在 middleware 里吞；HITL 暂停保持 `interrupt()` 原语义。
4. **验证**：用仓库 `libs/evals/` 做前后对比——构造"重复调用同一失败工具"的 case，指标看超限触发率、错误回灌后的收敛步数、总成本；注意项目 README 的收录标准要求"可验证 + 能落到扩展点"，本方案两条都满足。

## 生产级约束、口径风险与边界

- **副作用幂等**：任何重试/回灌都是 at-least-once；带写操作的工具若不可重入，重试会造成重复落地（[Fault tolerance](https://docs.langchain.com/oss/python/langgraph/fault-tolerance)）。
- **`thread_limit` 依赖 checkpointer**：没配 checkpointer 时跨 run 限额无法持久化，只有 `run_limit` 生效（[built-in middleware](https://docs.langchain.com/oss/python/langchain/middleware/built-in)）。
- **`exit_behavior='end'` 的适用边界**：ToolCallLimit 的 `'end'` 仅在限制单个工具时可用，其他工具有 pending call 会抛 `NotImplementedError`；全局限额用 `'error'` 更稳。
- **口径风险**：`recursion_limit=9999` 是 deepagents 的显式配置，不等于 LangGraph 通用默认；本轮两次尝试读取 LangGraph 默认常量源码路径均 404，**通用默认值未核实，请不要在方案中引用任何具体数字**。
- **反事实提示**：若只加 Limit middleware 而不设 `thread_limit`/`run_limit`，或只用 `exit_behavior='continue'`，方案会"看起来做了防护"但实际不挡循环——评审时必须逐项核对参数，而不是看 middleware 列表里有没有这个类。

## 未查清缺口与置信度

- **高置信（一手已核实）**：`recursion_limit=9999`、默认 middleware 栈完整清单及不含 Limit/Retry 类、super-step 计数语义、`GraphRecursionError` 继承关系、三档 `exit_behavior` 精确取值、interrupt 语义、`RetryPolicy` 默认重试集合、跨框架上限参数。
- **中置信（论坛/未回溯源码）**：`state["jump_to"]` 经 `_resolve_jump` 短路/终止循环——来自 LangChain 论坛 2025-11-03 回复（[forum #2066](https://forum.langchain.com/t/is-create-agent-formally-producing-a-react-agent/2066)），本轮未从 `create_agent` 源码核实；若把它写进方案需先验证。
- **未查清缺口**：① LangGraph 通用默认 `recursion_limit` 数值（源码路径 404，两路未核实）；② DeepAgents 专属的循环/异常 issue；③ "无进展检测"的可信阈值（仅 AutoGen `max_stalls=3` 近似，无权威通用出处，需自行用 eval 标定）；④ 一线工程的成本阈值经验（未找到可追到 T1 的原创复盘）。以上均**不猜测补齐**。

## 建议下一步

1. **待拍板**：是否把本调研立项为 05 号优化点（P0/P1）？若立项，建议范围限定为"在 `middleware=[...]` 加调用次数上限 + 无进展检测"，不改 deepagents 核心栈。
2. **交给 `oil-plan` 的硬约束**：挂载位固定为用户 middleware 插入点；`exit_behavior` 禁用默认 `continue` 做止损；`thread_limit` 必须配 checkpointer；重试工具须幂等；eval 需覆盖"重复失败调用"场景并给出前后对比。
