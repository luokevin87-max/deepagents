# 02: 05 P0 调用护栏与异常分层

**What to build:** 05 P0 调用护栏与异常分层（端到端可独立演示/验收的垂直切片；范围与边界以总体计划 §4 为准）。

**Blocked by:** None (can start immediately)

**Status:** completed (merged to main in PR #1)

- [x] 提供配置级调用护栏（走用户 middleware 挂载位）：ModelCallLimitMiddleware(thread_limit/run_limit, exit_behavior="end" 或按配置 "error") 与 ToolCallLimitMiddleware(run_limit, exit_behavior="error")；显式数值，绝不使用默认 continue
- [x] 新增 fault-tolerance 文档/指引：工具/模型调用包装、节点/图级容错、调用外层、控制流信号四层；明确 interrupt() 不是异常、禁止 try/except 吞；写操作工具幂等要求
- [x] 单测：假模型连续调工具在 run_limit 处按 exit_behavior 干净停止或抛明确异常；超限后 checkpoint 可恢复、不残留半执行工具；interrupt 场景不被新中间件影响
- [x] 不改 libs/deepagents 默认 recursion_limit=9999 与默认 middleware 栈顺序；libs/code 既有相关单测不回退
