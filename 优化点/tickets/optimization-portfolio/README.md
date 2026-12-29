# 优化点整体计划 · 本地 Ticket 索引

- 来源计划：[2026-12-25 优化点整体落地计划](../../../docs/plans/2026-12-25-optimization-portfolio-plan.md)
- 生成日期：2026-12-25
- 说明：共 22 张主票，按依赖顺序编号；未批准不发布到 GitHub Issues。
- 当前状态（2026-12-29）：票 01（PR #2）、票 02（PR #1）、票 03（PR #4）、票 04（PR #6）、票 05（PR #9）、票 06（内核 PR #12 + 代码 PR #13）、票 07（PR #16）、票 08（PR #20）、票 09（PR #19）、票 10（PR #23，默认索引模式演进 PR #25）、票 11（PR #28、#29）、票 12（PR #14）、票 13（PR #17）、票 14（PR #21）、票 15（PR #22）、票 16（PR #27）与票 17（PR #32）已合入 `main`；下一批 frontier 为平台轨票 18（审批中心独立页、权限隔离与原子恢复加固，依赖票 17 已解）与票 20（平台接入动态工作流，依赖票 07、16 均已解）。注：fork 的 GitHub Actions 正常，票 06–17 均经全绿 CI 合入；票 06 与票 11 按单包发布门禁拆为串行 PR（票 11 拆为 `deepagents` 与 `code`），票 09 因同步 CLI 测试提示词快照标题为 `feat(deepagents,code)`（仅 `libs/deepagents` 有发布包源码改动）。

| # | Ticket | Blocked by | Status |
| --- | --- | --- | --- |
| 01 | [01: Day-0 技术体检、工程骨架与 CI 接入](issues/01-day0-spike-and-ci.md) | None (can start immediately) | completed（已合入 main，PR #2） |
| 02 | [02: 05 P0 调用护栏与异常分层](issues/02-loop-guard-p0.md) | None (can start immediately) | completed（已合入 main，PR #1） |
| 03 | [03: 05 P1 无进展检测中间件](issues/03-loop-guard-p1.md) | Blocked by: 02 (05 P0 调用护栏与异常分层) | completed（已合入 main，PR #4；eval 标定未做） |
| 04 | [04: 02 M1 脚本存储、meta 校验、run_workflow 内核与前台 /workflow save/run](issues/04-dynamic-workflow-m1.md) | None (can start immediately) | completed（已合入 main，PR #6） |
| 05 | [05: 02 M2 多图注册 B1 + workflow_runner B2 + 后台 run + B3 事件/成本桥](issues/05-dynamic-workflow-m2.md) | Blocked by: 04 (02 M1 脚本存储与 run_workflow 内核) | completed（已合入 main，PR #9） |
| 06 | [06: 02 M3 阶段声明、phase() 校验、面板分组与运行前批准](issues/06-dynamic-workflow-m3.md) | Blocked by: 05 (02 M2 后台 run 与事件成本桥) | completed（已合入 main，PR #12、#13） |
| 07 | [07: 02 M4 模型起草主入口（/workflow draft + 名册注入 + 干跑 + 结构化回灌）](issues/07-dynamic-workflow-m4-model-draft.md) | Blocked by: 06 (02 M3 阶段声明与运行前批准) | completed（已合入 main，PR #16） |
| 08 | [08: 01 OP-01.9/01.10 scene_id、计划留痕与结果回执](issues/08-memory-scene-receipt.md) | None (can start immediately) | completed（已合入 main，PR #20） |
| 09 | [09: 01 OP-01.15 提示词 A/B + OP-01.1 预算与索引化注入](issues/09-memory-prompt-budget.md) | None (can start immediately) | completed（已合入 main，PR #19） |
| 10 | [10: 01 OP-01.12 收尾蒸馏（轻/重）+ OP-01.11 场景 playbook 与匹配](issues/10-memory-distill-playbook.md) | Blocked by: 08 (scene_id 与回执), 09 (提示词与预算) | completed（已合入 main，PR #23；默认索引模式演进 PR #25） |
| 11 | [11: 01 OP-01.13/14/16 幂等/所有权、可观测与 bench-memory 工具债](issues/11-memory-idempotency-observability-debt.md) | Blocked by: 10 (收尾蒸馏与场景 playbook) | completed（已合入 main，PR #28、#29） |
| 12 | [12: 平台薄服务端 + FlowGram 自由布局最小固定工作流端到端](issues/12-platform-free-layout-minimal.md) | Blocked by: 01 (Day-0 与工程骨架/CI) | completed（已合入 main，PR #14） |
| 13 | [13: 条件分支（condition）、变量作用域与防环端到端（自由布局）](issues/13-condition-scope-free-layout.md) | Blocked by: 12 (平台最小固定工作流) | completed（已合入 main，PR #17） |
| 14 | [14: 人工审批、Postgres 持久化与画布待办面板端到端](issues/14-approval-checkpoint-todo.md) | Blocked by: 13 (条件分支与校验) | completed（已合入 main，PR #21） |
| 15 | [15: 并行/汇合、SSE 断线重放与运行取消端到端](issues/15-parallel-sse-cancel.md) | Blocked by: 14 (审批与持久化) | completed（已合入 main，PR #22） |
| 16 | [16: 发布不可变版本 pin、草稿乐观锁与模块接口端到端](issues/16-release-version-pin-modules.md) | Blocked by: 15 (并行与 SSE/取消) | completed（已合入 main，PR #27） |
| 17 | [17: 节点中文配置表单、模板选择与业务防错完善](issues/17-node-forms-guards.md) | Blocked by: 16 (发布与模块接口) | completed（已合入 main，PR #32） |
| 18 | [18: 审批中心独立页、权限隔离与原子恢复加固](issues/18-approval-center-rbac-atomic.md) | Blocked by: 17 (节点表单与防错) | completed（已合入 main，PR #34） |
| 19 | [19: 子流程（subgraph）固定版本引用端到端](issues/19-subgraph-version-pin.md) | Blocked by: 18 (审批中心与权限) | completed（已合入 main，PR #38） |
| 20 | [20: 平台接入动态工作流（模型起草入口 + workflow_runner/Registry/SSE/成本/审批）](issues/20-platform-dynamic-workflow.md) | Blocked by: 07 (模型起草入口), 16 (平台发布/模块接口) | completed（已合入 main，PR #36） |
| 21 | [21: 跨轨集成：01 scene_id/回执/playbook 与 05 护栏注入验收](issues/21-cross-track-integration.md) | Blocked by: 10 (蒸馏与 playbook), 19 (子流程), 20 (平台接入动态工作流) | ready-for-agent |
| 22 | [22: 生产硬化收尾：审计、负载基线、模板库与 E2E](issues/22-production-hardening.md) | Blocked by: 21 (跨轨集成) | ready-for-agent |
