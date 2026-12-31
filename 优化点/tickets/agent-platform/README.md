# 智能体平台改造 · 本地 Ticket 索引

- 来源方案：[2026-12-30 从工作流平台升级为智能体平台 L3 修改方案 v0.2](../../docs/archive/2026-12-30-agent-platform-transformation-plan.md)
- 关联调研：[外部运行时与 UX 一手调研](../../docs/research/2026-12-30-agent-platform-runtime-and-ux-research.md)
- 生成日期：2026-12-30（经 `to-tickets` 按曳光弹垂直切片拆解，用户确认粒度与阻塞边并追加画布 pin 智能体一票）
- 基线：代码基线 PR #43（`eec8667f9`）与方案文档 PR #44（`08f5065b`）均已合入 `origin/main`；本地与远端 `main` 同步干净。
- 用户已拍板口径：基线处理 1A（已完成）；模型接入 2A（内网 OpenAI 兼容网关，同意新增 `langchain-openai` 依赖，由票 04 落地并配内置离线演示模型兜底）。
- 说明：共 **10 张票**，按依赖顺序编号（blockers first）；每张票（除 01 前置地基 prefactor/expand 外）均为「存储/接口/真实 UI/测试」垂直闭环切片；沿用本地文件 tracker，**未另行授权不发布到 GitHub Issues**。
- 共享约束：所有票遵守 L3 方案 v0.2 的 3.2–3.6、4.1–4.3、5.4、7.1–7.2、9.1 契约与红线（Python 3.11–3.14、禁 `deepagents_code`/`langgraph_api`、前端零新增 npm 依赖、禁 `deps-scan` 禁词含注释字符串、禁 `dangerouslySetInnerHTML`、单文件 ≤500 行、SSE 禁入 `AuditMiddleware._RULES`、不改 `libs/` 上游源码、执行子代理不自行 `git commit/push/fetch`）。
- 共享文件冻结纪律：票 01 冻结后端 `app.py`/`bootstrap.py`/`store_pg.py`/`audit.py` 与 `ci.yml` 挂载点后不再由后续票修改；票 02 冻结 `main.tsx` 外壳、`platform/types.ts` 与导航 helper 后，后续前端票只往各自模块目录增量开发，API 函数与新类型就近放在本模块专属 `api-<domain>.ts` / 模块类型文件中，不改共享 `types.ts` 尾部，保证并行票文件零重叠、每 PR 独立 CI 全绿。`langchain-openai` 的 `pyproject.toml`/`uv.lock` 变更随票 04 同包提交（沿用票 21 PR #40 同包加依赖先例；若提交前 `pr_lint`/`release` 范围规则提示冲突，则由主会话拆为先行独立依赖小 PR）。

| # | Ticket | Blocked by | Status |
| --- | --- | --- | --- |
| 01 | [01: 契约冻结、设计器等价拆分与公共底座骨架](issues/01-contract-foundation-and-sse-skeleton.md) | None (can start immediately) | completed |
| 02 | [02: 平台外壳、智能体草稿管理与首个端到端链路](issues/02-platform-shell-and-agent-drafts.md) | 01 (契约冻结、设计器等价拆分与公共底座骨架) | completed |
| 03 | [03: 工具与技能中心及智能体挂载绑定](issues/03-tools-skills-center-and-bindings.md) | 02 (平台外壳、智能体草稿管理与首个端到端链路) | completed |
| 04 | [04: 内网模型网关接入、图工厂与单智能体流式对话工作台](issues/04-model-gateway-and-agent-chat.md) | 03 (工具与技能中心及智能体挂载绑定) | completed |
| 05 | [05: 人工审批中断与原子恢复（HITL）及治理中心智能体待办](issues/05-hitl-approval-resume-and-governance.md) | 04 (内网模型网关接入、图工厂与单智能体流式对话工作台) | completed |
| 06 | [06: 三级记忆中心（会话 / 个人 / 场景）与人工维护](issues/06-three-tier-memory-center.md) | 04 (内网模型网关接入、图工厂与单智能体流式对话工作台) | completed |
| 07 | [07: 智能体发布上线（六闸门与 Git 载体）与版本 pin](issues/07-agent-publish-gates-git-pin.md) | 04 (内网模型网关接入、图工厂与单智能体流式对话工作台) | completed |
| 08 | [08: 多智能体委派编排（主管与成员）与子代理委派可视化](issues/08-supervisor-delegation-orchestration.md) | 07 (智能体发布上线（六闸门与 Git 载体）与版本 pin) | completed |
| 09 | [09: 流程画布 AI 节点绑定已发布智能体版本 pin](issues/09-canvas-agent-version-pin.md) | 07 (智能体发布上线（六闸门与 Git 载体）与版本 pin) | completed |
| 10 | [10: 全链路真接口联调收口、平台端到端 E2E 与生产门禁验收](issues/10-integration-e2e-and-production-gates.md) | 05, 06, 08, 09 | completed |

## 并行波次（frontier 调度）

1. **波次 1**：票 01（单独串行先行，合入主干）。
2. **波次 2**：票 02（单独串行，切换平台外壳与 `main.tsx`，同 PR 带旧 E2E 导航适配）。
3. **波次 3**：票 03。
4. **波次 4**：票 04。
5. **波次 5（多 Worktree 并行）**：票 05、票 06、票 07 三路并行（文件零重叠）。
6. **波次 6**：票 07 一合入，票 08 与票 09 即可开工（只被 07 阻塞，可与未完成的 05、06 并行；08 与 09 分处委派编辑与画布配置域，互不重叠）。
7. **波次 7**：票 05、06、08、09 全部合入后，执行票 10 收口并完成第 1 期总验收。

## 收口状态（2026-12-31）

- 10/10 票均已合入个人 fork `main`；L3 方案已归档至 [docs/archive/2026-12-30-agent-platform-transformation-plan.md](../../docs/archive/2026-12-30-agent-platform-transformation-plan.md)。
- 收口记录：票 08 PR #53、票 09 PR #52、票 10 PR #54；票 01–07 对应 PR #45–#51。
- 最终门禁与实测指标见 `examples/workflow-platform/docs/production-runbook.md` 第 8–12 节与 `examples/workflow-platform/benchmarks/agent-platform-perf.json`。
