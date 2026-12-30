# 从工作流平台升级为智能体平台：L3 修改方案 v0.2

- 日期：2026-12-30
- 状态：v0.2（已完成独立只读内审并按 18 条意见全部复核修订，待用户拍板；本方案阶段未改任何业务代码）
- 级别：L3 里程碑规格（跨前端信息架构重构、自建 MIT 薄对话运行时、智能体资产与图工厂、工具/技能管理、三级记忆中心、多智能体编排整合）
- 本期覆盖：用户要求的 6 个核心能力（看各智能体、创建智能体、配工具和技能、看记忆层级与内容、多智能体编排、直接对话）+ 既有工作流/审批/审计能力归位复用
- 本期明确不做：04 离线评测体系建设与自动评分门禁流水线（仅预留 `eval_status` 字段和内部评测写入接口）、06 完整意图分类器与约束账本（路由首期只支持用户在前端显式选智能体）、QwenPaw/Hermes 异构运行时接入（预留 `runtime_kind` 字段不实现）、原生 MCP 客户端连接（`langchain-mcp-adapters` 未安装）、外部 OA 回调 webhook（只做接口预留说明不开放外网入口）、二进制技能包/附件上传（只收 JSON 文本文件）、多实例无状态水平扩容与 Redis 跨进程广播、多租户行级 RLS 隔离、A2A/AG-UI 对外协议开放
- 关联文档：[一手外部调研](../research/2026-12-30-agent-platform-runtime-and-ux-research.md)、[03 Agent Server 蓝图](../../03-Agent%20Server架构设计.html)、[2026-12-23 双模式平台调研](../research/2026-12-23-dual-mode-platform-and-heterogeneous-agent-runtimes.md)、[整体落地计划](2026-12-25-optimization-portfolio-plan.md)

---

## 0. 一句话方案与核心判断

**把首页从「画工作流图」改成「以智能体为中心的平台」**：新增左侧一级导航（智能体管理、对话工作台、多智能体编排、工具与技能中心、记忆中心、治理与运行中心），后端在现有 `examples/workflow-platform` FastAPI 服务内新建一个 **MIT 许可的自建薄对话运行时（Thread/Run/SSE/中断恢复）** 和一个**按配置组装 `create_deep_agent` 的图工厂**，配上持久化 Postgres Store 与 Registry 发布机制。

核心判断：

1. **不推倒已有 22 票成果，只把它们的位置摆正。** 现有 FlowGram 画布与动态脚本页收进「多智能体编排」子标签；审批中心与审计收进「治理与运行中心」；已建的场景记忆、05 护栏、版本 pin、RBAC、原子恢复租约、审计中间件全部直接复用。
2. **坚持 `03` 已锁定的自建薄运行时，不引入 `langgraph-api` 官方服务器或 `deepagents_code`。** 前者是 Elastic-2.0 许可且 Lite 版限制自定义鉴权/有 100 万节点/年上限；后者要求 Python 3.14 且耦合 TUI 巨文件，平台 Python 3.11–3.14 后端不能 import。自建薄层只用 MIT 的 `langgraph`、`langgraph-checkpoint-postgres`（已含 `AsyncPostgresStore`）和 `deepagents`，零新增后端必需依赖。
3. **创建智能体采用「草稿即填即试、上线走受控闸门」双轨。** 解决「用户在界面点按钮建智能体」与 `03`「写入口不能绕过校验与评审直改生产库」之间的冲突。
4. **真凭据不进提示词、不假造数据。** 工具 Key 用环境变量名引用（`env:VAR_NAME`）由后端运行时注入，不落配置明文、不回显前端；未配置模型/起草模型时显示明确接入指引，不放假数据。

---

## 1. 改动前后用户能看到什么（外部可见变化）

### 1.1 整体导航对比

| 维度 | 改动前 | 改动后 |
| --- | --- | --- |
| 打开首页（`/`） | 直接进入工作流画布，顶部 3 个标签（流程编排/审批中心/动态工作流） | 进入**左侧纵向一级导航 + 右侧内容区**的平台外壳，默认落「智能体管理」总览（hash 路由 `#/agents`） |
| 一级入口 | 流程编排、审批中心、动态工作流 | **智能体管理、对话工作台、多智能体编排、工具与技能中心、记忆中心、治理与运行中心** |
| 旧工作流页面 | 是平台的全部 | 流程画布在「多智能体编排 → 流程编排」，模型起草动态脚本在「多智能体编排 → 动态脚本编排」，审批中心/审计在「治理与运行中心」，数据与历史草稿完全保留 |
| 切换页面时运行中的对话/流程 | 旧设计器切标签会卸载重挂载画布 | 平台外壳对已访问一级模块采用 **keep-alive（`hidden`/`display:none` 隐藏不卸载）**，切去审批中心再切回，流式回复和试运行进度不中断 |

### 1.2 六个核心模块的具体交互

| 模块 | 用户看到的界面与操作 | 正常结果 | 空态 / 异常 / 无权限表现 |
| --- | --- | --- | --- |
| **1. 智能体管理**（`#/agents`、`#/agents/:id`） | 卡片列表展示名称、业务域、状态（草稿/灰度/生产/下线）、模型、版本、Owner、风险等级色标、工具/技能/子代理数量；右上「新建智能体」。详情页含 5 个标签：配置、工具与技能、记忆与护栏、版本记录、测试对话 | 列表来自后端 PG 投影/草稿表；可搜索、按域和状态筛选 | 无智能体时显示引导空卡片；无 `edit` 权限角色只读，写按钮禁用且后端返回 403 |
| **2. 创建 / 配置智能体** | 分区表单：基础信息（名称、业务域、业务/技术负责人、风险等级）→ 模型与系统提示词 → 勾选工具、技能包 → 成员子代理 → 记忆开关与预算 → 护栏限额与需审批工具。底部固定按钮：「保存草稿」「在沙盒中试聊」「提交上线」 | 「保存草稿」写草稿表（`revision` 乐观锁）；「沙盒试聊」用草稿快照跳到对话页；「提交上线」走校验闸门生成不可变版本与 `yaml_commit_sha` | 模型/提示词为空禁保存；引用不存在的工具/技能/子代理给字段级中文错误；`risk_level=high` 且无有效 `eval_status` 不能直接进 `production`，可发布 `staging` 并显示原因 |
| **3. 工具与技能中心**（`#/tools-skills`） | 「工具」标签：内置/HTTP 工具卡片与新建表单、入参说明、凭据环境变量引用、「测试调用」；「技能」标签：技能包卡片（`name`、版本、文件列表）与在线 `SKILL.md` + 参考文本文件编辑 | 可挂载到 `AgentSpec`；技能保存为不可变版本，发布后写入 Postgres Store 固定版本路径 | URL 命中 SSRF 黑名单或 frontmatter `name` 不合规/与目录名不一致时拒绝保存并给出具体中文原因 |
| **4. 记忆中心**（`#/memory`） | 左侧记忆树 3 层：会话记忆（`thread_id`）→ 个人记忆（`user_id` 下的 `/memories/` 文件）→ 场景共享记忆（`scene_id` 下 `playbook`、条目、回执、inbox）。右侧看全文与来源 | 三层分开互不串库：会话层看白名单消息/摘要/todos；个人层看个人命名空间文件；场景层看 `active/suspect/stale` 三态色标、运行回执与预算占用 | 支持人工修订、标存疑、恢复（二次确认 + 审计）；重档巩固未配蒸馏模型时返回明确中文提示「未配置 distill_model」 |
| **5. 多智能体编排**（`#/orchestration`） | 3 个子标签：**委派编排**（成员列表表单编辑 + 简单关系预览，保存进主管 `AgentSpec.subagents`）；**流程编排**（现有 FlowGram 画布原样嵌入）；**动态脚本编排**（现有模型起草卡片页原样嵌入，已去 JS 化） | 委派配置保存为声明式 `SubAgent` 后，对话工作台试聊即可观察主管 `task()` 委派 | 保存时拦截子代理环引用、委派深度 >2 层、成员总数 >16，返回具体环路径 |
| **6. 对话工作台**（`#/chat`、`#/chat/:agentId`） | 三栏：左栏选智能体（草稿版或已发布版本）+ 历史会话；中栏流式聊天（气泡、工具折叠卡、子代理块、**内嵌审批卡**按 `review_configs.allowed_decisions` 渲染按钮）；右栏「本轮透视」（token/成本、护栏余量、已加载技能与记忆索引、真实用 `read_file` 读过的记忆文件） | 流式回复；触发审批进入 `interrupted`；点通过后**复用原 `run_id`** 从断点恢复且工具副作用恰好 1 次；刷新后完整恢复 | 同 `thread_id` 已有 `pending/running` run 时返回 409；离开页面只断流不取消后台任务，重进会话自动带 `Last-Event-ID` 续流；点「停止」显式调取消，≤5s 收敛；模型连不上给中文错误可重试 |

### 1.3 治理与运行中心（`#/governance`）

- 三个子标签：**审批中心**（包装复用现有 `ApprovalCenter` 展示工作流待办，并新增并列列表展示 `GET /api/v1/agent-approvals` 智能体审批待办——**不改动旧 `/api/v1/interrupts` 接口格式**，两套后端审批都支持点击批准后原地恢复）、**运行记录**（工作流 run 与智能体对话 run 分标签或合并列表，点对话 run 跳对应会话）、**审计日志**（复用 `/api/v1/audit-events` 查询，含新增动作类型）。

---

## 2. 已核实的仓内事实与必须复用的现成基建

以下路径与符号均经只读探索或本机 Python 实测核实，执行器**不得凭记忆改写或另造同名轮子**。

### 2.1 可直接复用的现成基建

