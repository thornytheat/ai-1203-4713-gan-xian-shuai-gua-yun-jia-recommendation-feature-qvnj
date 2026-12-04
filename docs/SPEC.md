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
