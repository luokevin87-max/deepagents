# Day-0 报告 00：基线差异核对与 origin 门禁核查

- Worktree：`/Users/mac/orca/workspaces/deepagents/wf-day0-reports`
- 分支：`luokevin87-max/docs/day0-spike-reports`
- HEAD：`fad3f748bd8b5fab41c4a398170ddeb158998035`（merge commit，双亲 `31d9c9867` + `7c12a665f`）
- 日期：2026-12-25
- 性质：只读调研。未改仓库代码、未改 `.github/**`、未动 GitHub 远端、未 push、未提 PR。
- 方法：`git diff`/`git show`/`git ls-remote`（只读）、直接读 `.github/workflows/**` 与
  `.github/scripts/**` 源码、本地运行 `check_pr_scope_files.py`（只读脚本，stdin 喂文件列表）。

---

## Part 1：基线差异 `31d9c986` → `fad3f748b`

`31d9c986`（deepagents 0.7.46 / langchain-quickjs 0.4.0，本地 docs 提交）与
`fad3f748b`（merge upstream `7c12a665f`，deepagents 0.7.56 / langchain-quickjs 0.4.3 /
langgraph>=1.3.6）。`31d9c986..7c12a665f` 共 412 个 upstream 提交。

### 1.1 版本与依赖下限（读两个提交的 pyproject.toml）

| 项 | 31d9c986 | fad3f748b | 对 02/票 01 的影响 |
|---|---|---|---|
| `deepagents` 版本（libs/deepagents） | 0.7.46 | 0.7.56 | 子代理/HITL 机制无 breaking 变化（见 1.2） |
| `langchain-quickjs` 版本 | 0.4.0 | 0.4.3 | REPL task 桥、中断语义不变；`max_result_chars` 默认值变化（见 1.2） |
| `langchain` 下限 | >=1.5.2 | >=1.7.1 | 无直接影响 |
| `langchain-core` 下限 | >=1.9.1 | >=1.9.6 | 无直接影响 |
| `langgraph` 下限 | >=1.2.25 | >=1.3.6 | interrupt/resume 语义以 1.3.6 实测为准（报告 03） |
| `langsmith` 下限 | >=0.16.8 | >=0.18.3 | 无直接影响 |
| quickjs 对 deepagents 的下限 | >=0.7.45 | >=0.7.56 | 两包版本需同步升级 |
| quickjs test 组 `langgraph-checkpoint-postgres` | >=3.2.1 | >=3.3.0 | 仅测试依赖 |
| deepagents-code 钉扎 | `deepagents==0.7.46` | `deepagents==0.7.56` | dcode 升级跟随 |
| deepagents-code 新增依赖 | 无 | `httpx2>=2.5.0`（dcode 自身 HTTP 调用改用 httpx2；`httpx>=0.28.1` 保留用于捕获 langgraph-sdk 抛出的错误） | 见 1.2 server.py |
| deepagents-code `langgraph-sdk` / `langgraph-cli[inmem]` | >=0.4.14 / >=0.4.45 | >=0.4.17 / >=0.5.2 | 无直接影响 |

### 1.2 关键文件核对（`git diff 31d9c986 fad3f748b -- <path>`）

**`libs/partners/quickjs/langchain_quickjs/_subagent.py`：两提交完全相同（diff 为空）。**
- `GraphInterrupt` 透传：`call_subagent_task_tool` 内 `task_tool.arun(...)` 外包
  `try/except GraphInterrupt: raise`——中断不包装、不吞掉，直接上抛。两提交均有。
- `_derive_dispatch_id(..., dispatch_ordinal, ...)`：两提交均有，签名与行为一致。
- 结论：对 02/票 01 无影响——dispatch id 派生与中断路径在基线升级中未变。