| 类别 | 路径与位置 | 复用方式与精确约束 |
| --- | --- | --- |
| 智能体内核入口 | `libs/deepagents/deepagents/graph.py:330` `create_deep_agent` | 用公开参数；**必须显式传非空 `model`**（`model=None` 走已弃用默认 `claude-sonnet-4-6`） |
| `TodoListMiddleware` | `langchain.agents.middleware.TodoListMiddleware`（本机 `langchain==1.7.1` 已验证可导入） | **本仓 `graph.py:1024-1060` 默认主栈没有它**，图工厂必须显式加入主 `middleware` 列表 |
| `MemoryMiddleware` | `libs/deepagents/deepagents/middleware/memory.py:356` 构造（`backend/sources/max_lines/max_bytes/add_cache_control`） | 图工厂**显式实例化** `MemoryMiddleware(backend=..., sources=["/memories/AGENTS.md"], max_lines=..., max_bytes=..., add_cache_control=True)` 放入 `middleware`，**不传 `memory=` 参数**给 `create_deep_agent`（否则 `graph.py:1076-1085` 自动按默认预算挂；同名 `.name` 虽会被 `_apply_custom_middleware` 原位替换（`graph.py:259-280,1101`），仍统一只用显式传参避免歧义） |
| 护栏与预算守卫 | `loop_guard.py:119,155` 工厂、`no_progress.py:140` `NoProgressMiddleware`、`cross_track/guards.py:432-439` `BudgetGuardMiddleware` | `BudgetGuardMiddleware` 真实签名 `(*, registry: RunTrackerRegistry, cost_per_1k_tokens=..., pricing=None, reservation_tokens=200.0)`；按 `thread_id` 查 tracker（`guards.py:549-552`），主代理与子代理**共享同一个 `RunTrackerRegistry` 实例**并共享 `thread_id` 才能合并计费。预算键名为 **`max_total_tokens` 与 `max_cost_usd`**（`register` 只做 `min` 收紧且**不清零已用量**，见 `guards.py:207-237`） |
| 场景记忆 | `scene_memory.py:264` `SceneMemoryMiddleware`、`_scene_store.py:633` `SceneMemoryStore` | 共享同一个 `SceneMemoryStore` 实例；公开方法 `list_entries/list_runs/replay_plan/list_inbox_entries/get_playbook_markdown/get_memory_index/mark_suspect/revise_entry/apply_correction/record_pre_compact/consolidate/aconsolidate`（均有异步 `a` 版或异步包装，执行器核对同步/异步后再调用）。`SceneMemoryMiddleware` 传 `store=该实例`，其 `store.backend` 为**专用裸 `StoreBackend`**（见 3.4 路径表），**不经过 `CompositeBackend`** |
| 持久 Store 与 checkpointer | `langgraph-checkpoint-postgres==3.3.0`（MIT）内的 `AsyncPostgresSaver` 与 `AsyncPostgresStore` | `AsyncPostgresStore` **必须经 async context 管理连接池**：`store = await stack.enter_async_context(AsyncPostgresStore.from_conn_string(dsn))` 后 `await store.setup()`（本机核实 `from_conn_string` 返回 async generator，`aio.py:176,226`）；生命周期由 B0 `platform/bootstrap.py` 唯一持有 |
| 文件后端与序列化 | `deepagents.backends.CompositeBackend/StoreBackend/StateBackend`、`deepagents.backends.utils.create_file_data` | `CompositeBackend(default=StateBackend(), routes={"/skills/": skill_store_backend, "/memories/": user_mem_store_backend})`（**不路由 `/memory/`**，`/memory/` 只留给场景记忆自己的 `StoreBackend`，彻底避免前缀剥离错配，精确公式见 3.4） |
| 场景只读路由 | `workflow_platform/server/scene_routes.py:43,57,68` | 保留旧路径兼容；旧路由也改为共享持久 `store` 支撑的 `SceneMemoryStore` |
| 存储迁移纪律 | `storage/base.py:74` `PlatformStorage` Protocol；`storage/postgres.py:254` `_init_sync`（`CREATE TABLE IF NOT EXISTS` + `ADD COLUMN IF NOT EXISTS ... DEFAULT`） | 新建独立 `platform/store_pg.py` 初始化新表；**绝不改旧列名、删列或改 `runs`/`interrupts` 旧表语义** |
| RBAC 权限 | `workflow_platform/server/permissions.py`（`edit/publish/run/approve/audit`） | 首期复用现有 5 个权限点：改智能体/工具/技能/记忆用 `edit`、发起对话/巩固用 `run`（或 `edit`）、审批用 `approve`、查审计用 `audit` |
| 审计中间件 | `workflow_platform/audit.py:31-41` `_RouteRule`、`:44-51` `_RULES`、`:178-260` `AuditMiddleware`；测试 `tests/unit_tests/test_audit_middleware.py:102`（子集 `<=` 断言） | **SSE 流式端点（`runs/stream`、`/runs/{id}/stream`）严禁加入 `_RULES`**——`AuditMiddleware._intercept` 会把 `response_parts` 整流缓冲到内存并 `_json_object`（`audit.py:208-243`），会拖垮长连接！审批 resume 审计改为在 `chat_service` 内原子 claim 成功后直接调 `audit_store` 记录 `action="approval.resume"`（脱敏 decisions）。普通 JSON 路由的审计规则在 B0 一次性写好并同步单测，B1/B2/B3 禁改 `audit.py` |
| SSE 无间隙发布与重放 | `workflow_platform/executor/runner.py:230-244`（`_pub_lock` 内先落库再入队）与 `:283-349`（先订阅再读历史、按 `seq` 去重、idle 轮询），拼帧/header 解析在 `server/routes.py` | **不凭 `routes.py` 以为它有全部逻辑**——B0 从 `runner.py` 抽取 per-run 串行发布锁与订阅重放核心到 `workflow_platform/server/sse.py`（`SeqEventPublisher`：per-run `_pub_lock` 内先写库提交成功再 `queue.put`；`subscribe(run_id, last_seq)` 先注册订阅者再回放 `seq > last_seq` 并按 `seq` 去重），旧 `runner.py` 与新对话服务共用 |
| 审批原子租约与取消 | `storage/postgres_approvals.py`、`executor/runner.py` 取消逻辑 | 参考 `claim_interrupt` 60s 租约与过期回收实现 `agent_approvals` 的原子认领与超时撤回 |

### 2.2 已核实的关键机制与环境硬约束

- **子代理继承与默认子代理**：`SubAgent`（`subagents.py:122-205`）在 `isolated` 模式下 `system_prompt`、`middleware`、`skills` 不继承，`tools`（指定即整体替换）/`model`/`interrupt_on` 默认继承，`system_prompt` 必填。`create_deep_agent` 自动加 `general-purpose` 默认子代理（`graph.py:531-536`），图工厂**显式传同名 `general-purpose` 配置**以覆盖默认，挂上护栏与受限工具集。`CompiledSubAgent`（`runnable`）不继承 `interrupt_on` 且绕过护栏，本期校验直接拒绝。`mode="fork"` 为 beta 且继承规则不同，本期固定 `mode="isolated"`。
- **技能名称与目录硬校验**：`SkillsMiddleware` 按 source 下找技能目录，强制校验 `frontmatter["name"] == 所在目录名`，命名规则为 1–64 字符、每字符满足 `c == '-' or (c.isalpha() and c.islower()) or c.isdigit()`（Unicode 小写字母与数字）、禁首尾 `-` 和连续 `--`（本机 `middleware/skills.py:403-441` 源码核实），不合格静默丢弃。因此**技能目录名必须用 frontmatter 的 `name`**（精确路径见 3.4）。
- **技能按 thread 缓存**：`skills_metadata` 存于 `state`（`skills.py:934-942`），技能改动后旧 thread 不自动重载；结合「技能 pin 不可变版本目录」设计，老会话本来就应继续使用老技能版本。
- **HITL resume 底层精确判定**（本机 `langgraph/pregel/_loop.py:1079-1109` 与 `human_in_the_loop.py:818-823` 源码核实）：
  - LangGraph 仅当 `resume` 是 dict 且 **所有 key 满足 `is_xxh3_128_hexdigest(k)`（32 位十六进制 hash）** 时才按 interrupt-ID map 处理（空 `{}` 会按 map 判并触发未决检查）；否则若当前未决 interrupt 数 `> 1` 直接 `raise RuntimeError`。
  - `HumanInTheLoopMiddleware` 从 `interrupt()` 返回值里读取 `{"decisions": [...]}` 且要求与 `action_requests` 等长。
  - 因此平台统一构造：`Command(resume={lg_interrupt_id: {"decisions": decisions_for_this_interrupt} for lg_interrupt_id, ...})`（**map 值是 `{"decisions": [...]}`，不是直接裸 list**），无论未决 1 个还是多个都走 map 分支，且先校验 key 集合**恰好等于当前 checkpoint 未决 interrupt ID 集合**（防消费已消费 interrupt）。未决 ID 取自 `checkpointer.aget_tuple` 的 `tasks[].interrupts[].id`（用公开属性 `.id`，勿用已弃用 `.interrupt_id`，`langgraph/types.py:723-731`）。
- **流式产出解包**（`graph.astream(..., stream_mode=["messages","updates","custom"], subgraphs=True)`）：每次 yield **3 元组 `(namespace, mode, payload)`**（`langgraph/pregel/main.py:4503-4504`）：
  - `mode == "messages"`：`payload` 为 `(AIMessageChunk, metadata)`；`namespace == ()` 标主代理，`namespace` 非空标子代理（形如 `tools:...`），名称可参考 `metadata.get("lc_agent_name")`。
  - `mode == "updates"`：`payload` 为 dict，中断在 `payload["__interrupt__"]` 列表；`interrupt.value` 内含 `action_requests` 与 `review_configs`。根命名空间与子图命名空间可能上报同一 interrupt，须**按 `interrupt.id` 去重**，并在流结束（或中断暂停）时以 `checkpointer.aget_tuple` 的未决 tasks 为准复核后再发 `run.interrupted`。
  - `mode == "custom"`：`payload` 为 `stream_writer` 原对象（如我们的 `memory.usage`）。
- **`Runtime` 字段**：本机 `langgraph.runtime.Runtime` 数据类字段为 `context, store, stream_writer, heartbeat, previous, execution_info, server_info, control`（**没有 `.config`**）。自建薄 FastAPI 没有官方 `langgraph-api` server context，不能依赖 `rt.server_info`。用户隔离通过调用图时传 **`context={"user_id": ctx_user_id}`**，`StoreBackend` 的 `namespace` callable 从 `rt.context.get("user_id")` 读取（若缺省回退 `"anonymous"` 需防串库：非匿名调用必须带 `user_id`，匿名会话统一标 `local-anonymous`）。
- **Python 与包依赖边界**：
  - 平台 CI Python `3.11–3.14`（`.github/workflows/ci.yml:532`），本地 `.venv` 为 Python 3.12；**严禁 import `deepagents_code`、私有下划线模块或 `langgraph_api` 私有函数**。
  - 已装可用：`langchain==1.7.1`、`deepagents==0.7.56`、`langchain-anthropic`、`langchain-google-genai`、`langgraph-checkpoint-postgres==3.3.0`（MIT）、`langgraph-sdk`、FastAPI、httpx。未装：`langchain_openai`、`langchain_mcp_adapters`、`python_multipart`。
- **前端与 CI 硬红线**：
  - `web/src/__tests__/deps-scan.test.ts:12-79`：禁 `@douyinfe/semi-ui`、`@douyinfe/semi-icons`、`@flowgram.ai/form-materials`、`@flowgram.ai/fixed-layout-editor`、`@flowgram.ai/runtime`——**连非测试源码里的注释和字符串字面量都不能出现这些包名**；FlowGram 精确 `"1.0.16"`。
  - **本期前端零新增 npm 依赖**（不引 `react-router`/`agent-chat-ui`/Tailwind/Next.js/Radix/MSW/Monaco；**严禁 `dangerouslySetInnerHTML`**，消息用 React 文本节点渲染防 XSS）。
  - `tests/unit_tests/test_template_catalog_api.py:20-81`：旧 4 模板路由、`/api/v1/templates` 与 `business-templates-fallback.json` 严格契约，本期不碰。
  - `web/src/App.tsx` 现 **2255 行**；`web/src/main.tsx:1-13` **没有 import 任何 CSS**（`styles.css` 目前由 `App.tsx` import 引入，所以 `main.tsx` 一旦改渲染别的根组件而不手动 import `styles.css`，全站 CSS 变量和样式会全部丢失！）。
  - 根 `AGENTS.md`：禁跨包私有符号；公开函数英文 Google docstring 与类型注解；`msg` 变量后 `raise`；函数约 ≤20 行；warnings 当 error；`asyncio_mode="auto"` 不加 `@pytest.mark.asyncio`；测可观察行为不写实现镜像测试。

---

## 3. 关键取舍与架构契约

### 3.1 运行时后端选型

| 选项 | 评价 | 结论 |
| --- | --- | --- |
| **A. 平台内自建 MIT 薄对话运行时（采用）** | 复用现有 FastAPI 进程与 PG；独立路由前缀 `/api/v1/agent-runtime/...`（不与现有 `/api/v1/runs/{run_id}` 撞车）；与 RBAC/审批中心/审计统一；纯 MIT | **采用**，路径命名语义对齐 `03` 最小接口清单，加独立前缀防撞 |
| B. 子进程跑 `langgraph dev`（`langgraph-api`） | Elastic-2.0 许可、Lite 鉴权/Cron 限制、跨进程事件还要再写桥接 | 不采用 |
| C. import `deepagents_code` | Python 3.14 专属语法与私有 API 依赖 | 禁止 |

**单实例边界**：沿用 `single_instance_lock`（生产 1 副本 + `--workers 1`）；对话后台 `asyncio` 任务句柄与订阅队列在单进程内，所有事件落 PG `agent_chat_events` 支持断线回放与重进续流。进程崩溃重启后内存任务句柄消失，启动恢复按第 4.2 节如实把孤儿 `pending/running` run 标 `failed` 并写 `run.failed` 事件，绝不假装还在跑。

### 3.2 `AgentSpec` 配置契约

存于草稿/版本表 `spec` JSONB（Pydantic 定义在 B0 的 `platform/spec.py`）：

