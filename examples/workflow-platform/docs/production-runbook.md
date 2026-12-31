# Workflow Platform 生产部署与硬化运行手册

本文覆盖票 22 的 D1 审计、D2 超时与取消穿透、D3 负载基线、D4 单副本健康检查自动拉起、重启恢复矩阵、RBAC 以及三个中文业务模板的操作手册。

## 1. 单副本与单 worker 部署边界 (D4)

生产单副本模式保持 **1 个副本 + 每个实例 1 个 uvicorn worker (`--workers 1`)** + `single_instance_lock=True`:

1. **单实例 session advisory lock (仅 `single_instance_lock=True` 且为 PostgresStorage 时获取)**: lifespan 启动时在专用持久连接上执行 `pg_try_advisory_lock(hashtextextended(key, 0))`, key 为 `workflow_platform:single_instance:<dbname>`。锁在整个 lifespan 持有, 退出时先 `pg_advisory_unlock` 再关闭该专用连接。
2. **抢不到锁立即拒绝启动**: `single_instance_lock=True` 时第二个同库实例或 `--workers 2` 启动直接抛出 `RuntimeError` (错误信息含 `advisory lock`), **不会扫描也不会修改任何 run 行**。
3. **`single_instance_lock` 两种模式的明确语义** (`PlatformSettings` 字段默认 `False`):
   - `False` (默认): 面向开发/测试以及显式多实例共享同一数据库的用法。启动时**不抢 advisory lock、不执行破坏性孤儿 `running`/`pending` reconcile**, 只执行按时间租约原子回收的 `reap_stale_interrupts(lease_seconds=...)`; 并发 resume 依赖存储层原子 `claim_interrupt` 与租约互斥 (票 18 语义, `test_postgres_atomic_leases_live.py` 默认配置下 2 passed 不受影响)。
   - `True` (单副本生产): 在 PostgresStorage 上先抢 advisory lock, 再执行 `reap_stale_interrupts` 和 `reconcile_runs_on_startup` (孤儿 `running`/`pending` 及缺失 checkpoint 的恢复清理)。
   - 若强行多实例部署, 必须把 `single_instance_lock=False`, 并自行承担「不做启动孤儿 running 集中清理, 卡死 run 只能按租约/人工或健康治理处理」的边界; 绝不能一边多开一边开破坏性 reconcile。
4. **进程内任务与订阅表**: `WorkflowRunManager` / `DynamicRunManager` 的后台 asyncio task 句柄和 SSE subscriber queue 都在单个进程内存中, 因此生产路径仍需 1 副本 + 1 worker。
5. **内存存储**: 使用 `InMemoryStorage` 时不加跨进程锁; 单测若显式传 `single_instance_lock=True` 可单独测试 reconcile 逻辑。

### 环境变量配置与 `from_env()` 生效路径

- **模块级 `app` 与程序化 `create_app()` 的区别**: `workflow_platform/server/app.py` 底部模块实例为 `app = create_app(PlatformSettings.from_env())`, 供 `uvicorn workflow_platform.server.app:app` (即 compose 启动命令) 使用; 程序化调用 `create_app(settings=None)` 内部仍为 `cfg = settings or PlatformSettings()`, **故意不读环境变量**, 避免测试环境或宿主 shell 中残留的 `DATABASE_URL` 污染离线单测/调用方默认值。
- `PlatformSettings.from_env()` 读取的环境变量 (同名 `WORKFLOW_PLATFORM_` 前缀变量作为后备):
  - `DATABASE_URL` (或 `WORKFLOW_PLATFORM_DATABASE_URL`): Postgres DSN; 未配置时 `database_url=None` 走内存。
  - `CHECKPOINTER_MODE` (或 `WORKFLOW_PLATFORM_CHECKPOINTER_MODE`): `"postgres"` 或 `"memory"`; 未设置时, 有 `database_url` 默认 `"postgres"`, 否则 `"memory"`。
  - `SINGLE_INSTANCE_LOCK` (或 `WORKFLOW_PLATFORM_SINGLE_INSTANCE_LOCK`): 未设置时默认 `bool(database_url)` (即 `from_env` 配了数据库默认开单实例锁); 设置时 `1/true/yes/on` (不区分大小写) 为 True, 其他非空值为 False。
- `tests/integration_tests/test_compose_runtime_live.py` 已用真实 `python -m uvicorn workflow_platform.server.app:app` 子进程验证 env 落 Postgres、审计可查以及第二个同 env uvicorn 进程非零退出。

### 启动与关闭顺序

`server/hardening_bootstrap.py` 封装了 lifespan 顺序, 异常退出由 `AsyncExitStack` 按 LIFO 清理:

1. `active_storage.init()` 后**立即** `push_async_callback(active_storage.close)`。
2. 当 `isinstance(active_storage, PostgresStorage) and settings.single_instance_lock` 时获取 `SingleInstanceLock` 并立即注册 `release`。
3. 初始化 checkpointer (显式 `checkpointer` 参数优先; `checkpointer_mode="postgres"` 时创建 `AsyncPostgresSaver` 并 `setup()`, 否则 `MemorySaver`)。
4. `reap_stale_interrupts` 回收租约过期项; 随后仅当 `settings.single_instance_lock=True` 时执行 `reconcile_runs_on_startup(storage, checkpointer)`。
5. 初始化 `AuditStore` 并注册 `close` (位于 storage close 之前执行), 最后创建 runner 与动态管理器。

### 健康检查与自动拉起配置

健康检查端点为 `GET /api/v1/health`, 正常返回 `200` 与 `{"status": "ok"}`。参考配置 `deploy/docker-compose.single.yml` 包含:

- `deploy.replicas: 1` 与 `--workers 1` (标准 Compose spec 的副本约束字段在 `deploy.replicas`, 不添加非标准顶层 `replicas` 键);
- `restart: unless-stopped` (容器退出或宿主机重启后 Docker 自动拉起);
- `healthcheck` 使用 `python -c` 调标准库 `urllib.request` 请求 `/api/v1/health` (不假设 slim 镜像自带 curl), `interval: 10s`、`timeout: 3s`、`retries: 3`、`start_period: 20s`;
- `environment` 显式设置 `CHECKPOINTER_MODE: "postgres"`、`SINGLE_INSTANCE_LOCK: "true"`、`DATABASE_URL: ${DATABASE_URL:?DATABASE_URL must be set to a postgresql:// DSN}` —— 使用 Compose `:?` 必填非空插值, 未设置或为空字符串时 `docker compose config` 直接报错, **不会静默退化为内存存储**。