**`libs/partners/quickjs/langchain_quickjs/_repl.py`：有差异，但 task 桥中断语义未变。**
- 两提交均有：`dispatch_ordinal`（取自 `PTCState.task_dispatch_count`，每次派发 +1）、
  并发 `asyncio.Semaphore(config.max_subagent_concurrency)`（`self._task_calls`）、
  `_bridge` 内 `except GraphInterrupt: raise`（其余异常才包成 `_TaskBridgeError`）。
- 两提交间的 diff 全部是 PTC/输出渲染相关：新增 `_PTCBindings` 与 deferred tools
  （`TOOLS_HAS`、工具别名解析）、`render_result` 内容块（多模态输出）、顶层 `return`
  SyntaxError 提示、`_SlotConfig.max_stdout_chars` 默认 4000 → 40_000。
- diff 中无 `dispatch_ordinal`/`Semaphore`/`GraphInterrupt`/`task_dispatch` 相关改动
  （`git diff ... -- _repl.py | grep -E '^[-+].*(dispatch_ordinal|Semaphore|GraphInterrupt|task_dispatch)'` 无命中）。

**`libs/partners/quickjs/langchain_quickjs/middleware.py`：有差异。**
- `max_result_chars` 默认 **4_000 → 40_000**（`_DEFAULT_MAX_RESULT_CHARS`；影响 eval
  result/stdout 截断与控制台缓冲上限——报告体积相关的票需按新默认值重算）。
- `max_subagent_concurrency` 默认不变 = 32（`_DEFAULT_MAX_SUBAGENT_CONCURRENCY` 在
  `_repl.py`，31d9c986:69 / fad3f748b:72）；非正整数构造即报错的逻辑两提交一致。
- 新增：`deferred_tools` 参数（集合或按 `ModelRequest` 求值的 callable）、`EvalSchema`
  拒绝多余键（`_reject_unexpected_keys`）、`fs` 支持 base64/图片值、eval 输出内容块。

**`tests/unit_tests/test_subagent_replay.py`：两提交均存在且完全相同（153 行）。**
官方重放保证（单测 `test_fanout_keeps_three_ids_across_checkpoint_resumes`）：
- 3 个 `CompiledSubAgent`（fast/review/cost，post_work_hook 内分别 `interrupt()` 0/1/3 次），
  一次 `js_eval` 里 `Promise.all` + `task()` 并发派发；父图 `InMemorySaver`。
- 最多 6 轮 `astream`，每轮用 `Command(resume={item.id: "approved"})` 恢复。
- 断言：恰好 5 轮；**每个子代理的 work 计数 == 1**（恢复不重跑已完成工作）；
  3 个子代理 id 跨恢复稳定；所有轮次的 start 事件 id 集合不变；末轮全部 complete；
  无残留 pending task；单个 eval ToolMessage 含全部子代理结果且无 `<error>`。
- 即：checkpoint 化的 JS 扇出在恢复时按逻辑子代理续跑，不重启工作；id 是幂等键。

**`tests/unit_tests/test_subagent_events.py`：两提交均存在且相同。** 覆盖 start→complete
顺序、error 事件并重抛、description/label 截断、缺 label 回退、writer 失败不破坏派发、
缺 stream_writer 为 no-op、缺 tool_call_id 省略 eval_id、结构化输出路径、重放后
complete 与中断前 start 同 id、不同 eval 的同载荷 id 不同、字段边界不可混淆、
response schema 变化改变 id（键序不变不改 id）。

**`libs/code/deepagents_code/client/launch/server.py`：有差异。**
- `_DCODE_GRAPH_REF = "deepagents_code.server_graph:make_graph"` 两提交均有（L57）。
- `generate_langgraph_json` 的 `http` 块（`app: deepagents_code.offload_api:app` +
  `enable_custom_route_auth: True`）两提交都只在 `graph_ref == _DCODE_GRAPH_REF` 时生成；
  自定义 `graph_ref` 两提交都拿不到 `http` 块（docstring 明确：no `/offload`）。
