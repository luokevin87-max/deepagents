# 05: 02 M2 多图注册 B1 + workflow_runner B2 + 后台 run + B3 事件/成本桥

**What to build:** 02 M2 多图注册 B1 + workflow_runner B2 + 后台 run + B3 事件/成本桥（端到端可独立演示/验收的垂直切片；范围与边界以总体计划 §4 为准）。

**Blocked by:** 04 (02 M1 脚本存储与 run_workflow 内核)

**Status:** completed (merged to main in PR #9; verified locally — fork GitHub Actions disabled by GitHub at scale)

- [x] B1：generate_langgraph_json 增加 extra_graphs 合并进 graphs；http/offload 段判定改为按是否包含 dcode graph（不是 graph_ref 相等），并保留最新源码中 http 段的 `disable_mcp: True`；回归测试覆盖多图与 http 段保留（另发现 `langgraph dev` 默认 `N_JOBS_PER_WORKER=1` 会串行阻塞主会话，已在 `_build_server_cmd` 显式传 `--n-jobs-per-worker 10`）
- [x] B2：workflow_runner 图工厂（单工具 agent 绑定 run_workflow，结构化强制 tool_choice 逐字传脚本、拿到真实 ToolRuntime 且不经过模型改写；成本经 checkpoint receipts 结算一次）
- [x] /workflow run 切后台立即返回 run_id 且主会话仍可输入（原子 `/runs/stream` 订阅 + 本地队列防丢启动早期事件）；`runs.cancel` 10s 内收敛；取消后不再产生新 task() 派发；支持 `/workflow cancel` 与 `/workflows` 明细
- [x] `max_subagent_concurrency` 可配置，不改 `_repl.py` 内部信号量（随 M1 内核 `WorkflowBudget.max_subagent_concurrency` → `_SlotConfig` 实现）
- [x] B3：RemoteAgent（委派 `WorkflowRunBridge`）订阅后台 thread custom 流，原生 `subagent` start/complete/error 事件不变地喂给 `subagent_panel`（按主线程过滤、取消时子集收尾）；后台成本写入主会话 `SessionCostTracker` 按 `run_id` 幂等账本，恰好一次且 `breakdown.total_cost_usd` 与总额一致
- [x] 单测/集成测试覆盖 langgraph_json 多图回归、后台启动延迟 P95 < 1s、会话可用性、取消收敛、成本唯一性；未配置 workflows 目录时显示空态
