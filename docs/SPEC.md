# 数据契约与运行规范

## 1. 车货匹配请求规范（`lane_request_schema`）

请求记录为 JSON 对象，核心字段与单位规则如下：

| 字段 | 类型 | 说明与归一化规则 |
|---|---|---|
| `request_id` | `str` | 必填，同批次内不允许重复，重复单进入隔离区 |
| `lane_code` | `str` | 干线编码，例如 `SH-GZ-TRUNK-01` |
| `origin_hub` / `destination_hub` | `str` | 始发分拨中心与到达甩挂站 |
| `dispatch_time` | `str` | 必须含显式时区偏移（`Z` 或 `+08:00` 等），统一换算为 UTC 并按 `bucket_minutes` 向下取整分桶 |
| `cargo_weight` + `weight_unit` | `float` + `str` | 支持 `t/ton/吨`、`kg/公斤/千克`、`g/克`，统一换算至 `kg`（上限 `120000 kg`）并保留带单位展示文本 |
| `line_distance` + `distance_unit` | `float` + `str` | 支持 `km/公里/千米`、`m/米`，统一换算至 `km`（上限 `15000 km`）并保留带单位展示文本 |
| `tractor_type` | `str` | 牵引车规格，默认 `4x2_drop_hook` |
| `requested_contract_version` | `str` | 目标特征契约版本，默认取注册表当前激活版本 `v2` |
| `candidate_carrier_ids` | `list[str]` | 候选车队清单，自动去重并保序；空列表安全进入排序并返回 `EMPTY_CANDIDATES` |

## 2. 双版本在线特征契约（`v1` -> `v2`）

契约配置存于 `configs/feature_contracts.json`，启动时写入 SQLite WAL 注册表：

| `v1` 旧字段（类型） | `v2` 规范字段（类型） | 演进变换规则 |
|---|---|---|
| `snapshot_ts` (`str`) | `snapshot_utc` (`str`) | 字段改名，统一解析为 UTC ISO-8601 |
| `ontime_pct` (`int`, 0–100) | `on_time_rate` (`float`, 0.0–1.0) | 改名 + 整数百分比放宽为 `[0, 1]` 浮点 |
| `unit_price_fen` (`int`) | `quote_cny_per_ton_km` (`float`) | 改名 + 分/吨公里换算为元/吨公里浮点 |
| `tractor_cap_ton` (`int`) | `tractor_capacity_kg` (`float`) | 改名 + 整数吨换算为公斤浮点 |
| `empty_return_pct` (`int`) | `empty_return_ratio` (`float`) | 改名 + 百分比换算为比率浮点 |
| `fleet_tag` (`str`) | `fleet_tags` (`list_str`) | 改名 + 标量标签放宽为字符串列表 |
| `trip_history_scores` (`list_float`) | `recent_trip_metrics` (`list_dict`) | 改名 + 评分列表升级为结构化履约序列点 |
| 新增可选字段 | `drop_hook_turns_7d` (`float`) | 缺失时使用契约默认值 `4.0` |

## 3. 过期与冷启兜底策略（`staleness_fallback`）

- 历史成交切片严格筛选 `dispatch_utc - lookback_days <= event_utc < dispatch_utc`，拒绝未来和同刻数据进入先验统计。
- 优先级：同线路+同车型历史先验（`lane_tractor_prior`） -> 同线路历史先验（`lane_prior`） -> 全局安全先验（`global_prior`）。
- 若上游超时、缺失快照或快照时间超前于请求时刻（`FUTURE_SNAPSHOT_BLOCKED`），立即回退至因果先验；若陈旧时长超过 `max_staleness_sec` 但不足 2 倍阈值，按指数衰减权重与先验融合（`STALE_BLENDED_PRIOR`），超过 2 倍则全量回退（`STALE_FULL_PRIOR_FALLBACK`）。

## 4. 运价估算、温度校准与 OOD 拒识

- 预计整车甩挂报价：`base_hook_fee_cny + ton_km * quote_cny_per_ton_km * (1 - return_load_discount_rate * (1 - empty_return_ratio)) - trailer_swap_subsidy_cny`（仅具备 `drop_hook` 标签时享受挂厢置换补贴）。
- 置信度采用温度缩放 `sigmoid(raw_logit / T)`，配置默认 `T = 2.35`，并支持离线验证集最小化负对数似然拟合 `T`。
- OOD 拒识综合检查欧氏 Z 距离、单维最大绝对 Z 值、能量分数与单价物理区间 `[0.12, 1.65] CNY/ton*km`，命中任一条件即移入 `rejected_ood_offers` 并附原因列表。

