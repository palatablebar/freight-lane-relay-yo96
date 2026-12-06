# 接口与数据契约规范 (`SPEC.md`)

## 1. 核心数据契约

### 1.1 干线班次余舱变更事件（`ShiftDeltaEvent` / `ShiftRecord`）

| 字段 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `event_id` | `str` | 非空，全局幂等键 | 变更流事件唯一标识 |
| `shift_id` | `str` | 非空 | 干线班次编码（如 `SHG-BJS-0800-A1`） |
| `revision_seq` | `int` | `>= 1`，按 `shift_id` 单调递增 | 班次修订序列号，低于高水位的乱序事件被隔离 |
| `origin_city` / `dest_city` | `str` | 2-4 位大写城市代码且互不相等 | 起运与到达分拨城市 |
| `hub_city` | `str` | 城市代码 | 途经或中转枢纽 |
| `corridor_code` | `str` | 大写干线编号 | 所属高速干线走廊（如 `G1-JINGHA`） |
| `vehicle_bay` | `str` | 非空 | 装车月台编号，用于半开时刻窗冲突检测 |
| `depart_epoch_min` / `arrive_epoch_min` | `int` | `0 <= depart < arrive` | 半开发车与到达时间窗 `[depart, arrive)`（分钟） |
| `capacity_tons` / `remaining_tons` | `float` | 有限数，`0 <= remaining <= capacity` | 核定载重与剩余可用吨位 |
| `capacity_cbm` / `remaining_cbm` | `float` | 有限数，`0 <= remaining <= capacity` | 核定容积与剩余可用立方米 |
| `on_time_rate` | `float` | `[0.0, 1.0]` | 历史准点率 |
| `rate_per_ton` | `float` | `> 0` | 干线吨运价（元/吨） |
| `service_tier` | `str` | `express_trunk \| trunk_direct \| hub_relay \| cold_chain_express` | 班次时效等级 |
| `status` | `str` | `ACTIVE \| HALTED \| CANCELLED \| COMPLETED` | 班次运行状态 |

### 1.2 索引策略配置（`CorridorIndexPolicy`）

位于 `configs/corridor_index_policy.json`，任意字段修改均会改变其规范化 SHA-256 摘要 `policy_digest`：

- `channel_weights`：`corridor_lexical`、`timeliness_vector`、`sla_reliability` 三路融合权重
- `vector_scales`：6 维时效与余舱特征缩放系数
- `softmax_temperature`：多路融合分数概率校准温度
- `hub_relay_penalty`：中转接驳等级惩罚项
- `max_ring_generations`：世代指针环保留历史上限
- `compaction_dead_ratio`：触发段压缩的死班次比例阈值
- `full_rollback_affected_ratio`：停运波及比例超过该值时触发整代回退

## 2. SQLite WAL 持久化表结构

数据库默认开启 `PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA foreign_keys=ON; PRAGMA busy_timeout=5000;`：

1. `ring_pointer`：单行表（`id = 1`），记录 `active_generation`、`previous_generation`、`policy_digest`、`reason`、`updated_at`
2. `generations`：不可变世代元数据清单（`generation_id`、`parent_generation`、`status`、`shift_count`、`tombstone_count`、`segment_checksum`）
3. `generation_shifts`：按 `(generation_id, shift_id)` 存储每个世代的活跃班次完整快照及 OD/走廊二级索引
4. `shift_tombstones`：按 `(generation_id, shift_id)` 记录已停运/撤单班次墓碑与压缩状态
5. `index_segments`：按 `(generation_id, policy_digest)` 持久化双模索引段 JSON 与校验和
6. `halt_receipts`：存储带 HMAC-SHA256 签名的极端天气停运撤单回滚凭证
7. `audit_snapshots`：存储守恒核验与零僵尸探针审计记录及导出摘要

## 3. CLI 与 HTTP API 规范

### 3.1 CLI 子命令 (`python3 -m freight_lane_index.cli`)

