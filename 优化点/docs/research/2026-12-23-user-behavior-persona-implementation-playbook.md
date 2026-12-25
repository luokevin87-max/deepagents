# 时序行为事件 → 用户习惯画像：可落地的工程方案盘点（2025–2026）

- 日期：2026-12-23
- 调研档位：`deep`（三路并行核实官方文档 / 开源仓库 / 产品文档 + 关键函数与许可逐条回原文）
- 时效窗口：2025-01 至 2026-12 官方文档、Release、GitHub 仓库与产品文档
- 关联上下文：独立技术调研，无关联仓库。目标：时序库存 App/网站行为事件（用户ID、事件时间、访问对象、动作、对象预设分类、会话/设备/停留/渠道），按“用户 + 时间窗口”读取；深度学习 + 智能体提炼用户级习惯特征，产出结构化标签 + 向量 + 自然语言画像，可解释、可更新、超大规模。
- 本报告只写**能直接实现的组件、表结构、SQL、代码骨架与编排方式**，不展开论文综述。

## 顶层结论

1. **可落地的方案已经收敛成四段流水线，每一段都有现成开源件，不需要自研论文模型**：Kafka 收事件 → ClickHouse 存明细并用物化视图做小时级预聚合（Doris / StarRocks 可替换）→ 统计 SQL 出“习惯特征表” + 序列模型出“用户向量 / 下一行为预测” → LangGraph 画像智能体在“窗口摘要”上提假设、跑只读 SQL 校验、写回 Postgres + pgvector 画像库。首版 2–3 周可上线，不需要 GPU。
2. **智能体的正确落点是“读摘要、提假设、跑校验、写画像”，不是读原始日志**。市面产品（火山引擎 DataFinder「用户研究 Agent / AI 行为研究」）的公开文档就是这个三段式：**画像分析 → 行为细查（把冗长日志压成语义化“行为流”，原文明确说目的是减少上下文长度）→ 行为洞察（结论带论据，可下钻到会话与事件）**，再加汇总报告与追问。照这个 I/O 形态设计即可。
3. **推荐叠加顺序：统计特征 + 规则标签（第 1 期，保底、可解释）→ 智能体画像（第 2 期，做叙述、假设与证据链）→ 序列模型（第 3 期，做用户向量与画像验证器）**。先证明画像对下游任务有增量，再上 GPU 与重资产；不要反过来先训模型。

## 市面产品怎么做的（可直接抄的形态）

