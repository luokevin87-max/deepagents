# 06: 02 M3 阶段声明、phase() 校验、面板分组与运行前批准

**What to build:** 02 M3 阶段声明、phase() 校验、面板分组与运行前批准（端到端可独立演示/验收的垂直切片；范围与边界以总体计划 §4 为准）。

**Blocked by:** 05 (02 M2 后台 run 与事件成本桥)

**Status:** completed（已合入 `main`：内核 PR #12（`e7477a3f`）+ 代码 PR #13（`ccd15bcc`），CI 全绿后合入；fork Actions 已恢复运行）

- [x] meta.phases 展示与运行前一次批准：启动前展示 phases + 子代理名册（聊天内展示计划 + 非阻塞模态弹窗一次确认，弹窗经 `_schedule_off_message_pump` 脱离消息泵避免卡死；非交互显式批准用 `--yes`），批准后才运行；未批准不派发（runner 工具内部也强制校验 `approved`/`approved_phases`/`approved_subagents`，未批准直接返回 `WorkflowApprovalError` envelope，`task_count=0`、0 子代理派发，真实 `langgraph dev` 集成测试验证）
- [x] phase(title) 必须命中 meta.phases 且只能前进不能回退；越界/回退立即报错终止；重复进入视为续跑不重复计数（已随 M1 内核在 PR #6 实现并有单测覆盖）
- [x] 面板按 workflow 分组显示阶段进度（含「已声明未开始」：`register_workflow_group` 预建全部声明阶段行，`WorkflowGroupTracker` 状态机区分 `pending`/`running`/`done`/`error`/`cancelled`）；续跑以阶段为粒度，已完成阶段的 task 派发次数为 0（`/workflow resume` 在原后台 thread 启动新 run，`workflow_cache` 以 checkpoint receipt 存真实 `task()` 结果且只取 `completed_phases` 的条目，JS 变量完整还原）；子代理级中断/checkpoint 重放直接复用最新 `langchain-quickjs 0.4.3` 的 `test_subagent_replay.py` 能力（修复 runner 原先随机 `tool_call_id` 为按 `(script, run_attempt)` 确定性派生，`eval_id` 稳定使 `_derive_dispatch_id` 稳定，按 `test_subagent_replay.py` 模式实测已完成子代理 `work` 只执行 1 次），未自行实现子代理重放
- [x] 验收：阶段事件完整率 100%，阶段序列一致率 100%（`workflow_phase_metrics` 纯函数与 `/workflows` 展示 `stage events=100% sequence match=100%`），失败可定位到 stage+subagent（`failed_phase` / `error.stage` / `error.subagent_type` 及输出 `Stage:`、`Subagent:`）；单测与真实 `langgraph dev` 服务端集成测试覆盖（`test_workflow_m3.py`、`test_workflow_m3_server.py` 等；全量单测 11,825 passed，仅基线既有 13 个安装脚本沙箱失败）