示例假设已有预构建镜像 `deepagents-workflow-platform:local`, 实际部署替换 `image` 或补充 `build` 段。Docker Compose 在非 swarm 模式下 `deploy.replicas` 主要作为声明约束, 启动时还应通过 `docker compose up -d --scale workflow-platform=1` 保证不扩容。systemd 部署等价配置: `ExecStart=<venv>/bin/python -m uvicorn workflow_platform.server.app:app --host 0.0.0.0 --port 8000 --workers 1` 配合环境变量 `DATABASE_URL`/`CHECKPOINTER_MODE=postgres`/`SINGLE_INSTANCE_LOCK=true` 与 `Restart=always`、`RestartSec=3`。

注意: 若进程崩溃退出, Docker/systemd 拉起的新进程在旧进程连接完全断开后获得 advisory lock (Postgres session 锁随连接断开自动释放); 若短暂重叠, 新实例第一次抢锁失败退出, 由 `restart` 策略下次重试直至成功。

Docker Compose 非 Swarm 模式下, `restart: unless-stopped` 在容器主进程退出或崩溃时自动拉起容器, `healthcheck` 提供健康状态探针与编排依赖 (`depends_on` 条件) 门控; 若进程卡死但主进程未退出, `healthcheck` 只会把容器标为 unhealthy 而不会自行杀死容器, 需配合外部监控重启策略处理。

## 2. 启动恢复语义矩阵 (D2 / 重启)

`reconcile_runs_on_startup` 只在 `settings.single_instance_lock=True` 时被启动流程调用 (生产 Postgres 下此时必定已持有单实例 advisory lock), 它扫描 `running`、`pending` 及带 open interrupt 的 `interrupted` 记录, 逐个检查 open interrupt (`pending` 或 `resuming`, 按 `created_at, interrupt_id` 稳定排序) 并通过公开 `checkpointer.aget_tuple({"configurable": {"thread_id": ...}})` 核实 checkpoint:

| 重启前状态 | Open interrupt | Checkpoint | 重启后处理 |
| --- | --- | --- | --- |
| 普通 `interrupted` + 全部 `pending` | 有 | 存在 | 保持 `interrupted` 原状, 不额外写同步事件, 可直接 resume |
| `running` / `pending` 或含 `resuming` 租约 | 有 | 存在 | 回收 `resuming` 租约为 `pending` (清空租约时间), run 回 `interrupted`, 写 `run.status_synced` 事件, `node_states` 仅更新已有节点 key, 审批节点标 `waiting` |
| 动态启动审批 (`approval_kind=workflow_launch`) | 有 | 无需 LangGraph checkpoint (外部启动审批) | 可恢复为 `interrupted`; `node_states` 不注入伪节点 `workflow_launch`; resume 可继续批准或驳回 |
| 任意 | 有 (非纯启动审批) | 不存在 (如 MemorySaver 重启) | 标 `failed`, `error` 含 `checkpoint_missing`, 写 `finished_at` 与 `run.failed` 事件, 剩余 open interrupt 作废为 `cancelled`, `node_states` 中 running/pending/waiting 节点标 `failed` |
| `running` / `pending` (含动态 running) | 无 | 不适用 | 标 `failed`, `error` 含 `interrupted_by_restart`, 写 `finished_at` 与可回放 `run.failed` 事件, 绝不自动重跑副作用 |

所有失败原因和恢复事件都通过 `storage.append_event` 落库, 客户端可通过 `GET /api/v1/runs/{id}/stream` (`Last-Event-ID: 0`) 回放。

## 3. D2 超时与取消边界

- `AgentTemplate.run` 与 `ToolDefinition.run` 通过 `inspect.iscoroutinefunction` 区分执行体: 协程 runner 直接 await; 同步 `def` runner 一律放入 `asyncio.to_thread`, 不再阻塞 FastAPI/uvicorn 事件循环 (并发 `/api/v1/health` 与兄弟请求不受影响)。
- 编译器对每个节点用 `asyncio.wait_for(..., timeout=timeout_seconds)` 限时: `node.config.timeout_seconds` 优先, 其次工具/Agent 定义的 `timeout_seconds`。超时节点失败并进入 `run.failed`。
- **不可强杀线程**: Python 无法安全终止正在执行的 OS 线程。若同步 runner 内部是阻塞 socket/HTTP 调用, `wait_for` 超时或 cancel 只会取消 asyncio 侧等待, 工作线程仍占资源直到下游调用自行返回。因此同步工具/HTTP client 必须配置自身 connect/read timeout (且小于业务可容忍时限), 不能仅靠节点 `timeout_seconds` 释放底层连接。协程 `asyncio.sleep`/可取消异步 IO 则会立即收到 `CancelledError` 退出。
- **默认 executor 共享边界**: `asyncio.to_thread` 使用的是进程默认 `ThreadPoolExecutor` (10 核机默认上限 `min(32, cpu_count + 4) = 14` 个线程), 它同时承载存储层 (`PostgresStorage` / `AuditStore`) 卸载的同步 SQL 查询。若大量同步阻塞工具因下游卡死长期占满这 14 个线程, 存储 SQL 与审计写入也会排队等待线程。因此同步工具必须配置下游 connect/read timeout 并保证小于业务可容忍时限, 必要时为存储或工具配置独立 executor。
- **运行中取消**: `POST /api/v1/runs/{id}/cancel` 原子取消 pending/resuming interrupt、写终态 `cancelled` 并持久化广播恰好一次 `run.cancelled` SSE 事件, 同时取消后台 task (最多等待约 2s), 实测响应与状态收敛远小于 5s 上限。
- **挂起态取消**: `interrupted` run 取消后所有 pending/resuming interrupt 变为 `cancelled`, 之后 resume 返回 `409`, SSE 回放可见 `run.cancelled`。终态 (`succeeded`/`failed`) 重复取消返回 `409`, 已 `cancelled` 重复取消幂等返回 `200`。

## 4. D3 真实负载基线

### 实测环境与口径

