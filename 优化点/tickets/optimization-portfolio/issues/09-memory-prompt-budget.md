# 09: 01 OP-01.15 提示词 A/B + OP-01.1 预算与索引化注入

**What to build:** 01 OP-01.15 提示词 A/B + OP-01.1 预算与索引化注入（端到端可独立演示/验收的垂直切片；范围与边界以总体计划 §4 为准）。

**Blocked by:** None (can start immediately)

**Status:** completed（已合入 `main`，PR #19）

- [x] OP-01.15：MEMORY_SYSTEM_PROMPT 精简版（目的+反例两段）与现状做 A/B，若不劣于现状则以精简版为准并记录数据
- [x] OP-01.1：MemoryMiddleware 增加 max_lines/max_bytes（对齐 200 行/25KB），超限只注入索引段；截断点稳定不破坏前缀缓存
- [x] 验收：记忆块 token 降 ≥ 60% 且正确率不降；补溢出用例（超限注入索引段、截断点稳定）；不改公开签名或仅加关键字参数
