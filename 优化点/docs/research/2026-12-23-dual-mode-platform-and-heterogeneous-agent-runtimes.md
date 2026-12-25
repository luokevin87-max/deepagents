# 双模式智能体平台与异构运行时接入：业界做法调研

- 日期：2026-12-23
- 调研档位：`deep`
- 时效窗口：2025-01 至 2026-12 一手资料为主；文档无发布日期的标“访问 2026-12-23”
- 关联上下文：内网业务智能体平台（deepagents/LangGraph 执行层，数十个业务 agent；既要开放 agent 模式，又要固定 workflow 模式；部分 agent 使用 QwenPaw/Hermes）。关联 `03-Agent Server架构设计`、`06-意图识别` 与 01–06 优化点

## 顶层结论

1. **双模式不是两套平台，业界收敛到“一个执行底座 + 两种资产/编排形态”。** agent 作为 workflow 节点是主桥；反向“workflow 当工具给 agent 调”存在但不对称。共享 run/checkpoint/HITL/观测，agent 会话记忆与 workflow state 分开存。
2. **异构运行时没有通用托管协议；事实标准是“容器 + HTTP/WS 契约 + 平台自定 SPI”。** A2A、AG-UI、MCP、OTel 是不同层的可选门面，不是托管契约；A2A 明确不暴露内部工具调用，HITL 不可移植。
3. **QwenPaw 与 Hermes 都是“个人助手型运行时”，不是库；两者都提供 ACP（Agent Client Protocol）适配器**（QwenPaw `qwenpaw acp`；Hermes `hermes-acp`，依赖 `agent-client-protocol==0.9.0`）。ACP 是两者最丰富的公共事件面（工具调用、权限、会话），适合做 sidecar 适配；REST/CLI 兜底。QwenPaw REST 只有文本+usage，无工具事件/审批；Hermes 主仓无文档化 HTTP API，所谓 `api-server` 未核实。

## 非显而易见的发现