- fad3f748b 在该 `http` 块内**新增 `"disable_mcp": True`**（附注释：端点关闭后 server
  bootstrap 跳过 MCP server SDK 导入；docstring 补充说明内置图禁用 LangGraph `/mcp`
  端点）。31d9c986 无此键。
- 其他：`wait_for_server_healthy` 与 `ServerProcess` 的 HTTP 客户端 `httpx` → `httpx2`
  （新增依赖 `httpx2>=2.5.0`）；`_PROCESS_GROUP_POLL_INTERVAL` 0.05 → 0.005；
  多日志保留提示改为编号列表。

### 1.3 upstream HEAD 与 `fad3f748b` 的关系

```
$ git ls-remote upstream main        # 只读
7c12a665f828902543de7ef9ee2bbc26dc5398f0	refs/heads/main
$ git merge-base --is-ancestor 7c12a665f fad3f748b && echo ok
ok
```

upstream `main` 最新 HEAD = `7c12a665f` = merge 的第二亲本。**`fad3f748b` 完整包含
upstream/main，无分叉**；本地独有提交仅 `31d9c986`（docs notes）。

---

## Part 3：origin 门禁核查与 PR 协作约定

只读核查 `.github/workflows/`（本机 `gh` 未登录、匿名 REST API 限流，未调 API；
结论全部来自 workflow/脚本源码 + 本地运行只读检测脚本）。

### 3.1 `block_fork_main_prs.yml`（证实）

- 触发：`pull_request_target`，types `[opened, reopened, synchronize, labeled, unlabeled]`。
- 条件：`head.repo.fork == true` **且** head ref 为 `main`/`master` **且**无
  `ci:bypass-fork-main` 标签。**不检查 base**——即使 base 也在 fork 内（fork 内部
  PR），fork 自己的 workflow 副本同样命中（fork 仓库的 `fork` 属性为 true）。
- 动作：发指引评论（marker 去重）→ **关闭 PR** → 取消该 head sha 上其它
  in_progress/queued runs → job 失败。
- **结论：功能分支绝不叫 `main`/`master`。** 唯一豁免是维护者加
  `ci:bypass-fork-main` 标签（fork 内自加标签理论上也触发本 workflow，但本任务不建议）。

### 3.2 `pr_labeler.yml` + `require_issue_link.yml`：准确因果链

**pr_labeler.yml**（`pull_request_target`，types `[opened, synchronize, reopened, edited]`）：

1. `Generate GitHub App token` 步骤（仅 `action == 'opened'`）用
   `actions/create-github-app-token@v3`（pin `f418cff`），输入
   `vars.ORG_MEMBERSHIP_APP_CLIENT_ID` + `secrets.ORG_MEMBERSHIP_APP_PRIVATE_KEY`。
   已核实该 action 的 `action.yml`：`private-key` 为 `required: true`
   （`client-id` 为 `required: false`，但空值同样无法签发）。
2. 个人 fork 上这两个 variable/secret 不存在（只配置在 langchain-ai 的仓库/组织；
   fork 不继承 secrets/variables）。该步骤**没有 `continue-on-error`** → 必填输入为空
   → 步骤失败（runner/action 校验失败）。
3. 步骤失败后，job 内所有后续步骤按默认 `success()` 门全部跳过：
   `Verify App token`（即使执行，token 为空也会 `exit 1`——双保险）、
   `Check org membership`、`Rename package component scopes`、`Apply PR labels`、
   `Apply contributor tier label`、`Add external label`。
4. 结果：fork 上 opened 事件 → **job 红叉（失败 run），且一个标签都不打**：
   无 size/package/title 标签、无 `org:internal`、**无 `org:external`**。
   （synchronize/reopened/edited 事件不跑 token 步骤——`if: action == 'opened'`——
   但 `Apply PR labels` 依赖 `steps.check-membership` 的输出仅在 opened 时使用；
   非 opened 事件 token 步骤被跳过、`Apply PR labels` 用 `GITHUB_TOKEN` 仍可执行，
   只缺 `org:*` 分类。红叉主要发生在 opened。）

