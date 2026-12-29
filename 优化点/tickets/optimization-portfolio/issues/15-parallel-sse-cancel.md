# 15: 并行/汇合、SSE 断线重放与运行取消端到端

**What to build:** 并行/汇合、SSE 断线重放与运行取消端到端（端到端可独立演示/验收的垂直切片；范围与边界以总体计划 §4 为准）。

**Blocked by:** 14 (审批与持久化)

**Status:** completed（已合入 `main`，PR #22）

- [x] IR/编译器加 parallel_fork（路由节点扇出 ≥2 分支）与 parallel_join（后支配校验：所有分支最终到达同一 join，不得提前连外部）；各分支写独立 node_outputs key 无冲突
- [x] limits 限额校验（节点超时、max_node_executions、run_timeout_seconds）；编译后 DAG 无环校验
- [x] SSE 持久化到 run_events（事务内单调 seq）；支持 Last-Event-ID 断线重连不丢不重与 : heartbeat 心跳
- [x] POST /runs/{id}/cancel 取消运行或作废挂起审批；画布并行节点渲染与状态实时显示、断线自动重连；A7 验收通过