- 硬件: Apple M4 / 10 核 / 25769803776 bytes (24 GiB) / macOS 27.3。
- 校准说明: Day-0 00 报告无硬件规格, 本次按子计划默认阈值 API P95 <= 500ms、SSE P95 <= 1s 校准, 错误率必须为 0, 不允许 409 乐观锁样本充数。
- Postgres: `PostgreSQL 16.16 on aarch64-unknown-linux-musl, compiled by gcc (Alpine 15.2.0) 15.2.0, 64-bit`, 服务端 `max_connections=100`, uvicorn workers=`1`, Python `3.12.13`, uvicorn `0.58.0`。
- 报告文件: `benchmarks/d3-load-baseline.json` (git_sha 与 timestamp 见下方自动同步结果段)。
- 连接优化: `PostgresStorage` (含 approvals mixin) 支持可选共享 `psycopg_pool.ConnectionPool` (`PostgresStorage(dsn, use_pool=True)` 开启, 构造默认 False 保持直连兼容既有 mock 单测, `close()` 关闭池且幂等), 池与 `AuditStore` 连接池均配置 `check=ConnectionPool.check_connection` (借出前检查连接存活, PG 重启后自动重连)。生产启动装配 `server/hardening_bootstrap.py` 在由 settings 创建 `PostgresStorage` 时显式使用 `use_pool=True` (与 compose 生产部署和压测服务 `scripts/load_server.py` 一致; 测试若需非池直连或自定义 storage 可显式传入 `create_app(storage=PostgresStorage(dsn, use_pool=False))`), 消除高并发下每条 SQL 新建 TCP 连接导致的 macOS 临时端口 (49152-65535, 16k) TIME_WAIT 耗尽。`AuditStore` 独立使用 min 6 / max 20 池并开启 `autocommit=True`, `close()` 后 `init/record/list_events` (含 InMemory 模式) 统一抛 `RuntimeError`。SSE 空闲心跳间隔设为 0.5s (过短的 0.05s 会让每条挂起 SSE 每 50ms 触发 `list_events`+`get_run` 轮询风暴), 实时事件通过内存队列立即推送不受心跳影响。
- API 并发参数: 10 个并发 PUT worker (每个固定独立 `workflow_id` 并维护递增 `expected_revision`, 记录 `expected_revision` 更新自响应 revision) + 5 个并发 GET `/interrupts` worker。并发状态: 先启动 20 个审批挂起 run (确认 20 个 pending interrupt), 再启动 20 个 `load_hold_tool` (`asyncio.sleep(120)` 可控慢节点, 纯离线无 LLM) 保持 `running` 的 run。压测前 API 检查 `20` running / `20` pending; 测量中每 1.5s 直连 DB 单查询周期抽样 (明细条数见 JSON `mid_window_samples`) 全部为 20 running + 20 pending (`mid_window_state_ok=True`)。
- SSE 测量口径: 订阅前查询 `max(seq)` 作为 `Last-Event-ID` 水位线 (排除历史回放, 仅统计订阅建立后实时帧; 收到首帧/心跳确认订阅已建立后才触发 resume)。全部 40 个额外审批 run 的 SSE 连接并发订阅, 每个 run 的 resume 请求由独立并发 task 在各自首块就绪后按 0.12s 间隔错峰触发, SSE 读取协程全程持续读流不阻塞等待 `/resume` 响应 (因为 `/resume` 同步等待图执行结束才返回, 若在读取循环内 await 它会把已推送帧积压在 socket 里并误算成推送延迟), 触发节奏与 API 负载窗口重叠。延迟 = 客户端收到以空行分隔的 SSE block 本地时刻 - envelope `data.ts` (UTC ISO8601, 在 DB 事务提交前生成, 因此包含事务提交与推送耗时)。压测后终止 uvicorn 子进程并清理本前缀 run/draft/audit 数据, 不残留后台服务。

<!-- D3_BASELINE_START -->
### 实测结果 (全部达标: pass = true)

| 指标 | 样本数 | P50 (ms) | P95 (ms) | P99 (ms) | Max (ms) | 错误率 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| PUT /api/v1/workflows/{id}/draft | 2558 | 22.006 | 134.296 | 333.639 | 1005.753 | 0.00% |
| GET /api/v1/interrupts?status=pending | 639 | 36.952 | 299.932 | 512.120 | 734.684 | 0.00% |
| SSE 实时业务帧延迟 | 280 | 7.128 | 12.679 | 16.992 | 17.331 | 0.00% |

- 报告文件 `benchmarks/d3-load-baseline.json` (git_sha `b8ad08057ad38ffcd970e35713dcfaa5a9c3b72b` (短 sha `b8ad08057ad3`), timestamp `2026-12-30T01:20:54.502532+00:00`)。
- HTTP 状态分布 `{"200": 3197}` (PUT 与 GET 合计非 2xx 计数 0), 409 计数 0。
- SSE 样本 `280` 帧, 事件类型分布 `{"run.resumed": 40, "node.completed": 120, "node.started": 80, "run.completed": 40}`。 SSE max 为 `17.331` ms, SSE P95 为 `12.679` ms (阈值 1000 ms)。
<!-- D3_BASELINE_END -->

### 复现步骤

```bash
cd examples/workflow-platform
# 确保 workflow_load_test 存在且为本机压测专用库; 脚本拒绝连接其他库名
env -u PYTHONPATH .venv/bin/python scripts/load_baseline.py \
  --dsn postgresql://postgres:postgres@127.0.0.1:55432/workflow_load_test \
  --out benchmarks/d3-load-baseline.json
```

可选参数 `--window-seconds` (默认最小 10s API 窗口) 与 `--sse-runs` (默认 40)。当 `--out` 为默认 `benchmarks/d3-load-baseline.json` (或 CLI 未传 `--no-update-runbook`) 时, 脚本跑完会自动把上方 `D3_BASELINE` 标记区间内的表格、HTTP 状态计数、SSE max、git_sha 与 timestamp 从报告 JSON 重新渲染写回本文档, 杜绝手抄笔误。已有 JSON 时也可离线同步: `env -u PYTHONPATH .venv/bin/python scripts/load_baseline.py --update-runbook-only`。一致性单测 `tests/unit_tests/test_runbook_consistency.py` 用同一渲染函数断言 runbook 标记区间与 JSON 渲染结果完全相等。通过 pytest 触发方式:

```bash
env -u PYTHONPATH WORKFLOW_RUN_LOAD_BASELINE=1 .venv/bin/python -m pytest -q -p no:xdist \
  tests/integration_tests/test_load_baseline_live.py
```