## 5. 持久化与原子导出

- 契约库 `feature_contracts.sqlite3` 与血缘库 `feature_lineage.sqlite3` 均开启 `PRAGMA journal_mode=WAL` 与 `PRAGMA synchronous=NORMAL`。
- 血缘快照导出采用同目录临时文件写入、`flush` + `os.fsync` 后 `os.replace` 原子切换，并校验落盘文件 SHA-256 摘要。

## 6. 往返配对锁价（`round_trip_pairing`，M8）

### 6.1 业务裁定原则

对去程单（O→D）报出的「可锁定往返价」必须同时通过两维裁定：

1. **两程能否接上（`assess_connectivity`）**：返程单必须是 D→O 反向走廊（显式枢纽名归一后双向相等；返程单未给枢纽时回退到反向线路编码，如 `SH-GZ-TRUNK-01` ↔ `GZ-SH-TRUNK-01`）；返程货重量不超过线路法定载重上限；车型一致（双方都声明时）；时间链满足
   `去程到达 = 发车 + 里程/速度`、`可接驳时刻 = max(返程货就绪, 去程到达 + 甩挂周转)`，
   且 `可接驳时刻` 不晚于返程提货截止、`可接驳时刻 + 返程里程/速度` 不晚于返程送达截止、返程货等待卡车时间不超过 `max_connect_wait_hours`。任一条件不满足即附原因码（`ROUTE_HUB_MISMATCH` / `RETURN_READY_TOO_LATE` / `PICKUP_DEADLINE_MISSED` / `RETURN_DELIVERY_DEADLINE_MISSED` / `RETURN_WEIGHT_EXCEEDS_CAPACITY` / `TRACTOR_TYPE_MISMATCH`）。
2. **去程发车时限（`RoundTripPolicy`，配置键 `round_trip`）**：以报价时刻 `as_of_utc` 计算距发车分钟数 `lead_minutes`，临发车阈值 `near_departure_minutes`（默认 120），边界为 `lead <= near`。

裁定状态码与动作矩阵：

| 条件 | `decision_code` | 动作 | 报价口径 |
|---|---|---|---|
| `lead < min_quote_lead_minutes`（默认 0，即已过发车） | `OUTBOUND_DISPATCH_PASSED` | 不锁价 | 去程全价 |
| 无任何可接驳返程 | `OUTBOUND_ONLY_NO_CONNECTABLE_RETURN` | 不锁价 | 去程全价（折扣 0） |
| 可接驳候选均已锁定/已撤单 | `OUTBOUND_ONLY_NO_USABLE_RETURN` | 不锁价 | 去程全价 |
| 存在可接驳且 `confirmation_status=CONFIRMED` 的返程 | `ROUND_TRIP_LOCKED` | **原子占用返程单并写配对锁** | 真实配对折扣价 |
| 仅有 `PENDING` 返程且 `lead <= near_departure_minutes` | `OUTBOUND_SOLO_NEAR_DEPARTURE` | 不锁价、不占返程单 | 去程全价（不承诺返程折扣），另给 `indicative_round_trip_price_cny` |
| 仅有 `PENDING` 返程且时间充裕 | `ROUND_TRIP_QUOTE_PENDING_CONFIRM` | 仅出指示性往返价 | 去程全价入精排；指示价展示折扣空间，确认后可经 `/round-trip/locks` 锁 |

候选排序为确定性键 `(时间裕量 desc, 计划接驳时刻 asc, return_order_id asc)`。

### 6.2 运价公式（精排与回执/台账同源）

- 去程全价（无实际配对，折扣率 0）：
  `solo = max(100, base_hook_fee_cny + ton_km_out * rate - trailer_swap_subsidy_cny[仅 drop_hook 标签])`。
- 锁定价：`locked = max(100, base_hook_fee_cny + ton_km_out * rate * (1 - discount) - subsidy)`，
  其中 `discount = round_trip.paired_discount_rate`（配置为 `null` 时取运价卡 `return_load_discount_rate`）。
  与 M5 公式族一致，但折扣来源从「车队历史空返率统计折扣 `card_rate*(1-empty_return_ratio)`」替换为「已实际配对返程单支撑的真实折扣」；未锁价链路一律 `discount=0`，绝不把无法兑现的折扣送入精排。
