# 18: 审批中心独立页、权限隔离与原子恢复加固

**What to build:** 审批中心独立页、权限隔离与原子恢复加固（端到端可独立演示/验收的垂直切片；范围与边界以总体计划 §4 为准）。

**Blocked by:** 17 (节点表单与防错)

**Status:** completed（已合入 `main`，PR #34）

- [x] 工作台拆出"流程编排"和"审批中心"两个业务视图；引入 edit/publish/run/approve 权限点与用户角色上下文（请求头/JWT 映射，预留 SSO）
- [x] approver_role 过滤待办、非审批角色不可自审；无权限角色编辑返回 403 且画布只读；sensitive 字段在 SSE/摘要中掩码
- [x] 审批 resuming 租约与异常回退 pending；并发 resume 只执行一次（下游写工具调用次数=1）；C1/C2/C7 验收通过