1. **身份与治理**：`agent_id`（`^[a-z][a-z0-9_-]{1,63}$`）、`runtime_kind`（固定 `"deepagents"`）、`title`、`description`、`domain`、`business_owner`、`tech_owner`、`risk_level`（`low|medium|high` 默认 `low`）、`approval_required`（bool，发布 production 必填显式布尔）、`eval_status`（可选 `{result, at, source}`，只由内部评测回调凭内部 token 写入，普通表单不可改）。
2. **模型与成员**：`model`（非空字符串，禁止 `None`）、`system_prompt`（非空 ≤20000 字符）、`tools`（白名单工具 ID 列表，每项带 `tool_version` pin）、`skills`（技能 `skill_id` + `skill_version` pin 列表，编译时解析为 `/skills/<skill_id>/v<version>/` 目录列表）、`subagents`（内联成员 `{name, description, system_prompt, tools?, skills?, model?, interrupt_on?}` 或引用已发布智能体 `{ref_agent_id, ref_agent_version, alias_name?}` 二选一）。
   - 子代理装配统一强制（图工厂）：`mode="isolated"`、静态校验禁止环引用/深度 >2/成员总数 >16；每个成员字典显式写入 `name/description/system_prompt/tools/model/interrupt_on/skills` 和其**专属护栏 `middleware`**（模型限额、工具限额、`NoProgressMiddleware`、共享 `registry` 的 `BudgetGuardMiddleware`）；技能路径写入该成员允许的技能版本目录；引用已发布智能体时取该版本冻结 `AgentSpec` 展平（发布主智能体时同时把所有引用成员的快照一并冻结校验）。
   - 显式生成同名 `general-purpose` 受控覆盖配置（挂同样护栏、限定工具白名单子集）。
3. **记忆**：`memory_enabled`（默认 `true`）、`memory_files`（默认 `["/memories/AGENTS.md"]`，注意前缀是 **`/memories/`** 路由到个人 namespace，与场景 `/memory/` 完全分开）、`memory_injection_max_lines`（默认 200）、`memory_injection_max_bytes`（默认 25000）、`scene_memory`（`{enabled: bool, scene_id 由会话上下文 `scene_id` 解析缺省回退 `agent_id`, suspect_failure_threshold: 2, stale_after_runs: 20, playbook_format: "index", enable_distill: false, enable_playbook: false}`）。启用时把 `SceneMemoryMiddleware(store=共享 scene_store, backend=scene_store_backend, ...)` 放入 `middleware`（具体参数组合以 B1 单测验证 `store.backend` 与中间件读写一致为准）。
4. **护栏与审批**：`model_call_run_limit`（默认 10）、`tool_call_run_limit`（默认 20）、`no_progress_threshold`（默认 3，`0` 关闭）、`budget_ceiling`（可选 `{max_total_tokens?: int, max_cost_usd?: float}`，字段名与 tracker 完全一致）、`interrupt_on`（`{tool_name: true | {allowed_decisions: [...]}}`）。`User` 不填 `budget_ceiling` 键时不往 `budget` 字典写 `None`（只传非空数值键，防止 `min` 比较报错）。

**预算 tracker 生命周期硬规则（防预算失效或跨轮误杀）**：图工厂持有一个共享 `RunTrackerRegistry`；新建对话 run 启动前调用 `registry.remove(thread_id)` 清理上一轮残留，再 `registry.register(thread_id, run_id=run_id, workflow_name=agent_id, budget=非空预算字典)`；run 进入 `interrupted` 时**保留** tracker（resume 继续累计本轮已用量），resume 时**不要重复 `remove`/`register`**；run 到达终态（`succeeded/failed/cancelled`）后在清理钩子调 `registry.remove(thread_id)`。图工厂用 `BudgetGuardMiddleware(registry=同一registry, ...)` 构造实例（主代理与各子代理 `middleware` 共用或各自实例但都引用同一个 `registry`）。B1 必须写单测覆盖「未 register 不拦截、register 后超限拦截、resume 保留累计、新 run 清理重计」。

### 3.3 Store 路径精确映射公式（消除 `CompositeBackend` 前缀剥离错配）

依据：`CompositeBackend` 命中路由后会**剥掉路由前缀**再调子 backend（`composite.py:221-224`），而 `StoreBackend` **原样**用收到的路径字符串作为 `store.get/put` 的 key（`store.py:407,434,469,492`）。因此任何绕过 `StoreBackend` 直写 `store.aput` 的代码都必须按下面的公式剥前缀，否则读取必 miss：

| 用途 | Store namespace（固定元组或 callable） | 写入 `store.aput` 时的 key | 智能体/接口使用的虚拟路径 | 读写入口 |
| --- | --- | --- | --- | --- |
| **技能包文件**（不可变版本） | `NS_SKILLS = ("agent_platform", "skills")` | `f"/{skill_id}/v{version}/{frontmatter_name}/{rel_file}"`（`rel_file="SKILL.md"` 时即 `.../{name}/SKILL.md`） | `skills=["/skills/{skill_id}/v{version}/"]`；文件在目录下位于 `<frontmatter_name>/` | 写入用 `store.aput(NS_SKILLS, key, create_file_data(text))`（或裸 skill `StoreBackend` 直传去掉 `/skills` 后的 key）；读取由 `CompositeBackend` `"/skills/"` 路由剥前缀后命中同一 key |
| **个人长期记忆文件**（`MemoryMiddleware`） | `namespace` callable：`lambda rt: ("agent_platform", "user_mem", str((rt.context or {}).get("user_id") or "local-anonymous"))` | 正常通过虚拟路径 `/memories/AGENTS.md` 由框架经 `CompositeBackend` 读写（key 自动变为 `"/AGENTS.md"`）；若后台预置直写 `aput` 则用 key `"/AGENTS.md"` | `/memories/AGENTS.md` | 主图 `CompositeBackend` `"/memories/"` 路由；记忆中心按同一 namespace 前缀查 |
| **场景记忆**（`SceneMemoryStore` 独占） | 固定 `NS_SCENES = ("agent_platform", "scene_mem")` | **原样完整路径** `/memory/scenes/<scene_id>/...`、`/memory/inbox/<scene_id>/...`（因为 `SceneMemoryStore` 直接对自己的裸 `StoreBackend` 传完整路径） | `/memory/scenes/<scene_id>/` | 专用裸 `scene_store_backend = StoreBackend(store=store, namespace=lambda rt: NS_SCENES)`，**不经 `CompositeBackend`**；场景枚举也只对这个裸 `scene_store_backend` 调 `als("/memory/scenes/")` 与 `als("/memory/inbox/")` 合并去重 |

**写后必读一致性验收**：B1 写单测 `test_store_key_roundtrip.py` 用内存 `InMemoryStore`（再补 PG 集成各 1 例）同时走两条路径验证：
1. 直写 `store.aput(NS_SKILLS, "/s1/v1/my-skill/SKILL.md", create_file_data(...))` 后，用 `CompositeBackend` 路由读 `/skills/s1/v1/my-skill/SKILL.md` 与 `SkillsMiddleware` 实际加载到技能 `name == "my-skill"`；
2. 在 `context={"user_id":"u1"}` 下写 `/memories/AGENTS.md` 后，用户 `u2` 上下文读不到，`u1` 能读到且 Store 底层 key 为 `/AGENTS.md`；
3. `SceneMemoryStore` 写一条测试场景条目后，在 `NS_SCENES` 下 `als("/memory/scenes/")` 能列出该场景，`CompositeBackend` 的 `ls` 列表 remap 不回错误路径。

### 3.4 工具、凭据与技能包管理（首期）

- **HTTP 工具**（`kind="http"`）：配置 `{method, url, timeout_seconds, headers_static?, query_mapping?, body_mapping?, response_path?}`。用 LangChain `StructuredTool` + 根据 `input_schema` 构造的 Pydantic 参数模型包装，暴露给模型的只有业务参数。
  - **SSRF 防护**（纯函数校验 + 单测）：仅允许 `http`/`https`；解析目标 host IP 后拒绝云元数据地址（`169.254.169.254`、`metadata.google.internal`）与链路本地段；非白名单回环地址（`127.0.0.0/8`、`::1`）默认拒绝（本地联调白名单由服务端 `PLATFORM_TOOL_ALLOW_HOSTS` 显式配置）；httpx 请求**显式 `follow_redirects=False`**（遇 3xx 直接报「禁止重定向跳转」错误，防预检通过后跳转内网元数据地址）；超时上限 ≤60s、响应体大小 ≤2MB；URL 模板参数仅允许白名单占位符且 URL 编码。
