# 20: 平台接入动态工作流（模型起草入口 + workflow_runner/Registry/SSE/成本/审批）

**What to build:** 平台接入动态工作流（模型起草入口 + workflow_runner/Registry/SSE/成本/审批）（端到端可独立演示/验收的垂直切片；范围与边界以总体计划 §4 为准）。

**Blocked by:** 07 (模型起草入口), 16 (平台发布/模块接口)

**Status:** completed（已合入 `main`，PR #36）

- [x] 平台工作台提供"自然语言描述目标→模型起草动态脚本→校验/干跑→人批准→保存"入口，复用 07 起草管线，不要求手写脚本
- [x] 平台图注册表注册 workflow_runner（平台侧薄 graph factory 复用 langchain_quickjs.workflow.run_workflow）；动态脚本登记为不可变资产（sha256+meta+roster+owner/risk）
- [x] 通过平台 RunService 队列运行，run 记录 parent_run_id/root_run_id；SSE 输出 phase/subagent 事件；成本按 root_run_id 恰好一次
- [x] 启动前批准与运行中 interrupt 接入审批中心（区分 workflow_launch 与 interrupt）；显式触发，不自动触发；嵌套 task() 子代理审批直接依赖最新官方 `_subagent.py` 的 `GraphInterrupt` 透传与 checkpoint 重放（`test_subagent_replay.py` 覆盖），按票 01 在选定基线上的回归结论确认，不走旧回退假设
