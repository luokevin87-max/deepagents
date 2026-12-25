# Day-0 报告 03：`task()` 子代理 `interrupt_on` 冒泡实测

- Worktree：`/Users/mac/orca/workspaces/deepagents/wf-day0-reports`
- 分支：`luokevin87-max/docs/day0-spike-reports`，HEAD `fad3f748b`
- 日期：2026-12-25
- 复跑脚本：`examples/workflow-platform/docs/day0/scripts/task_interrupt_spike.py`（随本报告提交）
- 结论：**通过**。子代理内部 `interrupt_on` 触发的 HITL 中断完整冒泡为父图
  interrupt（`ainvoke` 结果含 `__interrupt__`、`snapshot.interrupts` 可见、payload 为
  HITLRequest），`Command(resume=...)` 一轮恢复后子代理从 checkpoint 续跑、写副作用
  恰好执行一次（approve）或零次（reject），外层拿到 `task()` 结果正常结束。

## 1. 测试环境与实际执行命令

全部离线：脚本化假模型（`GenericFakeChatModel` 子类，`bind_tools` 返回自身，
复刻 `tests/_common.py` 的做法）、`InMemorySaver` 内存检查点、无网络、无真实
key、不用 conda。venv 为 `libs/partners/quickjs/.venv`（uv 管理，Python 3.12.13）。

| # | 命令（cwd = `libs/partners/quickjs`） | 退出码 | 关键输出 |
|---|---|---|---|
| 1 | `uv sync --group test --python 3.12` | 0 | 装入 deepagents 0.7.56（本地 `libs/deepagents`）、langchain-quickjs 0.4.3（本地）、langchain 1.7.1、langchain-core 1.9.6、langgraph 1.3.6 等 101 包 |
| 2 | `uv run --no-sync pytest -q --disable-socket --allow-unix-socket tests/unit_tests/test_subagent_replay.py tests/unit_tests/test_subagent_events.py` | 0 | `21 passed in 0.26s` |
| 3 | `uv run --no-sync pytest -q --disable-socket --allow-unix-socket -k "interrupt" tests/unit_tests/` | 0 | `8 passed, 444 deselected in 1.29s`（test_shutdown、test_end_to_end_async、test_slot_cleanup×2、test_eval_content 等 REPL 级中断/恢复测试） |
| 4 | `uv run --no-sync python ../../../examples/workflow-platform/docs/day0/scripts/task_interrupt_spike.py` | 0 | 4 场景全部 PASS（见 §4） |

注：命令 3 找到的是 REPL/slot 级 interrupt 测试（`test_resume_after_interrupt_keeps_live_slot`、
`test_ptc_state_updates_apply_once_after_interrupt_and_resume` 等），仓库内**没有**
子代理 HITL `interrupt_on` 的官方端到端测试——最接近的是 `test_subagent_replay.py`
（子代理内裸 `interrupt()`，见 §3）。

## 2. 测试层级

**完整端到端，未降级**：`create_deep_agent`（外层）+ `CodeInterpreterMiddleware`
（QuickJS REPL，默认工具名 `eval`）+ 声明式 `SubAgent` 规格（带
`interrupt_on={"sensitive_write": True}`）+ `InMemorySaver`。JS 代码在 REPL 内
`await task({description, subagentType: 'writer'})`，与官方
`test_subagent_replay.py` 同层。40 分钟降级条款未动用。

外层/子代理模型脚本（各 2 条消息）：
- 外层：`eval` 工具调用（code 为上面的 `task()`）→ 最终消息 `all done`。
- 子代理：`sensitive_write(path="/notes/release.md", content="ship it")` 工具调用
  → 最终消息 `writer finished`。

## 3. 官方重放保证（`test_subagent_replay.py` 源码总结，两基线提交均存在且相同）

单个测试 `test_fanout_keeps_three_ids_across_checkpoint_resumes`：3 个
`CompiledSubAgent`（post_work_hook 内 `interrupt()` 0/1/3 次）经一次 `js_eval` 的
`Promise.all` + `task()` 并发派发；父图 `InMemorySaver`；最多 6 轮 `astream` +
`Command(resume={item.id: "approved"})`。断言的保证：

