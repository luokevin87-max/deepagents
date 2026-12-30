# 22: 生产硬化收尾：审计、负载基线、模板库与 E2E

**What to build:** 生产硬化收尾：审计、负载基线、模板库与 E2E（端到端可独立演示/验收的垂直切片；范围与边界以总体计划 §4 为准）。

**Blocked by:** 21 (跨轨集成)

**Status:** completed（已合入 main，PR #41，CI 含 headless Playwright E2E 与 Postgres 硬化测试全绿）

- [x] 操作审计（草稿保存/发布/审批/取消/动态脚本登记）记录操作人、时间、对象与版本号
- [x] 服务重启恢复策略：卡死 running 清理、resuming 租约回收；单机 Postgres+单实例 20 并发挂起审批+20 并发运行基线压测报告（API P95、SSE 延迟按 Day-0 环境校准）
- [x] 预置 ≥3 个中文固定模板（发票审核、合同条款复核、费用报销审批）与业务操作说明；Playwright headless 全流程回归全绿
- [x] 部署/单副本边界文档；合并门禁全绿；D1–D4 验收通过