- **凭据零明文**：`credential_ref` 仅允许 `"env:<ENV_VAR_NAME>"`（`^[A-Z][A-Z0-9_]{1,63}$`）或空，`credential_header`（默认 `Authorization`）与 `credential_prefix`（默认 `Bearer `）。工具函数内 `os.environ.get` 读取注入请求头；`AgentSpec`、PG、前端响应、SSE、checkpoint、审计日志只出现 `env:VAR_NAME` 字符串，绝不出现变量值（审计脱敏额外对已知凭据环境变量值做字面遮罩）。
- **内置离线工具**：把现有 `ToolRegistry` 中非发票演示项包装成 `StructuredTool` 供选用（标记 `origin="builtin"`）。
- **技能包**（`skill_packages` 不可变版本表）：`files` 入参为包内相对路径映射（如 `{"SKILL.md": "...", "ref.md": "..."}`）。
  - `SKILL.md` 必须在根；frontmatter `name` 严格符合 2.2 规则；`description` 非空 ≤1024 字符。
  - 相对文件名校验：不含 `..`、不以 `/` 开头、不含 `\` 与控制字符、长度 ≤128、后缀白名单 `.md`/`.py`/`.json`/`.yaml`/`.yml`/`.txt`、单文件 ≤100KB、每包 ≤20 文件。只通过 JSON 传文本（无需 `python-multipart`）。
  - 保存即生成 `version`（从 1 递增）与 `sha256`；同 `sha256` 幂等返回旧版本。
  - 写入 Store 按 **3.3 表第一行精确公式**：把包内 `SKILL.md` 的 `name` 作为目录段写入 `/{skill_id}/v{version}/{name}/...`，这样 `SkillsMiddleware` 校验 `name == 父目录名` 100% 通过。

### 3.5 三级记忆中心接口与「本轮透视」

新增路由前缀 `/api/v1/agent-memory`（`memory_routes.py`，全走 RBAC；写操作走 `edit` 权限并由普通 JSON 路由经 `AuditMiddleware` 记审计）：

| 方法与路径 | 说明 | 底层来源 |
| --- | --- | --- |
| `GET /api/v1/agent-memory/overview` | 左树数据：会话列表（按 `user_id` 过滤）、有记忆的用户 ID、场景 ID 列表 | `agent_threads` 表 + 场景裸 `StoreBackend` 的 `als("/memory/scenes/")` 与 `als("/memory/inbox/")` 合并（**不调用 `CompositeBackend.als`**） |
| `GET /api/v1/agent-memory/sessions/{thread_id}` | 会话消息（白名单字段）、摘要信息、`todos`、未决 interrupts | `checkpointer.aget_tuple`（**只返回白名单 key，绝不整体外泄 state 内部通道**） |
| `GET /api/v1/agent-memory/users/{user_id}` | 个人 `/memories/` 文件与 KV 列表及内容 | 用请求方 `user_id`（非管理员只能查自己，防越权；管理角色可指定）拼与 3.3 一致的 namespace 调 `store.asearch` / `store.aget` |
| `GET /api/v1/agent-memory/scenes/{scene_id}` | `playbook_markdown`、`entries`（含 `status`/回执/修订历史）、`runs`、`inbox` 与 `inbox_stats`、`entry_stats`、预算占用预览 | 共享 `SceneMemoryStore` 公开方法（`asyncio.gather` 并行读） |
| `POST .../scenes/{scene_id}/entries/{memory_id}/revise` | body `{content, reason}` | `revise_entry`/`apply_correction`，审计 `memory.revise` |
| `POST .../scenes/{scene_id}/entries/{memory_id}/suspect` | body `{reason}` | `mark_suspect`，审计 `memory.mark_suspect` |
| `POST .../scenes/{scene_id}/consolidate` | body `{mode: "light"\|"heavy"}` | `light` 走 `record_pre_compact`（不调 LLM）；`heavy` 走 `aconsolidate`，未配蒸馏模型返回 400 明确中文提示 |

**「本轮透视」真实性**：`memory_usage_mw.py` 的 `MemoryUsageReporterMiddleware` 通过 `runtime.stream_writer` 发 `{"type":"memory_usage", ...}`：
- 读取 `state.get("skills_metadata")` 得「当前会话已加载技能索引」名称列表；
- 用同一 `get_memory_index` 预算函数算出本轮场景索引注入字节数；
- 记录所有 `read_file` 工具且路径以 `/memory/` 或 `/memories/` 开头的**实际文件路径参数**作为「模型本轮实际读取的记忆文件」。前端分两栏展示，不混淆「注入了索引」与「模型细读了文件」。

### 3.6 Registry 发布与六闸门（草稿双轨）

- **草稿接口**：`POST /api/v1/agents`、`GET /api/v1/agents`（合并草稿/版本状态与运行摘要）、`GET/PUT /api/v1/agents/{agent_id}/draft`（`expected_revision` 乐观锁，冲突 409）、`POST /api/v1/agents/{agent_id}/validate`（纯校验返回结构化中文问题数组）。
- **发布接口**：`POST /api/v1/agents/{agent_id}/publish`（body：`change_note`、`target_status: "staging"|"production"`、`approver_comment`）：
  1. `registry_validate.py` 纯函数跑六闸门：① Pydantic/schema 通过；② `business_owner`/`tech_owner` 在服务端配置的负责人目录可解析（环境变量/配置文件白名单，空目录给明确提示不静默放过）；③ `risk_level="high"` 且 `target_status="production"` 时要求 `eval_status.result=="passed"` 且 `at` 在 30 天内，否则只允许发布 `staging`；④ `production` 要求显式 `approval_required` 布尔且负责人非空；⑤ 运行时 `graph_id="agent_factory"` 在平台运行时图注册表中存在，且所有引用工具/技能/子代理版本均 pin 成具体版本冻结；⑥ 审批确认：`low` 风险由具 `publish` 权限者带非空 `approver_comment` 直接发布；`medium`/`high` 发布先生成一条 `agent_publish` 审批待办（复用平台审批流或内部审批记录表），批准后才落正式版本与投影。审批操作本身同样校验权限与幂等。
  2. `registry_git.py` 执行 `local_git` 落盘（精确安全约束）：
     - 配置项 `settings.platform_registry_dir`（默认绝对路径 `/data/registry`；本地开发/测试**必须显式传 pytest `tmp_path` 在仓库外的临时目录**，严禁默认往当前 repo 目录写 `.git` 或 YAML——否则 CI 末尾 `Verify Clean Working Directory`（`ci.yml:660-666`）必挂！）；`deploy/docker-compose.single.yml` 配置 `PLATFORM_REGISTRY_DIR: /data/registry` 并挂 named volume（持久化不被容器重建丢掉）。
     - 启动初始化检查 `shutil.which("git")`（内网 slim 镜像若没有 git，给出明确报错说明镜像需安装 git，或允许配置 `registry_backend="pg_only"` 纯 PG 审计降级模式并在界面明确标注「未启用 Git 载体」；默认仍 `local_git`），目录为空时执行 `git init` 与带固定身份的空基线提交。
     - 全程用 **进程级 `asyncio.Lock`** 包住「写 `agents/<agent_id>.yaml` 与 `configs/<agent_id>/v<version>.yaml` → `git add -- <仅这两个相对路径>` → `git commit` → `git rev-parse HEAD`」整段，且通过 `await asyncio.to_thread(subprocess.run, [...列表参数...], timeout=15, check=True, capture_output=True)` 执行（**不阻塞事件循环、不拼 shell 字符串**）；每条命令显式带 `git -c user.name="Agent Platform" -c user.email="platform@local"` 防容器缺 git 身份报 128。
     - 若 Git commit 已成功但后续 PG 投影写失败，重试时先按 `spec_sha256` 查 `agent_versions` 与 Git `HEAD` 文件内容幂等复用，不制造重复 commit。
     - `registry_mode="git_pr"`（外部 GitLab/GitHub PR 连接器）本期预留接口不实现，文档写清。
  3. 落 PG：`agent_versions`（不可变 `spec` 快照 + `status` + `yaml_commit_sha`）与 `runtime_assistants`（`assistant_id`、`graph_id="agent_factory"`、`config` **只放 `agent_id`/`agent_version` 运行时字段**），普通 `target_status` 流转按规则处理。全程记审计 `agent.publish`（走普通 JSON 路由 `_RULES`）。

---

## 4. 数据模型、存储迁移与运行时状态机

### 4.1 新增表（`platform/store_pg.py` 独占初始化，只增不改旧表）

迁移规则：`CREATE TABLE IF NOT EXISTS` + 新增列 `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` 带 `DEFAULT`；不碰旧 `runs`/`interrupts`/`workflow_drafts` 列。离线单测用同 `Protocol` 的 `platform/store_memory.py`，PG 行为用真实 PG 集成测试验证。

| 新表名 | 主键 | 关键字段（含默认值） | 索引与不变量 |
| --- | --- | --- | --- |
| `agent_drafts` | `agent_id TEXT PK` | `revision INT NOT NULL DEFAULT 1`、`spec JSONB NOT NULL`、`spec_sha256 TEXT NOT NULL`、`updated_by TEXT NOT NULL DEFAULT ''`、`created_at`、`updated_at` | 条件更新 `WHERE revision=$expected` 原子防冲突 |
| `agent_versions` | `(agent_id TEXT, version INTEGER)` | `spec JSONB NOT NULL`、`spec_sha256 TEXT NOT NULL`、`status TEXT NOT NULL DEFAULT 'staging'`、`owner TEXT NOT NULL DEFAULT ''`、`risk_level TEXT NOT NULL DEFAULT 'low'`、`change_note TEXT NOT NULL DEFAULT ''`、`published_by TEXT NOT NULL DEFAULT ''`、`yaml_commit_sha TEXT NOT NULL DEFAULT ''`、`created_at` | `(agent_id, spec_sha256)` 幂等；旧版本不可改 |
| `runtime_assistants` | `assistant_id TEXT PK` | `graph_id TEXT NOT NULL DEFAULT 'agent_factory'`、`config JSONB NOT NULL DEFAULT '{}'`、`created_at` | 只存运行时 `agent_id`/`agent_version` 字段 |
| `tool_definitions` | `(tool_id TEXT, version INTEGER)` | `kind TEXT NOT NULL DEFAULT 'http'`、`spec JSONB NOT NULL`、`credential_ref TEXT NOT NULL DEFAULT ''`、`credential_header TEXT NOT NULL DEFAULT 'Authorization'`、`credential_prefix TEXT NOT NULL DEFAULT 'Bearer '`、`created_by TEXT NOT NULL DEFAULT ''`、`created_at` | 不可变版本；无凭据明文 |
| `skill_packages` | `(skill_id TEXT, version INTEGER)` | `name TEXT NOT NULL`、`description TEXT NOT NULL`、`files JSONB NOT NULL DEFAULT '{}'`、`sha256 TEXT NOT NULL`、`created_by TEXT NOT NULL DEFAULT ''`、`created_at` | `(skill_id, sha256)` 幂等 |
| `agent_threads` | `thread_id TEXT PK` | `agent_id TEXT NOT NULL`、`agent_version INT NOT NULL`（草稿试聊为 `0` 并在 `meta` 存 `draft_revision`）、`user_id TEXT NOT NULL DEFAULT ''`、`scene_id TEXT NOT NULL DEFAULT ''`、`title TEXT NOT NULL DEFAULT ''`、`status TEXT NOT NULL DEFAULT 'active'`、`created_at`、`updated_at` | 索引 `(user_id, updated_at DESC)`；建会话后 pin 住 `agent_version` |
| `agent_chat_runs` | `run_id TEXT PK` | `thread_id TEXT NOT NULL`、`agent_id TEXT NOT NULL`、`agent_version INT NOT NULL`、`status TEXT NOT NULL DEFAULT 'pending'`、`request_id TEXT NOT NULL`、`input JSONB NOT NULL DEFAULT '{}'`、`error TEXT NOT NULL DEFAULT ''`、`total_tokens BIGINT NOT NULL DEFAULT 0`、`cost_usd NUMERIC NOT NULL DEFAULT 0`、`started_at`、`finished_at`、`created_at` | **部分唯一索引 `UNIQUE(thread_id) WHERE status IN ('pending','running')`**（注意 **`interrupted` 刻意不占名额**以便同 run 恢复，恢复复用原 `run_id` 转回 `running` 受该索引互斥保护）；`UNIQUE(thread_id, request_id)` 幂等 |
| `agent_run_requests` | `request_id TEXT PK`（每次用户请求的幂等键 UUID） | `run_id TEXT NOT NULL`、`thread_id TEXT NOT NULL`、`kind TEXT NOT NULL`（`new`/`resume`）、`created_at` | 幂等回放查询 `request_id → run_id`；新对话 run 与 resume 请求共用去重，不覆盖 `agent_chat_runs.request_id` |
| `agent_chat_events` | **`(run_id TEXT, seq INTEGER)` 联合主键** | `thread_id TEXT NOT NULL`、`type TEXT NOT NULL`、`data JSONB NOT NULL DEFAULT '{}'`、`ts TIMESTAMPTZ NOT NULL DEFAULT now()` | 按 **`(run_id, seq)` per-run 单调序号**（`seq` 从 1 起由 per-run 发布锁分配，**不用 BIGSERIAL 作 SSE 游标**——避免跨事务提交顺序错位漏帧或回滚空洞） |
| `agent_approvals` | `lg_interrupt_id TEXT PK`（`Interrupt.id` 32 位十六进制串） | `run_id TEXT NOT NULL`、`thread_id TEXT NOT NULL`、`agent_id TEXT NOT NULL`、`approver_role TEXT NOT NULL DEFAULT 'dept_manager'`、`action_requests JSONB NOT NULL DEFAULT '[]'`、`review_configs JSONB NOT NULL DEFAULT '[]'`、`payload JSONB NOT NULL DEFAULT '{}'`、`status TEXT NOT NULL DEFAULT 'pending'`、`decisions JSONB`、`request_id TEXT`（幂等键，可空唯一索引）、`lease_until TIMESTAMPTZ`、`resolved_by TEXT NOT NULL DEFAULT ''`、`created_at`、`resolved_at` | 状态含 `pending/resuming/approved/rejected/cancelled`；一个图 interrupt 一行（内含该 interrupt 的全部 `action_requests`），原子 claim 后一次生成等长 `decisions` |

### 4.2 Store 生命周期、启动恢复与 B0/B1/B2 冻结接口

- **Store 唯一持有者（B0 写死）**：`workflow_platform/platform/bootstrap.py` 在 `init_agent_platform(stack, app, settings, checkpointer)` 内：
  - PG 模式：`store = await stack.enter_async_context(AsyncPostgresStore.from_conn_string(settings.database_url))` 并 `await store.setup()`（**禁止在 `hardening_bootstrap.py` 与 `bootstrap.py` 两边重复开 store 连接池**——`hardening_bootstrap.py` 只负责原有 checkpointer/storage，不动 `store`）；
  - 内存模式（默认 `create_app()` 离线单测）：`store = InMemoryStore()`；
  - 构造共享 `scene_store_backend`、`scene_memory_store = SceneMemoryStore(backend=scene_store_backend, ...)`、共享 `budget_registry = RunTrackerRegistry()`，组装数据类 `AgentPlatformContext(store, checkpointer, settings, app, scene_store_backend, scene_memory_store, budget_registry)` 放入 `app.state.agent_platform`；
  - 依次 `await init_runtime_bootstrap(ctx, stack)`（B1 填 `runtime_bootstrap.py`）与 `await init_registry_bootstrap(ctx, stack)`（B2 填 `registry_bootstrap.py`），**两个函数名与参数签名由 B0 在骨架里固定写死**，B1/B2 只实现函数体，**严禁自建或关闭 `ctx.store`**。
- **FastAPI router 注册时机**：`include_router` 在调用时拷贝路由表（运行后动态 append 不生效）。B0 在 `platform/bootstrap.py` import 时导入 B1/B2 的路由模块，B1/B2 的路由模块在 **模块 import 期** 用 `@router.post(...)` 装饰 B0 预建的空 `router` 对象，B0 再统一 `app.include_router(platform_router)`。执行器不得把路由注册放在 lifespan 运行期去 append `router.routes`。
- **启动孤儿恢复（B1 `runtime_bootstrap` 实现）**：只在持有单实例锁（生产 PG 锁模式）时、开始接流量前执行，针对**新表**（不动旧 `reconcile_runs_on_startup` 工作流逻辑）：
  - 将残留 `status IN ('pending','running')` 的 `agent_chat_runs` 更新为 `failed`（`error='interrupted_by_restart'`）并写一条 `run.failed` 事件（per-run `seq` 续增）；
  - 保留带未决 `agent_approvals` 且 checkpoint 仍在（`checkpointer.aget_tuple` 校验非空，缺 checkpoint 标 `failed` 并作废剩余 pending 审批）的 `interrupted` run；
  - 回收 `agent_approvals` 中 `status='resuming'` 且 `lease_until < now()` 的过期租约回 `pending`（现有 `reap_stale_interrupts` 只扫旧表，新表必须自己回收）。当 `single_instance_lock=False` 时只做租约回收不做破坏性 run 清理（与票 22 语义一致）。

### 4.3 对话流接口、事件信封与 SSE 发布

端点（全部前缀 `/api/v1/agent-runtime`，避开旧路由）：
- `POST /threads`（body `{agent_id, agent_version?, use_draft?, scene_id?, title?}` → 绑定具体版本或草稿 `revision` 快照，返回 `{thread_id, agent_id, agent_version, status}`）；`GET /threads?agent_id=...`、`GET /threads/{thread_id}`、`GET /threads/{thread_id}/state`（白名单 `messages/todos/interrupts`）。
- `POST /threads/{thread_id}/runs/stream`：
  - 新对话 body `{input: "...", request_id}`；审批恢复 body `{resume_decisions: {"<lg_interrupt_id>": [{"type":"approve"}, ...]}, request_id}`（`input` 与 `resume_decisions` 互斥，同传或都不传返回 400）。普通新轮对话也可传多模态文本列表后续扩展，本期只支持字符串文本。
  - **新对话**：在同一事务内插入 `agent_chat_runs(status='pending')`（同 `(thread_id, request_id)` 已存在则直接转入该 run 的订阅流，实现天然幂等；触发部分唯一索引冲突返回 409 `thread_busy`），落 `run.started` 事件后启动后台执行。
  - **审批恢复（复用原 `run_id`，绝不新建 run 行！）**：先根据 `thread_id` 查当前 `status='interrupted'` 的原 run 与全部未决 `agent_approvals`；在**同一事务**内原子把全部待审批记录从 `pending`（或过期 `resuming`）认领为 `resuming` 并校验 `request_id` 幂等、把 `agent_chat_runs.status` 从 `interrupted` 改为 `running`（`UPDATE ... WHERE run_id=$1 AND status='interrupted'` 影响行数不为 1 即回滚报 409），同时把续写事件接入原 `run_id`（新 run 的 `request_id` 映射表或复用原 run `request_id` 加次数后缀索引保证不撞 `(thread_id, request_id)`——**契约写死**：`agent_chat_runs.request_id` 在 resume 时不改，新请求幂等键记录在单独的 `agent_run_requests(request_id TEXT PK, run_id TEXT, kind TEXT)` 表或事件去重表，避免覆盖原 `request_id` 导致唯一索引冲突！B0 DDL 直接加 `agent_run_requests` 表存每次请求的幂等键）。后续事件继续 append 到**同一个 `run_id`**，前端在同一流上继续收 `message.delta` → `run.completed`。
  - 经纯函数 `build_resume_command(pending_interrupts, resume_decisions)` 构造 `Command(resume={lid: {"decisions": ds} ...})`（先校验 key 集 == 当前 checkpoint 未决 `Interrupt.id` 集，否则 400/409 并释放租约；`decisions` 长度 == 对应 `action_requests` 长度、类型在 `review_configs.allowed_decisions` 内；`edit` 带合法 `edited_action{name,args}`，`reject`/`respond` 带 `message`）。流式执行传 `input_or_command = Command(resume=...)`。
  - **SSE 发布与重连**：复用 B0 抽取的 `SeqEventPublisher`（对齐 `runner.py:230-349`）：per-run 锁内先写 `agent_chat_events(run_id, seq)` 并提交成功，再推内存订阅队列。SSE 帧 `id: <seq>`、`event: <type>`、`data: <json>`，支持 `Last-Event-ID` header 或 `last_event_id` query。
  - **后台任务与 HTTP 流解耦**：`runs/stream` 响应只是订阅者；客户端断开只结束本订阅协程，**后台 run task 继续跑并落库**。发起时给内部 task 绑定独立上下文，不随请求 task group 被连带取消。
- **纯订阅续流端点（支持断线重连而不新建 run）**：`GET /api/v1/agent-runtime/runs/{run_id}/stream`（支持 `Last-Event-ID`，先回放 `seq > last_seq` 历史再无缝接实时，结束后关流）+ 非流式兜底 `GET /runs/{run_id}/events?after_seq=N` + `GET /threads/{thread_id}/active-run`（前端进入会话时先查 active-run，有活跃 run 则订阅 `/runs/{run_id}/stream`）。
- **取消**：`POST /runs/{run_id}/cancel`（`pending/running` → 原子写 `cancelled` 终态与 `run.cancelled` 事件并 `task.cancel()`；`interrupted` → 作废 pending `agent_approvals` 后写 `cancelled`；已 `cancelled` 幂等 200；已 `succeeded`/`failed` 返回 409）。`asyncio` 任务取消在预算清理 `finally` 中移除 tracker。
- `GET /assistants`：列 `runtime_assistants` 投影。

事件 `type` 枚举（B0 写 Python TypedDict + TS 类型 + 双端契约测试）：
- `run.started` `{run_id, thread_id, agent_id, agent_version}`
- `message.delta` `{text, role: "main"|"subagent", agent_name, message_id}`、`message.completed` `{text, role, agent_name, message_id}`
- `tool.started` `{tool_call_id, name, args_redacted}`、`tool.finished` `{tool_call_id, name, status, summary_redacted, duration_ms}`（摘要预览 ≤2000 字符并过 `redact.py` 脱敏）
- `subagent.started` / `subagent.finished` `{subagent_id, name, status, duration_ms?}`（从子图 namespace / 子代理生命周期事件推导，字段缺失时给空串兜底不报错）
- `memory.usage` `{loaded_skills: string[], injected_bytes: int, read_memory_paths: string[]}`
- `run.interrupted` `{interrupts: [{id, action_requests, review_configs}]}`（已按 id 去重并与 checkpoint 未决集核对）
- `run.completed` `{output_summary_redacted, total_tokens, cost_usd, duration_ms}`、`run.failed` `{error}`、`run.cancelled` `{reason}`

**执行参数**：统一调用 `graph.astream(stream_input, config={"configurable": {"thread_id": thread_id, "user_id": user_id}}, context={"user_id": user_id}, stream_mode=["messages","updates","custom"], subgraphs=True)`，循环解包 `for ns, mode, payload in ...`。**只走异步 `astream` 路径**（规避 `StoreBackend` 同步文件接口跨 loop 切换），必须用 `context` 传 `user_id` 供 namespace callable 隔离。

---

## 5. 前端信息架构、目录拆分与兼容策略

### 5.1 顶层入口、样式引入与 keep-alive（零新依赖）

- `web/src/main.tsx`（归 **B3** 独占改）改为渲染 `PlatformApp`（来自 `./platform/platform-app`）。**保留 `web/src/App.tsx` 导出名为 `App` 的兼容三标签组件**（默认渲染 `wf.designer.view` 及 `wf.view-tab.*`，供现有 121 个 vitest 原样导入）。
- **CSS 引入（修正 CSS `@import` 顺序与 `styles.css` 丢失问题）**：不在 `styles.css` 末尾写 `@import`（CSS 规范要求 `@import` 必须在样式表最顶部，写在末尾会被浏览器直接忽略），也**不改 `styles.css`**；改在 B3 的 `web/src/platform/platform-app.tsx` 顶部用 Vite ES import 显式引入：
  - `import '../styles.css';`（恢复 `--wf-*` 设计变量与所有基础类样式）
  - 依次 `import '../styles/platform-shell.css';`、`import '../styles/platform-forms.css';`、`import '../styles/platform-chat.css';`、`import '../styles/platform-memory.css';`。
  - `web/src/App.tsx` 原有的 `import './styles.css'` 保持不变（Vite 自动去重）。
- 路由：`useHashRoute` 监听 `hashchange`，解析 `#/agents`、`#/agents/:id`、`#/chat`、`#/orchestration`（支持子标签 `#/orchestration/flow`、`#/orchestration/dynamic`、`#/orchestration/delegation`）、`#/tools-skills`、`#/memory`、`#/governance`，默认/未知路由落 `#/agents`。URL query 在 `#` 前（如 `/?demo=1#/agents`），`resolveInitialDemoPresets` 继续读 `window.location.search`。
- 外壳与 keep-alive：左侧 `212px` 固定一级菜单（品牌「DeepAgents 智能体平台」+ 6 个菜单项 + 底部身份切换器与「内置演示样例」开关），右侧内容区。已访问过的顶级模块保持挂载，非活动项用 `hidden` 属性/`display:none` 隐藏，**不卸载正在跑 SSE 的组件**；各平台页根挂新 testid（`pa.view.agents` 等），内嵌 `WorkflowDesignerPanel` 挂原 `wf.designer.view`（隐藏状态下不查其可见性，激活时才 `to_be_visible`）。