1. 恰好 5 轮（3 个子代理共 4 次 interrupt + 收尾）后全部完成，无残留 pending task。
2. **每个子代理的 work 节点计数 == 1**：父节点重执行/恢复时，子代理从自己的
   checkpoint 续跑，已完成的工作不重启。
3. 子代理 id 跨恢复稳定（`_derive_dispatch_id` + `dispatch_ordinal`），start 事件
   的 id 是幂等键（重放时同 id 重发 start，消费端按 id upsert）。
4. 恢复后单个 eval ToolMessage 含全部子代理结果且无 `<error>`。

`_subagent.py` 的配套机制（两提交相同）：`call_subagent_task_tool` 对
`GraphInterrupt` 原样 `raise`（不包成普通错误）；`_repl.py` 的 task 桥
`_bridge` 同样 `except GraphInterrupt: raise`，其余异常才包成 `_TaskBridgeError`。

## 4. Spike 实测结果（`task_interrupt_spike.py`，4 场景）

### 场景 A：`hitl_approve` —— 中断冒泡 + approve 恢复

- 外层首次 `ainvoke` 结果**含 `__interrupt__` 键**（`ainvoke_result_had_interrupt_key: true`）；
  `aget_state` 的 `snapshot.interrupts` 恰有 1 个。
- 中断 payload（HITLRequest，batched 模式默认）：

```json
{
  "action_requests": [
    {
      "name": "sensitive_write",
      "args": {"path": "/notes/release.md", "content": "ship it"},
      "description": "Tool execution requires approval\n\nTool: sensitive_write\nArgs: {'path': '/notes/release.md', 'content': 'ship it'}"
    }
  ],
  "review_configs": [
    {"action_name": "sensitive_write",
     "allowed_decisions": ["approve", "edit", "reject", "respond"]}
  ]
}
```

- 中断点父图 pending task：node = `tools`（即外层 eval 工具节点），
  `path = ["__pregel_push", 0, false]`，interrupt id `f573a9fa...`。
- **payload 不含子代理名字**——子代理身份不在 interrupt 值里（见场景 C 与 §5）。
- 恢复：`Command(resume={interrupt.id: {"decisions": [{"type": "approve"}]}})`，
  **1 轮**完成。写副作用计数 `{"/notes/release.md": 1}`——**恰好执行一次**
  （子代理未从头重跑，JS eval 重放但子代理按 checkpoint 续跑）。
- 外层 eval ToolMessage = `<result>writer finished</result>`（拿到 task() 结果，
  无 `<error>`），最终消息 `all done`，无残留 interrupt。

### 场景 B：`hitl_reject` —— reject 决定被尊重

- 同样 1 个冒泡 interrupt、`__interrupt__` 键存在；恢复值
  `{"decisions": [{"type": "reject", "message": "Not this release."}]}`，1 轮完成。
- 写副作用计数 `{}`——**被拒的工具调用零执行**。
- 子代理继续走到最终回答，外层正常结束（`all done`）。

### 场景 C：`subagent_identity_events` —— 子代理身份在哪看

`astream(stream_mode=["custom", "updates"])` 捕获的 `subagent` 自定义事件：

```json
[
  {"type": "subagent", "phase": "start",
   "id": "ptc_task_c123a498fb461d36f506d357ca43d903",
   "subagent_type": "writer", "label": "Write the release note",
   "description": "Write the release note", "eval_id": "eval_1"},
  {"type": "subagent", "phase": "start", "id": "ptc_task_c123a498fb461d36f506d357ca43d903", "...": "同 id 重发"},
  {"type": "subagent", "phase": "complete", "id": "ptc_task_c123a498fb461d36f506d357ca43d903", "duration_ms": 3, "eval_id": "eval_1"}
]
```

- 恢复重放 eval 时 start 事件**同 id 重发**（`SubagentStartEvent` docstring 明确：
  id 是幂等键，消费端按 id upsert 而非 append）；complete 恰一次、id 与 start 一致。
