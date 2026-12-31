# 智能体平台运行时、记忆与对话交互一手调研

- 日期：2026-12-30
- 调研档位：`standard`（围绕「工作流平台升级为智能体平台」的一手最佳实践与运行时选型交叉核验，并与 3 路仓内 `oil-explore` 只读探索交叉印证）
- 时效窗口：2025–2026 一手资料与当前工作区安装包源码（`deepagents==0.7.56`、`langchain==1.7.1`、`langchain-core` 随 1.7.1、`langgraph-checkpoint-postgres==3.3.0`、`langgraph-api==0.20.2`）；文档无发布日的标"访问 2026-12-30"
- 关联上下文：内网私有化智能体平台（React 18.3.1 + Vite 7 + FlowGram 1.0.16 前端；Python 3.11–3.14 平台后端；已锁定 `03-Agent Server架构设计.html` 数据面六层/控制面四件、Registry 写入口与 HITL 图级透传纪律）。衔接既有调研 [2026-12-23 双模式平台调研](2026-12-23-dual-mode-platform-and-heterogeneous-agent-runtimes.md)。

## 顶层结论

1. **坚持 `03` 已锁定的「MIT 自建薄运行时（FastAPI + `langgraph` + `checkpoint-postgres`）」，不要改用 `langgraph dev` / `langgraph-api` 充当企业生产运行时。** 本地安装的 `langgraph-api==0.20.2` 许可为 Elastic-2.0（限制对外提供托管服务）；官方 Self-Hosted Lite 有 100 万节点/年执行上限、不支持 Cron 和自定义鉴权；而现有 `langgraph` 与 `langgraph-checkpoint-postgres==3.3.0` 均为 MIT，且 **`AsyncPostgresStore` 已经包含在 `langgraph-checkpoint-postgres` 包内**，跨会话持久化 Store 不需要新增后端依赖。
2. **底层 deepagents 能力足够支撑「管理/创建/工具技能/三级记忆/委派编排/直接对话」，但装配器不能照搬文档默认印象。** 本仓 `deepagents==0.7.56` 的默认主栈**没有 `TodoListMiddleware`**（需显式传 `TodoListMiddleware()`）；自定义 `isolated` 子代理的 `system_prompt`、`middleware`、`skills` 都**不继承**主代理，必须由平台图工厂逐项显式注入（否则护栏和技能会在子代理上静默失效）。
3. **对话前端不引入官方 `agent-chat-ui` 工程，只借鉴交互与断连语义。** `agent-chat-ui` 虽为 MIT 且维护活跃，但 `package.json` 使用 React `^19.3.1` + Next.js/Tailwind/Radix/动画/图表等 30+ 依赖，与本项目 React `18.3.1` + Vite + FlowGram 精确 pin 和 `deps-scan` 禁词红线冲突。前端采用零新 UI 依赖的原生 SSE 消费 + BFF 规整后的对话事件信封，后端按 `03` 最小接口语义提供 Thread/Run/HITL 接口并正确区分「断流离开（后台继续跑）」与「显式取消」。

## 非显而易见的发现