**require_issue_link.yml**（`pull_request_target`，types `[edited, reopened, labeled,
unlabeled]`——**不在 opened 触发**）：

- job 级 `if` 前置：PR 未 merged、无 `auto:trusted-contributor`/`trusted-contributor`/
  `ci:skip-issue-link`/`bypass-issue-check`，**且**满足之一：
  a) `action == 'labeled'` 且被加标签 ∈ `{org:external, external}`；
  b) PR 已带 `org:external`/`external` 标签，且（`unlabeled` 移除的是
  `auto:missing-issue-link`/`missing-issue-link`，或事件为 `edited`/`reopened`）。
- `ENFORCE_ISSUE_LINK: "true"`：命中后若 PR body 无 `Fixes/Closes/Resolves #N`
  或作者未被指派 → 打 `auto:missing-issue-link`、评论、**关闭 PR**、取消其它 runs、job 失败。

**因果链结论（证实并精确化「labeler 失败所以 issue-link 不触发」）**：
- fork 上 opened → pr_labeler 在 token 步骤失败 → `org:external` 永远不会被打上
  → require_issue_link 的两个触发分支（labeled 事件 / 已带标签）都无前置条件可用
  → **该 workflow 在 fork PR 上不会运行**。说法成立，但机制不是「labeler 失败直接
  阻止 issue-link」，而是「labeler 失败导致 issue-link 的门禁前置标签从未存在」。
- 边界情形：若有人**手动**给 fork PR 加 `org:external`/`external` 标签，
  require_issue_link 会命中并可能关 PR（无 issue link 时）。fork 上勿加这两个标签。
- 对照：fork:feature → upstream:main 的 PR，这些 `pull_request_target` workflow
  运行在 **upstream base 副本**、用 upstream 的 secrets——labeler 正常工作，
  issue-link 门禁按设计对贡献者生效。红叉/失效场景特指 **fork 内部 PR**（base=fork）。

### 3.3 `markdown_file_check.yml`

- `pull_request_target`，types `[opened, edited, synchronize, reopened, labeled, unlabeled]`；
  检测器 `.github/scripts/checks/markdown_file_check.js` 从 **base.sha** 稀疏检出
  （PR 不能改检测器自欺）。不依赖 langchain-ai secrets，fork 内也能跑。
- 行为：非 `docs(...)` 标题（正则 `^docs(?:\([^)]*\))?!?:\s`）的 PR **新增** `.md`
  文件 → sticky 评论列出文件 + **检查失败**。豁免：`docs(...)` 标题、
  release-please 出处（作者/分支/同仓库 head 三重门，非标题）、`ci:ack-markdown`
  标签（labeled/unlabeled 会重跑）。
- **约定：纯文档 PR 用 `docs(...)` 标题；代码+`.md` 混合 PR 用 `ci:ack-markdown`
  标签或拆 PR。** 本任务三个新增文件都是 `.md`/`.py`，若提纯文档 PR，标题必须
  `docs(...)` 开头（pr_lint 的 scope 白名单见 3.7，`docs` 是 type 不是 scope）。

### 3.4 `pr_scope_file_check.yml` / `check_pr_scope_files.py`

- `pull_request`（非 target）：检测器与 `pr-labeler-config.json` 从 **base** 检出执行；
  fork PR 用只读 token，评论失败回退 job summary。不依赖 langchain-ai secrets。
- 检测器逻辑（读码 + 本地实测）：
  - 只有 `libs/` 前缀的 fileRules 才算包目录规则——**`examples/` 规则被跳过**，
    `examples/**` 的改动根本不会被本门禁标记；`.github/**` 同样不算。
  - `uv.lock` 与各包 release-please `exclude-paths`（如 `tests/`）先过滤。
  - **标题不含任何包 scope 时直接返回 `[]`**（`if not changed or not declared: return []`）。
  - 检测器本身恒 `exit 0`（offenders 以 JSON 打到 stdout、摘要打到 stderr；仅配置
    损坏 `exit 2`）；红叉由 workflow 的 comment 步骤 `core.setFailed` 决定。
