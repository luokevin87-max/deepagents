# 11: 01 OP-01.13/14/16 幂等/所有权、可观测与 bench-memory 工具债

**What to build:** 01 OP-01.13/14/16 幂等/所有权、可观测与 bench-memory 工具债（端到端可独立演示/验收的垂直切片；范围与边界以总体计划 §4 为准）。

**Blocked by:** 10 (收尾蒸馏与场景 playbook)

**Status:** ready-for-agent

- [ ] OP-01.13：复用 history/records.py 的 redo journal+revision 去重；复用 memory_guard.py 的 ManagedMemoryGuardMiddleware 区域所有权；跑 1 次与跑 3 次内容一致，agent 误改机器区被还原并收到明确错误
- [ ] OP-01.14：扩 context_doctor 报告，加条目级统计（引用次数、最近结果、suspect 状态、最后修改来源），识别从不被引用却每轮注入付费的零命中条目
- [ ] OP-01.16：make bench-memory 注册 memory_benchmark 标记并补真实用例，或删除空 target；命令能列出真实执行用例数
