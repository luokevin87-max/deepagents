# 11: 01 OP-01.13/14/16 幂等/所有权、可观测与 bench-memory 工具债

**What to build:** 01 OP-01.13/14/16 幂等/所有权、可观测与 bench-memory 工具债（端到端可独立演示/验收的垂直切片；范围与边界以总体计划 §4 为准）。

**Blocked by:** 10 (收尾蒸馏与场景 playbook)

**Status:** completed（已合入 `main`：`deepagents` PR #28 + `code` PR #29）

- [x] OP-01.13：复用 history/records.py 的 redo journal+revision 去重；复用 memory_guard.py 的 ManagedMemoryGuardMiddleware 区域所有权；跑 1 次与跑 3 次内容一致，agent 误改机器区被还原并收到明确错误
- [x] OP-01.14：扩 context_doctor 报告，加条目级统计（引用次数、最近结果、suspect 状态、最后修改来源），识别从不被引用却每轮注入付费的零命中条目
- [x] OP-01.16：make bench-memory 注册 memory_benchmark 标记并补真实用例，或删除空 target；命令能列出真实执行用例数

**实施说明（2026-12-29）**：按单包发布门禁拆为两张串行 PR：`feat(deepagents)` PR #28（redo journal + revision/`op_id` 去重、`SceneMemoryMiddleware` 机器文件所有权保护、`SceneMemoryStore.entry_stats`/`aentry_stats` 公开统计 API、`memory_benchmark` marker 与 4 个真实基准用例）与 `feat(code)` PR #29（`context_doctor` 条目级明细与零命中识别、`ManagedMemoryGuardMiddleware` 扩展守卫场景机器文件）。