- **ADK 已弃用“workflow agents”类层级**（Sequential/Parallel/Loop），改为 graph-based / dynamic workflows。把“固定编排”和“自主 agent”做成两套类体系是过时做法，应统一到图/动态工作流原语（[ADK workflow agents](https://google.github.io/adk-docs/agents/workflow-agents/)，访问 2026-12-23）。
- **OpenAI Agent Builder 正在退场**：Agent Builder 与 Evals 自 2026-11-30 起不可用，官方建议“需要继续作为代码运行的工作流”改用 Agents SDK。可视化画布不能当长期运行时契约，代码/DSL 才是源（[OpenAI AgentKit](https://openai.com/index/introducing-agentkit/)，2025-10-06，2026-06-03 更新）。
- **Dify 的“外部/开放 agent”是被装进工作流的异步步骤，不是自由对等体**：1.21 支持 A2A 1.0 外部 agent，但 `EXTERNAL_AGENTS_ENABLED` 默认 `false`，还需独立 `worker_external_agents`；官方原话是 “orchestrate them as reliable asynchronous steps inside Workflows and Chatflows”（[Dify 1.21.0](https://github.com/langgenius/dify/releases/tag/1.21.0)，2026-12-11）。
- **Dify 删掉了 Agent 专属 `AskHuman`，保留共享的 Workflow Human Input**：HITL 放在工作流边界，而不是 agent 内部（Dify releases，1.18）。
- **“LangGraph Platform 只能跑 LangGraph”是错的**：LangSmith Agent Server 可用 Functional API 或 `deployments-wrap-sdk` 包装 ADK、Strands、Claude Agent SDK、CrewAI、AutoGen 等（[Agent Server](https://docs.langchain.com/langsmith/agent-server)，访问 2026-12-23）。
- **“Vertex Agent Engine 支持 CrewAI”不成立**：当前部署文档列的是 `google-adk`、`langchain`、`langgraph`、`ag2`、`llama-index`（Preview）、`custom`（[Deploy agents](https://docs.cloud.google.com/gemini/platform/scale/runtime/deploy-an-agent)，访问 2026-12-23）。
- **Azure Hosted Agents 的隔离与计费比宣传更硬**：per-session VM 隔离；A2A 仅 v1.0 透传（Preview），明确不支持 v0.3；endpoint 100% 流量打一个版本，没有流量切分；计费按 allocation 不按 utilization（[Hosted agents](https://learn.microsoft.com/en-us/azure/ai-foundry/agents/concepts/hosted-agents)，页面引用 2026-06-25）。
- **AgentCore 的 `/ping` 有反直觉坑**：不要把 `time_of_last_update` 每次刷新成当前时间，否则 idle timeout 永不触发、会耗尽 session 配额；配额错误还按协议映射成不同形态（HTTP 402 / A2A 429 / MCP `-32003` / AG-UI SSE `SERVICE_QUOTA_EXCEEDED`）（[HTTP contract](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-http-protocol-contract.html)，访问 2026-12-23）。
- **AG-UI 的 interrupt 还是 DRAFT**：`RunFinished.outcome={type:"interrupt", interrupts:[...]}`，恢复方式是“新开一个 run，在 `RunAgentInput` 里带 `resume` 数组”；同时有 `SubagentStarted/Finished/Error` 与 `Reasoning*` 事件（[AG-UI events](https://docs.ag-ui.com/concepts/events)，访问 2026-12-23）。
- **QwenPaw 的 ACP 不是 A2A**：ACP 文档链接的是 Agent Client Protocol，实现是 `qwenpaw acp` 的 stdio JSON-RPC；README 有处写成 “Agent Communication Protocol”，以文档实现为准。REST 文档只定义文本输出和完成时的 usage，**没有 tool_call/tool_result/progress 字段，也没有审批端点**（[QwenPaw API](https://qwenpaw.agentscope.io/docs/api-tutorial)、[ACP](https://qwenpaw.agentscope.io/docs/acp-integration)，访问 2026-12-23）。
- **QwenPaw 的 localhost 鉴权绕过是硬坑**：开启 Web 鉴权后 `127.0.0.1/::1` 仍自动绕过，远程才强制 Bearer；每次登录生成新 token，旧 token 不自动吊销。Code Mode 不自动开 sandbox，`security.sandbox_enabled` 默认 `false`（同上）。
- **Hermes 主仓没有文档化 HTTP API**：README 明确的是 CLI/TUI、gateway、MCP、Python tool RPC、六种终端后端；仓库有 `acp_adapter/`、`hermes_sdk/`、`gateway/`、`approval/`，`pyproject.toml` 有 `hermes-acp = acp_adapter.entry:main`、`agent-client-protocol==0.9.0`、版本 `1.0.6`；**没有 `api-server` 目录**。`api-server`/`Idempotency-Key` 只能标未核实，不能当设计前提（[hermes-agent](https://github.com/NousResearch/hermes-agent)、[pyproject](https://raw.githubusercontent.com/NousResearch/hermes-agent/main/pyproject.toml)，访问 2026-12-23）。
- **Mastra 的恢复语义有坑**：restart 后“已完成但结果未保存”的步骤会重跑，带副作用的步骤必须幂等（[Mastra workflows](https://mastra.ai/docs/workflows/overview)，访问 2026-12-23）。

## 核心对比与一手证据

### 1. 双模式产品/框架怎么建模

| 对象 | 两种模式怎么建模 | 共享底座 | 组合方向 | 证据 |
| --- | --- | --- | --- | --- |
| **Dify 1.21** | Workflow / Chatflow / Agent 三种应用；Chatflow 可直接放 Agent 节点；外部 A2A agent 作为异步步骤 | 共享 Agent V2 开关；统一 tracing 与日志导出；但 1.18 起 run 路由按模式分开 | 双向：Agent 进 Chatflow；Dify MCP server 把 workflow/chatflow/agent 暴露给外部 MCP 客户端 | [1.21.0](https://github.com/langgenius/dify/releases/tag/1.21.0)（2026-12-11） |
| **Microsoft Agent Framework** | Agents 与 Workflows 分开；Workflow 用显式路径连接 agent 与函数 | 共享 session/state、middleware、telemetry；长任务与 HITL 状态 | Workflow 编排 Agent；Agent 调工具/MCP | [Overview](https://learn.microsoft.com/en-us/agent-framework/overview/agent-framework-overview)（访问 2026-12-23） |
| **Google ADK** | 原 Sequential/Parallel/Loop workflow agents 已弃用，转向 graph-based / dynamic workflows | 统一 agent 原语 | 子 agent 组合；图工作流 | [Workflow agents](https://google.github.io/adk-docs/agents/workflow-agents/)、[Graphs](https://adk.dev/graphs/) |
| **CrewAI Flows** | Flow 是事件驱动编排层（`@start/@listen/@router/@human_feedback/@persist`），Crew/Agent 是 Flow 里被调用的单元 | Flow 有 typed state、持久化（SQLite 默认） | Flow → Crew/Agent；反向未在该页文档化 | [Flows](https://docs.crewai.com/en/concepts/flows)（访问 2026-12-23） |
| **Mastra** | Workflow 是 step 图；step 可调已注册 agent；workflow 可嵌套 | 共享 logger/telemetry/storage；agent usage 汇总进 workflow run | 双向：step 调 agent；注册后的 workflow 可被 agent/tool 调用 | [Workflows](https://mastra.ai/docs/workflows/overview) |
| **LangSmith Agent Server** | LangGraph 图；assistants/threads/runs/crons/store；一个 thread 同时最多一个 run | PostgreSQL + Redis；逐步 checkpoint；LangSmith traces | 非 LangGraph agent 用 Functional API / wrap SDK 包装；HITL 暂停 run | [Agent Server](https://docs.langchain.com/langsmith/agent-server) |
| **OpenAI AgentKit（反面教材）** | Agent Builder 可视化画布编排多 agent 工作流 | 预览、inline eval、版本 | — | Agent Builder/Evals 2026-11-30 下线，建议转 Agents SDK（[AgentKit](https://openai.com/index/introducing-agentkit/)） |

**提炼**：双模式的正确切法是“一个图/run 底座 + 两种资产（agent / workflow）+ 显式节点契约”。共享 checkpoint、HITL、观测、成本；不要共享 agent 的对话记忆与 workflow 的确定性状态。**workflow 调 agent 是主路径；agent 调 workflow 要加配额与审批**，否则自主性会让流程不可复现。

> **LangSmith 的“工作流模式”在哪**：LangGraph 官方把 workflow 与 agent 都建在 `StateGraph` 上——workflow 用显式边/条件边/`Send` 并行，agent 用模型 `tool_calls` 决定循环；两者 `.compile()` 后由同一个 Agent Server 部署（[Workflows and agents](https://docs.langchain.com/oss/python/langgraph/workflows-agents)，访问 2026-12-23）。LangSmith 平台没有单独的 workflow 产品开关；Studio 是图可视化、运行调试、time travel、prompt/数据集实验与 no-code agent，不是拖拽式工作流画布（[Studio](https://docs.langchain.com/langsmith/studio)）。

### 2. 框架无关的托管契约

| 平台 | 支持框架/接入方式 | 契约与端口 | 会话/状态 | HITL | 关键限制 |
| --- | --- | --- | --- | --- | --- |
| **AWS Bedrock AgentCore Runtime** | 任意容器化 agent | `0.0.0.0:8080`；`POST /invocations`（JSON/SSE）；`/ws`；`GET /ping` 返回 `Healthy/HealthyBusy`；session 头 `X-Amzn-Bedrock-AgentCore-Runtime-Session-Id`；MCP `:8000/mcp`、A2A `:9000/`、AG-UI `:8080/invocations` | session 隔离；`HealthyBusy` 维持会话 | 抓取到的契约无 HITL 原语 | ARM64 默认、x86_64 在 platform V2；保留端口 4317–4318；idle/MaxLifetime 数值未抓取；`/ping` 时间戳坑 |
| **Google Gemini 平台 Agent Runtime**（原 Vertex AI Agent Engine） | `google-adk`、`langchain`、`langgraph`、`ag2`、`llama-index`（Preview）、`custom`；容器可任意语言 | `0.0.0.0:8080`；`/api/reasoning_engine`、`/api/stream_reasoning_engine`；`api_mode`：async/async_stream/stream/bidi_stream | Sessions/Memory Bank 服务存在（API 未抓） | 抓取页无 HITL | 默认 4 CPU/4Gi；`container_concurrency` 默认 9；min 0–75/max 1–1000；`keep_alive_probe` 900–3600s，仅 AdkApp 支持默认 probe；idle 15 分钟缩容 |
| **Azure AI Foundry Hosted Agent** | 任意框架；Microsoft Agent Framework、LangChain/LangGraph/**Deep Agents**（`langchain-azure-ai[hosting]`）、Claude Agent SDK、GitHub Copilot SDK、OpenAI Agents SDK 样例；Python/C# | ACR 容器；协议：Responses（`/responses`，OpenAI 兼容）、Invocations（`/invocations`）、Invocations WebSocket、Activity、A2A v1.0 passthrough（Preview，v0.3 不支持）；MCP via Toolbox | per-session VM 隔离沙箱；Responses 用 conversation ID，Invocations 用 session ID，A2A 用 contextId | 抓取页无 HITL；`background: true` + 平台轮询/取消 | 计费按 allocation 不按 utilization；idle 2–240 分钟默认 15；30 天不活跃删会话；endpoint 100% 单版本、无流量切分 |
| **LangSmith Agent Server** | LangGraph；其他框架用 Functional API 或 `deployments-wrap-sdk`（ADK、Strands、Claude Agent SDK、CrewAI、AutoGen） | 部署图 + PostgreSQL + Redis；API servers + queue workers；`/stream` SSE | assistants/threads/runs/crons/store；逐步 checkpoint；一个 thread 最多一个 run | 文档称“暂停 run 等人工审阅”，interrupt/resume API 细节未抓 | `N_JOBS_PER_WORKER` 默认 10；`async` durability 默认 |

**提炼**：真正可复用的不是某家协议，而是“**容器 + 一个启动端点 + 一个健康端点 + 一个流式/异步结果通道 + 会话键**”。平台自定 Runtime Adapter SPI，A2A/AG-UI/MCP 作为可选门面；不要用 A2A 当内部托管契约。

### 3. 协议分工与平台可见性

| 协议 | 层 | 关键对象/事件 | 平台能看到什么 | 版本/状态 |
| --- | --- | --- | --- | --- |
| **A2A** | agent ↔ agent | `AgentCard`（`supportedInterfaces[]`、`protocolBinding` JSONRPC/GRPC/HTTP+JSON、`capabilities.streaming/pushNotifications`、`skills`）；`Task`（`id/contextId/status.state/artifacts/history`）；状态含 `INPUT_REQUIRED`、`AUTH_REQUIRED`；`SendMessage/SendStreamingMessage/GetTask/CancelTask/SubscribeToTask`；SSE；push webhook | 任务状态、消息、产物、状态更新；**看不到内部思考/计划/工具实现**；LLM usage 除非放进 metadata/artifacts | 1.0.0；`A2A-Version` 用 Major.Minor；Azure 仅 v1.0 Preview，v0.3 明确不支持 |
| **AG-UI** | agent ↔ frontend | `RunStarted/RunFinished/RunError`；`StepStarted/Finished`；`TextMessageStart/Content/End`、`ToolCallStart/Args/End/Result`；`StateSnapshot/StateDelta`；`ActivitySnapshot/Delta`；`SubagentStarted/Finished/Error`；`Reasoning*`；`RunFinished.outcome=interrupt`（DRAFT） | 事件只在适配器发出时可见；不是托管/会话契约 | 文档无版本日期；`THINKING_*` 将在 1.0.0 移除；interrupt 为 DRAFT |
| **MCP** | agent ↔ tools | JSON-RPC；stdio / Streamable HTTP（单端点 POST，JSON 或请求级 SSE）；tools/resources/prompts | 工具列表、调用、结果、资源；看不到 agent 生命周期/会话/HITL | 规范 2026-07-28；不是 agent 托管协议 |
| **OTel GenAI** | 观测 | `invoke_agent`、`execute_tool`、`chat` 等 span（字段未核实） | 有埋点才有 span/token；无埋点看不到 | 已迁到 `semantic-conventions-genai` 仓库，旧仓库不再维护；稳定性/字段未核实 |

### 4. QwenPaw / Hermes 接入面

| 维度 | QwenPaw（agentscope-ai/QwenPaw） | Hermes Agent（NousResearch/hermes-agent） |
| --- | --- | --- |
| 运行形态 | `pip install qwenpaw` → `qwenpaw init --defaults` → `qwenpaw app`（Console `127.0.0.1:8088`）；TUI；桌面 Beta；钉钉/Lark/微信/Discord/Telegram/QQ/iMessage 等频道；Docker `agentscope/qwenpaw` | `hermes` CLI/TUI；`hermes gateway` 单进程承载 Telegram/Discord/Slack/WhatsApp/Signal/CLI；桌面/移动端；终端后端 local/Docker/SSH/Modal/Daytona/Vercel Sandbox + Singularity/Apptainer 插件 |
| 对外接口 | REST（AgentScope Runtime 协议扩展）：`POST /api/console/chat`、`/api/auth/*`、`/api/version`、`/api/loops`；SSE；`X-Agent-Id`、`session_id/user_id`；`QWENPAW_AUTH_ENABLED=true` 后 Bearer；**ACP Server `qwenpaw acp`（stdio JSON-RPC）**；MCP 客户端；插件 SDK；无文档化 OpenAI 兼容入站/官方业务 Python SDK | README 无 HTTP API/OpenAI 兼容/A2A；MCP；Python tool RPC；`hermes-acp`（`acp_adapter.entry:main`，`agent-client-protocol==0.9.0`）；`hermes_sdk/`、`gateway/`、`approval/` 目录；`pyproject` 版本 `1.0.6`；**主仓无 `api-server` 目录** |
| 流式/事件 | REST SSE：`created → in_progress → completed/failed`，带 `sequence_number`；只文档化文本输出，`usage` 完成时返回；**无 tool_call/tool_result/progress**；ACP 有 `agent_message_chunk`、`agent_thought_chunk`、`tool_call`、`tool_call_update`、权限 `respond`、会话 `new/load/resume/list/close` | TUI 流式工具输出；`/usage`、`/insights`；批量轨迹生成、轨迹压缩；无 OTel/事件导出 API 文档 |
| HITL/审批 | Access Policy（allow/deny/request human approval，工具级 + source-aware）；Tool Guard `STRICT/SMART/AUTO/OFF`；TUI 内联权限提示；ACP 可暂停并 respond；**REST 无审批端点** | README 安全文档：命令审批、DM pairing、容器隔离；`approval/`、ACP 的 `permissions.py`/`edit_approval.py`/`elicitation.py`；细节未文档化 |
| 记忆/技能 | 三层记忆（ReMe，Markdown 可读/可搜索），默认 `~/.qwenpaw`；Docker 卷 `qwenpaw-data:/app/working`；子 agent 独立 memory/skills；Backup & Restore；**无技能版本固定/回滚/外部注入/租户隔离文档** | Agent-curated memory、周期性 nudges、任务后自主建技能、技能使用中自进化、FTS5 会话搜索 + LLM 摘要、Honcho 用户建模、agentskills.io、Skills Hub；导入技能在 `~/.hermes/skills/openclaw-imports/`；**无版本/回滚文档**；GEPA/冷冻快照不在 README |
| 部署/隔离 | pip/uv、Docker、QwenPaw Hub 多用户、OS 级 Sandbox（Seatbelt/Bubblewrap/Landlock/AppContainer）、per-agent 模型路由；**无 RBAC/租户/配额细节**；Code Mode 不自动开 sandbox，`security.sandbox_enabled` 默认 `false` | local/Docker/SSH/Modal/Daytona/Vercel Sandbox、隔离子 agent、容器隔离；**并发上限/多租户未说明** |
| 版本/许可 | v2.3.1（2026-12-14），Apache-2.0，Python `>=3.11,<3.14` | MIT；`pyproject` 版本 1.0.6（访问 2026-12-23）；官网本次 451 |

**提炼**：QwenPaw 与 Hermes 的最丰富公共面是 **ACP**，不是 REST/HTTP。两者都支持 ACP，意味着可以写**一个 ACP 客户端适配器**覆盖两家（需核对 ACP 版本/方法差异）；但 ACP 是 stdio JSON-RPC、面向客户端- agent 会话，做平台托管要包在 sidecar 里，并自行补 run/thread/usage/审计。QwenPaw REST 只适合“文本 + usage”的轻量接入；Hermes 目前没有可依赖的官方 HTTP API。

## 生产级约束、口径风险与边界

- **HITL 不可移植**：A2A 用 `INPUT_REQUIRED/AUTH_REQUIRED` 标准化了中断态，但 Azure/AgentCore/Vertex 抓取页没有一等 HITL；AG-UI interrupt 仍是 DRAFT。审批必须放平台侧（工作流审批节点 + 平台待办表 + 工具网关拦截），不要假设 runtime 会给。
- **A2A 是 opaque execution**：规范明确不共享内部思考/计划/工具实现；想在前端展示工具调用，必须靠 runtime 自己的事件或平台工具网关，不能靠 A2A。
- **“支持框架”是深度阶梯**：原生 SDK（Vertex ADK）> 包装包（LangSmith wrap SDK / Azure `langchain-azure-ai[hosting]`）> 任意容器（AgentCore/Azure Invocations）> 协议透传（A2A）。选型要问清平台到底托管哪一层：会话/checkpoint、HITL、流式、追踪。
- **会话键是主要集成税**：Azure 同一产品三种主键（Responses conversation ID / Invocations session ID / A2A contextId）；AgentCore 用 session 头；LangSmith 用 assistant/thread/run；QwenPaw 用 `session_id`；ACP 用 session。平台必须有显式映射表与“状态归谁”的决策。
- **成本/冷启动/并发是一阶问题**：Azure 按 allocation 计费、无流量切分；Vertex idle 15 分钟缩容、keep-alive 最长 1 小时且关闭 CPU throttling 照计费；AgentCore 有 idle/MaxLifetime；LangSmith 一个 thread 最多一个 run、每 worker 默认 10 jobs；Mastra 重启会重跑未保存的步骤。
- **版本与兼容**：A2A 1.0 与 0.3 有实质差异（`supportedInterfaces`、`A2A-Version`、`TASK_STATE_*`），Azure 明确不支持 0.3；MCP 规范 2026-07-28；AG-UI interrupt 草案；OTel GenAI 迁移中。所有协议都要 pin 版本并做协商测试。
- **QwenPaw 安全**：localhost 绕过鉴权、旧 token 不吊销、Code Mode sandbox 默认关闭、ACP 的 `bypassPermissions` 不要默认开启；平台化必须放在受控反向代理后、显式开 sandbox、工具走网关。
- **Hermes 治理**：记忆/技能自进化但无版本文档；生产要冻结技能快照、按资产版本发布、过评测门禁；`api-server` 未核实，不要基于 fork commit 做设计前提。
- **口径提示**：Dify 外部 agent 是 opt-in（默认关）；OpenAI Agent Builder 已下线；ADK workflow agents 已弃用；“支持某框架”要核对具体文档日期与列表；本文引用页面无发布日期的均按访问日 2026-12-23 记录。

## 未查清缺口与置信度

- **高置信（一手已核实）**：Dify 1.21 外部 agent/A2A/opt-in 与 Dify 1.18 `AskHuman` 变更；ADK workflow agents 弃用；OpenAI Agent Builder 下线；AgentCore HTTP 契约/`/ping`/协议配额错误；Vertex 支持框架列表与部署参数；Azure Hosted Agents 协议/隔离/计费/无流量切分；LangSmith Agent Server 对象模型与 wrap SDK；A2A 1.0 对象与 opaque 规则；AG-UI 核心事件与 interrupt DRAFT；MCP 2026-07-28；QwenPaw REST/ACP/鉴权/localhost 绕过/sandbox 默认值；Hermes `hermes-acp`/版本 1.0.6/主仓无 api-server。
- **中置信（文档存在但细节不足）**：LangSmith interrupt/resume API、auth/多租户；AgentCore 具体 idle/MaxLifetime 数值、异步调用 API、cancel 语义；Vertex Sessions/Memory Bank API、HITL、cancel；Azure HITL 缺失仅基于抓取页；QwenPaw 多用户 Hub 隔离/RBAC/配额、技能版本化；Hermes ACP adapter 的实际方法集/权限语义/轨迹导出。
- **低置信/未查清**：Hermes `api-server`、`Idempotency-Key`、CORS（仅 fork commit 线索，主仓无）；Hermes GEPA/冷冻快照（百科来源，非一手）；OTel GenAI 精确 span/attribute 与稳定性；AG-UI interrupt 页完整契约；Temporal/Inngest 未覆盖；Coze/n8n/AWS Step Functions 未覆盖；CrewAI 是否有 Flow-as-tool 未证实（仅“未在文档出现”）。

## 建议下一步

1. **架构拍板**：采用“一个 LangGraph/deepagents 执行底座 + 两种资产（agent/workflow）+ 一个 Registry + 一个 Agent Server”；workflow 节点可引用任意 runtime；agent 调 workflow 作为受配额约束的工具；HITL 归平台（审批节点 + 工具网关），不依赖 runtime。
2. **QwenPaw 接入**：优先写 ACP 客户端 sidecar 适配器（拿 `tool_call/tool_call_update`、权限请求、session resume）；REST `/api/console/chat` 仅作轻量兜底；强制反向代理 + Bearer、显式开 sandbox、工具走平台网关。
3. **Hermes 接入**：先做 `hermes-acp`（ACP 0.9.0）源码级 spike，确认方法集/权限/事件；跑在独立容器，pin 1.0.6，冻结技能/记忆快照；不要依赖未核实的 `api-server`；拿不到事件时用工具网关 + 模型网关补调用链。
4. **公共适配层**：定义 `RuntimeAdapter` SPI + `CapabilityManifest` + 归一化事件；对外可选暴露 A2A（跨组织 agent）、AG-UI（富前端事件）、MCP（工具）；内部不以 A2A 为托管契约。
5. **最小 PoC**：一条 LangGraph 固定工作流 + 一个 deepagents agent + 一个 QwenPaw ACP sidecar + 一个 Hermes ACP sidecar；验收 start/stream/cancel/snapshot/interrupt（或降级）/usage/成本归因；记录每个 runtime 的能力缺口。
6. **待拍板**：ACP 是否作为 QwenPaw/Hermes 的统一内部适配协议（需核对两家 ACP 版本/方法差异）；记忆归平台还是 runtime；审批走原生/工具网关/前移；thread↔session 映射与多租户隔离策略；版本 pin 与技能快照策略。
