# 12: 平台薄服务端 + FlowGram 自由布局最小固定工作流端到端

**What to build:** 平台薄服务端 + FlowGram 自由布局最小固定工作流端到端（端到端可独立演示/验收的垂直切片；范围与边界以总体计划 §4 为准）。

**Blocked by:** 01 (Day-0 与工程骨架/CI)

**Status:** completed（已合入 `main`，PR #14，CI 48 个 check-runs 全绿后合入）

- [x] examples/workflow-platform 薄 FastAPI 服务：最小运行服务（内存/Postgres Checkpointer 可切换，`PlatformSettings(checkpointer_mode='memory'|'postgres', database_url=...)` 在 lifespan 内装配 `MemorySaver` 或 `AsyncPostgresSaver`），Schema 落库（`InMemoryStorage` 内存等价与 `PostgresStorage` 的 `workflow_drafts`/`runs`/`run_events` 最小表 DDL 可切换，草稿带乐观锁 `expected_revision` 冲突返回 409）。注：本机 Docker/Postgres 未运行，Postgres 表结构与事务行锁 SQL 用离线 fake `psycopg` 单测覆盖，默认内存 + `MemorySaver` 路径端到端实测通过，真实 Postgres 实例联调在票 14 环境执行
- [x] 扁平 DAG IR 最小实现（start/agent/tool/assign/end + nodes/edges + IFlowValue 的 constant/ref/template，禁止 `expression` 与非法模板占位符）；中文校验报告（`code`/`node_id`/`field_path`/`message_zh`/`suggestion_zh`，覆盖 DAG/首尾端口/可达性/上游引用与类型兼容/必填绑定/注册名册/limits，另提供 `compute_ir_sha256` 与上游变量目录）；编译成带 `MemorySaver` 的 StateGraph（`compile_workflow` 默认 `MemorySaver`，单次 `ainvoke` + 实时 `node.started/completed/failed` 回调）
- [x] 前端工作台首屏用 FlowGram 自由布局加载「发票要素提取→查验→汇总」模板（`toCanvasJSON` 经 `initialData` 加载，`start`/`agent`/`tool`/`assign`/`end` 五类节点中文渲染，保留 Day-0 registry 兼容全部 15 个既有测试）；可拖动节点位置（坐标只进 `ui.positions`，不改变逻辑规范化结果）、编辑输入映射（右侧面板支持 ref/constant/template 并经 `formModel.setValueIn` 同步进画布表单数据，试运行提交快照包含修改后的 IR）；点试运行在画布上看到节点变蓝→绿（`wf-node-card--running` → `--succeeded`）并看到各节点输出与最终汇总输出
- [x] SSE run.*/node.* 事件（`run.started`、`node.started`、`node.completed`、`node.failed`、`run.completed`/`run.failed`，信封 `{seq, run_id, ts, type, data}`，支持 `Last-Event-ID` 断线重放不丢不重，单测断言 seq 连续与重放后缀完全一致）；局部单测（后端 64 passed，前端 26 vitest passed）与前端 adapter 纯函数 + 真实 FlowGram 编辑器 round-trip 测试通过；`npm run typecheck`/`build` 通过；不改 `libs/deepagents` 默认公共 API（零改动）、不改依赖清单与锁文件