### 5.2 `App.tsx` 2255 行拆减（B0 先行等价重构）

只做不改行为、不改 testid 的代码搬移，拆完**原有 121 个 vitest 在零修改断言下全绿**：

| 目标文件（每个 ≤500 行，`App.tsx` ≤350 行） | 职责 |
| --- | --- |
| `web/src/workflow-designer/use-workflow-draft-publish.ts` | 草稿保存/加载/冲突、revision、发布弹窗与确认、版本与已发布模块/子流程版本列表 |
| `web/src/workflow-designer/use-workflow-run.ts` | 试运行输入与校验、run 状态与输出、SSE `consumeRunSseWithReconnect` 订阅、取消、`todos` 与 `handleResumeTodo` |
| `web/src/workflow-designer/use-canvas-history.ts` | 撤销/重做、画布同步抑制、节点增删改、`onContentChange` 与定位高亮 |
| `web/src/workflow-designer/workflow-designer-panel.tsx` | 单个流程编排设计器完整 JSX（两行工具栏、指南、横幅、三栏 `.wf-body`、底部待办/输出），根挂 `data-testid="wf.designer.view"`；导出 `WorkflowDesignerPanel`（平台「流程编排」直接嵌它，**不带旧三标签顶栏**，避免双导航） |
| `web/src/App.tsx`（瘦身 ≤350 行） | 保留 `App({ initialDemoPresets }: AppProps = {})`：原顶栏三 tab + `WorkflowDesignerPanel` / `ApprovalCenter` / `DynamicWorkflowsPanel` 条件渲染 + 校验/发布弹窗按原位置渲染，原样 `import './styles.css'` 与 FlowGram CSS |

B0 同时让 `WorkflowDesignerPanel` 接受可选 `externalRunBridge` 或直接导出自带 hooks 的组件供 B3 调用，B0 在接口定义里把 props 类型冻结，B3 不改 `workflow-designer/**`。

### 5.3 新前端目录与文件清单（全在 `web/src/platform/`，每个 ≤500 行）

