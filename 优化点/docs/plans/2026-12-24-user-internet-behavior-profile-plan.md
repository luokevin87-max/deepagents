# 用户上网行为画像平台（强加密流量版）：初步方案 v0.3

- 日期：2026-12-24
- 状态：v0.3，按“默认假设”重写；5 个未知事实用 **Day-0 数据体检** 补齐，不阻塞设计
- 级别：L3 里程碑规格（跨存储 / 身份识别 / 特征 / 输出契约 / 日更编排）
- 背景调研：[2026-12-23 可落地工程方案盘点](../research/2026-12-23-user-behavior-persona-implementation-playbook.md)
- 与 v0.2 的关系：v0.2 假设“网站/App、分类、动作”是现成字段；强加密场景下这三个字段不存在，本版改为从 **证书 + 五元组 + 包特征** 推断“服务簇 / 流类型 / 实体”，再做组合特征与画像。v0.2 作废。

## 0. 未知事实怎么处理：假设登记 + Day-0 数据体检

暂时不知道没关系。做法是：**每个未知项给一个默认假设 + 一个降级开关**；开工前拿 1 天脱敏样本做一次“数据体检”，把假设换成实测值（`data_capability.yaml`），流水线按开关自动选特征集。

| 编号 | 未知事实 | 默认假设 | 不成立时怎么降级 |
| --- | --- | --- | --- |
| A1 | 证书能看到哪些字段（指纹 / Subject / Issuer / SAN / 有效期） | 指纹、Issuer、SAN 可得；可能来自 TLS 代理或 TLS 1.2 握手 | 拿不到 → `cert_id=0`，服务簇退化为“目的 IP/ASN 簇”，依赖身份标签的可信度 ×0.5 |
| A2 | SNI / 域名是否可见 | 部分流量有 SNI（ECH / QUIC 可能没有） | 没有 → 只用证书 + IP + 包特征切簇 |
| A3 | 用户怎么映射（DHCP / 802.1X / Portal / NAT） | 至少有其中一种，可映射到 `user_id` | 没有 → 实体退化为“设备”（IP 哈希，`entity_type=device`）；NAT 下用 (IP, 端口, 时间) 映射 |
| A4 | 包特征粒度 | NetFlow / IPFIX 级 flow 摘要 | 只有 pcap → 特征更丰富；只有聚合 → 用最小特征集（字节/包数/时长） |
| A5 | 规模 | 10 万用户、5,000 万 flow/日、热数据 180 天 | 实测后调集群与 TTL |

**Day-0 数据体检清单**（拿 1 天样本即可回答）：字段清单与缺失率；证书字段可得率；SNI 可得率；TLS 1.3 / QUIC 占比；JA3/JA4 是否有；用户映射来源是否有；flow 还是 pcap；flow 数/日与日均包数；各字段样例值。产出 `data_capability.yaml`（布尔开关 + 缺失率），特征清单按开关启用。

## 1. 要做什么（外部可见变化）

- **输入**：加密流量的 **flow 记录**（五元组 + 时间 + 上下行字节/包数 + 包大小与到达间隔统计 + TLS 元数据 + 证书信息），不是明文事件。
- **每天 T 日 06:00 前**，为每个实体（用户，缺映射时为设备）产出三件套：
  1. **上网日志汇总**：3–5 句中文 + 固定字段统计（流数、会话数、活跃时段、上下行流量、流类型分布、服务簇分布、近期变化）；**没有明文域名时，用“服务簇 + 流类型”描述**，不编造 App 名。
  2. **行为标签**：时段节律、流量行为类型、服务簇偏好、组合模式、生命周期五类，每个标签带证据与识别可信度。
  3. **可信度**：`证据可信度 × 识别可信度`；证据可信度由公式算（支持度、lift、样本量、稳定性），识别可信度按“证书是否唯一 / 是否共享 / 是否只靠 IP / 是否只靠包特征”分档。
- **查询**：按 `entity_id` 查最新画像；按 `dt` 批量导出；`T→T+1` 回放（次日数据就绪后跑）。
- **不训练模型**：流类型用规则阈值；服务簇用证书指纹分组；需要聚类时用无监督分组（HDBSCAN / k-means），按周重算、版本化，不当作训练模型；用户向量用免训练分块向量。