- **子代理标识来源结论**：interrupt payload 只有工具名+args；子代理身份
  （`subagent_type`/`label`/dispatch id/eval_id）要从 custom 流事件或 checkpoint
  namespace 获取。父图 `snapshot.tasks[i].state` 在本场景未暴露 `checkpoint_ns`
  （为 null），身份关联靠事件 id 与 `_derive_dispatch_id` 的稳定性。

### 场景 D：`concurrency_option` —— 非默认并发可构造

`CodeInterpreterMiddleware(max_subagent_concurrency=4)` 构造正常，trivial eval
（`2 + 2`）返回 `<result>4</result>`，agent 正常结束。（仅构造+单 eval 验证，
未做并发 dispatch 压测，见 §6。）

运行期仅一条 `LangChainBetaWarning: CodeInterpreterMiddleware is in beta`——API
可能变化，属预期。

## 5. 机制分析（冒泡链条）

1. 子代理（声明式 `SubAgent` 规格经 `create_sub_agent` → `create_agent` 编译，
   `interrupt_on` 映射为 `HumanInTheLoopMiddleware(interrupt_on=...)`，batched 模式）
   在 tools 节点执行 gated 工具前调用 `interrupt(HITLRequest)`。
2. 子代理 Pregel 抛 `GraphInterrupt`；`call_subagent_task_tool` 与 `_repl.py`
   task 桥 `_bridge` 都对 `GraphInterrupt` 原样重抛（不包装）。
3. 中断穿过 JS eval（worker 线程 ↔ 外层事件循环桥接）浮出 eval 工具 → 父图
   ToolNode → 父 Pregel：父图（有 checkpointer）把中断记入 state，`ainvoke` 返回
   `__interrupt__`，`snapshot.interrupts` 可见。
4. 恢复：`Command(resume={interrupt_id: value})` 按 id 把值送回子代理的
   `interrupt()` 调用点；子代理从自己命名空间下的 checkpoint 续跑（tools 节点），
   **不从头重跑**——副作用计数（approve=1、reject=0）与官方重放测试的 work 计数
   （==1）共同证明。
5. 父图 eval 工具节点是重放单元：恢复时 JS 代码整体重执行、`task()` 重新派发
   （start 事件同 id 重发），但子代理侧按 checkpoint 续跑，`dispatch_ordinal`/
   `_derive_dispatch_id` 保证派发身份稳定。

## 6. 结论、未验证项与回退方案

**结论：通过。** `interrupt_on` 子代理中断可冒泡、可按 interrupt id 恢复、副作用
恰好一次（approve）/零次（reject）、外层正常拿到 `task()` 结果结束；
`max_subagent_concurrency` 非默认值可构造。

**未验证项（需要时另开 spike）：**
- `interrupt_mode="per_call"`（每调用一个 interrupt、带 `response_schema` 校验）
  经 task() 冒泡的行为；本次只测默认 batched。
- 同一子代理同一轮多个 gated 工具调用（batched 单 interrupt 多 action_requests）
  经 REPL 的重放一致性。
- 并发多个 `task()` 同时中断（`max_subagent_concurrency>1` + 多子代理各自中断）
  的恢复交错；本次并发只做了构造验证。
- `mode="fork"` 子代理（experimental）与 `AsyncSubAgent`（远程）路径。
- 子代理自带独立 checkpointer（而非共享父检查点命名空间）时的行为。
- 中断期间父图/子代理状态的持久化后端（Postgres checkpointer，integration 测试层）。

**回退方案（若某条路径冒泡不成立时的降级设计）：**
1. 子代理只开放只读/幂等工具——把写操作留在父图阶段边界，父图自身用
   `interrupt_on`/`permissions` 审批（父图中断是最早验证过的路径）。
2. 审批放阶段边界：子代理整体视为一个原子阶段，阶段入口（派发前）由父图或
   人工一次性批准，子代理内部不再设 interrupt。
3. 启动前一次批准 phases+名册：把「哪些子代理、哪些工具、什么参数范围」在运行
   前冻结成白名单（等价于 `allowed_decisions` 前置化），运行期零中断。