| 文件 | 职责 |
| --- | --- |
| `platform-app.tsx` | 外壳 + ES 引入 CSS + 一级导航 + hash 路由 + keep-alive 容器 + 身份上下文（复用 `identity.ts` `IDENTITY_PRESETS`/`buildIdentitySelection`/`createAuthFetch`） |
| `use-hash-route.ts` | hash 解析、`navigate()`、参数匹配纯函数 |
| `api-client.ts` / `api-agents.ts` / `api-runtime.ts` / `api-memory.ts`（各 ≤500 行） | fetch 封装（复用 `DEFAULT_API_BASE` 与 `ApiRequestError` 风格）与 `streamAgentChat`/`subscribeRunStream` SSE 解析器（按 `\n\n` 分帧解析 `id/event/data`，原生 `fetch` reader，断线本地 `AbortController` 只停读取不取消 run） |
| `types.ts`（B0 冻结基础，B3 只可新增可选字段） | `AgentSpec`、草稿/版本、工具/技能、SSE 事件信封类型 |
| `agents/agent-list-page.tsx`、`agent-form.tsx`、`agent-detail-page.tsx`、`agent-bindings-editor.tsx`、`agent-publish-modal.tsx` | 列表/新建编辑表单/5 标签详情/工具技能成员编辑/六闸门上线弹窗 |
| `chat/chat-workbench-page.tsx`、`use-chat-stream.ts`、`chat-events.ts`（纯函数 reducer）、`message-list.tsx`、`tool-call-card.tsx`、`hitl-approval-card.tsx`、`memory-inspector-panel.tsx` | 对话三栏、流状态机、事件归并纯函数、气泡与代码块安全文本渲染（无 `dangerouslySetInnerHTML`）、工具卡、按 `review_configs` 渲染与生成 `resume_decisions` map 的审批卡（防双击 `request_id`）、右栏透视 |
| `orchestration/orchestration-page.tsx`、`delegation-editor.tsx` | 编排三子标签容器（流程嵌 `WorkflowDesignerPanel`，动态嵌 `DynamicWorkflowsPanel`）与成员表单 + 内联 SVG 关系预览 |
| `tools-skills/tools-skills-page.tsx`、`tool-form.tsx`、`skill-editor.tsx` | 工具/技能页与编辑器 |
| `memory/memory-center-page.tsx`、`scene-memory-view.tsx`、`session-user-memory-view.tsx` | 三级记忆树与场景/会话/个人详情及人工操作 |
| `governance/governance-page.tsx` | 审批中心包装（并列原 `ApprovalCenter` 与新 `agent_approvals` 卡片列表）、运行记录、审计查询表 |
| `web/src/styles/platform-shell.css`、`platform-forms.css`、`platform-chat.css`、`platform-memory.css` | 平台专属样式（各 ≤500 行，沿用 `styles.css` CSS 变量） |

### 5.4 测试与 E2E 同批兼容规则（保证每个 PR 独立 CI 全绿）

1. **121 个旧 vitest**：B0 靠 `App.tsx` 兼容壳保证不改断言全绿；B3 后 `App.tsx` 仍在，旧测试继续导入 `../App` 完全不受影响。B3 新增 `web/src/__tests__/platform-*.test.tsx`（默认落 `#/agents`、无发票选项逻辑隔离、表单保存/乐观锁 409、三级记忆切换、HITL 卡按 `review_configs` 渲染与 `resume_decisions` 生成、SSE 事件 reducer 中途态、`chat-events.ts` 乱序去重、关闭流不取消 vs 点停止调取消 API、`deps-scan` 通过）。`hitl` resume 结构用纯函数 `buildResumeDecisionsMap` 抽出单测覆盖多 interrupt 与 edit/reject/respond。
2. **官方跨轨 E2E 导航适配必须放进 B3（不能拖到 B4！）**：
   - 原因：B3 一改 `main.tsx` 就触发 CI `e2e-workflow-platform`（filter 匹配 `examples/workflow-platform/**` 含 web），若 E2E 还在找 `wf.view-tab.*` 就会挂。
   - B3 白名单包含新建 `tests/e2e/navigation.py` 与修改 `tests/e2e/cross_track_e2e_child.py`、`tests/e2e/production_e2e_chains.py`（**只准把 `wf.view-tab.designer`/`approval-center`/`dynamic` 的点击替换为 `navigation.py` 的 `open_flow_designer` / `open_approval_center` / `open_dynamic_panel` 函数**，所有后续业务断言与按钮点击不动）。`navigation.py` 通过点击平台一级菜单/子标签（SPA 内不整页刷新，保留 SSE 状态与组件状态）到达目标并等待原 testid 可见。B3 合并门禁跑 `test_cross_track_e2e.py` 全绿后才允许合入。
   - B0 不改 `main.tsx`，B0 若提前用 `navigation.py` 会多余，故 `navigation.py` 归 B3 创建；B0/B1/B2 因未改 `main.tsx` 旧 E2E 原样通过。

---

## 6. 分阶段里程碑、并行 Worktree 切分与文件归属

### 6.1 开工前置红线（B0 前必须完成）

当前主工作区有上一轮**已完成但未提交的 UI 美化与去发票改动**（18 个已跟踪修改 + 未跟踪新文件 `web/src/templates/generic.ts`、`web/src/__tests__/clean-default-workbench.test.tsx`）。写模式派发前：
1. 停掉当前占用 8000/5173 的预览后台任务（`it5yXz`、`8dxG76`），在主工作区确认前端 `typecheck` 与 `test:unit` 全绿。
2. 主会话（获得用户确认后）新建分支 `luokevin87-max/examples/platform-workbench-ui-polish`，**仅 `git add` 上述 20 个文件**（绝不 `git add .`，不动 `.workbuddy/`、`.qoder/`、`docs/`），PR 标题 `feat(examples): polish workflow workbench and default business presets`，CI 全绿后 squash 合入个人 fork `origin/main`。本方案与调研两个 `.md` 单独走 `docs(repo):` PR 并打 `ci:ack-markdown` 标签。
3. 同步主工作区 `main` 到 `origin/main` 且 `git status` 无跟踪改动后再开 B0。执行子 Agent 全程禁止自行 `git commit/push/fetch`。

### 6.2 批次与 Worktree（Worktree 放同级父目录 `/Users/mac/Desktop/大模型学习/智能体相关/`，不嵌套主仓库内）

| 批次 | 内容 | 并行关系 | 可观察交付 |
| --- | --- | --- | --- |
| **B0** | 契约冻结 + 公共 SSE 抽取 + `App.tsx` 拆减 + PG `AsyncPostgresStore`/bootstrap 生命周期骨架 + 审计规则骨架 + CI PG/E2E 测试步骤一次配好 + 全部新表 DDL 骨架 | 串行先行（唯一前置） | 121 旧单测不改断言全绿；原 E2E 全绿；`App.tsx` ≤350 行；`AgentSpec` 与事件契约测试通过；所有未来 router/函数签名挂载点冻结；CI 新增 PG smoke 真实测试通过（非 skip） |
| **B1** | 后端对话运行时 + 图工厂 + 预算 tracker 接线 + HITL resume 桥 + 持久化与启动孤儿恢复 | 与 B2、B3 并行（文件零重叠） | 建会话、流式对话、审批原子恢复（复用原 run_id 副作用=1）、取消、断流续流、重启保留 |
| **B2** | Agent 草稿/发布与六闸门 + `local_git` + 工具/凭据 + 技能包 Store 写入 + 三级记忆 API | 与 B1、B3 并行（文件零重叠） | 草稿乐观锁、发布六闸门与 PG 投影、SSRF/frontmatter 拦截、技能目录公式实测通过、记忆查询修订与审计 |
| **B3** | 前端 `PlatformApp` 外壳 + 六大模块 UI（按 B0 契约 mock 开发）+ 切 `main.tsx` + **同 PR 完成旧 E2E 导航 helper 适配** | 与 B1、B2 并行 | 新平台入口可用，mock 单测全绿，旧 `test_cross_track_e2e.py` 在 B3 自身 CI 即全绿 |
| **B4** | 前后端真接口联调 + 新增智能体平台 E2E（真 Chromium + 真 PG）+ 合并门禁 | B1/B2/B3 顺序合入主干后串行 | 六模块不再靠 mock 全链路跑通，新平台 E2E 与旧跨轨 E2E 在 CI 同一 job 全绿（非 skip） |
| **B5** | 第 2 期增强（第 1 期验收后再确认开工） | 依赖 B4 | 委派关系图高级预览与真实智能体间互引、流程画布 `agent` 节点引用已发布智能体版本 pin、内网 OpenAI 兼容模型 `langchain-openai` 依赖接入、评测门禁接通 |

第 1 期已支持子代理执行：B1 图工厂直接装配 `subagents`（内联成员或引用已发布成员），B3 先用「成员列表表单」编辑子代理，因此第 1 期对话工作台就能试「主管派活给子代理」，不被图形关系编辑器阻塞；B5 只补更强的图形编辑和画布引用。

### 6.3 B0 预建骨架与文件归属白名单（防并行冲突）

- **B0 冻结并预建**：`platform/spec.py`、`platform/contracts.py`（Python TypedDict/事件类型）、`platform/store_pg.py` 与 `platform/store_memory.py`（**B0 建完全部新表 DDL 与基础 CRUD Protocol 骨架，B1/B2 只在自己的 store 服务文件中调用，不各建一套 DDL**；若 B1/B2 需要各自业务查询方法，加在各自的 `chat_store.py`/`agent_registry_store.py` 中执行 SQL 复用表）、`platform/bootstrap.py`（唯一 `AsyncPostgresStore` 生命周期 + `ctx` 数据类 + 固定签名 `init_runtime_bootstrap(ctx, stack)` / `init_registry_bootstrap(ctx, stack)` + 导入期 `include_router` 聚合）、全部未来 route 模块空骨架（内含 `router = APIRouter()`，B1/B2 填 `@router...` 装饰器）、`server/sse.py`、`audit.py` 普通 JSON 路由新规则与单测、`.github/workflows/ci.yml` 的新增测试步骤。
- **B0 在 `ci.yml` `e2e-workflow-platform` job 末尾一次性加两个步骤（B1/B2/B4 之后都禁改 `ci.yml`，彻底避免多人改同一 YAML 冲突）**：
  1. `Run Agent Platform PG Live Tests`：`run: WORKFLOW_PLATFORM_TEST_PG_DSN=postgresql://postgres:postgres@127.0.0.1:5432/workflow_t22 uv run --no-sync pytest -q -p no:xdist tests/integration_tests/ -k "agent_platform_smoke_live or agent_runtime_pg_live or agent_registry_pg_live"`（**用目录收集 + `-k` 过滤，文件尚未合并进来也不会报路径不存在**；`uv run pytest` **不带 `--disable-socket`**，否则 TCP 连不上 PG！DSN 变量名用 CI 实际的 `WORKFLOW_PLATFORM_TEST_PG_DSN`，**不是 `DATABASE_URL`**）。
  2. `Run Agent Platform E2E`：`run: WORKFLOW_PLATFORM_REQUIRE_E2E=1 uv run --no-sync pytest -q -p no:xdist tests/integration_tests/ -k "agent_platform_e2e or agent_e2e_smoke"`（同理带 `-k` 目录收集）。
  - **防 `pytest` exit code 5（0 个用例被选中时返回 5 判 CI 失败）**：B0 同时创建真实可运行的 `tests/integration_tests/test_agent_platform_smoke_live.py`（含 `-k` 名含 `agent_platform_smoke_live` 的**真 PG `AsyncPostgresStore` 读写与 `/api/v1/agent-runtime/assistants` 200 断言测试，不 skip**，验证 B0 的 Store 与路由骨架本身可用）与一个 `agent_e2e_smoke` 最小真页面测试（如 B0 先放在冒烟文件里验后端 `/docs` 或 `assistants` JSON 200；若用无头页面由 B0 写最小非 skip 用例），保证每个新步骤从 B0 起就至少收集到 1 个真实测试；B1/B2/B4 往同名 `-k` 覆盖的新测试文件加用例后自动被 CI 跑起来，永不改 `ci.yml`。`Verify Clean Working Directory` 步骤（`ci.yml:660-666`）继续保留——所有 `local_git` 测试必须传 `tmp_path`（仓库外临时目录），严禁在 repo 内生成 `.git` 或 YAML 未跟踪文件。