| 产品 / 开源项目 | 形态 | 输入与处理 | 输出 | 可借鉴点 | 出处 |
| --- | --- | --- | --- | --- | --- |
| 火山引擎 DataFinder「用户研究 Agent · AI 行为研究」（Beta，邀测，需购买 DataFinder） | 个体探查 + 分群探查（分群最多随机抽 100 人） | 输入 UID（支持多 UID 及各自日期范围）或分群；探查时间 ≤ 7 天；事件过滤；Markdown 任务描述（背景/任务/要求/提示）；业务空间可上传埋点范围与业务知识（csv/xlsx/md），解析后人工确认 | 每个用户跑三个子任务：**画像分析 → 行为细查 → 行为洞察**；输出画像结论、核心会话链路与“动线”图、洞察结论 + 论据 + 下钻到事件、汇总报告；支持追问与重新分析 | ① 三段式任务拆分；② 行为流摘要（原文：把冗杂日志增强总结为语义化、精炼的行为流描述，“大大减少模型分析过程中的上下文长度”）；③ 结论必须带论据并可下钻；④ 建议把已有用户标签作为“用户属性”上报，提升画像可靠性 | [官方文档](https://www.volcengine.com/docs/6285/2310366) |
| Amplitude AI | SaaS | AI Agents 执行复杂分析、查根因、建看板、告警、给建议，可接 Slack；另提供 MCP Server 把行为数据上下文带到外部 AI 工具；单列 AI Governance | 分析结论、看板、告警 | 把分析能力做成 MCP 暴露给外部 agent；治理与权限单列 | [amplitude.com/ai](https://amplitude.com/ai) |
| Mixpanel Spark AI / 神策 AI Growth Team | SaaS | 常驻监控指标、解释变化、给建议（厂商页口径，未核实细节与定价） | 指标解读、建议 | “常驻监控 + 变化解释”可作为画像库的下游消费形态 | [Spark AI](https://mixpanel.com/spark-ai/) |
| PostHog（开源参考架构，MIT，`ee/` 为企业许可） | 开源产品分析 | ClickHouse 事件表核心字段 `event`、`distinct_id`、`timestamp`、`properties`，另有 `uuid`、`team_id`、`person_id`；`person` 表存用户属性；session 用 `$session_id` 属性表达 | 分析、回放等 | 事件表 / person 维度表 / session 作为属性的字段设计可直接借 | [GitHub](https://github.com/PostHog/posthog) |
| Snowplow | 开源行为数据管线 | 一行一条 enriched event，含 `event_id`、`app_id`、`event_name`、`collector_tstamp`、`dvce_created_tstamp`、`user_id`、`domain_userid`、`session_id`、`contexts` | 原子事件表 | 原子事件 schema（尤其双时间戳 + session_id + contexts） | [Canonical event](https://docs.snowplow.io/docs/understanding-your-pipeline/canonical-event/) |

## 参考架构与选型

```mermaid
flowchart LR
  A[App / 网站 SDK<br/>event_id, user_id, ts, obj, action, category] --> B[Kafka / Pulsar]
  B --> C[ClickHouse 事件明细<br/>ORDER BY user_id, event_time<br/>按天分区 + TTL]
  B --> D[Flink SQL<br/>SESSION 会话切分]
  C --> E[ClickHouse 物化视图<br/>AggregatingMergeTree 小时/天预聚合]
  D --> E
  B --> F[Paimon on Flink<br/>全量历史 + 训练样本回放]
  E --> G[习惯特征宽表<br/>SQL 计算 1h/1d/7d/30d]
  F --> H[序列模型<br/>SASRec / HSTU 参考实现 + hour 门控]
  H --> I[用户向量 + 下一行为预测]
  G --> J[画像智能体 LangGraph<br/>摘要 → 假设 → SQL 校验 → 写回]
  I --> J
  J --> K[(Postgres + pgvector<br/>标签 JSONB + 叙述 + 向量<br/>证据 / 置信度 / 有效期)]
  K --> L[按用户查询 / 批量导出 / 下游应用]
```

| 层 | 职责 | 推荐组合 | 备选 | 关键事实（已核实） |
| --- | --- | --- | --- | --- |
| 采集传输 | 削峰、回放、多下游 | Kafka（`JSONEachRow`） | Pulsar | ClickHouse 有官方 `Kafka` 表引擎，可由物化视图写入明细/聚合表（[文档](https://clickhouse.com/docs/en/engines/table-engines/integrations/kafka)） |
| 事件明细 | 按用户+时间窗口取原始事件 | ClickHouse `MergeTree` 家族 | Doris（Routine Load 支持 Kafka JSON 导入）/ StarRocks 主键表 | Doris Routine Load 官方支持 JSON（[文档](https://doris.apache.org/docs/data-import/import-way/routine-load-manual/)）；StarRocks 主键表支持实时更新与部分列更新（[文档](https://docs.starrocks.io/docs/table_design/table_types/primary_key_table/)） |
| 预聚合 | 小时/天级用户指标，避免扫明细 | ClickHouse `AggregatingMergeTree` + 物化视图 | Doris 异步物化视图（`REFRESH COMPLETE ON MANUAL`，透明改写）/ StarRocks 异步 MV | 官方原话：写入用 `-State` 聚合函数，查询用 `-Merge`（[文档](https://clickhouse.com/docs/en/engines/table-engines/mergetree-family/aggregatingmergetree)） |
| 会话切分 | 会话边界、会话内事件数 | Flink SQL `SESSION(TABLE …, DESCRIPTOR(ts), INTERVAL '5' MINUTE)` | 采集端生成 `session_id`（更省事，推荐） | Flink 官方 window TVF 有 SESSION 语法（[文档](https://nightlies.apache.org/flink/flink-docs-stable/docs/dev/table/sql/queries/window-tvf/)） |
| 历史 / 训练样本 | 全量回放、宽表拼接 | Paimon 2.1.x（Flink 流写；主键表 `merge-engine=partial-update` 做部分列更新；可 lookup join 当维表） | Iceberg / Hudi | Paimon 最新 Release 2.1.1（2026-11-25，[Release](https://github.com/apache/paimon/releases/tag/release-2.1.1)；[文档](https://paimon.apache.org/docs/2.1/)） |
| 特征平台（可选） | 离线/在线一致性、point-in-time join | Feast 或 Airbnb Chronon | 自建 ClickHouse 宽表（够用） | Feast Apache-2.0，离线源含 Parquet/Spark/BQ 等，在线 Redis/Postgres 等（[docs](https://docs.feast.dev/)）；Chronon Apache-2.0，v0.0.117（2026-12-12）仍活跃，同一 GroupBy 定义做 PIT backfill 与在线对比（[repo](https://github.com/airbnb/chronon)） |
| 序列模型 | 用户向量、下一行为预测 | PyTorch 自写 100 行（SASRec + hour 门控）或 RecBole | HSTU 参考实现 / Transformers4Rec | HSTU 参考实现 Apache-2.0，2026-12-22 仍有提交（[repo](https://github.com/meta-recsys/generative-recommenders)）；Transformers4Rec Apache-2.0，2026-08 有提交（[repo](https://github.com/NVIDIA-Merlin/Transformers4Rec)）；RecBole MIT，v1.2.1（2025-02-23，README 称仅学术用途，[repo](https://github.com/RUCAIBox/RecBole)） |
| 画像 / 向量库 | 标签 + 叙述 + 向量，按用户查 | Postgres + pgvector（`CREATE EXTENSION vector`，HNSW/IVFFlat） | Milvus / Qdrant（Apache-2.0）/ LanceDB | pgvector 是 Postgres 扩展，最小表 `profiles(user_id, labels jsonb, embedding vector, updated_at)`，`<=>` 余弦查询（[repo](https://github.com/pgvector/pgvector)） |
| 智能体编排 | 摘要 → 假设 → 校验 → 写回 | LangGraph（MIT）+ Postgres checkpointer + `with_structured_output` | OpenAI Agents SDK（MIT，2025）/ Google ADK（Apache-2.0，2025） | LangGraph 用 `interrupt()` + `Command(resume=…)` 做人工介入（[文档](https://docs.langchain.com/oss/python/langgraph/interrupts)）；`mcp-clickhouse` 提供只读 `run_query`（Apache-2.0，[repo](https://github.com/ClickHouse/mcp-clickhouse)） |

## 步骤 1：事件表与预聚合（可直接抄的 ClickHouse DDL）

```sql
-- 1) 事件明细：排序键按“低基数在前”的官方建议，(user_id, event_time) 即升序
CREATE TABLE IF NOT EXISTS events (
    event_id     String,                          -- 幂等键，客户端或接入层生成
    user_id      UInt64,
    event_time   DateTime64(3, 'Asia/Shanghai'),  -- 事件发生时间，不是入库时间
    obj_type     LowCardinality(String),          -- app / site
    obj_id       String,                          -- 访问对象（App 或站点）
    action       LowCardinality(String),          -- 动作
    category     LowCardinality(String),          -- 对象预设分类
    session_id   String,
    device       LowCardinality(String),
    dwell_ms     UInt32,
    channel      LowCardinality(String),
    ingest_time  DateTime DEFAULT now()
)
ENGINE = ReplacingMergeTree(ingest_time)          -- 同键保留最新 ingest_time，用于重试去重（最终一致）
PARTITION BY toYYYYMMDD(event_time)
ORDER BY (user_id, event_time, event_id)
TTL toDateTime(event_time) + INTERVAL 180 DAY     -- 冷热分层：热数据 180 天，历史沉到湖仓
SETTINGS index_granularity = 8192;

-- 2) 小时级用户预聚合：物化视图是“插入触发器”，只处理新写入
CREATE TABLE IF NOT EXISTS user_hourly (
    user_id     UInt64,
    hour        DateTime,
    events      AggregateFunction(count),
    active_mins AggregateFunction(uniq, UInt8),
    top_actions AggregateFunction(topK(5), String),
    top_cats    AggregateFunction(topK(5), String)
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(hour)
ORDER BY (user_id, hour);

CREATE MATERIALIZED VIEW IF NOT EXISTS mv_user_hourly TO user_hourly AS
SELECT
    user_id,
    toStartOfHour(event_time) AS hour,
    countState() AS events,
    uniqState(toUInt8(toMinute(event_time))) AS active_mins,
    topKState(5)(action) AS top_actions,
    topKState(5)(category) AS top_cats
FROM events
GROUP BY user_id, hour;

-- 3) 查询：近 7 天每用户活跃小时数 + Top 动作
SELECT user_id,
       sum(countMerge(events))            AS events_7d,
       uniqExact(hour)                    AS active_hours_7d,
       topKMerge(5)(top_actions)          AS top_actions
FROM user_hourly
WHERE hour >= now() - INTERVAL 7 DAY
GROUP BY user_id;
```

- **排序键取舍有官方数字**：复合键按基数升序排；官方基准里三列键 `(IsRobot, UserID, URL)` 查 `UserID` 为 0.003s / 20.32k 行，`(URL, UserID, IsRobot)` 为 0.026s / 7.92M 行；同一份 8.87M 行数据，`UserID` 列压缩 39×（33.83 MiB → 877 KiB）对 3×（→ 11.24 MiB）。官方示例也把时间放排序键最后：`ORDER BY (UserID, URL, EventTime)`（[文档](https://clickhouse.com/docs/guides/best-practices/sparse-primary-indexes)）。
- **Doris / StarRocks 同理**：Doris 前缀索引按排序键前 36 字节定位数据块，用户列、时间列放排序列最前（[前缀索引](https://doris.apache.org/docs/table-design/index/prefix-index/)）；StarRocks 主键表先按 PK 替换再按 `ORDER BY` 排序，前缀索引建在排序列上（[文档](https://help.aliyun.com/zh/emr/emr-serverless-starrocks/use-cases/best-practices-for-using-emr-serverless-starrocks)）。
- **回填注意**：物化视图只对创建后的新写入生效，历史回填要补数（重放 Kafka 或 `INSERT SELECT` 重建）；`ReplacingMergeTree` 去重是合并时最终一致，精确去重要 `FINAL` 或 `argMax`。
- **会话切分**：ClickHouse 官方聚合函数文档未收录 `sessionize`（本轮未核实到），推荐在采集端生成 `session_id`，或用 Flink SQL SESSION TVF 补算。

## 步骤 2：习惯特征清单与计算口径（SQL + numpy 即可）

| 习惯维度 | 具体特征 | 计算口径 | 实现 |
| --- | --- | --- | --- |
| 活跃时段 | 24 维小时直方图、7 维星期直方图、峰值时段、时段熵、与大盘的 JS 散度 | 近 30 天 `GROUP BY toHour(event_time)` 计数后归一化；`H = -Σ p·log2(p)`；与大盘分布算 JS | SQL + Python |
| 访问频率 | 7/30 天事件数、活跃天数、会话数、日均事件数、DAU/WAU 粘性 | `uniqExact(toDate(event_time))`、`uniqExact(session_id)`、`count()` | SQL |
| 偏好类别 | 类别分布 Top-5、集中度 HHI、近 7 天 vs 前 28 天分布漂移 | `topK(5)(category)`；`HHI = Σ share²`；JS 散度 | SQL + Python |
| 常用动作 | 动作 Top-5、动作占比、单会话动作数、漏斗完成度 | `topK(5)(action)`；`windowFunnel(86400)(event_time, action='view', action='click', action='pay')` | SQL |
| 行为序列模式 | 动作转移 Top-10（A→B）、典型模式命中次数、留存 | `sequenceCount('(?1)(?2)')(event_time, cond1, cond2)`；`retention(cond1, cond2, …)`；转移矩阵在 Python 里对动作列表 `zip(actions[:-1], actions[1:])` 计数 | SQL + Python |
| 近期变化 | 事件数 z-score、新类别出现、分布漂移分 | 近 7 天日均 vs 前 28 天日均与标准差；`change_score = w1·JS + w2·|z| + w3·新类别` | Python |
| 节律周期 | 24h / 168h 自相关、周末/工作日比 | 30 天小时计数序列（720 点）算 `corr(x[:-24], x[24:])`、`corr(x[:-168], x[168:])` | numpy |
| 会话特征 | 会话时长、会话内事件数、会话深度、跨 App 跳转 | Flink SESSION TVF 或 SDK `session_id` + `max(ts)-min(ts)` | Flink / SQL |

```sql
-- 活跃时段直方图（Python 端再做熵与 JS）
SELECT user_id, toHour(event_time) AS h, count() AS c
FROM events
WHERE event_time >= now() - INTERVAL 30 DAY
GROUP BY user_id, h;

-- 行为序列模式：先看视频再分享，近 7 天每用户命中次数
SELECT user_id,
       sequenceCount('(?1)(?2)')(event_time, category = 'video', action = 'share') AS video_then_share
FROM events
WHERE event_time >= now() - INTERVAL 7 DAY
GROUP BY user_id;

-- 漏斗：浏览 → 点击 → 支付，24h 窗口内完成的最大步数
SELECT user_id,
       windowFunnel(86400)(event_time, action = 'view', action = 'click', action = 'pay') AS max_step
FROM events
WHERE event_time >= now() - INTERVAL 7 DAY
GROUP BY user_id;
```

```python
# 近期变化与节律：每用户 10 行左右
p = counts_7d / counts_7d.sum(); q = counts_28d / counts_28d.sum()
def js(p, q):
    m = 0.5 * (p + q)
    return 0.5 * (p * np.log(p / (m + 1e-12))).sum() + 0.5 * (q * np.log(q / (m + 1e-12))).sum()

x = hourly_counts_30d                       # 720 个点
ac24, ac168 = np.corrcoef(x[:-24], x[24:])[0, 1], np.corrcoef(x[:-168], x[168:])[0, 1]
```

> 说明：特征表按天落一张 `user_features_daily(user_id, dt, feature_name, value)` 或宽表，供智能体只读查询；所有特征必须用事件时间、按 point-in-time 口径计算，禁止用未来数据。

## 步骤 2b：关系层——连续时间动作、跨 App/网站、跨用户关联

**特征计算的根据**：Step 2 的特征全部来自事件表的核心字段（`user_id`、`event_time`、`obj_type/obj_id`、`action`、`category`，加上 `session_id`），再乘以 5 个旋钮——**窗口**（1d/7d/28d）、**维度**（时段/类别/动作/对象）、**聚合**（count / topK / funnel / sequence）、**过滤**（哪些事件）、**基线**（大盘同窗口）。它只覆盖“单用户 × 窗口 × 聚合”这一族；下面三类关系需要单独的关系层。

### 关注点不一样：用特征注册表（spec）而不是改管道

```yaml
feature_id: evening_video_share_7d
metric: share                      # countIf(cond) / count()
filter: {category: video, hour: [18, 23]}
window: 7d
baseline: population_7d            # 大盘同窗口
materialize: user_features_daily
tag: time_evening                  # 可选：绑定行为标签
```

- 换关注点 = 新增一条 spec（换 filter / window / 维度 / 基线），调度器按注册表跑，不改代码；规则标签绑定 spec。
- 关注点需要的字段不在事件表里（如“完播率”要 `progress`、“搜索词”要 `query`），属于埋点 schema 扩展，先补字段再注册 spec。
- LLM 智能体可按业务问题提新 spec → 回测 → 注册；通过审计后固化为规则，和“提假设”同一套机制。

### 三类关系与可执行口径

| 关系类型 | 要解决的问题 | 新增表 / 模型 | 计算口径（可执行） | 例子 |
| --- | --- | --- | --- | --- |
| 连续时间动作关系 | 动作之间的先后、间隔、链式模式 | `user_action_seq(user_id, dt, seq)`；Δt 分桶（≤10s / 10s–1min / 1–10min / 10min–1h / 1–24h / >24h） | 转移 `P(b \| a, Δt桶)`；`windowFunnel(600)` 做时间窗内链路；Δt 中位数/IQR；序列模型加 Δt embedding；要建模“下一次何时发生”再上 TPP（Hawkes / attentive TPP） | open→play（3s）→like（4m26s）→share（1m22s）→ 命中“play→like→share 10 分钟内” |
| 跨 App / 网站 | 同一用户在不同对象间的动作链路 | `identity_map(id_type, id_value, user_id, confidence)`（登录 ID / 设备 / Cookie 映射）；`user_journey(user_id, journey_id, steps)`（跨对象按 30 分钟间隔切 journey） | 跨对象转移 `P(对象B \| 对象A, Δt)`；路径模式（条件里加 `obj_type` / `obj_id`）；归因窗口（如 24h）；对象共访图 | 视频App play → 资讯站 search → 资讯站 click → 购物App pay |
| 跨用户 | 用户之间的关联动作 / 群体模式 | `user_relation(a, b, rel_type, source, weight, ts)`：群组 / 好友 / 同设备 / 同对象短时共现；图存储或 Postgres 边表 + 窗口聚合 | 邻居 / 群组聚合（同群 30 人中 12 人近 7 天用过 X）；时序 motif（A 动作后 1h 内 B 跟做）；跟风指数；协同 / 刷量检测 | 群里有人分享链接后 30 分钟内 3 人访问同站点 |

```sql
-- 连续时间：10 分钟内完成 play → like → share 的最大步数
SELECT user_id,
       windowFunnel(600)(event_time, action = 'play', action = 'like', action = 'share') AS max_step
FROM events
WHERE event_time >= now() - INTERVAL 7 DAY
GROUP BY user_id;

-- 跨对象路径：视频App 播放 → 网站搜索 → 购物支付（24h 窗口）
SELECT user_id,
       windowFunnel(86400)(event_time,
         obj_type = 'app'  AND category = 'video' AND action = 'play',
         obj_type = 'site' AND action = 'search',
         category = 'shop' AND action = 'pay') AS video_to_pay_step
FROM events
WHERE event_time >= now() - INTERVAL 7 DAY
GROUP BY user_id;
```

- **身份打通是跨对象的前提**：登录 `user_id` > 设备 ID > Cookie 映射；在 iOS ATT / Android 广告 ID 限制下，没有登录态就没有可靠的跨 App 链路。
- **跨用户只输出聚合**：`k ≥ 10` 才出数，不把 A 的行为细节暴露给 B；关系边来自群组、好友、同设备、同对象短时共现；协同 / 刷量检测只做风险标签，不做个人定性。
- **输出扩展**：开启关系层时，`log_summary` 增加 `sequence_summary`、`cross_obj_paths`、`social_context` 三个子对象；`behavior_tags` 增加 `relation_pattern` 维度（如 跟风型 / 独立型），可信度仍按公式算（`n` 取关系样本量）。

## 步骤 3：用户向量与下一行为预测（能跑的开源栈）

| 阶段 | 做法 | 说明 |
| --- | --- | --- |
| 样本构造 | 从 ClickHouse / Paimon 取每用户近 30 天序列，按时间排序，取最近 `L=50` 条；每条含 `(category_id, action_id, obj_id, hour, weekday, Δt 分桶)` | 输出 JSONL，一条一个用户；标签是“下一条事件的 action/category” |
| 模型 | 第 1 版：2 层因果 Transformer（SASRec 结构）+ hour-of-day 门控；词汇表用 `category/action/obj` 的整数编码 | 参考 [TiSASRec](https://github.com/JiachengLi1995/TiSASRec) 的时间间隔 embedding；TGT 论文（[arXiv:2502.16957](https://arxiv.org/abs/2502.16957)）没有检索到官方代码，门控需自写 |
| 规模化 | 换 HSTU 参考实现（Apache-2.0）或 Transformers4Rec（Apache-2.0） | 只建议在用户量/序列长度确实压不动时再换，先用小模型验证画像增益 |
| 训练目标 | 下一动作 / 下一类别交叉熵；大词表用 sampled softmax | 单卡即可起步 |
| 用户向量 | 最后位置 hidden state（128–256 维，L2 归一化），或 mean pooling | 写入 `user_embedding(user_id, dt, vec)` 与 pgvector / Milvus |
| 批推理 | 每晚全量活跃用户（日更，T-1 快照） | 不做在线推理；画像按 `dt` 分区、可重跑 |
| 冷启动 | 事件数 < 5 的用户只用统计特征，不产出向量与叙述 | 长尾用户走规则标签 |

```python
# hour-of-day 门控：TGT 思路的最小实现（实际训练需加 causal mask 与 padding mask）
class TimeGatedBlock(nn.Module):
    def __init__(self, d, n_head=4):
        super().__init__()
        self.hour_emb = nn.Embedding(24, d)
        self.gate = nn.Linear(2 * d, d)
        self.attn = nn.MultiheadAttention(d, n_head, batch_first=True)
        self.norm1, self.norm2 = nn.LayerNorm(d), nn.LayerNorm(d)
        self.ffn = nn.Sequential(nn.Linear(d, 4 * d), nn.GELU(), nn.Linear(4 * d, d))

    def forward(self, x, hour):
        g = torch.sigmoid(self.gate(torch.cat([x, self.hour_emb(hour)], dim=-1)))
        x = x * g                                   # 按小时重标定特征维度
        h = self.norm1(x + self.attn(x, x, x, need_weights=False)[0])
        return self.norm2(h + self.ffn(h))
```

**定位**：序列模型不产出“习惯标签”，只产出两样东西——用户向量（给画像做特征/相似人群）和下一行为预测（用来验证画像有没有用：用 T 时刻画像预测 T+1 行为）。

## 步骤 4：画像智能体（LangGraph 图 + 工具 + 校验 + 写回）

```text
load_features ──► summarize ──► propose ──► validate ──┬─通过─► write_profile ──► END
  (只读特征表)   (行为流摘要)   (结构化假设)  (只读 SQL)  └─不通过─► drop / 降级为假设
                                                 ▲                 │
                                                 └──── 最多重试 1 轮 ┘
```

| 节点 | 输入 | 做什么 | 输出 |
| --- | --- | --- | --- |
| `load_features` | `user_id`、窗口 | 查 `user_features_daily` + `user_embedding`，不查原始明细 | 特征 JSON（≤ 2k token） |
| `summarize` | 特征 JSON + Top-K 事件 | 模板或小模型把事件压成“语义化行为流”（对齐 DataFinder 的“行为细查”） | ≤ 800 token 摘要 |
| `propose` | 摘要 + 允许的标签词表 | LLM 用 `with_structured_output` 产出 3–8 条候选断言，每条自带可执行校验 SQL 模板与证据字段 | `list[Claim]` |
| `validate` | 候选断言 | 只读账号执行 SQL：support ≥ 阈值、相对大盘 lift ≥ 阈值、holdout 不下降；记录 sample_event_ids | `verified_claims` |
| `write_profile` | 校验通过的断言 | 生成自然语言叙述，算 embedding，按版本号 upsert；低置信/高影响标签进人工审核队列 | 画像记录 + 审计日志 |

**为什么是“提假设”而不是“直接写画像”**：

- **统计层只给数字，不给意义**：特征表能算出“20–23 点事件占 61%（大盘 18%）、视频类 72%”，但“这算不算晚间型、算不算追剧习惯”是语义判断，需要 LLM 命名与组合。
- **LLM 直接下结论不可核对**：自由文本画像读起来通顺，却无法验证对错；假设化后每条都是“断言 + 校验 SQL + 证据”，SQL 说真才算真，幻觉进不了画像库。
- **假设是特征发现机制，不是每次重提**：通过校验的假设固化成 SQL 特征或标签模板，之后直接算、不再调 LLM；没通过的进“假设池”等更多数据再验。LLM 调用量随系统运行下降，这是“减少人工预设规则”的落点。
- **不是所有事都值得提假设**：Top 类别、时段占比这类能直接 SQL 算的不用 LLM；LLM 只做语义命名、跨维度组合、变化归因和解释“为什么”。一句话：LLM 负责“提什么、怎么验”，数据库负责“是不是真的”。

```json
{
  "user_id": 1008611,
  "claims": [
    {
      "tag": "active_window",
      "value": "晚间 20:00–23:00",
      "confidence": 0.86,
      "evidence": {
        "metric": "share_of_events_in_window",
        "value": 0.61,
        "baseline": 0.18,
        "window": "2026-12-01/2026-12-21",
        "sample_event_ids": ["evt_...", "evt_..."]
      },
      "method": "sql_v1",
      "valid_until": "2027-01-21"
    }
  ]
}
```

- **触发策略（已定：日更）**：每天对 T-1 数据跑一批。统计特征与规则标签覆盖全部活跃用户；LLM 画像只跑“变化分 > 阈值或高价值”的用户（变化分 = 0.5·类别 JS + 0.3·|z| + 0.2·新类别），其余沿用上一版叙述、只更新数值标签；周批全量重写叙述；单用户按需（对齐 DataFinder 的个体探查）。
- **成本控制（合理推算，非实测）**：按 1 亿 MAU、日触发 1%、每次约 4k token 估算 → 100 万次/日 × 4k = 40 亿 token/日；按 0.15 美元/百万 token 计约 600 美元/日。把稳定前缀（系统提示、标签词表、SQL 模板、业务知识）放最前以命中 prompt caching（OpenAI 自动缓存、Anthropic 用 `cache_control`，[OpenAI](https://platform.openai.com/docs/guides/prompt-caching) / [Anthropic](https://platform.claude.com/docs/en/build-with-claude/prompt-caching)）；长尾用户只走统计 + 规则，不调 LLM。
- **护栏**：只读数据库账号 + 表白名单 + 查询超时（如 10s）+ `LIMIT`；`user_id` 哈希后进 prompt，不传 PII；结构化输出用 JSON Schema 强约束（OpenAI `strict:true`，[文档](https://platform.openai.com/docs/guides/structured-outputs)）；校验不通过不写库；失败进死信队列；每次运行留审计日志（输入摘要、SQL、输出、模型版本）。
- **人工介入**：高影响标签（如涉及权益、风控）或置信度 < 0.6 的断言走 `interrupt()` 暂停，人工审核后 `Command(resume=…)` 继续（[LangGraph interrupts](https://docs.langchain.com/oss/python/langgraph/interrupts)）。
- **可选**：用 `mcp-clickhouse`（Apache-2.0，只读 `run_query`）把查询能力做成标准 MCP 工具，方便换编排框架或让外部 agent 复用。

## 日更批次编排（已定：画像日更，T 日早间产出 T-1 画像）

每天只跑一次批，所有产物按 `dt = T-1` 分区、可重跑、可补数；不做在线推理，下游读 T-1 快照。

| 时点 | 任务 | 输入 | 产出 | 幂等 / 重跑 |
| --- | --- | --- | --- | --- |
| 00:30 | 冻结 T-1 数据 | 水位线 `event_time < T 00:00` | 标记 `dt=T-1` 就绪 | 迟到事件进次日批次或按 dt 补数 |
| 01:00 | 习惯特征 | `events` + `user_hourly` | `user_features_daily(dt)` | `INSERT SELECT` 覆盖该 dt 分区 |
| 02:00 | 序列模型批推理 | 近 30 天序列 | `user_embedding(dt)` + 下一行为预测 | 按 dt 覆盖；只算活跃用户 |
| 03:00 | 变化分筛选 | 近 7 天 vs 前 28 天分布 | 当日 LLM 画像名单 | 阈值可调，可重跑 |
| 03:30 | LLM 画像 | 窗口摘要 + 特征 | `claims` + `narrative` | 按 `user_id + dt` 幂等；失败进死信 |
| 04:45 | 校验与写回 | claims | `user_profile(version=dt)` + history | 版本号单调；失败回滚上一版 |
| 05:15 | 下游同步 + 回放评测 | `user_profile` | 导出 / 缓存 / 指标 | 用 T 时刻画像预测 T+1 行为 |
| 06:00 | SLA：画像可用 | | | 超时告警 |

- **版本号**：`version` 用 `dt`（如 `20261223`），`valid_until` 默认 `dt + 30 天`；下游只读最新 `dt`。
- **谁每天重算**：统计特征与规则标签覆盖全部活跃用户；LLM 叙述只给“变化分 > 阈值或高价值”的用户重写，其余沿用上一版叙述、只更新数值标签（控制成本）。
- **迟到与补数**：事件时间晚于水位线的进次日；口径调整时按 `dt` 重跑单日分区，画像版本号递增一位小数（如 `20261223.1`），历史表保留旧版。
- **回放天然对齐**：日更下评测就是“T 日画像 → 预测 T+1 行为”，不需要额外构造在线切片。

## 步骤 5：画像库、更新与评测

```sql
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS user_profile (
    user_id       BIGINT PRIMARY KEY,
    version       INT NOT NULL,
    window_start  TIMESTAMPTZ NOT NULL,
    window_end    TIMESTAMPTZ NOT NULL,
    tags          JSONB NOT NULL,       -- 每条断言含 evidence / confidence / valid_until / method
    narrative     TEXT,                 -- 自然语言画像
    embedding     vector(128),          -- 用户向量
    model_version TEXT,
    generated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    valid_until   TIMESTAMPTZ,
    status        TEXT NOT NULL DEFAULT 'active'
);
CREATE INDEX IF NOT EXISTS idx_user_profile_embedding
    ON user_profile USING hnsw (embedding vector_cosine_ops);

CREATE TABLE IF NOT EXISTS user_profile_history (   -- 只追加，便于审计与回滚
    id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL, version INT NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(), payload JSONB NOT NULL
);

INSERT INTO user_profile (user_id, version, window_start, window_end, tags, narrative, embedding, model_version, valid_until)
VALUES ($1,$2,$3,$4,$5::jsonb,$6,$7,$8,$9)
ON CONFLICT (user_id) DO UPDATE SET
    version = EXCLUDED.version, tags = EXCLUDED.tags, narrative = EXCLUDED.narrative,
    embedding = EXCLUDED.embedding, window_start = EXCLUDED.window_start, window_end = EXCLUDED.window_end,
    generated_at = now(), valid_until = EXCLUDED.valid_until, model_version = EXCLUDED.model_version
WHERE EXCLUDED.version >= user_profile.version;
```

- **更新语义**：新断言覆盖旧断言前先写 `user_profile_history`；新旧冲突用 `valid_until` 失效而不是物理删除（bi-temporal：事件时间 `window_start/end` 与写入时间 `generated_at` 分开）。
- **增量（日更口径）**：统计特征每天对全部活跃用户全量重算（按 `dt` 覆盖分区）；LLM 叙述只重写变化分超阈值的用户；画像叙述与 embedding 只在该用户标签集合变化时重算。
- **评测四件套**：① 回放——冻结 T 时刻特征，用画像预测 T+1 的下一动作/次日活跃，对比“有画像 vs 无画像”；② 人工审计——抽 200 个用户逐条核对断言与证据；③ 运行指标——覆盖率（≥3 条已验证标签的用户占比）、新鲜度（`generated_at` 在 SLA 内）、证据链完整率（每条断言有 ≥1 个 `sample_event_id`）；④ 下游 A/B——只在上线后做。
- **合规落到实现**：每条断言带 `tag_key`，提供按用户/标签的删除接口并同步下游；提供“关闭个性化”开关，关闭后不生成也不使用画像（《互联网信息服务算法推荐管理规定》第 17 条要求提供关闭选项与“选择或者删除用于算法推荐服务的针对其个人特征的用户标签的功能”，[原文](https://www.gov.cn/zhengce/2022-01/04/content_5728941.htm)；《个人信息保护法》第 24 条要求非个性化选项或便捷拒绝、重大影响决定可要求说明并拒绝仅自动化决策，[原文](https://www.cac.gov.cn/2021-08/20/c_1631050028355286.htm)；GDPR 第 22 条只约束“仅自动化且产生法律或类似重大影响”的决定，[原文](https://gdpr-info.eu/art-22-gdpr/)）。敏感属性（健康、宗教、性取向等）不要推断。

## 输出契约：上网日志汇总 + 行为类型标签 + 可信度

每个用户每天一条记录（`user_id + dt`），三件套：`log_summary`（上网日志汇总）、`behavior_tags`（行为类型标签）、每条标签的 `confidence`（可信度）。

### 1）上网日志汇总 `log_summary`

- `stats`：确定性 SQL 产出，字段固定：`events`、`sessions`、`active_days`、`obj_split`（App / 网站占比）、`top_window`、`window_share`、`top_category`、`category_share`、`top_actions`、`top_transition`、`delta_7d_vs_28d`。
- `text`：2–4 句中文。LLM 只负责“把 stats 写成话”，**每个数字必须能在 stats 里找到**（validator 做数值回查，查不到就重写）；不调 LLM 时用模板兜底。
- `coverage`：数据覆盖度 = `min(1, events / 100) × active_days / 7`，表示这份汇总有多少数据支撑；低于 0.3 只出 stats，不出 text。

### 2）行为类型标签 `behavior_tags`

四个维度，每个标签绑定一条可执行 SQL 规则（规则标签，taxonomy v1）：

| 维度 | 标签示例 | 判定规则（示例） |
| --- | --- | --- |
| `time_rhythm` 时段节律 | 晚间型 / 夜猫型 / 日间型 / 晨间型 | `share(18–23 点事件) ≥ 0.5 且 ≥ 大盘 × 1.5` |
| `content_pref` 内容偏好 | 视频偏好 / 社交偏好 / 资讯偏好 / 购物偏好 / 游戏偏好 / 工具偏好 | `share(video 类) ≥ 0.5 且 ≥ 大盘 × 1.5` |
| `behavior_pattern` 行为模式 | 高频短会话型 / 沉浸长会话型 / 搜索驱动型 / 分享驱动型 / 多 App 跳转型 | `单日会话数 ≥ 4 且会话时长中位数 < 3 分钟` |
| `lifecycle_state` 生命周期 | 稳定活跃 / 新晋活跃 / 回流 / 流失预警 / 迁移型 | `近 7 天事件数 < 前 28 天日均 × 0.3 且 ≥ 3 天无事件` |

- 两类来源：**规则标签**（SQL 直接算）+ **LLM 提出的组合标签**（如“晚间视频追剧型”，必须过 SQL 校验和可信度阈值；通过后进候选词表，人工复核后固化为规则）。
- 每用户每维度最多 2 个标签，总数 ≤ 6；低可信度的只进假设池，不进画像库。

### 3）可信度 `confidence`（由代码算，不采信 LLM 自报）

```text
confidence = 0.5 × wilson_lb(support, n) + 0.3 × min(1, ln(lift) / ln(5)) + 0.2 × stability
```

- `support`：命中规则的事件（或会话）占比；`n`：样本量；`lift = support / 大盘 baseline`；`stability`：最近 3 个窗口通过次数 / 3。
- `wilson_lb` 用 95% 置信下界，样本少自动降分（42 次会话的标签天然比 860 条事件的标签低）。
- 分级：**≥ 0.75 高；0.55–0.75 中；< 0.55 只进假设池**。阈值在 200 人人工审计集上校准，要求“高”档准确率 ≥ 90%。
- 示例：视频偏好（support 0.83 / 大盘 0.28 / n=860 / 3/3）→ 0.80 高；晚间型（0.61 / 0.18 / 860 / 3/3）→ 0.72 中；高频短会话（0.64 / 0.35 / 42 / 3/3）→ 0.56 中；稳定活跃（活跃 12/14 天）→ 0.58 中。

### 4）表结构

```sql
CREATE TABLE IF NOT EXISTS user_daily_profile (
    user_id      BIGINT NOT NULL,
    dt           DATE NOT NULL,             -- T-1
    window_start DATE NOT NULL,
    window_end   DATE NOT NULL,
    log_summary  JSONB NOT NULL,            -- {text, stats, coverage}
    behavior_tags JSONB NOT NULL,           -- [{tag_id, dimension, label, confidence, level, evidence}]
    confidence_method TEXT NOT NULL,
    model_version TEXT,
    generated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, dt)
);
```

`user_profile` 保留为“最新版”服务表（按 `dt` upsert 自 `user_daily_profile`），历史与回放查 `user_daily_profile`。

### 5）样例走查：用户 1008611，批次 T=2026-12-23，处理 T-1=12-22

1. **原始日志**（12-22 共 86 条，节选）：20:03:11 视频App open video（会话 s_9f2）→ 20:03:14 play → 20:07:40 like → 20:09:02 share → 20:26:18 close；21:40:05 资讯站 view news（s_a13）→ 21:42:20 click；22:15:44 视频App open（s_b07）→ 22:16:02 play。
2. **00:30 冻结**：水位线 `event_time < 2026-12-23 00:00`，`dt=2026-12-22` 就绪。
3. **01:00 特征**（近 7 天）：events 860、sessions 42、active_days 6、App 740 / 网站 120；18–23 点占比 0.61（大盘 0.18）；video 0.83（大盘 0.28）；top actions play 34% / view 21% / like 12% / share 9%；play→like 37 次（31%）；近 3 天 vs 前 4 天晚间事件 +38%。
4. **02:00 向量**：序列模型出 128 维 embedding；下一动作预测 P(play)=0.41、P(view)=0.22（用于次日回放）。
5. **03:00 变化分**：JS 0.41、|z| 0.8 → `0.5×0.41 + 0.3×0.8 = 0.45 > 0.2`，进入当日 LLM 名单。
6. **03:30 LLM 提假设 + SQL 校验**：
   - H1 晚间型：18–23 点占比 0.61、lift 3.4、n=860 → 通过，可信度 0.72（中）。
   - H2 视频偏好：0.83、lift 2.96、n=860 → 通过，可信度 0.80（高）。
   - H3 追剧型（LLM 组合标签，规则“单会话连续 play ≥ 3 次且 ≥ 25 分钟的会话占比 ≥ 0.5”）：11/42 = 0.26 → 不通过，进假设池。
   - R1 高频短会话型（规则标签）：42/6 = 7 次/天、会话时长中位 2.4 分钟；support 0.64、lift 1.83、n=42 → 通过，可信度 0.56（中）。
7. **04:45 写回**：`user_daily_profile(user_id=1008611, dt=2026-12-22)` 写 `log_summary`（4 句 + stats）与 3 个 `behavior_tags`；`user_profile` 按 `version=20261222` upsert。
8. **06:00 对外 + 次日验证**：12-23 20:07 首事件为 play，与向量预测 top1 一致（回放命中）；下游读“晚间型 + 视频偏好”做 20:00 后触达；H3 于 12-30 用新窗口重验，通过则升级为标签并固化为规则。若当日变化分 < 0.2，则跳过 LLM，只更新规则标签与 stats、沿用上一版叙述。

## 生产级约束、口径风险与边界

- **预聚合只覆盖新数据**：物化视图是插入触发器，改口径要重建或补数；`ReplacingMergeTree` 去重是最终一致，别把它当强约束。
- **别把分析压时序库**：明细只做“用户 + 时间窗”扫描与回放；Top-K、漏斗、留存走物化视图；训练样本与全量历史放 Paimon/Iceberg，按需回灌。
- **LLM 不是全量跑的**：全量逐用户调用在 1 亿 MAU 量级不可承受；必须分层触发 + prompt caching + 长尾走规则。
- **特征泄漏**：所有窗口特征用事件时间且截至 T；训练/回放时冻结特征快照；不要把“画像生成时间之后的事件”算进去。
- **幻觉**：自然语言叙述不得包含没有 SQL 证据的推断；标签进库前必须过校验，LLM 只负责“提假设”和“写解释”。
- **论文数字不能当验收**：HSTU 线上 +12.4%、PinFM 新 item 互动 +20%、BehaveGPT 离线 recall +10% 的口径各不相同，且都不产出习惯标签；Mem0/Zep 的分数是对话记忆基准的厂商自报。验收只看本业务回放与 A/B。

## 未查清缺口与置信度

- **高置信（官方文档 / 仓库已核实）**：ClickHouse `sequenceMatch`/`sequenceCount`/`windowFunnel`/`retention`/`groupArray`/`topK`/`uniqCombined` 函数与 `AggregatingMergeTree` + MV、Kafka 引擎、TTL、排序键基准；Doris Routine Load / 异步 MV / 前缀索引；StarRocks 主键表；Flink SESSION TVF；Paimon 2.1.1；PostHog MIT 与事件表字段；各开源仓库许可与版本（generative-recommenders、Transformers4Rec、RecBole、Chronon、pgvector、LangGraph、mcp-clickhouse、Mem0、Graphiti、Letta）；DataFinder AI 行为研究文档与 Amplitude AI 页面；OpenAI / Anthropic 结构化输出与缓存文档。
- **中/低置信**：DataFinder 的 AI 行为研究为 Beta 邀测，效果与内部实现未公开；Mixpanel Spark AI / 神策 AI Growth Team 仅厂商页；Chronon 许可按公开信息标 Apache-2.0（未逐页打开 LICENSE）；Snowplow `snowplow-rdb-loader` 使用 Limited Use License（各仓库许可不一）；PostHog AI 上线时间未核实；TGT 未检索到官方代码。
- **未查清缺口**：① 没有公开的“这套栈”端到端性能/成本基准；② ClickHouse vs Doris 在“用户 + 时间窗口”上的官方对比数字；③ ClickHouse `sessionize` 是否存在（官方聚合函数页未收录）；④ Feast 最新版本与在线存储一致性细节；⑤ pgvector / Milvus 精确最新版本号；⑥ 国内 CDP 产品的内部实现；⑦ 真实行为日志上“画像 → 业务指标”的公开 A/B；⑧ EU AI Act 对画像的具体条款。

## 建议下一步

1. **第 1 周（存储 + 特征）**：建 `events` 表 + `user_hourly` 物化视图；写 10 个 SQL 特征（时段直方图、频率、Top 类别/动作、漏斗、转移矩阵、变化分）；导出 1 万用户特征宽表。
2. **第 2 周（智能体 + 画像库）**：LangGraph 五节点图（load → summarize → propose → validate → write）+ Postgres 画像表 + pgvector；抽 200 个用户人工审计断言与证据，调阈值。
3. **第 3 周（回放评测）**：冻结 T 时刻特征，对比“有画像 vs 无画像”预测 T+1 下一动作/次日活跃；有增量再进入第 3 期（序列模型 + 用户向量），没有增量就回到特征口径与标签词表。
4. **待拍板**：存储选 ClickHouse 还是 Doris（已有集群则跟随现有运维）；日更 SLA 时点（如 06:00 前画像可用）；LLM 触发比例与预算上限；合规口径（是否允许推断敏感属性、标签删除接口如何同步下游）。