## 2. 输入数据模型

### 2.1 flow 表（核心事实表）

```sql
CREATE TABLE IF NOT EXISTS flows (
    flow_id       UInt64,                       -- hash(五元组 + start_time)
    entity_id     UInt64,                       -- 用户 ID（有映射）或设备 ID（无映射）
    entity_type   Enum8('user' = 1, 'device' = 2),
    start_time    DateTime64(3, 'Asia/Shanghai'),
    end_time      DateTime64(3, 'Asia/Shanghai'),
    duration_ms   UInt32,
    src_ip_id     FixedString(16),              -- 带密钥 HMAC-128，IPv4/IPv6 分域
    src_port      UInt16,
    dst_ip_id     FixedString(16),
    dst_port      UInt16,
    protocol      Enum8('other' = 0, 'tcp' = 6, 'udp' = 17),
    bytes_up      UInt64,
    bytes_down    UInt64,
    packets_up    UInt32,
    packets_down  UInt32,
    pkt_size_mean UInt16,
    pkt_size_std  UInt16,
    iat_mean_ms   UInt32,
    iat_p95_ms    UInt32,
    burst_count   UInt16,
    tls_version   LowCardinality(String),       -- TLS1.2 / TLS1.3 / QUIC / unknown
    sni           String,                       -- 有则填，无则空
    ja3           String,
    ja4           String,
    cert_id       UInt32,                       -- 0 = 证书不可见
    flow_type     LowCardinality(String),       -- 规则推断，见 §4.2
    ingest_time   DateTime64(3) DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(ingest_time)
PARTITION BY toYYYYMMDD(start_time)
ORDER BY (entity_id, start_time, flow_id)
TTL toDateTime(start_time) + INTERVAL 180 DAY
SETTINGS index_granularity = 8192;
```

- 排序键 `(entity_id, start_time, flow_id)`：按“实体 + 时间窗口”查询走前缀索引；`entity_id` 基数低于毫秒级时间，符合“复合键按基数升序”的官方建议。
- 高基数 `src_ip_id` / `dst_ip_id` / `cert_id` 不进排序键；明文 IP 只在受限 `ip_map` 表。
- 原始 pcap 只短期留存（建议 7 天）用于回溯与特征补算，长期只留 flow 特征。

### 2.2 字典与映射表

```sql
CREATE TABLE IF NOT EXISTS cert_dict (
    cert_id UInt32, fingerprint String, subject String, issuer String, san String,
    san_count UInt16, not_before DateTime, not_after DateTime, is_self_signed UInt8, version UInt16
) ENGINE = ReplacingMergeTree(version) ORDER BY cert_id;

CREATE TABLE IF NOT EXISTS entity_ip_map (       -- DHCP / 802.1X / Portal / NAT 日志归一
    ip_id FixedString(16), ip_start DateTime, ip_end DateTime,
    entity_id UInt64, entity_type Enum8('user' = 1, 'device' = 2),
    source LowCardinality(String)                -- dhcp / 8021x / portal / nat
) ENGINE = ReplacingMergeTree ORDER BY (ip_id, ip_start);

CREATE TABLE IF NOT EXISTS service_cluster (     -- 服务簇（证书簇 / 降级簇）
    cluster_id UInt32, cluster_key String,       -- 指纹 / SNI 模式 / IP-ASN
    issuer String, cert_id UInt32, sni_pattern String, asn UInt32,
    id_level LowCardinality(String),             -- cert_unique / cert_shared / ip_asn / flow_only
    purity Float32, cluster_version UInt16, alias String
) ENGINE = ReplacingMergeTree(cluster_version) ORDER BY cluster_id;

CREATE TABLE IF NOT EXISTS ip_map (              -- 仅授权角色可查，画像链路不读
    ip_id FixedString(16), ip String, first_seen DateTime, last_seen DateTime
) ENGINE = AggregatingMergeTree ORDER BY ip_id;
```

### 2.3 每日批算聚合表