| 批次 | 允许修改/新建的文件（白名单） | 禁改文件 |
| --- | --- | --- |
| **B0** | `workflow_platform/server/sse.py`（新）、`workflow_platform/executor/runner.py`（仅换调 `sse.py` 公共发布器，行为不变）或仅新增 `sse.py` 供新平台使用（优先只新增不动旧 runner，降低风险）、`workflow_platform/server/app.py`（仅 bootstrap 与 router 挂载）、`workflow_platform/audit.py`（仅普通 JSON 新 `_RULES`）、`workflow_platform/platform/**`（骨架与 `spec.py`/`contracts.py`）、`tests/unit_tests/platform/**`、`tests/unit_tests/test_audit_middleware.py`、`.github/workflows/ci.yml`（仅加上述两步）、`tests/integration_tests/test_agent_platform_smoke_live.py`（新）、`web/src/workflow-designer/**`（新）、`web/src/App.tsx`（拆减）、`web/src/__tests__/workflow-designer-extract.test.ts`（可选新增拆分纯函数测试） | 旧测试断言（除审计新增子集无需改原断言时不动）、`business-templates-fallback.json`、`web/src/main.tsx`、`libs/**` |
| **B1** | `workflow_platform/platform/` 下 B0 划给运行时的文件：`graph_factory.py`、`model_resolver.py`、`budget_tracker.py`、`chat_service.py`、`chat_routes.py`、`resume_builder.py`、`memory_usage_mw.py`、`runtime_bootstrap.py`、`chat_store.py`；`tests/unit_tests/platform/runtime/**`；`tests/integration_tests/test_agent_runtime_pg_live.py`（新） | `app.py`、`audit.py`、`bootstrap.py`、`store_pg.py`（DDL 已冻结）、`ci.yml`、`web/**`、B2 文件、`libs/**` |
| **B2** | `workflow_platform/platform/` 下划给控制面的文件：`agent_registry_store.py`、`registry_validate.py`、`registry_git.py`、`agent_admin_routes.py`、`http_tools.py`、`tool_store.py`、`tools_routes.py`、`skill_store.py`、`skill_routes.py`、`memory_service.py`、`memory_routes.py`、`registry_bootstrap.py`、`agent_approval_routes.py`；`tests/unit_tests/platform/registry/**`；`tests/integration_tests/test_agent_registry_pg_live.py`（新） | `app.py`、`audit.py`、`bootstrap.py`、`store_pg.py`、`ci.yml`、`web/**`、B1 文件、`libs/**` |
| **B3** | `web/src/main.tsx`（仅切 `PlatformApp`）、`web/src/platform/**`（除 B0 冻结 `types.ts` 只能新增可选字段）、`web/src/styles/platform-*.css`（新）、`web/src/__tests__/platform-*.test.tsx`（新）、`tests/e2e/navigation.py`（新）、`tests/e2e/cross_track_e2e_child.py` 与 `tests/e2e/production_e2e_chains.py`（仅替换 tab 导航为 `navigation` helper） | `web/src/App.tsx`、`web/src/workflow-designer/**`、`web/package.json`、`styles.css`、`deps-scan.test.ts`、后端全部文件、`ci.yml` |
| **B4** | 联调对齐（限 `web/src/platform/api*.ts` 与各 batch 模块内类型微调，跨批改动由主会话统一串行做）、`tests/e2e/agent_platform_e2e_child.py`（新）、`tests/integration_tests/test_agent_platform_e2e.py`（新，文件名含 `agent_platform_e2e` 自动被 B0 CI `-k` 收集） | `ci.yml`、`package.json`、`libs/**`、旧业务断言 |

**骨架命名纪律**：B0 白名单中预建哪些空骨架文件名，后续 B1/B2 就**只准往这些同名文件填代码**，不允许各自另起名（上面列出的文件名就是 B0 预建清单，B0 执行器必须原样创建）。B1 白名单额外允许 `workflow_platform/platform/runtime_helpers.py`、B2 允许 `workflow_platform/platform/registry_helpers.py` 作 500 行拆分缓冲，除此之外不跨命名空间新增文件。

---

## 7. 分层验证标准与执行控频纪律

### 7.1 分层验证命令（均已在仓库核实真实存在）

#### A. 编码途中秒级检查（随时跑）

```bash
# 目录：examples/workflow-platform/web
npm run typecheck

# 目录：examples/workflow-platform
make typecheck          # ty check workflow_platform
env -u PYTHONPATH .venv/bin/ruff check workflow_platform tests
env -u PYTHONPATH .venv/bin/ruff format workflow_platform tests --diff
```

#### B. 执行器改完后的局部快测（离线单测；失败修复重跑最多 3 轮）

```bash
# 目录：examples/workflow-platform（make test 自带 --disable-socket --allow-unix-socket，仅用于离线单测）
# B0：
make test TEST_FILE="tests/unit_tests/platform tests/unit_tests/test_audit_middleware.py tests/unit_tests/test_sse_limits_and_cancel.py tests/unit_tests/test_template_catalog_api.py" COV_ARGS= PYTEST_EXTRA="-q"
cd web && npm run typecheck && npm run test:unit && cd ..

# B1：
make test TEST_FILE="tests/unit_tests/platform/runtime" COV_ARGS= PYTEST_EXTRA="-q"
make test TEST_FILE="tests/unit_tests/test_approval_center_rbac.py tests/unit_tests/test_approval_concurrency.py" COV_ARGS= PYTEST_EXTRA="-q"

# B2：
make test TEST_FILE="tests/unit_tests/platform/registry tests/unit_tests/test_template_catalog_api.py" COV_ARGS= PYTEST_EXTRA="-q"

# B3（目录：examples/workflow-platform/web）：
npm run test:unit -- src/__tests__/platform- src/__tests__/deps-scan.test.ts
```

#### C. 合并前统一门禁（每批合入前跑一次，不中途反复跑）

1. 离线后端全量与 lint（`examples/workflow-platform`）：`make lint` 与 `make test COV_ARGS= PYTEST_EXTRA="-q"`（基线 **381 passed** 只增不减，0 failed，无未接受 warnings）。
2. 前端全量（`web/`）：`npm run typecheck && npm run test:unit && npm run build`（基线 **121 passed** 只增不减；B3 起含新平台测试）。
3. **PG 集成门禁（单独命令，不能用 `make test`——它带 `--disable-socket` 会禁掉 Postgres TCP 连接！）**：
   - 本机连 Docker PG `wf-pg-t14`（`127.0.0.1:55432`，专用库如 `workflow_agent_test`，提前用 `psql`/`psycopg` 建好库）：
     `WORKFLOW_PLATFORM_TEST_PG_DSN="postgresql://postgres:postgres@127.0.0.1:55432/workflow_agent_test" env -u PYTHONPATH .venv/bin/python -m pytest -q -p no:xdist tests/integration_tests/test_agent_platform_smoke_live.py tests/integration_tests/test_agent_runtime_pg_live.py tests/integration_tests/test_agent_registry_pg_live.py`
     （B1/B2 单批尚无对方文件时只跑本批已存在的具体文件路径，合并门禁 B4 三个文件一起跑；要求 **0 skip**，测试读 `WORKFLOW_PLATFORM_TEST_PG_DSN`）。
   - 旧 PG 兼容回归同 CI 方式（`test_audit_postgres_live.py`、`test_recovery_postgres_live.py`、`test_compose_runtime_live.py`、`test_postgres_atomic_leases_live.py`）。
4. **E2E 门禁**（真 Chromium，`PLAYWRIGHT_BROWSERS_PATH=/tmp/da-pw-browsers`）：
   - B0/B3 必跑：`WORKFLOW_PLATFORM_REQUIRE_E2E=1 env -u PYTHONPATH .venv/bin/python -m pytest -q -p no:xdist tests/integration_tests/test_cross_track_e2e.py`（B3 验证导航适配）。
   - B4 合并门禁追加新平台 E2E 文件 `tests/integration_tests/test_agent_platform_e2e.py`（0 skip）。

### 7.2 过程不变量与关键安全/性能预算（写进确定性测试断言）

- **审批副作用与恢复计数**：`HumanInTheLoopMiddleware` 在工具执行前中断，interrupt 时工具真实执行计数为 **0**；resume approve 后计数变为 **1**；重复提交同一 `request_id` 或并发两次 resume，工具执行计数仍为 **1**（一次成功恢复、另一次 200 幂等或 409，绝不二次执行）。
- **多中断与多动作恢复**：2 个 `action_requests` 生成等长 `decisions`；同时 2 个未决子图 interrupt 时，构造的 `resume` 为以两个真实 32 位十六进制 `lg_interrupt_id` 为 key、值为 `{"decisions":[...]}` 的 map（不带 `decisions` 裸键），缺任一未决 ID 或长度不符返回 400/409 且释放本次租约回原状态。
- **单活跃 run**：并发向同一 `thread_id` 发 2 个新对话 run，恰好 1 个受理、1 个 409（由 PG 部分唯一索引保证）；`interrupted` run 执行 resume 期间把它状态改为 `running` 后，对该 thread 再发新对话也返回 409。
- **SSE 无漏无重（per-run 口径）**：客户端收到第 2 个 `message.delta` 后断开本地 HTTP 流，后台 run 继续跑到 `succeeded`；随后用 `GET /runs/{run_id}/stream` 带 `Last-Event-ID: <最后收到的 seq>` 重连，收到的事件 `seq` 严格为 `last_seq+1, last_seq+2, ...`（该 run 内连续无缺口无重复）。`run.started` 到终态的事件都落在同一 `run_id` 下。
- **跨重启持久化**：关闭 app 实例并在同 DSN 新建实例（重跑 bootstrap setup）后，会话消息/`todos`、个人 `/memories/` 文件、场景 `playbook`/`entries` 均完整保留；且单实例锁模式下启动后孤儿 `running` run 被标 `failed` 并可写 `run.failed` 事件、不再卡死 thread。
- **版本与技能 pin**：thread 在 `agent_version=1` 中断后发布 `v2`，resume 时图工厂仍收到版本 1 的 `AgentSpec` 与版本 1 技能目录；修改技能保存新版本不影响旧版本目录内容。Store key 公式 roundtrip 测试三种存储全部通过。
- **安全零泄漏与 SSRF**：设 `credential_ref="env:TEST_SECRET_KEY"`（值 `super-secret-123`），在工具接口响应、SSE、PG `agent_chat_events`/`tool_definitions`/`agent_versions` 文本导出、审计 `detail` 中检索不到 `super-secret-123`；`http://169.254.169.254/latest/meta-data`、`file:///etc/passwd`、非白名单 `http://127.0.0.1:...`、以及返回 `302 Location: http://169.254.169.254/` 的跳转响应全部拦截（HTTP client 发送计数断言为 0 或首跳后停止，无二次内网请求）；非管理员调 `GET /agent-memory/users/<别人ID>` 返回 403/404。
- **小负载性能预算**（M4 级机器 + Docker PG 16 单 worker，SSE 用独立并发 task 触发 resume 且读流协程持续 drain 的票 22 口径）：20 个挂起智能体审批 + 20 个并发对话运行窗口内，草稿 PUT 与智能体列表 GET P95 ≤500ms、`/api/v1/health` P95 ≤200ms、实时 SSE 推送帧 P95 ≤1000ms、HTTP 非 2xx（除预期测试构造的并发 409）错误率 0。`local_git` 并发 10 次发布提交测试通过 `asyncio.Lock` 串行化无 `.git/index.lock` 报错且每次只含对应两个 YAML。

---

## 8. 独立内审记录

### 8.1 内审过程与合规核验

- 执行方式：`oil-plan` L3 默认独立只读挑刺（全新上下文的独立 `general-purpose` 子 Agent，明确只读禁改文件，限定最多 24 次检索/读取步数，重点核查事实路径、Store 映射、HITL 契约、并发/事务、CSS 与多 Worktree 合并）。
- 内审前后工作区核对：内审前保存 `git status --porcelain=v1` 快照，内审返回后 `diff` 比对结果完全一致（输出 `GIT_STATUS_UNCHANGED_BY_CRITIQUE`），确认挑刺过程未修改工作区任何文件。

### 8.2 意见采纳情况（共 18 条：P0×10、P1×6、P2×2 —— 全部经本机源码二次复核后采纳）