- 本地实测（stdin 喂文件列表，退出码均 0）：

| 标题 | 改动文件 | 输出 |
|---|---|---|
| `ci(examples,ci): test scope gate` | `examples/workflow-platform/README.md` + `.github/workflows/ci.yml` | `[]`（与你的实测一致；注意 examples/ 本就不被追踪） |
| `ci(examples,ci): test` | `libs/deepagents/deepagents/graph.py` + 上述两文件 | `[]`（标题无包 scope → 门禁静默） |
| `ci(quickjs): mixed` | `libs/deepagents/...` + `libs/partners/quickjs/...` | `[{"package": "package:deepagents", "dirs": ["libs/deepagents/"]}]` → workflow 红叉 |
| `feat(deepagents): x` | 仅 `libs/deepagents/...` | `[]` |

- **结论：同一 PR 若改 `libs/deepagents/**`，只要标题声明了任何包 scope，就必须
  覆盖它（`deepagents` 或 `sdk` → `package:deepagents`）；标题完全不带包 scope 时
  本门禁静默放行（但 pr_lint/labeler/release-please 归因仍按约定工作）。**

### 3.5 `release-please.yml`

- 触发：`push` 到 `branches: [main]` + `workflow_dispatch`（维护用 refresh）。
- 认证：`secrets.GITHUB_TOKEN`（`GH_TOKEN`/`github.token`），**不需要 langchain-ai
  secret**，fork 上可用。release-please 用 GITHUB_TOKEN 开 PR，其事件不再触发其它
  workflow（防循环，文件内注释明确）。
- **后果（核实）**：在 fork 的 `main` 上合并 conventional commits → fork 副本的
  release-please 运行 → 在 **fork 内**自动开/更新 release PR（版本号 bump + changelog）。
  影响限于 fork 自身（噪音、版本线漂移），不触及 upstream；也不会触发 upstream 任何
  workflow。另有 `reject_empty_commit.sh` 空提交守卫。release PR 合并后由 release.yml
  发 GitHub release（`skip-github-release: true`，release-please 不直接发）——fork 上
  同样只在 fork 内生效。

### 3.6 其它 `pull_request_target` / langchain-ai secret 依赖扫描

实际以 `pull_request_target` 触发的 workflow（9 个；其余文件仅在注释里提及）：
`block_fork_main_prs`、`clear_pending_deletion`、`dependabot_lockfile_fix`、
`markdown_file_check`、`pr_labeler`、`release_notes`、`require_issue_link`、
`sync_priority_labels`（另含 issues/workflow_dispatch）、（`keep_open_on_comment`
实为 `issue_comment`，不在其列）。

引用 `ORG_MEMBERSHIP_APP_CLIENT_ID/PRIVATE_KEY` 的全部 12 个文件：
`pr_labeler`、`pr_labeler_backfill`、`release_notes`、`dependabot_lockfile_fix`、
`close_unchecked_issues`、`tag-external-issues`、`sync_topic_labels`、
`refresh_shard_weights`、`release`、`bump_code_sdk_pin`、`bump_genai_prices`、
`raise_langchain_minimums`。其中 PR 事件可触发的只有 `pr_labeler`、
`dependabot_lockfile_fix`、`release_notes`；其余为 issues/schedule/dispatch 触发，
fork PR 不会触发它们。

**fork 内部 PR 风险表：**

