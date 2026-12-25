# 可视化工作流编排：开源方案选型与接入路径

- 日期：2026-12-23
- 调研档位：`standard`（工具选型，关键事实已核对一手源）
- 时效窗口：2025-01 至 2026-12 一手资料为主
- 关联上下文：内网业务智能体平台（deepagents/LangGraph 执行层，双模式：开放 agent + 固定 workflow；已有 Agent Server / Registry / SSE / HITL 设计）。目标：给固定工作流加“可视化编排”，尽量不引入第二套运行时。

## 顶层结论

1. **没有看到成熟开源项目把“可视化画布 → LangGraph StateGraph”作为官方能力开箱提供。** 现实有两条路：**A. 拿编辑器工具链（FlowGram / React Flow）+ 自研工作流 IR 与编译器，执行仍走现有 LangGraph/Agent Server**；**B. 直接采用一个可视化工作流平台（Langflow / Coze Studio / Sim / Dify）作为独立运行时**，再通过适配器接进平台。
2. **推荐 A，编辑器首选 FlowGram（MIT，字节开源，Coze Studio 同款画布引擎）**：它提供画布、节点表单、变量作用域、物料与运行时，定位就是“给你搭自己的工作流平台”；只取 editor/form/variable，产出自己的 IR，编译成 LangGraph，不接它的 runtime。前端人力不足时用 React Flow（MIT）自己搭，控制力更强但工作量更大。
3. **B 路线里 Langflow（MIT）和 Sim（Apache 2.0，企业功能除外）最像“可直接用”的候选**；Coze Studio（Apache 2.0）与 Dify（修改版 Apache 2.0，有多租户/LOGO 限制）是完整平台，接入等于再接一套治理。**Flowise 已于 2026-08 归档、Rivet 已停止维护，不要作为新项目起点。**

## 非显而易见的发现

