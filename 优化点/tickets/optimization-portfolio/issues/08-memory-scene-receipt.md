# 08: 01 OP-01.9/01.10 scene_id、计划留痕与结果回执

**What to build:** 01 OP-01.9/01.10 scene_id、计划留痕与结果回执（端到端可独立演示/验收的垂直切片；范围与边界以总体计划 §4 为准）。

**Blocked by:** None (can start immediately)

**Status:** completed（已合入 `main`，PR #20）

- [x] 引入 scene_id 契约（调用方传入或 agent_id 默认），随 invocation 落进 state 与记忆路径；SessionEnd 把 todos 快照与关键工具调用序列写入 cases/<run_id>.md
- [x] 场景记忆条目挂 runs 回执（run_id、outcome、cited、evidence）；被引用且失败转 suspect，长期零引用转 stale；连续失败/人工阈值防误杀
- [x] 验收：给定 scene_id 可召回该场景全部历史 run；任一 run 的计划可回放（步骤与顺序可复原）；构造"错误经验导致失败"用例能被标记并改对；正确条目误标率 < 5%
- [x] 单测覆盖 scene_id 召回、计划留痕、回执状态迁移；不依赖 04/06；输出结构保留 run_id/outcome 供动态/固定工作流后续接入
