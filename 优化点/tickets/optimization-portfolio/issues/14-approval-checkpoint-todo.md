# 14: 人工审批、Postgres 持久化与画布待办面板端到端

**What to build:** 人工审批、Postgres 持久化与画布待办面板端到端（端到端可独立演示/验收的垂直切片；范围与边界以总体计划 §4 为准）。

**Blocked by:** 13 (条件分支与校验)

**Status:** completed（已合入 `main`，PR #21）

- [x] IR 加 approval 多端口路由节点（approve/reject 两条命名出边，必有且仅有两个 handle）与 approver_role；节点内 interrupt() 恢复写 node_outputs 并按决策路由
- [x] 切换 Postgres Checkpointer（AsyncPostgresSaver）与 workflow_drafts/runs/run_events 表落库；草稿可保存读取
- [x] 画布可加审批节点；试运行触发 interrupt 后节点变"等待审批"并推 SSE interrupt；工作台内嵌审批待办面板列出待办（显示 payload 摘要）
- [x] 点通过/驳回后 run 从 checkpoint 恢复继续执行，前序节点调用次数仍为 1；重启后端后待审批 run 仍能恢复；A4/A8 验收通过
