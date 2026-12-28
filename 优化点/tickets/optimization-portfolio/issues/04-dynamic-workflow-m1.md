# 04: 02 M1 脚本存储、meta 校验、run_workflow 内核与前台 /workflow save/run

**What to build:** 02 M1 脚本存储、meta 校验、run_workflow 内核与前台 /workflow save/run（端到端可独立演示/验收的垂直切片；范围与边界以总体计划 §4 为准）。

**Blocked by:** None (can start immediately)

**Status:** completed (merged to main in PR #6; verified locally — fork GitHub Actions disabled by GitHub at scale)

- [x] .deepagents/workflows/<name>.js 读写与命名校验（workflow_store）；meta 静态解析与校验 _workflow_meta（name 与文件名一致、phases 非空字符串数组、重复阶段/缺字段拒绝、全局白名单 task/phase/log/JSON/Math/Promise 等）
- [x] run_workflow(script, runtime, budget) 内核：复用现有 Dynamic Subagents 能力（`CodeInterpreterMiddleware` / `_repl.py` 的 `task()` 注入、`find_subagent_task_tool`、`call_subagent_task_tool`、`_subagent.py` 的事件与 GraphInterrupt 透传），在 QuickJS mode=call 中增加 `phase()`；不重复实现 task() 派发与子代理恢复；未注册 subagentType 立即报错
- [x] /workflow save 与 /workflow run 前台可运行；同一脚本两次运行结果一致；meta 缺失/非法、白名单外调用（fs/tools/eval）被拒
- [x] 单元测试覆盖 meta 解析、phase 越界、路径命名、命令注册与存储读写；不改 libs/deepagents 主包