- `demo`：在临时 WAL 数据库中执行完整正常发布、单条/拼批不变检索、暴雪走廊停运、墓碑压缩与零僵尸快照审计并输出 JSON
- `degraded`：执行脏流隔离、CAS 冲突检测、极端 Logit 稳定校准、空命中安全返回与强制整代回退并输出 JSON
- `publish --db <path> --input <json> [--expected-gen <int>]`：增量发布班次流并物化双模段
- `halt-corridor --db <path> (--notice <json> | --corridor <code> ...)`：执行紧急停运撤单或整代回退
- `match --db <path> (--origin <c> --dest <c> | --batch-file <json>)`：查询活跃世代可用干线班次
- `audit --db <path> [--export <json_path>]`：执行守恒核验、零僵尸探针及原子快照导出

### 3.2 HTTP API (`python3 -m freight_lane_index.server`)

- `GET /healthz`：返回服务状态、SQLite WAL 模式、当前 `active_generation` 与 `policy_digest`
- `GET /routes`：返回全部端点清单及所属模块
- `GET /api/generations`：查看当前指针与世代环历史
- `POST /api/stream/publish`：校验变更流、CAS 切换世代并物化双模段（CAS 冲突返回 HTTP 409）
- `POST /api/index/policy`：更新索引策略并触发基于策略摘要的缓存失效与段重建
- `GET /api/index/cache`：查询缓存命中、失效与重建计数
- `POST /api/match` / `POST /api/match/batch`：单条与拼批不变路由检索。直连命中为空时同一响应内附带枢纽接续字段：`relay_candidate_count`（通过硬过滤的两段组合数）、`relay_hits[]`（每个组合含 `hub_city`、`first_leg`/`second_leg` 两段班次、`hub_connection_buffer_min` 同枢纽换装缓冲、`total_handling_min`、`combined_rate_per_ton` 与三路分解分及校准概率）、`relay_empty_reason`（`relay_unserved_no_hub_chain` 表示网络中不存在同枢纽两段链，`no_relay_combination_meets_buffer_capacity_or_window` 表示链存在但组合全部被 45 分钟缓冲/整票容量/时窗/停运硬条件拒绝）
- `POST /api/weather/halt` / `GET /api/weather/receipts`：触发停运撤单回滚与查询签名凭证
- `POST /api/pruner/compact`：扫描悬空引用并压缩墓碑与旧世代索引段
- `POST /api/audit/snapshot`：运行守恒与零僵尸审计并可选原子落盘快照

## 4. 核心不变量

1. **半开区间无假冲突**：相邻发车窗 `[t0, t1)` 与 `[t1, t2)` 不触发同车台冲突。
2. **乐观锁并发安全**：任意陈旧 `expected_generation` 的写入或回退均被拒绝且不修改活跃指针。
3. **单条与拼批逐位一致**：同一活跃世代下 `match_single(q)` 与 `match_batch([..., q, ...])` 对应结果逐字段相等。
4. **数值稳定与空命中安全**：任意有限 Logit 校准概率和恒为 1.0；空候选集不抛异常。
5. **零僵尸班次与容量守恒**：停运或回退完成后，活跃世代 WAL 班次集合、OD 倒排集合、向量集合及剩余吨位/方量总和严格一致，且已停运班次在实时检索中的命中数恒为 0。
6. **直达停运的同枢纽两段接续**：直连 OD 倒排无存活命中时，匹配入口在同一请求内回退枢纽倒排，仅放行满足全部硬条件的 `起运点->枢纽` 与 `枢纽->目的地` 两段组合——两段在同一枢纽换装且 `二段发车 - 一段到达 >= 45` 分钟、两段各自余舱（吨位与方量）都能装下整票货、两段均为非墓碑 ACTIVE 且满足查询时窗与冷链/危险品约束；任一段停运、余舱不足或缓冲不够的组合一律拒绝。直连命中优先，存在直连命中时不返回接续负载。
7. **接续排序不受余舱松紧失真**：余舱容量只作为硬过滤门槛，不进入接续评分；接续向量将余舱 slack 两维置零、SLA 仅取准点率，融合分由词面/时效向量/准点率与确定性换装时延惩罚构成，并以 `(-fused, 一段发车, 换装缓冲, 组合均价, 两段 shift_id)` 全序键决胜，保证任意输入排列下结果确定。