```sql
CREATE TABLE IF NOT EXISTS entity_day_cluster (
    entity_id UInt64, dt Date, cluster_id UInt32,
    flows UInt32, bytes_down UInt64, bytes_up UInt64
) ENGINE = ReplacingMergeTree PARTITION BY toYYYYMM(dt)
ORDER BY (entity_id, dt, cluster_id) TTL dt + INTERVAL 400 DAY;

CREATE TABLE IF NOT EXISTS entity_day_flowtype (
    entity_id UInt64, dt Date, flow_type LowCardinality(String),
    flows UInt32, bytes_down UInt64, bytes_up UInt64
) ENGINE = ReplacingMergeTree PARTITION BY toYYYYMM(dt)
ORDER BY (entity_id, dt, flow_type) TTL dt + INTERVAL 400 DAY;

-- 每日批：按 dt 从 flows FINAL 重算，幂等覆盖（不用物化视图，避免重试重复计数）
INSERT INTO entity_day_flowtype
SELECT entity_id, toDate(start_time) AS dt, flow_type,
       count() AS flows, sum(bytes_down) AS bytes_down, sum(bytes_up) AS bytes_up
FROM flows FINAL
WHERE start_time >= '2026-12-22 00:00:00' AND start_time < '2026-12-23 00:00:00'
GROUP BY entity_id, dt, flow_type;
```

## 3. 时序库选型（与 v0.2 相同结论）

| 候选 | 适配点 | 结论 |
| --- | --- | --- |
| **ClickHouse**（Apache-2.0） | 排序键 `(entity_id, start_time, flow_id)` 前缀稀疏索引；按天分区 + TTL；`ReplacingMergeTree` 去重；Kafka 引擎；批算聚合成熟 | **首选** |
| Apache Doris（Apache-2.0） | Routine Load 导入 JSON；异步物化视图；前缀索引 | 备选（已有集群则用） |
| StarRocks（Apache-2.0） | 主键表、异步物化视图 | 次备选 |
| InfluxDB 3 / TimescaleDB / GreptimeDB / TDengine | 面向“指标曲线”，不是“高基数实体 × 时间 × 多维事件明细” | 不作主库，可做监控辅库 |

**推荐**：ClickHouse 主库；同一份数据只进一个主库，Doris / StarRocks 是替换选项。容量估算（按 10 万实体、5,000 万 flow/日，属推算，待 Day-0 校准）：原始约 5 GB/日，压缩 10–15× 后 0.3–0.5 GB/日；含聚合、字典、特征表约 1.3–1.5×，180 天约 70–130 GB。

## 4. 身份层（强加密版新增）：从证书 / 五元组 / 包特征到“服务簇 + 流类型 + 实体”

### 4.1 服务簇（替代“网站 / App”）

- **主键**：证书指纹（SHA-256）→ `cluster_id`；同一证书挂多个域名/对象的，用 SAN、SNI、目的 IP/ASN 再切分。
- **共享证书处理**：`san_count > 10` 或一个指纹下出现多个 SNI 时，标记 `id_level=cert_shared`，按 SNI 模式（或目的 IP/ASN）拆子簇。
- **降级链**：证书不可见 → 目的 IP/ASN 簇（`id_level=ip_asn`）；连 IP 都不可靠 → 纯包特征簇（`id_level=flow_only`，只做行为相似，不当“服务”用）。
- **命名**：簇 ID 稳定为 `c_000123`；若指纹库/人工能确认，填 `alias`（如“某视频 CDN”）；**没有确认前不写 App 名**，日志汇总里写“服务簇 c_000123”。
- **识别可信度 `id_conf`**（进最终可信度）：证书唯一且簇纯度高 ≥0.9 → 0.9；共享证书但 SNI 可切 → 0.7；只靠 IP/ASN → 0.5；只靠包特征 → 0.4。

### 4.2 流类型（替代“动作”）

默认规则阈值（**配置项，Day-0 用样本分位数校准**）：