- **文档说默认有 `TodoListMiddleware`，本仓代码里实际没有（版本漂移）。** 部分旧版官方文档/中文镜像页写「`create_deep_agent` 自动附加 `TodoListMiddleware`、`FilesystemMiddleware`、`SubAgentMiddleware`」；但本仓 `libs/deepagents/deepagents/graph.py:1024-1060` 的主栈拼装只有 `FilesystemMiddleware` → `SubAgentMiddleware`（有内联子代理时）→ `_ParentNotifierMiddleware` → `create_summarization_middleware` → `PatchToolCallsMiddleware`，`TodoListMiddleware` 仅在 `profiles/harness/_openai_codex.py:72-77` 的 Codex profile 中出现。当前最新官方 [Prebuilt middleware](https://docs.langchain.com/oss/python/deepagents/middleware) 页（标题已是 Prebuilt middleware，访问 2026-12-30）也只把 `FilesystemMiddleware` 明确标为默认包含，**未再声明 `TodoListMiddleware` 默认包含**。结论：平台若要 `todos` 计划展示和场景记忆 todos 快照，必须自己在 `middleware` 列表显式加 `TodoListMiddleware()`（本机 `langchain.agents.middleware.TodoListMiddleware` 已验证可导入）。
- **自定义子代理的护栏 middleware 和 skills 默认都不继承，最容易造成「界面上配了、子代理没生效」。** 官方 [Subagents](https://docs.langchain.com/oss/python/deepagents/subagents)（WebFetch 核实 200，访问 2026-12-30）明确：默认 `mode="isolated"` 下，`system_prompt`、`middleware`、`skills` 均**不继承**主代理；`tools`、`model`、`interrupt_on` 默认继承（指定后 `tools` 是整体替换而非追加）；只有 `general-purpose` 子代理自动继承主代理 `skills`。因此给主智能体配的模型/工具限额、无进展护栏和技能路径，**必须逐个写进每个子代理字典自己的 `middleware` 与 `skills`**。
- **`CompiledSubAgent`（传 `runnable`）不继承 `state_schema` 和 `interrupt_on`。** 本仓 `subagents.py:278-344` 与官方文档一致：预编译图子代理只认 `name/description/runnable`，自身状态必须含 `messages`；配合本仓票 21 已验证的「护栏 middleware 被忽略且 `recursion_limit` 绑定 9999」问题，平台声明式多智能体委派首期只允许声明式 `SubAgent`，禁用裸 `runnable` 注入。
- **技能改完以后，老会话不会自动重新加载。** 本仓 `middleware/skills.py:934-942` 把技能元数据缓存在图状态 `state["skills_metadata"]` 中（按 thread 缓存），传入 `skills_metadata=None` 才触发重载。因此产品上要明确「技能更新默认对新会话立即生效，进行中的旧会话沿用当时快照（避免对话中途规则突变）」，这比强制刷新所有老会话更安全可解释。
- **长期记忆/技能文件放哪个 backend，决定了它是「跨会话持久」还是「每个会话 checkpoint 复制一份」。** 官方 middleware 文档明确：文件工具默认写 `state` 内临时文件系统（`StateBackend`），只有配置 `CompositeBackend` 把 `/memories/` 等前缀路由到 `StoreBackend` 并挂 `store` 才跨 thread 持久（[Prebuilt middleware](https://docs.langchain.com/oss/python/deepagents/middleware)，访问 2026-12-30）。本机实测签名：`CompositeBackend(default, routes: dict[str, BackendProtocol], *, artifacts_root="/")`、`StoreBackend(*, namespace: Callable[[Runtime], tuple[str, ...]], store: BaseStore | None = None)`。若把技能塞进 `StateBackend` 的 `state["files"]`，每个会话 checkpoint 都会存一份技能全文副本，浪费存储且更新困难。
- **持久 Store 已随现有依赖就位，且 `SceneMemoryStore` 的「场景列表」没有现成方法。** `langgraph-checkpoint-postgres==3.3.0`（License MIT）内可直接 `from langgraph.store.postgres.aio import AsyncPostgresStore`（本机实测导入成功，含 `setup`/`aput`/`asearch`/`alist_namespaces`）。它的同步 `get()` 是通过 `asyncio.run_coroutine_threadsafe(..., self._loop).result()` 切回所属事件循环执行，因此平台执行智能体时统一使用 `astream`/`ainvoke` 异步路径最稳妥，并用真实 PG 测试覆盖。另一个缺口：`SceneMemoryStore` 有 `list_entries`/`list_runs`/`list_inbox_entries`/`get_playbook_markdown` 等丰富公开方法，但**没有 `list_scenes()`**；记忆中心列场景需要枚举 backend 目录（`StoreBackend` 有 `ls`/`als`）或维护轻量场景索引。
- **HITL 审批恢复负载不是工作流审批里的 `{decision, comment}`，而是 LangChain `decisions` 数组。** 本机 `langchain==1.7.1` 的 `langchain/agents/middleware/human_in_the_loop.py` 源码核实四种决策：
  - `{"type": "approve"}`
  - `{"type": "edit", "edited_action": {"name": ..., "args": ...}}`（人修改工具入参后再执行）
  - `{"type": "reject", "message"?: ...}`（可选驳回理由，会以用户驳回措辞反馈给模型）
  - `{"type": "respond", "message": ...}`（跳过工具执行，直接把人工回答作为成功的 `ToolMessage` 给模型，适合 ask_user 类工具）
  - 恢复时传 `Command(resume={"decisions": [...]})`，`decisions` 必须与 `interrupt.value["action_requests"]` **等长且按位置一一对应**；多子图中断冒泡场景则按 interrupt `id` 映射。`HumanInTheLoopMiddleware` 签名含 `interrupt_mode: InterruptMode = "batched"`（另有 `per_call` 模式），BFF 翻译层必须按当前 state 的实际 interrupt 结构构造，不能瞎拼固定字符串。
- **生产级 Agent Server 的官方许可与内网限制，反证 `03` 选「自建薄版」是对的。** 官方部署文档镜像（访问 2026-12-30）载明 Self-Hosted Lite 免费上限为 **100 万节点/年**、功能受限，Lite 与 Enterprise 对比中 Lite **不支持定时任务（Cron）与自定义身份验证**，自托管还要求 Postgres + Redis，Lite 需 `LANGSMITH_API_KEY` 启动认证（[LangGraph Server](https://langgraph.com.cn/concepts/langgraph_server/index.html)、[部署选项](https://github.langchain.ac.cn/langgraphjs/concepts/deployment_options/)）。而本地 `libs/code` 用的 `langgraph-api==0.20.2` METADATA 标 `License: Elastic-2.0`，其 LICENSE 禁止「向第三方提供托管/管理服务并提供该软件实质性功能」。内网若还要开放自定义 RBAC 或未来对外提供服务，直接套 `langgraph dev` 都有许可或功能边界；用 MIT 的 `langgraph` 原语 + `AsyncPostgresSaver` + `AsyncPostgresStore` 自包薄层则完全可控。
- **`deepagents_code` 不能被 Python 3.12 平台 import，只能隔进程 HTTP 交互。** 本仓 `libs/code/pyproject.toml:13` 要求 `requires-python = ">=3.14,<3.15"`，且代码含 Python 3.14 才允许的无括号多异常语法（`client/launch/server.py:948` `except OSError, ValueError:`）以及私有 `langgraph_api` 导入。同时 TUI 巨文件 `app.py`（36,263 行）、`tui/textual_adapter.py`（4,847 行）、`client/non_interactive.py`（3,326 行）耦合极深，**不可作为平台引用库**。平台只可参考其独立的 `client/workflow_stream.py`（372 行，`apply_workflow_part` 处理 `subagent`/`workflow_phase`/`session_cost` 自定义事件的思路）。
- **官方 `agent-chat-ui` 很重且为 React 19，宜借鉴交互不引代码。** 经 GitHub API 核实 `langchain-ai/agent-chat-ui`：MIT 协议、3,246 stars、`updated_at=2026-12-24T20:15:05Z`（维护活跃），官方文档见 [Agent Chat UI](https://docs.langchain.com/oss/javascript/langchain/ui)（支持实时聊天、工具可视化、中断渲染、时间回溯调试）；但 `package.json` 依赖 `react`/`react-dom` `^19.3.1`、Next.js passthrough/Tailwind/Radix/framer-motion/recharts/katex/syntax-highlighter 等 30+ 包。直接并入本项目会破坏 React 18 与 Vite 构建及 `deps-scan` 约束。
- **断流与取消必须是两个不同按钮语义。** 官方 [Join and rejoin streams](https://docs.langchain.org.cn/oss/python/langchain/frontend/join-rejoin)（对应英文 `https://docs.langchain.com/oss/python/langchain/frontend/join-rejoin`，访问 2026-12-30）强调：离开页面或断网重连时调用 `disconnect()`（等价 `stop({ cancel: false })`）让服务端继续跑，回来时按持久化的 `threadId` 重新挂载续读；只有用户点「停止」时才调 `stop()` / `client.runs.cancel`。错误地把关闭 SSE 连接等同于取消运行，会导致用户切个页面后台任务就被杀掉。
- **工具面安全与凭据隔离有明确一手方向，但完整独立 egress 网关属于 L2 后续工程。** `03` 第十章已写「凭据不进 agent 进程，agent 拿短时 token → egress 网关 → 真实 vendor key」，且工具授权读 Registry `tools[]`、逐次记录工具审计。第一期可在平台服务端工具代理层先实现「凭据只存服务端环境变量/凭据表引用 ID，运行时由后端代注 Header，前端与 checkpoint 明文不落 Key」，独立 egress 进程与 5 分钟短期 token 交换列为后续阶段，分期目标不虚报。

## 核心对比与一手证据

| 对比维度 | 方案 A：自建 MIT 薄运行时（推荐） | 方案 B：直接跑 `langgraph dev` / `langgraph-api` 服务器 | 方案 C：引入官方 `agent-chat-ui` 前端工程 | 依据与出处 |
| --- | --- | --- | --- | --- |
| 许可与托管边界 | `langgraph` + `checkpoint-postgres` 均 MIT，无第三方托管限制 | `langgraph-api==0.20.2` 为 Elastic-2.0；Self-Hosted Lite 每年 100 万节点限额 | MIT 可商用修改 | 本地 `importlib.metadata` LICENSE；[部署选项](https://github.langchain.ac.cn/langgraphjs/concepts/deployment_options/)（访问 2026-12-30） |
| 鉴权与权限 | 直接复用平台 RBAC/JWT 与自定义鉴权 | Lite 不支持自定义身份验证，需 Enterprise 许可证 | 前端只发 Bearer/自定义头，鉴权靠后端 | [LangGraph Server 版本对比](https://langgraph.com.cn/concepts/langgraph_server/index.html)（访问 2026-12-30） |
| 运行依赖与 Python 版本 | Python 3.11–3.14，复用平台 `.venv` 与单进程单 worker 约束 | 依赖 `langgraph-api` + 本地 `inmem` extra；`deepagents_code` 还需 Python 3.14 | Next.js / React 19 / Tailwind，与现有 React 18.3 + Vite 冲突 | `libs/code/pyproject.toml:13`；`agent-chat-ui` `package.json`（2026-12-30 抓取） |
| HITL 中断恢复 | 图级 `interrupt()` + `Command(resume=decisions)`，可精确适配 BFF 审批与幂等 | 原生协议支持 `command` 与 interrupt，但审批待办外部化仍要在 BFF 建四件套 | 原生适配 `HumanInterrupt` 模式；非该结构只显示文本、不保证完整 resume | 本机 `human_in_the_loop.py`；[Agent Chat UI 文档](https://docs.langchain.com/oss/javascript/langchain/ui)、[03 第四章](../../03-Agent%20Server架构设计.html) |
| 与既有平台投入关系 | 复用 PG 存储、SSE 重放、审批中心、RBAC、审计、SceneMemoryStore | 与已有 `workflow_platform` runs/SSE/审批形成双套运行时并存 | 形成两套前端构建链与两套状态管理 | 本仓 3 路 `oil-explore` 探索核实 |

## 生产级约束、口径风险与边界

- **单实例内存任务句柄约束仍然存在**：`03` 强调 API 进程与 Worker 分离需 Redis pub/sub 跨进程广播，但本项目当前规模与票 22 已验证的单副本模式是「1 副本 + 1 uvicorn worker + PG advisory lock」。第一期薄运行时沿用该边界（后台 `asyncio` 任务句柄与订阅队列在单进程内，落库事件到 PG 支持重连回放），**不要宣称支持多实例无状态水平扩容**；多实例任务调度队列（PG `FOR UPDATE SKIP LOCKED` + Redis 广播）列入后续 L2 扩展。
- **记忆与配置一致性口径**：技能元数据按 thread 缓存在 `skills_metadata`（改技能老会话不自动刷新）；`AgentSpec` 发布新版本后，已开始的会话按 `graph_id + 版本` 或启动时 pin 的 spec 快照恢复（必须按 `thread_id` 记录绑定 `agent_id + agent_version`，否则重启/恢复用最新配置重编译会导致节点/中断结构漂移——这是官方 Graph API 文档强调的「恢复运行执行当前编译的图，节点内 task/interrupt 顺序变更会导致不匹配」风险，[Graph API 概述](https://docs.langchain.org.cn/oss/python/langgraph/graph-api)，访问 2026-12-30）。所以平台必须保证**恢复旧 thread 时用该 thread 启动时的 `agent_version` 构建图**。
- **口径与反事实提示**：官方部分镜像页（`docs.langchain.org.cn`）仍写 `TodoListMiddleware` 在默认栈中，与 `deepagents==0.7.56` 源码不符——凡涉及默认行为的结论一律以本仓 `graph.py` 源码和实测为准。英文原路径 `https://docs.langchain.com/langsmith/deployment-options` 在访问时返回 404，故部署限制引用可访问的官方翻译镜像页并结合本地包 LICENSE 原文双证。
- **合规边界**：内网私有化必须默认关闭外发遥测（`LANGSMITH_TRACING=false`、`HF_HUB_OFFLINE=1` 视依赖而定），模型走内网 vLLM/Ollama/自建 OpenAI 兼容网关（`03` 第八章六项内网替换）；技能包支持用户上传文本文件时限制后缀与大小（仅 `.md`/`.py`/`.json`/`.yaml`/`.txt`、单文件上限如 100KB、拒绝路径穿越），技能目录只通过 backend 读写不直接落宿主机任意路径。

## 未查清缺口与置信度

- **高置信（一手源码/本机实测已核实）**：`create_deep_agent` 参数与默认栈、`SubAgent` 继承矩阵、`SkillsMiddleware` 缓存行为、`SceneMemoryStore` 文件布局与公开方法签名、`AsyncPostgresStore` 已在现有依赖内且为 MIT、HITL 四种 `Decision` 结构与 `interrupt_mode` 默认值、`langgraph-api` Elastic-2.0、`deepagents_code` Python 3.14 与私有 API 绑定、`agent-chat-ui` MIT 与 React 19 依赖。
- **中置信（依赖官方文档镜像与公开对比表）**：Self-Hosted Lite 每年 100 万节点限额、Lite 无 Cron/自定义鉴权（多个官方翻译镜像一致，英文主站原链接本次 404 未直抓成功；Enterprise 许可报价未公开，未查到具体价格数字）。
- **未查清缺口**：
  - `langchain-openai`、`langchain-mcp-adapters` 在本项目平台 `.venv` 未安装——若选 OpenAI 兼容模型网关或真实 MCP 工具连接，需新增依赖并完成维护/采用/发版评估与锁文件更新（MCP 传输也可先仅做 HTTP 工具包装延后原生 MCP 客户端）。
  - 内网具体可用的模型端点地址、模型 ID 与鉴权方式（本机环境变量无 LLM API Key），属部署配置输入，不影响代码方案结构设计，但影响「真模型端到端验收」何时能跑。

## 建议下一步

1. 采用 [2026-12-30 智能体平台改造 L3 方案](../archive/2026-12-30-agent-platform-transformation-plan.md) 中的默认口径：自建 MIT 薄运行时 + `AgentSpec` 草稿/发布双轨 + `CompositeBackend`（PG `AsyncPostgresStore`）+ 三层记忆中心 + 零新前端 UI 依赖的 SSE 对话工作台。
2. 用户确认开工前的 2 个外部输入：① 内网模型端点与凭证方式（决定是否需要引入 `langchain-openai` 依赖）；② 当前工作区未提交的上一轮前端美化改动如何归集提交基线后再开并行 Worktree。