| Workflow | 触发 | secret 依赖 | fork 上行为 | 风险 |
|---|---|---|---|---|
| `block_fork_main_prs.yml` | pr_target | 无 | head=main/master 即关 PR + 取消 runs | **误关**（仅当用 main/master 作 head） |
| `pr_labeler.yml` | pr_target | ORG_MEMBERSHIP_APP_* | opened：token 步骤失败 → 红叉、零标签 | **红叉 + 无标签**（每个 opened PR 必现） |
| `require_issue_link.yml` | pr_target | 无 | 无 `org:external` 不触发；手动加标签则可能关 PR | 潜在误关（勿手动加 external 类标签） |
| `markdown_file_check.yml` | pr_target | 无 | 正常工作；非 docs 标题新增 .md → 红叉 | 设计内红叉（按 3.3 约定规避） |
| `pr_scope_file_check.yml` | pull_request | 无 | 正常工作；scope 不覆盖包目录 → 红叉 | 设计内红叉（按 3.4 约定规避） |
| `pr_lint.yml` / `pr_lint_trailer.yml` | pull_request | 无 | 标题/trailer 校验 | 设计内红叉（按 3.7 约定规避） |
| `sync_priority_labels.yml` | pr_target + issues | 无 | 每个 PR 事件跑；无关联 issue → 近似 no-op；移除/创建标签需 issues:write（fork 默认 token 权限若受限可能失败） | 低-中（视 fork Actions 默认权限） |
| `release_notes.yml` | pr_target(ready_for_review) + issue_comment | ORG_MEMBERSHIP_APP_*、RELEASE_BOT_*、LLM keys | validate 用 fork 自己的 main 检出 + 默认 token，普通 PR 快速跳过；draft job（App token）仅 `/release-notes draft` 命令触发 | 低（draft→ready 转换时 validate 会跑但应通过） |
| `release_notes_check.yml` | pull_request | RELEASE_BOT_*（仅 env） | 非 release-please PR 直接通过 | 低 |
| `clear_pending_deletion.yml` | pr_target | 无 | 门控 `auto:pending-deletion` 标签 → fork 上静默 | 无 |
| `dependabot_lockfile_fix.yml` | pr_target | ORG_MEMBERSHIP_APP_* | 门控 dependabot[bot] + 同仓库 → fork 上静默 | 无 |
| `branch_name_check.yml` | pull_request（仅同仓库 PR） | 无 | 仅建议性：sticky 评论 + warning，**恒通过** | 无（fork→upstream PR 直接跳过） |
| `ci.yml` + `_test.yml`、`check_*.yml`、`project_readme_check`、`release_please_*_check`、`release_fanout_bypass_warn` | pull_request/push | RELEASE_BOT_*（仅门控 bot 专属步骤，fork 上跳过） | 功能性检查，真实失败才红 | 正常 CI 信号 |
| `close_old_prs.yml` | schedule（每日 cron） | 无 | 关闭所在仓库的老 PR——fork 上会关 fork 自己的老 PR | 低（长期 stale 的 fork PR） |
| `keep_open_on_comment` / `waiting_on_author*` / `reopen_on_assignment` / `close_unchecked_issues` / `tag-external-issues` / `auto-label-by-package` | issue_comment/issues 等 | 部分用 ORG_MEMBERSHIP_APP_* | 不由 PR 事件触发 | 无 |

### 3.7 处置选项（只建议，不执行）

**选项 A（倾向）：在 fork 仓库禁用社区治理类 workflow。**
路径：fork 仓库页 → Actions → 左侧 workflow 列表 → 每项 `...` → Disable workflow
（或 Settings → Actions → General 里整体关闭 Actions，代价是失去全部 CI 信号）。
建议禁用的治理/标签/关 PR 类清单（文件名）：

```
block_fork_main_prs.yml      pr_labeler.yml               pr_labeler_backfill.yml
require_issue_link.yml       sync_priority_labels.yml     sync_topic_labels.yml
tag-external-issues.yml      auto-label-by-package.yml    close_old_prs.yml
close_unchecked_issues.yml   keep_open_on_comment.yml     reopen_on_assignment.yml
waiting_on_author.yml        waiting_on_author_reply.yml  clear_pending_deletion.yml
dependabot_lockfile_fix.yml  branch_name_check.yml        project_readme_check.yml
release_notes.yml            release_notes_check.yml      release-please.yml
release.yml                  release_comment_update.yml   release_fanout_bypass_warn.yml
release_please_initial_baseline_check.yml  release_please_parse_check.yml
release_please_scope_check.yml  refresh_shard_weights.yml
bump_code_sdk_pin.yml        bump_genai_prices.yml        bump_uv_pin.yml
raise_langchain_minimums.yml check_dep_freshness.yml      check_extras_sync.yml
check_partner_bounds.yml     check_release_deps.yml       check_sdk_pin.yml
check_versions.yml
```