## 5. 三个中文模板业务操作手册

统一模板目录接口:

- `GET /api/v1/templates`: 返回 `{"templates": [...]}` (含 `title`、`description`/`description_zh`、`branch_rules_zh`、`operation_guide_zh`、`input_fields`、`ir`)。
- `GET /api/v1/templates/{key}`: `key` 支持 `invoice_approval`、`contract_clause_review`、`expense_reimbursement` (按 key 或 `workflow_id` 匹配), 返回 IR 与元数据; 原有固定端点 `/templates/invoice`、`/templates/condition`、`/templates/approval`、`/templates/parallel` 响应保持 100% 不变。
- `GET /api/v1/business-templates`: 委托同一 `builtin_business_templates()` 目录。
- 前端工作台「模板」下拉 `data-testid="wf.template.select"` 保留原 4 个 option value 不变, 新增「合同条款复核」与「费用报销审批」选项; 选择后画布经现有 `applyTemplateToCanvas` (`resetHistoryFor` + `setInitialCanvas` + `canvasKey`) 加载对应 IR, 下方 `data-testid="wf.template.guide"` 展示中文操作说明。目录请求失败或 mock 未覆盖时静默使用内置 fallback, 不影响画布渲染。
- **试运行动态输入表单**: 画布下方试运行输入框按当前 IR `input_schema.properties` 动态渲染 (标签取 `title` 或字段名, 必填星标看 `input_schema.required`), `data-testid` 统一为 `wf.input.<field>` (发票模板仍为 `wf.input.invoice_no`/`wf.input.amount` 并新增可编辑 `wf.input.seller`; 合同为 `wf.input.contract_no`/`wf.input.amount`/`wf.input.seller`; 报销为 `wf.input.expense_no`/`wf.input.amount`/`wf.input.applicant`)。提交 `input` 只包含当前 IR `input_schema` 声明的字段, number/integer 转数值, 任一 required 字段为空时前端拦截并提示中文标签 (错误显示在 `wf.run.error`), 不再硬编码提交 `invoice_no` 导致 422。

### 5.1 发票审核 (`invoice_approval`)

- **入口路径**: 工作台顶部模板下拉选「发票人工审批（含通过/驳回）」或点「加载发票审批模板」, 或 API 直接用 `workflow_id="invoice_approval"` 草稿/试运行。
- **字段示例**: 填写 `invoice_no="INV-2026-001"` (发票号码), `amount=80000` (金额), `seller="示例供应商"` (销售方, 元数据标为必填, 试运行表单可直接编辑); 为保持旧模板 `ir_sha256` 不变, 底层 `INVOICE_APPROVAL_TEMPLATE_IR` 未改动。
- **阈值与角色**: `amount >= 50000` 进入 `finance_lead` (财务主管) 审批, `amount < 50000` 走 default 免审分支 (`auto_summary`)。
- **结果含义与防错**: 审批结果与汇总说明在 `approved_summary`/`rejected_summary`/`auto_summary` 对应汇总节点 output (`result=approved`/`rejected`/`auto_approved` 及 `decision`/`comment`, 见 `node_states` 中该节点 output); 最终 run 的 end output 字段为 `invoice_no`/`amount`/`verified`/`branch` (不含 `result`), 审批结论请按 `branch` 或汇总节点 output 读取。`invoice_no` 以 `INVALID` 开头使 `verified=false`, 但免审判断仅按金额阈值 (`< 5 万` 仍免审), 如需查验异常强制审批可使用合同/报销模板同类 OR 条件规则或另发新版本发票流程。

### 5.2 合同条款复核 (`contract_clause_review`)

- **入口路径**: 下拉选择「合同条款复核」(`option value="contract_clause_review"`), 或 `GET /api/v1/templates/contract_clause_review` 获取 IR。
- **字段示例**: `contract_no="HT-2026-001"`, `amount=5000`, `seller="华东供应商"`。
- **分支规则**: 高优先分支 `high` 条件为 `amount >= 100000` **或** `compliant == false` (`combinator: "or"`, 左值分别引用 `extract_contract.amount` 与 `check_contract.compliant`, 均为合法支配上游)。`contract_no` 以 `RISK` 开头时 checker 返回 `compliant=false`。
- **审批角色与结果**: 总经理 `general_manager` 复核; 免审输出 `result="auto_approved"`、`decision="approve"` 与自动通过说明, 审批后输出 `result="approved"` 或 `"rejected"` 及真实 `decision`、`comment` (各自独立 end 节点保证支配作用域合法, `validate_workflow` 与 `compile_workflow` 全过)。
- **防错提示**: 低额如 `contract_no="RISK-1", amount=5000` **必须进入审批**而非免审, 已通过单元测试覆盖。`clause_summary` 由提取器真实返回并与 schema 对齐。

### 5.3 费用报销审批 (`expense_reimbursement`)

- **入口路径**: 下拉选择「费用报销审批」(`option value="expense_reimbursement"`), 或 `GET /api/v1/templates/expense_reimbursement`。
- **字段示例**: `expense_no="BX-2026-001"`, `amount=8000`, `applicant="张三"`。
- **分支规则**: 高优先分支条件为 `amount >= 10000` **或** `verified == false` (`or` 组合)。`expense_no` 以 `INVALID` 开头时 checker 返回 `verified=false`。
- **审批角色与结果**: 部门经理 `dept_manager` 审批; 低额且 `verified=true` 自动通过 (`auto_approved`), 审批输出 `approved`/`rejected` 并保留 `decision`/`comment`。提取器输出 `category` 与声明 schema 一致。
- **防错提示**: 低额票据无效不会免审; 提交前确认报销单号与实际票据一致。

## 6. 审计 (D1) 与 RBAC

### 审计动作与字段契约

审计中间件 `AuditMiddleware` 只拦截以下 6 类路由的正常完成响应, SSE/GET 透传不缓冲:

- `draft.create` (`POST /api/v1/workflows`), `draft.save` (`PUT /api/v1/workflows/{id}/draft`), `workflow.publish` (`POST /api/v1/workflows/{id}/publish`)
- `approval.resume` (`POST /api/v1/runs/{id}/interrupts/{iid}/resume`), `run.cancel` (`POST /api/v1/runs/{id}/cancel`)
- `dynamic.register` (`POST /api/v1/dynamic-workflows`)

