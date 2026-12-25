# 12: 平台薄服务端 + FlowGram 自由布局最小固定工作流端到端

**What to build:** 平台薄服务端 + FlowGram 自由布局最小固定工作流端到端（端到端可独立演示/验收的垂直切片；范围与边界以总体计划 §4 为准）。

**Blocked by:** 01 (Day-0 与工程骨架/CI)

**Status:** ready-for-agent

- [ ] examples/workflow-platform 薄 FastAPI 服务：最小运行服务（内存/Postgres Checkpointer 可切换），Schema 落库（workflow_drafts/runs/run_events 最小表或内存等价）
- [ ] 扁平 DAG IR 最小实现（start/agent/tool/assign/end + nodes/edges + IFlowValue 的 constant/ref/template）；中文校验报告；编译成带 MemorySaver 的 StateGraph
- [ ] 前端工作台首屏用 FlowGram 自由布局加载"发票要素提取→查验→汇总"模板；可拖动节点位置、编辑输入映射；点试运行在画布上看到节点变蓝→绿并看到输出
- [ ] SSE run.*/node.* 事件；局部单测与前端 adapter round-trip 测试通过；不改 libs/deepagents 默认公共 API
