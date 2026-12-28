# 05: 02 M2 多图注册 B1 + workflow_runner B2 + 后台 run + B3 事件/成本桥

**What to build:** 02 M2 多图注册 B1 + workflow_runner B2 + 后台 run + B3 事件/成本桥（端到端可独立演示/验收的垂直切片；范围与边界以总体计划 §4 为准）。

**Blocked by:** 04 (02 M1 脚本存储与 run_workflow 内核)

**Status:** ready-for-agent（第 4 项中的并发预算参数已随票 04 在 PR #6 完成）

- [ ] B1：generate_langgraph_json 增加 extra_graphs 合并进 graphs；http/offload 段判定改为按是否包含 dcode graph（不是 graph_ref 相等），并保留最新源码中 http 段的 `disable_mcp: True`；回归测试覆盖多图与 http 段保留（最新 server.py 仍只写 `graphs: {"agent": graph_ref}`，自定义 graph 仍丢 http 段，因此 B1 仍必需）
- [ ] B2：workflow_runner 图工厂（单工具 agent 节点绑定 run_workflow，强制 tool_choice 拿到真实 ToolRuntime）
- [ ] /workflow run 切后台 runs.create，立即返回 run_id 且主会话仍可输入；runs.cancel 10s 内收敛；取消后不再产生新 task() 派发
- [x] `max_subagent_concurrency` 可配置，不改 `_repl.py` 内部信号量（随 M1 内核 `WorkflowBudget.max_subagent_concurrency` → `_SlotConfig` 实现）
- [ ] B3：RemoteAgent 订阅指定 thread lifecycle/custom 流并按 workflow_name+phase 转面板事件（直接复用 `_subagent.py` 已发的 `subagent` start/complete/error 事件与 `subagent_panel` 已支持的 phase 字段，不自造事件结构）；后台 run 成本（`_js_cost.py` 的 `record_cost_receipt`）在会话桶或 /workflows 恰好出现一次
- [ ] 单测/集成测试覆盖 langgraph_json 多图回归、后台启动延迟 P95 < 1s、会话可用性、取消收敛、成本唯一性；未配置 workflows 目录时显示空态