约束规则:

- **只记 2xx 成功结果**: `status >= 300` (含 307/308 重定向) 及 4xx/5xx 一律不记成功审计; 业务返回 `idempotent: true` 的重复发布/重复 resume 不重复记。
- 记录 `actor_id`、ISO 时间 `ts`、对象类型 `target_type` 与 `target_id`、版本 `version` (draft revision、发布 version、动态资产 version; 无显式版本时按 run 的 draft_revision/ir_sha256 推导, 确实无则 null)。审批 `detail` 含 `decision`、限长 `comment` (2000 字)、`interrupt_id`、`approver_role`、`workflow_id`、`run_status`。
- `request_id` 优先取请求头 `X-Request-ID`, 其次 body `request_id`。`detail` 统一经 `mask_sensitive` 递归脱敏, `comment`/`change_note` 截断至 2000 字。
- 审计写入异常在 `_intercept` 捕获并记日志, 绝不改变已发出的业务响应或 SSE。`app.state.audit_store` 未初始化时查询接口返回 `503`。

### AuditStore 顺序与游标

- Postgres 表 `audit_events` 使用 `audit_seq BIGINT GENERATED ALWAYS AS IDENTITY` (通过 `CREATE TABLE IF NOT EXISTS` + `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` 兼容既有表) 提供严格单调顺序; 查询固定 `ORDER BY audit_seq DESC` **最新优先**, 默认 `limit=200` 返回最新 200 条而非最老 200 条。
- 支持 `action`、`target_id`、`actor_id` 过滤与 `before_seq` 游标分页 (下一页传上一页最后一条的 `audit_seq`)。InMemory 实现使用进程内自增 `audit_seq` 提供一致语义。
- 过滤排序对齐索引: `idx_audit_events_action_seq (action, audit_seq DESC)`、`idx_audit_events_target_seq (target_id, audit_seq DESC)`、`idx_audit_events_actor_seq (actor_id, audit_seq DESC)` 及唯一 `idx_audit_events_seq (audit_seq)`; 草稿期 `(target_id, ts)`/`(action, ts)` 索引通过 `DROP INDEX IF EXISTS` 幂等清理, 避免冗余写放大。
- `init()` 在 `asyncio.to_thread` 中打开连接池并建表, 不阻塞 loop; `close()` 设置 `_closed=True` 并关闭池, 之后 `record`/`list_events`/`init` 均抛 `RuntimeError`, **绝不静默重开新池**。

### 审计 RBAC 权限点

- `permissions.py` 新增 `"audit"` 权限: 加入 `ALL_PERMISSIONS` (本地无身份 header 默认模式自动包含), `admin` 角色自动拥有; 新增角色 `auditor` -> `ROLE_PERMISSIONS["auditor"] = frozenset({"audit"})`; 中文标签 `"audit": "审计查询"`。原有 `edit`/`publish`/`run`/`approve` 语义不变。
- 查询接口: `GET /api/v1/audit-events`, 参数 `action`、`target_id`、`actor_id`、`before_seq`、`limit` (1..1000)。
- 普通 `editor`、`viewer`、`finance_lead` 访问返回 `403`; `X-User-Role: admin`、`X-User-Role: auditor`、显式 `X-Permissions: audit` 或无身份 header 本地默认返回 `200`。JWT 亦可通过 `permissions`/`scope` claim 携带 `audit`。

## 7. 已知边界与跨轨 HITL 最终实现

- **并发 HITL 双层防线 (票 21 最终实现)**: ① 静态预检 `concurrent_hitl_issue` 在脚本登记、run 启动与 `run_workflow` 工具入口拦截常见并发 `task()` 写法 (含别名、`task?.(`、模板 `${}`、`map` 并发、正则干扰等词法形态), 返回 HTTP 400 错误码 `concurrent_hitl_task_unsupported` 及三种回退建议 (改为串行直接 `await task(...)` 顺序派发、使用启动前 phases 与子代理名册一次批准、将敏感写放到固定流程审批节点且子代理只保留只读/幂等工具); ② 运行时硬边界: 本次 run 有效允许子代理名册与 `interrupt_on` 子代理集合相交时, 强制 `max_subagent_concurrency=1` (即使请求 budget 传更大并发), 配合 QuickJS `Semaphore(1)` 与内核 sticky fatal 机制: 首个 HITL task 中断后, 任何仍在排队的 `task()` (包括绕过静态预检的语法写法) 在进入子代理派发前即被中止, 保证 0 未批准副作用。
- **同 thread HITL 恢复 (票 21 最终实现)**: `Command(resume=...)` 携带 `skip_task_cache=True` (state 字段使用 last-write-wins reducer), 由 LangGraph 原生子图 checkpoint 重放恢复前序任务: 已完成子代理不重复执行工具副作用、dispatch ordinal 保持稳定; 恢复前校验 `action_requests` 等长 decisions 与 `allowed_decisions`。非 HITL 名册脚本仍保留 `Promise.all` 并行能力。
- **子代理形态与限额边界 (票 21 最终实现)**: 拒绝 `runnable` (`CompiledSubAgent`) 规格以避免绕过 middleware 与 bound `recursion_limit` 9999, 仅支持声明式 SubAgent 注入 05 护栏; 声明式子代理内部循环由注入的 `ModelCallLimitMiddleware` / `ToolCallLimitMiddleware` 约束, 外层 `recursion_limit` 只约束外层编排图步数; 固定模型 agent 使用有界 `recursion_limit`。
- **跨轨审计核对接口**: `GET /api/v1/audit-events?target_id=<workflow_id_or_run_id>&action=<action>`, 请求头需 `X-User-Role: admin` 或 `X-User-Role: auditor` (或 `X-Permissions: audit`); 返回 `{"events": [...]}` 为 `audit_seq` 降序, 字段含 `actor_id`、`ts`、`action`、`target_type`、`target_id`、`version`、`audit_seq`、`detail`; 无 `audit` 权限返回 403。
- **平台 CI 全流程覆盖**: `e2e-workflow-platform` job 同时运行票 21 跨轨 headless Playwright E2E 与 `workflow_t21` PG 测试 (`test_cross_track_pg_live.py`)、票 22 同一浏览器会话内的三中文模板全流程回归 (`contract_clause_review` 审批通过/驳回/免审、`expense_reimbursement` 无效票据审批、`invoice_approval` 大额财务主管审批及 6 类审计动作与 RBAC 403 断言), 以及 `workflow_t22` 库上的票 22 Postgres 审计/恢复/compose 运行时/原子租约测试 (`test_audit_postgres_live.py`、`test_recovery_postgres_live.py`、`test_compose_runtime_live.py`、`test_postgres_atomic_leases_live.py`, 顺序 `-p no:xdist` 执行)。票 22 前端入口 testid 为 `wf.template.select` (option value `contract_clause_review`、`expense_reimbursement`, 发票业务模板沿用 `invoice_approval`) 与 `wf.template.guide`, 动态试运行输入框 `wf.input.<field>` (合同 `contract_no`/`amount`/`seller`, 报销 `expense_no`/`amount`/`applicant`, 发票 `invoice_no`/`amount`/`seller`)。