| 流类型 | 默认规则（同时满足） | 含义 |
| --- | --- | --- |
| `streaming` 长流 | `duration ≥ 60s` 且 `bytes_down ≥ 1 MB` 且 `down/up ≥ 5` | 看视频、直播、长连接下载流 |
| `short_req` 短请求 | `duration < 5s` 且 `bytes_down < 100 KB` | 刷网页、API 调用、心跳前奏 |
| `download` 下载 | `duration < 30s` 且 `bytes_down ≥ 1 MB` 且 `down/up ≥ 10` | 文件/安装包/更新下载 |
| `upload` 上传 | `bytes_up ≥ 200 KB` 且 `up/down ≥ 1` | 上传文件、备份、发图/视频 |
| `heartbeat` 心跳长连接 | `duration ≥ 60s` 且 `packets_down ≤ 20` 且 `pkt_size_mean < 200B` | IM 在线、推送通道 |
| `other` | 其余 | 兜底 |

- 先规则后聚类：规则跑通后，如需更细的流类型，在 flow 特征上做 HDBSCAN / k-means（无监督、按周重算、版本化），簇再人工或 LLM 命名。
- `flow_type` 写回 `flows` 表（或每日批算时临时生成）。

### 4.3 实体映射（替代“用户 id”）

- `entity_ip_map` 合并 DHCP / 802.1X / Portal / NAT 日志；NAT 场景用 `(ip, 端口, 时间)` 映射到 `entity_id`。
- 映射不到 → `entity_type=device`，用 IP 哈希做实体；日志汇总里注明“设备级画像”。
- 映射表晚到：按天回填 `flows.entity_id`（`ALTER TABLE UPDATE` 或重写分区）。

## 5. 特征分析

### 5.1 时序特征（单实体 × 窗口）

| 维度 | 特征 | 口径 |
| --- | --- | --- |
| 时段节律 | 24 小时流数直方图、峰值小时、4 段时段熵、星期直方图、24h/168h 自相关 | 窗口 30 天 |
| 流量规模 | 1d/7d/28d flow 数、会话数、上下行字节、包数、平均流时长 | 窗口 1d/7d/28d |
| 流类型分布 | 各 `flow_type` 的流数占比与字节占比、Top 流类型 | 7 天 |
| 服务簇分布 | Top 服务簇（按字节 / 流数）、簇数、集中度 HHI、颁发者分布、自签名占比 | 7 天 |
| 客户端指纹 | JA3/JA4 Top-K（若可得） | 7 天 |
| 目的地多样性 | 独立目的 IP 数、ASN 数、端口数、目的地熵 | 7 天 |
| 并发与突发 | 峰值并发流数、突发次数、Δt 中位 / IQR | 7 天 |
| 趋势变化 | 7d vs 28d 斜率、z-score、JS 漂移 | 参考统计取截至 T-1 的大盘滚动 28 天 |

### 5.2 组合特征（证书簇 × 流类型 × 时段）

| 组合特征 | 口径 | 例子（实体 1008611，7 天） |
| --- | --- | --- |
| 服务簇 × 流类型 | 同一簇内各流类型的字节占比 | `c_000123 × streaming` 占下行字节 61% |
| 组合模板 | Top-2 服务簇 + 主流量类型拼接 | `c_000123 + streaming` |
| 流类型序列 | 按时间排序的流类型转移 `P(b \| a, Δt 桶)` | `short_req → streaming` 占 34% |
| 跨簇转移 | 10 分钟 / 1 小时内从簇 A 到簇 B | `c_000123 → c_000456` 3 次/周 |
| 时段 × 流类型 | 某时段的流类型字节占比 | 晚间 20–23 点 `streaming` 占 78% |
| 组合漂移 | 近 7d 组合 vs 前 28d 组合的 JS | +0.18 |
| 组合标签规则 | 主簇 ≥ 0.5 字节、主流类型 ≥ 0.5 字节、共现天数 ≥ 4/7、3 窗口稳定 | “晚间长流型” |

- 组合标签证据：`support = 共现天数 / 活跃天数`（如 6/7 = 0.86），`baseline = 大盘同日同组合天数占比`（如 0.25），`n = 活跃天数`，`stability = 3 窗口通过数 / 3`。
- 输出到 `behavior_tags` 的 `combo_pattern` 维度。

### 5.3 免训练分块向量（不变）

- 特征块：时段 24、星期 7、流类型 K、服务簇 K、动作转移 M、节律 6、趋势 4、组合 K（≈ 120 维）。
- 分布类 `sqrt(p)`（Hellinger）；计数类 `log1p + z-score`（参考统计截至 T-1）；块权重配置；拼接后 L2 归一化。
- 新增特征 = 新增一块；`vector_version` 递增；旧版本保留。

