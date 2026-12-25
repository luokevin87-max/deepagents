# 03: 05 P1 无进展检测中间件

**What to build:** 05 P1 无进展检测中间件（端到端可独立演示/验收的垂直切片；范围与边界以总体计划 §4 为准）。

**Blocked by:** 02 (05 P0 调用护栏与异常分层)

**Status:** completed (merged to main in PR #4; eval calibration deferred, default threshold=3)

- [x] 新增无进展检测 middleware：在 before_model 或 wrap_tool_call 维护最近 N 次 tool call 签名（工具名+参数规范化哈希），连续重复达阈值终止并给出"检测到重复调用，已停止"的明确消息
- [ ] 阈值与窗口做成参数，默认值用 eval 标定后填写；与调用次数上限正交（上限管总量，无进展管重复）（参数化与正交性已实现；默认 threshold=3 为保守初值，未经 eval 标定）
- [x] 单测：同一工具+相同参数连续 N 次触发终止；正常收敛用例不被误杀；挂载位仍为用户 middleware 列表，不进默认栈
- [ ] 若做 eval 标定：跑 deepagents-evals 的 tool_use 类别或新增循环场景，记录 tool_call_ratio/step_ratio 不劣化与成本下降证据（不阻塞离线单测）