## 8. 智能体平台架构契约（票 01–09 收口）

### 8.1 AgentSpec 与草稿/发布双轨状态机

- 智能体配置契约 `AgentSpec` 定义于 `workflow_platform/platform/spec.py`（子模型 `spec_sub.py`）：`agent_id`、`title`、`model`、`system_prompt`、`tools`/`skills` 固定版本 pin、`subagents`（内联或引用已发布版本两种互斥形态，`mode` 固定 `isolated`）、`memory_enabled`/`memory_files`/`scene_memory`、`model_call_run_limit`/`tool_call_run_limit`/`no_progress_threshold`/`budget_ceiling`、`interrupt_on`、`risk_level`/`approval_required`/`eval_status` 与业务/技术负责人。
- **草稿轨**（`/api/v1/agents`）：`POST` 创建 revision 1，`PUT /{id}/draft` 要求 `expected_revision` 乐观锁，冲突返回 409 并携带当前 revision（前端提示草稿已被他人修改并可重新加载）；草稿保存/校验时对工具/技能版本引用、成员委派拓扑（环/深度 ≤2/成员数 ≤16）做静态校验，错误以中文 `issues[{field,message_zh}]` 返回。
- **发布轨**（`POST /{id}/publish`）：运行发布六闸门 `schema`（结构校验）、`owners`（负责人目录核验）、`eval`（高风险生产发布要求 30 天新鲜评测记录，否则只允许灰度）、`approval_flag`（显式上线审批声明）、`runtime_pins`（运行时图与工具/技能/成员版本均已 pin）、`approval_policy`（风险与目标环境发布策略）；任一闸门失败返回 422 `detail.gates`（前端发布弹窗展示中文原因并提供一键切换 `staging` 灰度）；满足条件时直接发布或生成 `agent_publish_approvals` 待办审批。
- **版本**：`agent_versions` 为不可变整数版本（Postgres 事务内 advisory lock 分配 1,2,…，同 `spec_sha256` 幂等），同时写入本地 Git 注册表 YAML 快照与 `runtime_assistants` 投影；已发布版本按 `(agent_id, version)` 冻结解析，后续新版本或草稿修改不影响已 pin 会话/流程/委派引用。
- **版本状态生命周期**：`POST /api/v1/agents/{id}/versions/{v}/status` 仅允许可逆的 `staging|production -> offline` 与 `offline -> staging`，且需 `publish` 权限并匹配操作人 owner 或 admin 角色；禁止通过该接口直接设为 `production`（必须走六闸门与发布审批）、禁止设置或恢复 `deprecated`（废弃不可逆）。画布智能体 pin 校验对不存在/下线/废弃版本或含非空工具审批 `interrupt_on` 的版本给出带 `node_id` 的中文错误。

### 8.2 路由前缀与职责边界

| 路由前缀 | 职责 |
| --- | --- |
| `/api/v1/agents` | 智能体草稿 CRUD、校验、发布六闸门与发布审批、不可变版本查询/状态收口、内部评测回调 |
| `/api/v1/agent-runtime` | 对话线程/运行、SSE 流式事件（`/threads/{id}/runs/stream`、`/runs/{id}/stream`、`/events`）、取消、状态、模型列表与网关状态、assistants 投影 |
| `/api/v1/agent-approvals` | 智能体 HITL 审批列表/详情/决策（原子恢复同一 run） |
| `/api/v1/agent-publish-approvals` | 智能体发布审批待办列表/详情/决策 |
| `/api/v1/agent-tools`、`/api/v1/agent-skills` | HTTP/内置工具不可变版本登记与测试、技能包不可变版本与文件目录 |
| `/api/v1/agent-memory` | 三级记忆中心总览、会话/个人/场景记忆、条目修订与标存疑、轻/重档巩固 |

SSE 长连接路由不进入 `AuditMiddleware._RULES`，既不做响应缓冲审计，也不因响应缓冲导致流式截断；普通 JSON 控制面变更路由按 `workflow_platform/audit.py` 规则记录审计（`agent.create`、`agent.draft.save`、`agent.publish`、`tool.create`/`tool.test`、`skill.save`、`memory.revise`/`memory.mark_suspect`/`memory.consolidate`、`agent.version.status` 等）。

### 8.3 Store 三命名空间与路径映射

平台通过 `workflow_platform/platform/bootstrap.py` 独占持有 `AsyncPostgresStore`（内存模式回退内存 Store），所有虚拟路径映射固定为：

| 命名空间 | Store namespace | 虚拟路径/关键映射 | 说明 |
| --- | --- | --- | --- |
| 技能目录 | `("agent_platform", "skills")` | 虚拟源 `/skills/{skill_id}/v{version}/`；key 为 `/{skill_id}/v{version}/{frontmatter_name}/{rel_file}` | 技能版本不可变，挂载后新版本不影响旧会话 |
| 场景共享记忆 | `("agent_platform", "scene_mem")` | `SceneMemoryStore` 路径 `/memory/scenes/<scene_id>/...`（含 `cases/`、`entries.json`、`playbook.md`、`MEMORY.md`、`inbox/`） | 按 `scene_id` 隔离，防路径穿越 |
| 个人记忆 | `("agent_platform", "user_mem", <user_id>)` | 虚拟文件 `/memories/AGENTS.md` 对应 key `/AGENTS.md`，可扩展 `/memories/<name>`；缺省用户 `local-anonymous` | 仅本人或管理员可读 |

### 8.4 三级记忆模型与权限映射