## 6. 输出契约

```json
{
  "entity_id": 1008611, "entity_type": "user", "dt": "2026-12-22", "version": "20261222",
  "window_start": "2026-12-16", "window_end": "2026-12-22",
  "valid_until": "2027-01-21", "generated_at": "2026-12-23T05:10:00+08:00",
  "log_summary": {
    "text": "近 7 天活跃 6 天、42 个会话、1,240 条流（域名不可见，以服务簇与流类型描述）。集中在 20–23 点（61%，大盘 18%）；长流（streaming）占下行字节 78%，服务簇 c_000123 占下行字节 61%；短请求占流数 64%；近 3 天晚间流量较前 4 天 +38%。",
    "stats": {"flows": 1240, "sessions": 42, "active_days": 6, "bytes_down": 183000000, "bytes_up": 9200000,
              "top_window": "20-23", "window_share": 0.61, "top_flow_type": "streaming", "flow_type_byte_share": 0.78,
              "top_cluster": "c_000123", "cluster_byte_share": 0.61, "delta_7d_vs_28d": 0.38},
    "coverage": 0.86
  },
  "behavior_tags": [
    {"tag_id": "time_evening", "dimension": "time_rhythm", "label": "晚间型", "confidence": 0.72, "level": "medium",
     "evidence": {"support": 0.61, "baseline": 0.18, "lift": 3.39, "n": 1240, "n_unit": "flows", "stability": "3/3", "id_conf": 1.0}},
    {"tag_id": "flow_streaming", "dimension": "traffic_type", "label": "长流视频型", "confidence": 0.73, "level": "medium",
     "evidence": {"support": 0.78, "baseline": 0.35, "lift": 2.23, "n": 1240, "n_unit": "flows", "stability": "3/3", "id_conf": 1.0}},
    {"tag_id": "cluster_c000123", "dimension": "service_cluster", "label": "服务簇 c_000123（共享证书，按 SNI 切分）", "confidence": 0.55, "level": "medium",
     "evidence": {"support": 0.61, "baseline": 0.12, "lift": 5.08, "n": 1240, "n_unit": "flows", "stability": "3/3", "id_conf": 0.7}},
    {"tag_id": "combo_evening_streaming", "dimension": "combo_pattern", "label": "晚间长流型", "confidence": 0.67, "level": "medium",
     "evidence": {"support": 0.86, "baseline": 0.25, "lift": 3.43, "n": 7, "n_unit": "days", "stability": "3/3", "id_conf": 1.0}}
  ],
  "confidence_method": "evidence_conf=0.5*wilson_lb(support,n)+0.3*min(1,max(0,ln(lift))/ln(5))+0.2*stability; confidence=evidence_conf*id_conf",
  "model_version": "profile-encrypted-2026.12"
}
```

- **证据可信度**：`0.5×wilson_lb(support,n) + 0.3×min(1, max(0, ln(lift))/ln(5)) + 0.2×stability`；`baseline` 做 `max(baseline, 0.01)` 平滑；`stability` = 最近 3 个 7 天窗口通过次数 / 3。
- **最终可信度**：`confidence = evidence_conf × id_conf`；`id_conf` 见 §4.1（证书唯一 0.9 / 共享证书按 SNI 切 0.7 / 仅 IP·ASN 0.5 / 仅包特征 0.4）；纯流量形状类标签（如“晚间型”“长流型”）`id_conf = 1.0`。
- **分级**：≥ 0.75 高、0.55–<0.75 中、< 0.55 只进假设池。阈值在 200 人独立审计集上校准。
- **标签维度 v1**：`time_rhythm`（晨间/日间/晚间/夜猫/规律）、`traffic_type`（长流视频/短请求浏览/下载/上传/心跳长连接/高并发混合）、`service_cluster`（主服务簇 + 识别级别）、`combo_pattern`（类别组合）、`lifecycle_state`（稳定活跃/新晋/回流/流失预警/迁移）。**语义偏好标签（视频/购物…）本期不产出**，除非簇有确认的 `alias`。
- **LLM 角色**：只写 `log_summary.text` 与提候选组合标签；每个数字必须能在 `stats` 回查；标签过 SQL 校验；`id_conf` 与 `evidence_conf` 由代码算。发给 LLM 的摘要中 `cluster_id` / `entity_id` 假名化，不出域名与明文 IP。