可保留（功能检查，想要 CI 信号时启用）：`ci.yml`、`_test.yml`、`_lint.yml`、
`pr_lint.yml`、`pr_lint_trailer.yml`、`pr_scope_file_check.yml`、
`markdown_file_check.yml`、`check_lockfiles.yml`。
优点：零代码改动、即时生效、与 upstream 合并无冲突。缺点：fork 与 upstream 的
workflow 集合漂移；将来想恢复要逐个手动启用。

**选项 B：给 workflow 加 `if: github.repository == 'langchain-ai/deepagents'` 守卫。**
优点：显式在代码里、workflow 仍可见可审计、防止误启用。缺点：要改
`.github/workflows/**`（fork 从此与 upstream 分叉，后续 merge upstream 会携带这些
diff，且本任务红线禁止改 `.github/**`，只能另开任务）；多 job 的 workflow 需要把
守卫加到正确的 job 上；对缺 secret 的场景守卫必须落在用 token 的 job 前。
**结论：本任务只交付清单与对比，不执行任何一项。**

### 3.8 PR 协作约定（建议固化）

1. **只 push `origin`（个人 fork）的非 main 分支；绝不 push `upstream`。**
2. **head 分支绝不叫 `main`/`master`**（`block_fork_main_prs` 会直接关 PR）。
3. 分支命名 `<username>/<scope>/<desc>`（仓库 AGENTS.md + `branch_name_check` 的
   SCOPES_RE）：scope ∈ `acp|ci|code|dcode-gha|daytona|deepagents|deepagents-acp|
   deepagents-code|deepagents-talon|deps|deps-dev|docs|evals|examples|harbor|infra|
   langchain-daytona|langchain-modal|langchain-quickjs|langchain-runloop|
   langchain-vercel-sandbox|langsmith-sandbox|modal|quickjs|repo|runloop|sdk|talon|vercel`。
   当前分支 `luokevin87-max/docs/day0-spike-reports` 合规。
4. **PR 标题 Conventional Commits**：type ∈ `feat|fix|docs|style|refactor|perf|test|
   build|ci|chore|revert|release|hotfix`；**scope 必填且 ∈ pr_lint 白名单 28 项**
   （`docs` 是 type 不是 scope；白名单：`acp, ci, code, dcode-gha, daytona, deepagents,
   deepagents-acp, deepagents-code, deepagents-talon, deps, deps-dev, evals, examples,
   harbor, infra, langchain-daytona, langchain-modal, langchain-quickjs,
   langchain-runloop, langchain-vercel-sandbox, langsmith-sandbox, modal, quickjs,
   repo, runloop, sdk, talon, vercel`）；`release`/大写 scope 被禁。
   纯文档 PR 要过 `markdown_file_check`，标题须 `docs(...)` 开头 → 如
   `docs(repo): ...`。
5. 改 `libs/deepagents/**` 的 PR 标题带 `deepagents`（或 `sdk`）scope；改其它包目录
   同理（见 3.4，避免 `ci:allow-scope-mismatch` 之外的红叉）。
6. **lockfile 同步**：任何 `pyproject.toml` 改动必须同提交对应 `uv.lock`
   （`check_lockfiles.yml` + pre-commit `refresh_lockfiles.py`）。本任务零依赖变化。
7. commit 不带 `Co-authored-by` 等 trailer（`pr_lint_trailer.yml` 校验 trailer）。