- **会话记忆**：来自 `agent_threads`/`agent_chat_runs`/`agent_chat_events`，`GET /api/v1/agent-memory/sessions/{thread_id}` 返回标题、消息、todos、中断待办与摘要。
- **个人记忆**：Store 中按 `user_mem_namespace` 按用户隔离的长期文件，`GET /api/v1/agent-memory/users/{user_id}` 返回文件清单与正文；非管理员查询他人个人记忆返回 403/404，管理员（`admin` 角色或本地默认）可查看全部。
- **场景共享记忆**：`GET /api/v1/agent-memory/scenes/{scene_id}` 返回 playbook/索引、条目列表（含状态/修订历史）、运行回放列表、待评 inbox 与预算统计；`POST .../entries/{memory_id}/revise` 与 `.../suspect` 需 `edit` 权限且正文/原因非空（空白返回 422，条目不存在 404），修订/标存疑写审计事件；`POST .../consolidate` 支持 `light`（收尾蒸馏 inbox）与 `heavy`（需 `distill_model`，未配置返回 400）。
- 读取总览 `GET /api/v1/agent-memory/overview` 按调用者可见范围返回树数据（本地默认/管理员可见所有会话与用户；普通用户仅见自己的个人记忆与相关会话）。

### 8.5 共享预算注册表生命周期

- `ctx.budget_registry`（`RunTrackerRegistry`）为单进程内共享实例：图工厂为主管与所有成员/子代理注入 `BudgetGuardMiddleware`，按当前运行 `thread_id` 取同一个 tracker，因此主管与子代理模型调用合并计入同一轮 `total_tokens`/`cost_usd` 预算与护栏限额；`prepare_run_budget` 在运行开始时以 `budget_ceiling` 注册 tracker（预留与超限检查在锁内原子完成），运行终态（完成/失败/取消/中断收敛）在 `finally` 中 `clear_run_budget` 释放，避免跨运行串扰。
- 画布智能体 pin 节点每次执行使用独立临时键 `canvas-pin:{workflow_run_id}:{node_id}:{rand}` 注册预算，并在节点结束（成功/超时/取消/异常）的 `finally` 中清理预算与临时 checkpoint，不污染外层流程运行预算。

## 9. 模型网关配置与状态自检（票 04 / 10）

- **配置项**（均支持 `PLATFORM_` 前缀或标准名，前者优先）：
  - 网关地址 `base_url`：`PLATFORM_OPENAI_BASE_URL` 或 `OPENAI_BASE_URL`（OpenAI 兼容 `/v1` 端点）。
  - 网关密钥 `api_key`：`PLATFORM_OPENAI_API_KEY` 或 `OPENAI_API_KEY`。
  - 默认模型 ID：`PLATFORM_MODEL_ID` 或 `OPENAI_MODEL`（可选；未填时网关模型项使用请求中的模型 ID）。
- **前端配置（管理员）**：平台侧边栏「模型网关」页（`#/model-gateway`，需 `admin` 角色或本地默认全权限身份）可填写网关地址、API Key、默认模型 ID 与其他模型 ID（逗号分隔），支持「保存配置」「测试连接」「清除页面配置」；页面配置持久化到 Store 命名空间 `("agent_platform", "settings")` 的 `model_gateway` 键，保存或清除后立即生效并清空图编译缓存；页面配置优先于环境变量，清除后回退到环境变量或离线模型。配置接口为 `GET/PUT/DELETE /api/v1/agent-runtime/model-gateway/config` 与 `POST /api/v1/agent-runtime/model-gateway/test`（写操作需管理员，接口只返回 `****` + 末 4 位掩码，不返回密钥明文；审计仅记录 `model_gateway.configure` / `model_gateway.reset` 的操作者、HTTP 状态与请求号，不含密钥）。
- **接入方式**：`langchain-openai` 的 `ChatOpenAI(model=..., base_url=..., api_key=SecretStr(...), temperature=0, max_retries=1, timeout=60)` 在运行时解析（`workflow_platform/platform/model_resolver.py`）；环境变量方式的密钥仅以 `SecretStr` 存在于进程内存，不进入草稿/版本快照、审计、SSE 或接口响应；前端配置页保存的密钥持久化于平台 Store 的 `model_gateway` 配置项（仅管理员可改、接口只回掩码、不进入上述其他出口）。工具凭据另由 `credential_ref="env:VAR_NAME"` 在调用时解析并在所有出口脱敏。
- **离线兜底**：`base_url` 与 `api_key` 未同时配置时，`offline-demo` 内置离线演示模型始终可用（确定性流式、工具调用、记忆写入与委派触发），不会发起任何外网请求；配置网关后选择对应模型 ID（或 `openai:<model>`）即切换真实网关调用。未配置密钥的本地/CI 自动化测试全程只使用 `offline-demo`，0 外网调用。
- **状态自检**：`GET /api/v1/agent-runtime/model-gateway/status` 返回 `{configured, mode, label, default_model}`（只含是否配置、模式与模型名，绝不含密钥）；`GET /api/v1/agent-runtime/models` 返回下拉模型列表与 `gateway_configured` 标记；对话工作台顶部徽标展示「模型网关：已连接网关 / 内置离线演示模型」。自检示例:
  - `curl -s "$API_BASE/api/v1/agent-runtime/model-gateway/status"`
  - `curl -s "$API_BASE/api/v1/agent-runtime/models"`
- **网关冒烟（有凭证环境执行）**：配置上述环境变量后调用状态/模型接口确认 `configured=true, mode="gateway"`，再创建 `model=<网关模型ID>` 的智能体并发起一次流式对话验证真实网关返回；无凭证环境不执行该项并保持离线测试全绿。

## 10. 安全红线与零泄漏复验（票 03 / 05 / 06 / 10）

