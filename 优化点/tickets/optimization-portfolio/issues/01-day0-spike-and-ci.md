# 01: Day-0 技术体检、工程骨架与 CI 接入

**What to build:** Day-0 技术体检、工程骨架与 CI 接入（端到端可独立演示/验收的垂直切片；范围与边界以总体计划 §4 为准）。

**Blocked by:** None (can start immediately)

**Status:** completed (merged to main in PR #2)

- [x] 在 examples/workflow-platform/ 建 Python 包骨架（pyproject.toml + uv.lock + Makefile + tests/unit_tests 骨架），在 examples/workflow-platform/web/ 建 React+Vite+TS 前端骨架并安装 @flowgram.ai/free-layout-editor@1.0.16（不引 FlowGram Runtime、不引 fixed-layout-editor、不整包引 form-materials）
- [x] 两个子工程可独立构建与跑测：后端局部快测通过、前端 typecheck + unit + build 通过；后端 uv.lock 已生成并纳入锁文件检查
- [x] 在 .github/workflows/ci.yml 的 changes.filters 与 lint/test job 中显式接入 examples/workflow-platform（及前端检查），单独 PR 跑过一次全量门禁；标题 scope 用 examples,ci，本地 check_pr_scope_files 验证为 []（PR #2 全量 CI 71 项通过 0 失败，squash 合入 origin/main：9eae00635）
- [x] Day-0 报告 1：FlowGram 自由布局在不引 Semi UI 下能渲染带自定义多输出端口的节点与中文表单校验，document.toJSON()/fromJSON 往返正常，canAddLine 能拒绝成环连线并给中文原因
- [x] Day-0 报告 2：在 langchain>=1.5.2 独立 venv 下验证 ModelCallLimitMiddleware/ToolCallLimitMiddleware（exit_behavior=error）能拦住死循环假模型；子图挂载 checkpointer=False 时内层 interrupt 冒泡与恢复正常
- [x] Day-0 报告 3：实测 task() 子代理内部 interrupt_on 是否冒泡成父图 interrupt，并记录结论与回退方案
- [x] 同步最新官方基线：把开发分支同步到桌面 worktree 合并后的 upstream/main（fad3f748b 或更新：deepagents 0.7.56 / langchain-quickjs 0.4.3 / langgraph>=1.3.6），记录与当前 pompano 31d9c986（0.7.46 / 0.4.0）的差异；用最新版本重跑 Day-0 报告 2/3（注意最新 `_subagent.py` 已透传 GraphInterrupt、已有 `test_subagent_replay.py`、`max_subagent_concurrency` 可配置、`generate_langgraph_json` 的 http 段新增 `disable_mcp: True`）
- [x] 确认个人 origin（luokevin87-max/deepagents）上的上游社区门禁处理：block_fork_main_prs 要求功能分支；决定在 fork 内关闭/限定 require_issue_link.yml 等社区专用 workflow 或接受其限制，并记录 PR 协作约定（不向 upstream 提 PR）（已执行选项 A：在 fork 的 Actions 设置中禁用 27 个上游社区/发版/定时机器人 workflow，保留 CI/Lint/Lockfiles/PR 标题/分支/trailer/scope 等工程门禁；零 `.github/workflows` 代码改动，merge upstream 无冲突；PR 协作约定见 Day-0 报告 00 §3.8）