## 7. 日更流程

| 时点 | 任务 | 产出 |
| --- | --- | --- |
| 00:30 | 冻结 T-1 的 flow 数据（`start_time < T 00:00`） | `dt=T-1` 就绪 |
| 00:50 | 实体映射回填（`entity_ip_map`）、服务簇/流类型标注（规则或周更聚类版本） | `flows.entity_id / flow_type` |
| 01:00 | 批算 `entity_day_flowtype`、`entity_day_cluster`（`flows FINAL`） | 聚合表 |
| 01:30 | 时序特征 + 组合特征 | `user_features_daily(dt)`、`user_combo_features(dt)` |
| 02:00 | 免训练分块向量 | `user_vector_block(dt)` |
| 03:00 | 变化分筛选（决定谁调 LLM） | 当日 LLM 名单 |
| 03:30 | LLM 汇总文案 + 候选标签（可关） | `log_summary.text`、候选 claims |
| 05:00 | SQL 校验 + 可信度（证据 × 识别）+ 写回 | `entity_daily_profile`、`entity_profile` |
| 05:30 | 下游同步 | 导出 / 缓存 |
| 06:00 | SLA：画像可用 | 超时告警 |
| 次日 07:00 | `T→T+1` 回放评测 | 命中率、稳定率 |

## 8. 风险、边界与合规

- **识别风险**：证书不可见 / 共享证书 / 通配符 / CDN → 服务簇粒度粗，`id_level` 与 `id_conf` 如实标注，不硬猜 App 名；簇命名需人工确认。
- **流类型阈值漂移**：阈值是配置项，按样本校准；每月复盘一次分布，必要时升版本。
- **NAT / 映射缺失**：无映射时输出设备级画像，`entity_type=device`；NAT 下必须用 (IP, 端口, 时间) 映射。
- **包特征成本**：pcap 只留 7 天；长期只存 flow 摘要；原始包不进入画像链路。
- **合规**：流量元数据 + 证书 + 包特征仍属个人信息；不做内容还原；明文 IP 只在受限表；按《个人信息保护法》第 24 条与《互联网信息服务算法推荐管理规定》第 17 条落地（关闭选项 + 可删除标签）；删除接口覆盖画像表、向量、审计日志、LLM 缓存；企业内网员工场景需额外合规评审。

## 9. 验证标准（PoC，数值待 Day-0 校准）

- **存储**：写入 ≥ 3 万 flow/s（3 节点）；单实体 90 天窗口 P95 ≤ 300ms；1 万实体批量导出 ≤ 10 分钟；压缩比 ≥ 8×。
- **身份层**：证书/SNI/映射字段可得率与缺失率如实记录；`service_cluster` 抽样 200 条核对纯度；流类型规则抽样 200 条人工核对准确率 ≥ 85%。
- **特征**：20 个特征与手算样本对拍一致；point-in-time 抽查无未来数据。
- **标签**：200 实体独立审计集“高”档准确率 ≥ 90%；有 ≥ 3 个已验证标签的实体覆盖率 ≥ 70%。
- **回放**：T 日标签预测 T+1 的主流类型 / 活跃时段，命中率 ≥ 大盘众数基线 + 10pp；标签 7 天稳定率 ≥ 80%。

## 10. 本期不做

跨实体关系画像、序列模型 / 训练型向量、分钟级实时画像、内容还原 / 明文还原、明文 IP 进入画像库、多租户、语义型偏好标签（无确认 alias 时）。

## 11. 可后补的事实（不阻塞，Day-0 数据体检回答）

1. 证书字段可得率与来源（TLS 代理 / TLS 1.2 / 端点）；
2. SNI、DNS、JA3/JA4 是否有，QUIC 占比；
3. 用户映射来源（DHCP / 802.1X / Portal / NAT）与 NAT 粒度；
4. 包特征粒度（flow 摘要 / pcap）与留存期；
5. 规模（flow 数/日、包数/日、保留天数）。