- **凭据零明文**：HTTP 工具凭据只允许 `credential_ref="env:VAR_NAME"`，运行时注入请求头并在工具响应、SSE 全量文本与错误消息中脱敏为 `***`；Postgres `tool_definitions`/`agent_versions`/`agent_drafts`/`agent_chat_events`/`audit_events` 导出文本中不出现秘密明文。
- **SSRF 与出站护栏**：HTTP 工具仅允许 `http/https`，拒绝云元数据/链路本地/组播/未授权回环（`PLATFORM_TOOL_ALLOW_HOSTS` 显式白名单，如 `127.0.0.1,localhost`）、`file://`/`ftp://` 与 URL userinfo；严格禁止跟随 3xx 重定向（不产生二次请求），响应体上限 2MB、超时 ≤60 秒。
- **权限与隔离**：个人记忆仅本人或管理员可读（非本人 403/404）；HITL 审批按角色匹配与 `approve` 权限过滤，审批写操作需 `approve`；只读 viewer 无 `edit` 时前端管理按钮禁用且后端返回 403；智能体版本状态接口仅 owner/admin 可调用。
- **SSE 与前端注入**：SSE 路由不在审计规则表且跨 chunk 实时到达不被缓冲；前端源码（非测试文件）不存在 `dangerouslySetInnerHTML` 注入点。复验命令：
  - `WORKFLOW_PLATFORM_TEST_PG_DSN=... pytest -q -p no:xdist tests/integration_tests/test_agent_platform_smoke_live_security.py`（凭据/SSRF/提前重定向/记忆越权/SSE 实时与审计规则/网关密钥不泄漏/无 `dangerouslySetInnerHTML` 断言，0 skip）。

## 11. 智能体平台小负载性能预算（票 10）

### 11.1 口径与复现步骤

- 口径与方案 7.2 / 票 22 一致：真实 Postgres（Docker PostgreSQL 16）+ 单 uvicorn worker；**20 个挂起智能体审批 + 20 个并发对话运行窗口**（`慢速` 流式模式，读流协程全程持续 drain）；窗口内重复抽样 `PUT /api/v1/agents/{id}/draft`、`GET /api/v1/agents` 与 `GET /api/v1/health`；SSE 推送延迟以事件持久化时间戳到客户端收帧时间计算（毫秒）；除刻意构造的过期 revision 409 探针外，HTTP 非 2xx 错误率为 0。
- 复现：
  1. `.venv/bin/python scripts/agent_platform_perf.py --dsn postgresql://postgres:postgres@127.0.0.1:55432/workflow_agent_perf`
  2. 脚本自动创建/使用专用库 `workflow_agent_perf`，启动 `uvicorn workflow_platform.server.app:app --workers 1 --port <free>`，生成/更新报告 `benchmarks/agent-platform-perf.json` 并在结束时清理压测数据；退出码 0 表示全部阈值通过。

### 11.2 实测环境与样本配置

- 机器：macOS 27.3 arm64（Apple Silicon，10 核 CPU），Python 3.12.13。
- 数据库：本机 Docker PostgreSQL 16.16（`127.0.0.1:55432`，专用库 `workflow_agent_perf`）。
- 服务：单 uvicorn worker（`--workers 1`），`offline-demo` 模型。
- 样本配置：挂起审批 20 个、并发慢速 SSE 对话 20 条、预热 1.0 秒、测量窗口 6.0 秒，草稿 PUT 并发 3、智能体列表 GET 并发 3、健康检查间隔 50ms；总计耗时 8.65 秒；`http_status_counts = {"200": 2752}`，刻意 409 探针状态码 409（不计入错误率），非预期 HTTP 错误 0。

### 11.3 实测结果（全部达标）

| 指标 | 样本数 | P50 (ms) | P95 (ms) | P99 (ms) | Max (ms) | 预算 P95 | 错误数 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 智能体草稿 `PUT /api/v1/agents/{id}/draft` | 1835 | 9.273 | 14.396 | 18.091 | 57.492 | ≤ 500 ms | 0 |
| 智能体列表 `GET /api/v1/agents` | 802 | 21.672 | 29.334 | 37.137 | 66.703 | ≤ 500 ms | 0 |
| 健康检查 `GET /api/v1/health` | 115 | 1.648 | 3.066 | 4.209 | 8.221 | ≤ 200 ms | 0 |
| SSE 实时推送帧（20 并发流，持续 drain） | 579 | 4.274 | 7.127 | 10.232 | 12.613 | ≤ 1000 ms | 0 |

- 报告文件：`examples/workflow-platform/benchmarks/agent-platform-perf.json`（`pass = true`，全部检查项通过）。SSE 帧包含 `message.delta`、`message.completed`、`memory.usage`、`run.completed` 等事件，20 条并发流全部完成且流错误 0。

## 12. 智能体平台验证门禁清单（票 10）

- 后端静态检查：`make lint`（`ruff check` + `ruff format --diff` + `ty check workflow_platform`）。
- 离线单测：`make test COV_ARGS= PYTEST_EXTRA="-q"`（门禁基线 618 passed，0 failed）。
- 前端：`cd web && npm run typecheck && npm run test:unit && npm run build`（51 个测试文件 / 223 用例通过，含 deps-scan 与 `dangerouslySetInnerHTML` 检查）。
- 真实 Postgres 平台测试（CI step 1 等价）：`WORKFLOW_PLATFORM_TEST_PG_DSN=...pytest -q -p no:xdist tests/integration_tests/ -k "agent_platform_smoke_live or agent_runtime_pg_live or agent_registry_pg_live"`（31 passed；唯一 skip 为仅在 `workflow_t21` 运行的 `test_cross_track_pg_live.py`；含跨模块契约与安全零泄漏文件）。
- 真实 Chromium 平台 E2E（CI step 2 模式，`WORKFLOW_PLATFORM_REQUIRE_E2E=1` 且不设 PG DSN，自动探测 CI `5432` 或本地 `55432` 真实 Postgres）：`pytest -q -p no:xdist tests/integration_tests/ -k "agent_platform_e2e or agent_e2e_smoke"`（9 passed：5 条 `agent_platform_e2e` 新链路 + 4 条既有 smoke 链路）。
- 旧平台硬化回归（真实 Postgres）：`test_audit_postgres_live.py`、`test_recovery_postgres_live.py`、`test_compose_runtime_live.py`、`test_postgres_atomic_leases_live.py`（11 passed）。
- 跨轨 E2E 与 PG：`WORKFLOW_PLATFORM_REQUIRE_E2E=1 WORKFLOW_PLATFORM_TEST_PG_DSN=...workflow_t21 pytest -q -p no:xdist tests/integration_tests/test_cross_track_e2e.py tests/integration_tests/test_cross_track_pg_live.py`（4 passed，0 skip）。
- 性能预算：`.venv/bin/python scripts/agent_platform_perf.py`（`pass=true`，见第 11 节）。
