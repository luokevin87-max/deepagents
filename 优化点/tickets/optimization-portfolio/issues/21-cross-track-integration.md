# 21: 跨轨集成：01 scene_id/回执/playbook 与 05 护栏注入验收

**What to build:** 跨轨集成：01 scene_id/回执/playbook 与 05 护栏注入验收（端到端可独立演示/验收的垂直切片；范围与边界以总体计划 §4 为准）。

**Blocked by:** 10 (蒸馏与 playbook), 19 (子流程), 20 (平台接入动态工作流)

**Status:** completed（已合入 main，PR #40，CI 含 headless Playwright E2E 全绿）

- [x] 固定工作流（workflow_id+node_id）与动态工作流（workflow_name+phase）都写 scene_id 计划/回执；01 按场景注入对应 playbook
- [x] 05 限额中间件注入所有固定节点内嵌 agent 与动态子代理；JS 循环限额（max_tasks/max_wall_clock/budget）生效；动态嵌套 interrupt_on 结论落实
- [x] 跨轨集成测试与 headless E2E 两条链路（固定画布编排→发布→模块调用→审批；模型起草动态脚本→批准→运行→阶段进度→审批/取消→成本）全绿