- **Flowise 已归档**：官方公告 2026-07-29 代码冻结、2026-08-13 仓库归档、2026-08-31 EOL，源码保留但 npm/Docker 标记 deprecated；官方理由是“rigid workflow low-code 在复杂任务上遇到上限”。不要选它做新平台（[Future of Flowise](https://github.com/FlowiseAI/Flowise/discussions/6727)，2026-08-13）。
- **Rivet 已停止维护**：README 顶部明确 “This project is no longer maintained, and will not receive any further updates.”，并指向 Rivet 2（[Rivet](https://github.com/Ironclad/rivet)，访问 2026-12-23）。
- **FlowGram 是“造平台的工具”，不是平台**：MIT；提供 Free/Fixed Layout Canvas、Form、Variable、Material、Runtime；Coze Studio 的前端工作流画布就是它（[FlowGram](https://github.com/bytedance/flowgram.ai)、[LICENSE](https://github.com/bytedance/flowgram.ai/blob/main/LICENSE)，访问 2026-12-23）。
- **Coze Studio 是 Go + Eino 运行时 + FlowGram 画布**：Apache 2.0，Docker 自托管，API/Chat SDK；官方 README 对公网部署列了一串安全风险（注册、Python 代码节点、SSRF、越权等），生产必须收口（[Coze Studio](https://github.com/coze-dev/coze-studio)，访问 2026-12-23）。
- **Dify 不是标准 Apache 2.0**：修改版 Apache 2.0，未经书面授权不得用 Dify 源码运营多租户环境（一个 workspace 即一个 tenant），且不得移除/修改前端 LOGO 与版权信息（[Dify LICENSE](https://github.com/langgenius/dify/blob/main/LICENSE)，访问 2026-12-23）。
- **Langflow 是独立可视化运行时，不是 LangGraph 的编辑器**：MIT；README 明确“Visual builder / Deploy as API / Deploy as MCP server / export as JSON”，但**未声明导出 LangGraph 代码或图**；接进你的平台应作为外部 runtime（API/MCP），不是编译到 LangGraph（[Langflow](https://github.com/langflow-ai/langflow)，访问 2026-12-23）。
- **LangSmith Studio 不是工作流画布**：它是 Agent Server 的 IDE，功能是图可视化、运行调试、assistants/threads、prompt 迭代、数据集实验、time travel、一键部署与 no-code agent；没有拖拽建工作流的文档（[Studio](https://docs.langchain.com/langsmith/studio)，访问 2026-12-23）。
- **Sim 的 HITL 与持久执行是产品级能力**：Apache 2.0（`apps/sim/ee` 企业功能除外）；Human block 可暂停到人审批/修正且无超时，Wait block 可挂起 30 天；自托管 + 可视化/代码双编辑（[Sim](https://github.com/simstudioai/sim)，访问 2026-12-23）。
- **React Flow 的 MIT 是真的，但官方请求保留角落 attribution**：移除 attribution 不是法律强制，但官方希望订阅支持（[xyflow](https://github.com/xyflow/xyflow)，访问 2026-12-23）。
- **n8n 不是 OSI 开源**：Sustainable Use License（fair-code），允许内部业务使用，但对外提供/转售需商业协议；自动化优先，不是 agent 原生画布（[n8n license](https://docs.n8n.io/sustainable-use-license/)，访问 2026-12-23）。

## 核心对比

| 项目 | 类型 | 许可 | 运行时 | 可视化 | 与 LangGraph 关系 | 适合怎么用 | 主要风险 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **FlowGram** | 工作流开发框架/工具链 | MIT | 自带 runtime（可不用） | Free/Fixed 画布、Form、Variable、Material | 不绑定；产出 JSON，可自写编译器到 StateGraph | **路线 A 首选**：只取编辑器包，IR 自己定 | 需要前端开发；需核对导出格式与包边界；文档深度未全面验证 |
| **React Flow / xyflow** | 节点画布库 | MIT | 无 | 基础画布 + 自定义节点 | 无；完全自建 | 需要完全自定义 UI、节点表单自己写 | 工作量最大；变量/表单/校验都要自建 |
| **Langflow** | 可视化 agent/workflow 平台 | MIT | 自有 runtime | 拖拽画布、playground | 无官方 LangGraph 导出 | 路线 B：外部 runtime（API/MCP）；或原型验证 | 第二套运行时/鉴权/观测；与平台治理重复 |
| **Coze Studio** | 一体化 agent/工作流平台 | Apache 2.0 | Go + Eino | FlowGram 画布 | 无；Eino 图 | 路线 B：独立平台；或借鉴 FlowGram | 第二套平台；公网安全风险；API 细节需验证 |
| **Sim** | 可视化 agent 工作流平台 | Apache 2.0（ee 除外） | 自有 durable runtime | 画布 + 代码 | 无 | 路线 B：重视 HITL/持久执行的独立流程 | 企业功能要授权；第二套治理 |
| **Dify** | LLMOps/agent 平台 | 修改版 Apache 2.0 | 自有 | Workflow/Chatflow/Agent | 无 | 路线 B：完整平台；或作为外部 A2A agent | 多租户限制、LOGO 限制；第二套治理 |
| **n8n** | 自动化工作流 | Sustainable Use（fair-code） | 自有 | 画布 | 无 | 系统集成/定时任务；非 agent 原生 | 非 OSI；对外提供服务需商业协议 |
| **Flowise** | 可视化 agent 平台 | Apache 2.0 | 自有 | Agentflow | — | **不要新用** | 已归档/EOL（2026-08） |
| **Rivet** | 可视化 agent IDE | — | 自有 TS runtime | 画布 | 无 | **不要新用** | 已停止维护 |
| **LangSmith Studio** | Agent Server IDE | 商业/平台 | LangGraph/Agent Server | 图可视化、调试、time travel | 原生 | 调试/观测，不做业务编辑 | 不是拖拽式工作流画布 |

## 两条接入路线

### 路线 A（推荐）：编辑器只做“视图”，IR + LangGraph 是唯一运行时

```
工作流 IR（JSON/YAML，source of truth）
   ↕ 可视化编辑器（FlowGram / React Flow）
   → 编译器 + CI 校验
   → LangGraph StateGraph（固定拓扑）
   → 现有 Agent Server（checkpoint / SSE / HITL / eval / 成本）
```

- **IR 先定**：`workflow_id/version/input_schema/output_schema/nodes[]/edges[]/approval_nodes[]/limits/retry/budget`；节点类型先收敛到 6–8 种：`agent`（deepagents 或 runtime agent）、`tool/function`、`condition`（规则/校验器）、`parallel/fan-out`、`join`、`approval`（interrupt）、`subgraph`、`loop`（有上界）。
- **编辑器**：FlowGram 提供画布、节点表单、变量作用域、物料；只接 editor/form/variable，不用它的 runtime；保存即写 IR，不直接写 DB。React Flow 作为备选（完全自建）。
- **编译器/CI**：IR → `StateGraph`；校验 DAG、边两端 schema 兼容、agent_id 存在、审批点存在、循环有上界、变量作用域；产物是编译好的图 + manifest，注册进 Registry。
- **发布**：编辑器保存草稿 → PR/CI → 评测 → 发布版本；旧 run 钉旧版本；灰度按版本。
- **调试**：LangSmith Studio / time travel 负责看图和回放，不承担业务编辑。
- **收益**：一个运行时、一套 HITL/评测/成本；非开发同学可视化编排，开发仍可用代码/DSL。
- **代价**：前端 + 编译器自建；MVP 估算约 5–9 人周（6 个节点类型、单团队、基础表单/校验，属工程量估算而非调研事实）。

### 路线 B：直接用可视化平台，当外部运行时

- 平台里把 Langflow/Coze/Sim/Dify 的 workflow 注册成 `asset_kind: workflow` + `runtime: langflow|coze|sim|dify`，通过 HTTP/API 适配器调用；平台只保留 Registry、路由、审批待办、评测、成本。
- 现实问题：这些平台各自有会话、HITL、观测、权限、版本；接入后会出现**双份治理**；HITL 要么用它们的，要么用工具网关；观测要么接它们的 trace，要么在适配器补。
- 适合：非核心流程、快速原型、业务团队自建；不建议作为核心业务工作流的唯一运行时。

## 生产级约束与风险

- **双源真相**：可视化画布一旦能直接写库/直接运行，就会和代码/DSL 漂移；必须“编辑器只写 IR，IR 过 CI 才发布”。
- **节点爆炸**：不要开放任意代码节点；节点类型来自 Registry，参数用 schema 表单；否则画布变成低代码泥球。
- **循环/并行**：循环必须 `max_iterations`；fan-out 要有 join 与聚合 schema；否则编译期就该拒绝。
- **HITL**：审批是合规控制，必须是显式节点，不能在画布上被隐藏或绕开；审批人角色由平台校验。
- **权限**：谁能编辑、谁能发布、谁能运行要分开；画布不是绕过 CI 的后门。
- **版本**：图版本 + 节点引用的 agent 版本 + prompt/model 版本都要钉；旧 run 不能用新图续跑。
- **路线 B 的许可**：Dify 多租户需商业授权；n8n 对外提供服务需商业协议；Sim 企业功能需授权；Flowise/Rivet 不要新用。
- **路线 B 的隔离**：Coze Studio 官方明确公网部署有注册、代码节点、SSRF、越权风险；必须内网 + 反代 + 权限收口。

## 未查清缺口与置信度

- **高置信（一手已核实）**：FlowGram MIT + 画布/表单/变量/物料 + Coze Studio 采用；React Flow MIT；Langflow MIT + 可视化 + API/MCP + 未声明 LangGraph 导出；Coze Studio Apache 2.0 + Go/Eino/FlowGram + 安全警告；Sim Apache 2.0（ee 除外）+ HITL/持久执行；Dify 修改版 Apache 2.0 的多租户/LOGO 限制；n8n fair-code；Flowise 归档/EOL；Rivet 停止维护；LangSmith Studio 非画布。
- **中置信**：FlowGram 编辑器包与 runtime 的边界、IR 导出格式、是否可直接只取画布（README 说提供 building blocks，但未逐包核对）；Langflow 是否可通过自定义组件嵌入 LangGraph（未文档化）；Coze Studio 的 API 是否足以做平台适配；Sim 的 ee 功能边界。
- **低置信/未查清**：Langflow 的 flow 数据模型到 LangGraph 的编译可行性（无官方支持）；Dify DSL 导出与外部编译可行性；Coze Studio 多租户/SSO 开源版边界；各项目真实生产性能/并发数据（未做压测）；FlowGram 中文文档/版本兼容性。

## 建议下一步

1. **拍板路线**：核心业务工作流走 A（FlowGram/React Flow + IR + LangGraph 编译）；非核心/原型可用 B（Langflow 或 Sim）作为外部 runtime，不混入核心治理。
2. **先定 IR**：用 1 条现有固定工作流（如“发票审核”）写出 IR，包含 6 种节点与审批点；用 FlowGram 做一个只读/编辑原型，验证“画布 → IR → StateGraph”闭环。
3. **编译器优先**：先写 IR → StateGraph 的编译与校验（DAG、schema、审批点、循环上界），再接编辑器；避免先做漂亮 UI 却编译不出来。
4. **权限与发布**：编辑/发布/运行分离；保存草稿 → PR/CI → 评测 → Registry 版本；旧 run 钉旧版本。
5. **保留退路**：如果前端人力不足，先用 LangSmith Studio 做内部调试 + 代码/DSL 编排；把可视化编辑作为第二阶段，不要让画布成为第二个运行时。