- **P0 全部采纳（10 条）**：
  1. Store 直写 key 须剥路由前缀保留前导 `/` → 已写成 3.3 三列精确公式并加 roundtrip 测试要求。
  2. `SkillsMiddleware` 强制 `name == 父目录名` → 技能路径修正为 `/skills/<id>/v<ver>/<name>/SKILL.md`、`skills=["/skills/<id>/v<ver>/"]`，并补全 Unicode 小写/数字/单连字符精确规则（本机 `skills.py:403-441` 复核）。
  3. 场景 StoreBackend 直挂与 Composite `als` 冲突 → 场景独立裸 `StoreBackend`（`NS_SCENES`）存 `/memory/...`，主 `CompositeBackend` 只路由 `/skills/` 与 `/memories/` 不路由 `/memory/`，枚举只对场景裸 backend 调 `als` 并合并 `inbox`。
  4. 多 interrupt resume map 规则（`_loop.py:1079-1109` 本机核实 `is_xxh3_128_hexdigest` 判定）→ 统一构造 `{lg_interrupt_id: {"decisions": [...]}}` map 并校验 key 集恰等于未决集，用公开 `.id` 属性。
  5. resume 新建 run 与 `interrupted` 状态语义冲突 → 改为**复用原 `run_id`**、同事务 `interrupted→running` 原子更新并原子 claim；另加 `agent_run_requests` 幂等键表避免覆盖原 `request_id`。
  6. `BIGSERIAL` 提交顺序错位漏帧 → 改 **per-run `(run_id, seq)`** + per-run 发布锁先落库后入队（对齐 `runner.py:230-349` 真实实现位置），新增 `GET /runs/{run_id}/stream` 纯订阅续流端点。
  7. B3 单独合并会挂旧 E2E → 旧 E2E `navigation.py` 导航替换从 B4 提前到 **B3 同 PR**，B4 只加新平台 E2E 与联调。
  8. CSS `@import` 位置无效与 `styles.css` 丢失 → 取消改 `styles.css`，改在 `platform-app.tsx` 顶部 ES import `../styles.css` 与四个平台 CSS 文件。
  9. `BudgetGuardMiddleware` 构造与 tracker 用法错误 → 按真实签名 `registry=共享 RunTrackerRegistry`、`max_total_tokens`/`max_cost_usd` 键、新 run `remove+register`、interrupted 保留、终态 `remove` 写死规则（`guards.py` 签名已本机复核）。
  10. B0/B1/B2 bootstrap 与 Store 归属未冻结 → B0 `bootstrap.py` 独占 `AsyncPostgresStore.from_conn_string` async context 生命周期并固定 `init_runtime_bootstrap(ctx, stack)` / `init_registry_bootstrap(ctx, stack)` 签名与导入期装饰器注册机制。
- **P1 全部采纳（6 条）**：
  - 11 启动孤儿 `agent_chat_runs` 清理与新表 `resuming` 租约回收已写入 4.2。
  - 12 `local_git` 的 `to_thread` 非阻塞、`git` 存在性检查与 `-c user.name/-c user.email`、默认绝对路径 `/data/registry` + compose volume + `tmp_path` 测试隔离（防 CI Clean Working Directory 失败）、`asyncio.Lock` 串行与幂等重试已写入 3.6；另补充无 git 环境的显式报错/可选 `pg_only` 降级说明（默认仍要求 local_git 可用并在缺 git 时启动自检明确报错，不静默降级导致丢载体）。
  - 13 PG 测试漏跑与 DSN 变量名错误 → B0 独占在 `ci.yml` 加两步（`uv run --no-sync pytest` 不带 `--disable-socket`，目录收集 + `-k` 过滤，B0 自带非 skip smoke 测试防 exit code 5），后续批次禁改 `ci.yml`；DSN 统一 `WORKFLOW_PLATFORM_TEST_PG_DSN`；`make test` 不用于 PG 测试的警示写入 7.1 C。
  - 14 审计行号勘误与 `AuditMiddleware` 缓冲 SSE 风险 → 修正为 `audit.py:31-51,178-260` 与子集断言说明；SSE 路径明确禁入 `_RULES`，审批 resume 改在 `chat_service` claim 后直接写 `audit_store`。
  - 15 流式 3 元组与 `interrupt.value` 解包及 checkpoint 未决复核 → 写入 2.2 与 4.3 执行参数。
  - 16 `user_id` namespace 改从 `rt.context` 读取（本机核实 `Runtime` 无 `.config`，传 `context={"user_id":...}`）与 HTTP `follow_redirects=False` 已写入 2.2/3.3/3.4。
- **P2 采纳（2 条）**：17 修正 `MemoryMiddleware` 自动挂载行号为 `graph.py:1076-1085` 并补 `add_cache_control=True` 与 `.name` 原位替换说明；18 将 `StoreBackend` 部分异步接口经线程池包装的延迟关注点纳入第 7.2 节 20 并发 P95 门禁实测覆盖，不另改后端框架。

---

## 9. 严格派发契约与收尾合并清单

### 9.1 派发契约模板（每个批次派给执行器时填入对应 Bx 范围）

```text
请严格按《从工作流平台升级为智能体平台：L3 修改方案 v0.2》对应批次实现，不自行扩展需求或额外发明新抽象：

【目标与外部表现】
<填入本批 6.2 对应外部可观察行为>

【指定范围、模块拆分与必须复用的基建】
- 必须直接复用：
  - create_deep_agent（libs/deepagents/deepagents/graph.py:330，只用公开参数；model 必填非空）
  - TodoListMiddleware（langchain.agents.middleware）显式挂入；MemoryMiddleware 显式实例化（sources=["/memories/AGENTS.md"]、add_cache_control=True）且不传 memory= 给 create_deep_agent
  - AsyncPostgresSaver 与 ctx.store（AsyncPostgresStore，由 B0 bootstrap.py 统一生命周期持有，B1/B2 严禁自建/关闭）
  - StoreBackend / CompositeBackend（deepagents.backends）与 create_file_data；严格按方案 3.3 Store key/namespace/虚拟路径公式写入，技能目录名必须等于 frontmatter name
  - SceneMemoryStore / SceneMemoryMiddleware 公开方法（场景用专用裸 StoreBackend，不走 CompositeBackend）与 BudgetGuardMiddleware(registry=ctx.budget_registry 共享实例)
  - 平台 RBAC（permissions.py 现有 edit/publish/run/approve/audit）、redact.py、B0 server/sse.py 的 per-run 发布锁与重放器、前端 identity.ts 与 styles.css 变量（在 platform-app.tsx 顶部 ES import styles.css）
- 允许修改/新建的文件：<严格填入 6.3 表对应批次白名单；骨架文件只准填 B0 同名文件，不准改名另建>
- 防大文件膨胀：新建或修改后的 Python/TS/TSX/CSS 文件 ≤500 行（旧测试文件小修除外）；函数尽量 ≤20 行并拆辅助函数；App.tsx 只允许在 B0 减行。
- 本期明确不做：评测流水线、06 意图分类器、MCP 原生客户端、二进制上传、外部 OA webhook、git_pr 外部连接器实现（只留接口）、Redis 多实例队列、修改 libs/ 下上游包代码。

【边界、隔离与打包安全要求】
- 支持 Python 3.11–3.14；严禁 import deepagents_code、langgraph_api 私有函数或任何跨包下划线私有符号。
- 公开函数英文 Google docstring 与类型注解；错误先放 msg 变量再 raise；warnings 视为 error；不加 @pytest.mark.asyncio。
- 前端零新增 npm 依赖；不引 react-router/Tailwind/Next.js；非测试源码注释和字符串严禁出现 deps-scan.test.ts 禁用包名；FlowGram 精确 1.0.16；禁 dangerouslySetInnerHTML。
- 安全：SSE 流式端点绝不加入 audit.py `_RULES`（防全流缓冲），resume 审计在 chat_service 原子 claim 成功后直接写 audit_store；凭据只存 env:VAR_NAME 引用，变量值不进 DB/SSE/审计/前端；HTTP 工具禁重定向并做 SSRF IP 校验；local_git 必须 asyncio.to_thread + asyncio.Lock + 固定 git 身份 + 绝对目录配置 + 测试传 tmp_path（严禁在工作仓库生成 .git/YAML）。
- 状态机：resume 复用原 run_id 并原子从 interrupted 改 running；审批恢复统一用 Command(resume={lg_interrupt_id: {"decisions": [...]}}) 且校验 key 集等于 checkpoint 未决 Interrupt.id 集、decisions 与 action_requests 等长；同 thread 新 run 靠 PG 部分唯一索引互斥；后台 run 与 HTTP 订阅解耦，客户端断流不取消后台 run。
- 新增测试保持隔离：不弹窗、不抢焦点、不读写用户真实配置目录、不调真实外部 LLM/互联网；PG 测试读 WORKFLOW_PLATFORM_TEST_PG_DSN 且断言 0 skip，跑完清理测试数据。

【执行快规则（严格遵守）】
1. 修缺陷先写失败测试复现再改码；新功能先对齐 B0 契约，不空跑全量基线。
2. 编码途中只跑 typecheck/ruff/ty 秒级检查；严禁中途跑全量测试或完整打包。
3. 写完后跑契约给定的局部快测命令；失败修复重跑最多 3 轮；仍失败停下如实汇报，禁止删测试、加 skip 或放宽断言。注意 make test 带 --disable-socket 只能跑离线单测，PG 测试必须用方案 7.1 C 的 pytest 直接命令。
4. 疑似基线失败不要 stash/reset/checkout 回滚；写明用例与理由交主会话核实。
5. 需要改白名单外文件（尤其 app.py、audit.py、bootstrap.py、store_pg.py、ci.yml、main.tsx、package.json）时停下报告原因，不自行扩大范围。
6. 不要执行 git commit / git push / git fetch。
7. 完成后用 ≤15 行中文汇报：改动文件、核心处理点、实际运行测试命令与结果（pass/fail/skip 数）、遗留缺口。
```

### 9.2 收尾合并清单（主会话执行）

1. **越界与质量验收**：`git diff --name-only <base>...<branch>` 对照契约白名单；检查无删测/跳测/放宽断言，无超 500 行文件膨胀（B0 拆减除外）；主会话亲自跑一次该批局部快测核实。随后进入 `oil-code-review`（本方案全部批次命中高风险：HITL/并发状态机、PG 表结构、RBAC/凭据/SSRF、SSE 协议与存储迁移 → **全部走独立只读深审**）通过后合并。
2. **合并顺序**：
   - B0 先合入 `origin/main`（合前在 B0 跑 C 组离线全量、前端门禁、PG smoke 测试、原 E2E）。
   - B1、B2、B3 各自同步最新 `main`（因 B0 已冻结 `app.py`/`bootstrap.py`/`store_pg.py`/`ci.yml`/`audit.py`/`styles.css`/`main.tsx`（除 B3 独占）等热点，正常无冲突）；**每合入一个 PR 前其自身 CI（含 `e2e-workflow-platform`）必须全绿**，并在主干复跑一次受影响局部快测。B3 必须带旧 E2E 导航适配一起合入。
   - B4 基于包含 B1+B2+B3 的主干做真接口联调与新平台 E2E，全绿后完成第 1 期交付。
3. **提交与 PR 规范**（根 `AGENTS.md`）：
   - 执行器不提交，主会话统一提交；分支名 `<github-username>/<scope>/<short-kebab>`，本批 scope 统一 `examples`（`.github/workflows/pr_lint.yml:122` 允许）。
   - PR 标题 `feat(examples): ...`（类型后小写开头、代码符号单反引号、无 Linear 关闭标记）。正文遵循 `.github/PULL_REQUEST_TEMPLATE.md`：`---` 上方一句平实英文用户可见摘要（不重复标题、不加 release-note 标题），`---` 下写原因与方案（不引行号）。
   - **范围纪律**：业务 PR 只含 `examples/workflow-platform/**` 发布文件与 B0 那两处 `.github/workflows/ci.yml` 测试步骤（`.github/workflows/ci.yml` 随 `feat(examples)` 同 PR 已有仓库成功先例：票 21 PR #40、票 22 PR #41 均以此方式通过 `pr_lint` 与 CI）。不碰 `libs/` 包源码；若后续引入 `langchain-openai` 改 `pyproject.toml`/`uv.lock`，按依赖与发布包规则单独拆 PR。本方案与调研 `.md` 走单独 `docs(repo):` PR（`优化点/docs/` 目录，打 `ci:ack-markdown` 标签）。
   - 只推个人 fork `origin`（`luokevin87-max/deepagents`），**绝不向 `upstream`（`langchain-ai/deepagents`）提 PR**；网络直连 `github.com` 不稳定时沿用已验证的 `api.github.com` Git Data API 推送与 PR 流程脚本。
4. **合并后收尾**：全部批次合入后在主干跑一次合并门禁复验；用 Worktree 盘点确认已合入且无未提交改动后才清理 `../da-wt/agent-*`（未确认的不删；保留中的预览进程改用最新构建产物重启）。实现完成后把长期有效契约（`AgentSpec`、路由前缀、Store 路径公式、三级记忆模型、权限映射）并入常驻架构文档，本 L3 规格按 `oil-plan` 约定移入归档目录（`优化点/docs/archive/`）并在 `优化点/README.md` 更新索引。