- 精排逐车队使用 `realizable_carrier_quote`：以候选车队自身 `quote_cny_per_ton_km` 与 `fleet_tags`（是否享挂厢补贴）计算上述可兑现价，经 `TariffFeatureJoiner.join_batch(quote_overrides=...)` 覆盖 `estimated_quote_cny` 与 `price_competitiveness` 后再进入线性精排；默认链路不传覆盖，输出与历史完全一致。
- 返程运费：返程单显式 `freight_cny` 优先；否则 `return_base_fee_cny + (return_weight_kg/1000) * return_distance_km * return_rate`（`return_rate` 取返程单 `rate_cny_per_ton_km`，缺省 `round_trip.default_return_rate_cny_per_ton_km=0.42`）。回执同时给出 `outbound_solo_price_cny`、`locked_outbound_price_cny`、`discount_amount_cny`、`return_freight_cny`、`round_trip_revenue_cny` 与 `price_digest`（SHA-256）。

### 6.3 并发互斥与撤单因果

- 配对库 `round_trip_pairing.sqlite3` 开启 WAL / `synchronous=NORMAL` / `busy_timeout=15000`，含 `rt_return_orders`、`rt_cancellations`、`rt_pairing_locks` 三表；`rt_pairing_locks.request_id` 与 `return_order_id` 各有 **UNIQUE** 约束。
- 锁价事务以 `BEGIN IMMEDIATE` 串行化：事务内复核返程单生命周期与撤单表，插入锁行并把返程单置 `LOCKED`；同一返程单的第二笔去程在唯一约束/状态复核下必败，抛 `ReturnOrderAlreadyLocked`（HTTP 409 `ROUND_TRIP_CONFLICT`）。服务层另有可重入线程锁与冲突后一次重裁（落败返程已 LOCKED，改选下一候选或回退去程实价），保证「同一返程单不能给两笔去程锁价」。
- 同一 `request_id` 重复报价幂等返回原回执（`replayed=true`），不产生第二把锁。
- 撤单记录保留 `cancelled_utc`（撤单事件时间）与 `received_utc`（台账接收时间）。一旦撤单入库：① 新报价评估该返程单立即标记 `RETURN_CANCELLED` 不可用；② 已存在的配对锁仅置 `return_cancelled_after_lock=1`，**价格列与结算价永不改写**；结算接口 `POST /api/v1/round-trip/settlements` 返回的 `settlement_price_cny` 恒等于锁定价——已锁价去程遇到返程撤单仍按原价结算。

### 6.4 HTTP 与台账查询

- `POST /api/v1/rank-carriers` 请求体新增可选 `return_orders`、`cancellations`、`as_of_utc`（或嵌套 `round_trip: {...}`）；每个决策新增 `round_trip` 块（裁定码、回执 `lock/receipt`、逐车队 `realizable_quote_by_carrier`、候选评估明细），批级新增 `round_trip_enabled` / `round_trip_locked_count`。
- 专用端点：`POST /api/v1/round-trip/quote`（复用推荐批链路，返回 `decision`+`ranking`）、`POST /api/v1/round-trip/locks`（显式锁，成功 201 / 策略拒绝 422 / 冲突 409）、`POST /api/v1/round-trip/cancellations`、`POST /api/v1/round-trip/settlements`、`POST/GET /api/v1/round-trip/return-orders`、`GET /api/v1/round-trip/pairings?request_id=&return_order_id=&lock_id=&lock_status=&limit=`；`/api/v1/round_trip/...` 下划线路径同为别名。
- 回执（报价响应中的 `receipt`/`lock`）与台账（`rt_pairing_locks` 及查询/原子导出 `rt_pairings` JSON）使用同一 `lock_id`（即 `receipt_id`/`pairing_id`），均可按去程请求、返程单或锁 ID 查到实际配对与价格。
- CLI 新增 `rt-quote`（`--payload` 或 `--request/--return-orders/--cancellations/--as-of`，可 `--export-pairings`）、`rt-cancel`、`rt-pairings`；`rank` 新增 `--return-orders`、`--cancellations`、`--as-of`、`--export-pairings`。样例：`sample_data/return_orders.json`（返程目录）与 `sample_data/round_trip_quote_payload.json`（含确认/待定/晚到撤单三类返程的完整场景）。

