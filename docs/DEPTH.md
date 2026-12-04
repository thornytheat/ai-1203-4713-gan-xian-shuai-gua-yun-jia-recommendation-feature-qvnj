# 深度设计与工程校验登记

- **领域 / 标准子方向**：AI/ML - 搜索与推荐
- **业务角色**：公路零担线路运力策略师
- **核心业务环节**：线上特征版本兼容与兜底（干线甩挂车货匹配请求与双版本在线特征契约 -> 可复核报价排序运力单与血缘台账）
- **运行形态**：纯后端（CLI / 标准库 `ThreadingHTTPServer` HTTP API / SQLite WAL），零第三方依赖

## 功能模块

| 编号 | 模块名称 | 职责与核心算法 | 核心源码 | 独立测试 |
|---|---|---|---|---|
| M1 | `lane_request_schema` | 车货匹配请求解析、混用 `Z` 与 `+08:00` 统一 UTC 分桶、吨/公斤与 km/m 单位归一与脏单隔离 | `src/freight_lane_features/lane_request_schema/contracts.py`、`src/freight_lane_features/lane_request_schema/service.py` | `tests/test_lane_request_schema.py` |
| M2 | `feature_contract_reg` | SQLite WAL 持久化双版本在线特征契约注册表、字段改名与类型放宽演进校验、迁移视图生成 | `src/freight_lane_features/feature_contract_reg/contracts.py`、`src/freight_lane_features/feature_contract_reg/service.py` | `tests/test_feature_contract_reg.py` |
| M3 | `dual_schema_migrator` | `v1`/`v2` 双版本在线特征兼容迁移、变换 DAG 环检测、基于代码版本+配置哈希+上游摘要的缓存失效 | `src/freight_lane_features/dual_schema_migrator/contracts.py`、`src/freight_lane_features/dual_schema_migrator/service.py` | `tests/test_dual_schema_migrator.py` |
| M4 | `staleness_fallback` | 上游特征超时/过期冷启兜底、严格历史时间窗（`< dispatch_utc`）分级因果先验与防未来穿越 | `src/freight_lane_features/staleness_fallback/contracts.py`、`src/freight_lane_features/staleness_fallback/service.py` | `tests/test_staleness_fallback.py` |
| M5 | `tariff_feature_join` | 线路甩挂运价卡与车队实时/序列特征拼接、动态 Padding 掩码池化与锁定静态统计量批不变性推理 | `src/freight_lane_features/tariff_feature_join/contracts.py`、`src/freight_lane_features/tariff_feature_join/service.py` | `tests/test_tariff_feature_join.py` |
| M6 | `carrier_linear_ranker` | 线性加权运力报价精排、温度缩放 ECE 校准、Z 距离与能量 OOD 拒识、空候选/全负桶安全评估 | `src/freight_lane_features/carrier_linear_ranker/contracts.py`、`src/freight_lane_features/carrier_linear_ranker/service.py` | `tests/test_carrier_linear_ranker.py` |
| M7 | `feature_lineage_log` | 绑定特征契约版本、配置哈希与降级原因的 SQLite WAL 血缘审计台账与 `os.replace` 原子 JSON 导出 | `src/freight_lane_features/feature_lineage_log/contracts.py`、`src/freight_lane_features/feature_lineage_log/service.py` | `tests/test_feature_lineage_log.py` |
| M8 | `round_trip_pairing` | 去程单往返配对锁价：反向枢纽/时间窗/周转/载重接驳裁定、按发车时限与返程确认状态裁决何时锁价、实际可兑现运价注入精排、SQLite WAL 配对台账与 `BEGIN IMMEDIATE`+双 UNIQUE 并发互斥、晚到撤单因果隔离与锁定价不可变结算 | `src/freight_lane_features/round_trip_pairing/contracts.py`、`src/freight_lane_features/round_trip_pairing/service.py`（兼容别名包 `round_trip_locking/` 与扁平模块 `round_trip.py`） | `tests/test_round_trip_pairing.py` |

## 模块依赖 DAG

- `lane_request_schema` -> 无内部依赖
- `feature_contract_reg` -> 无内部依赖
- `dual_schema_migrator` -> `feature_contract_reg`
- `staleness_fallback` -> `lane_request_schema`, `dual_schema_migrator`
- `tariff_feature_join` -> `lane_request_schema`, `staleness_fallback`
- `carrier_linear_ranker` -> `tariff_feature_join`
- `feature_lineage_log` -> `lane_request_schema`, `feature_contract_reg`, `carrier_linear_ranker`
- `round_trip_pairing` -> `lane_request_schema`（时间/单位归一）、`tariff_feature_join`（`TariffRateCard` 运价卡）
- `pipeline` / `http_server` / `cli` -> 全部 M1–M8 门面；M8 通过 `TariffFeatureJoiner.join_batch(quote_overrides=...)` 把实际可兑现运价回注 M5/M6 精排，不反向穿透任何子包私有实现

跨模块交互仅通过各子包公开门面（`__init__.py` / `contracts.py` / `service.py`），无任何循环依赖或跨模块私有穿透。

## 深度陷阱登记表（TRAP）

| 陷阱编号 | 业务与算法风险 | 防御策略 | 处理位置 | 验证测试 |
|---|---|---|---|---|
| TRAP-11 | 请求混用 `Z` 与 `+08:00` 时区偏移导致同一时刻落入不同时间桶 | 强制校验带时区 ISO-8601 时间并先归一 `timezone.utc`，再按固定分钟粒度向下取整分桶 | `src/freight_lane_features/lane_request_schema/service.py` | `tests/test_lane_request_schema.py::TestLaneRequestSchema::test_trap11_mixed_utc_and_plus08_fall_in_same_bucket` |
| TRAP-15 | 货重混用吨/公斤、里程混用公里/米造成合计误差 1000 倍 | 查表归一至基准单位（`kg` / `km`），保留原始单位并随数字输出展示文本与批汇总 | `src/freight_lane_features/lane_request_schema/service.py` | `tests/test_lane_request_schema.py::TestLaneRequestSchema::test_trap15_mixed_weight_and_distance_units_sum_accurately` |
| TRAP-17 | 在线特征换版（`v1` 到 `v2` 列改名、类型放宽、可选列新增）触发 `KeyError` 或服务异常 | 注册表校验兼容演进并构建迁移视图，迁移器自动重命名、放宽类型并补齐契约默认值 | `src/freight_lane_features/feature_contract_reg/service.py`、`src/freight_lane_features/dual_schema_migrator/service.py` | `tests/test_feature_contract_reg.py::TestFeatureContractReg::test_trap17_v1_to_v2_diff_is_backward_compatible`、`tests/test_dual_schema_migrator.py::TestDualSchemaMigrator::test_trap17_v1_record_migrates_to_v2_without_keyerror` |
| TRAP-42 | 历史先验统计或在线快照混入未来时刻样本造成未来数据穿越 | 严格执行 `event_utc < dispatch_utc` 因果时间窗切片与排当前车队平滑计算，并拦截超前时间戳快照 | `src/freight_lane_features/staleness_fallback/service.py` | `tests/test_staleness_fallback.py::TestStalenessFallback::test_trap42_modifying_future_records_does_not_alter_causal_prior`、`tests/test_staleness_fallback.py::TestStalenessFallback::test_trap42_future_online_snapshot_is_blocked_and_falls_back` |
| TRAP-43 | 空候选列表或全负样本评估桶触发 `0/0` 除零崩溃或指标失真 | 显式返回 `EMPTY_CANDIDATES` / `NO_POSITIVE_LABELS` 状态码与 `empty_positive_buckets`，安全计算 PR-AUC、宏微 F1 与 NDCG | `src/freight_lane_features/carrier_linear_ranker/service.py` | `tests/test_carrier_linear_ranker.py::TestCarrierLinearRanker::test_trap43_empty_candidates_return_safe_status_without_zero_division`、`tests/test_carrier_linear_ranker.py::TestCarrierLinearRanker::test_trap43_all_negative_buckets_avoid_zero_division_and_report_counts` |
| TRAP-44 | 未校准 Logits 过度自信放行，合成 OOD 极端报价车队获高置信误判 | 温度缩放拟合与推理显著降低 ECE，叠加 Z 距离、单维 Z 值、能量与价带门限输出显式 `ood_rejected` | `src/freight_lane_features/carrier_linear_ranker/service.py` | `tests/test_carrier_linear_ranker.py::TestCarrierLinearRanker::test_trap44_temperature_scaling_reduces_ece_on_overconfident_logits`、`tests/test_carrier_linear_ranker.py::TestCarrierLinearRanker::test_trap44_synthetic_ood_candidate_is_explicitly_rejected` |
| TRAP-53 | 动态 Padding 拼批时 pad 占位值或跨样本统计量污染短序列导致与 `batch=1` 输出不一致 | 逐层传递精确 `valid_masks` 屏蔽 pad 步，并锁定静态标准化均值/方差，保证 `batch=8` 与 `batch=1` 误差 `< 1e-6` | `src/freight_lane_features/tariff_feature_join/service.py` | `tests/test_tariff_feature_join.py::TestTariffFeatureJoin::test_trap53_batch8_mixed_length_padding_matches_batch1_within_1e6`、`tests/test_tariff_feature_join.py::TestTariffFeatureJoin::test_trap53_nonzero_pad_sentinel_never_leaks_into_pooled_features` |
| TRAP-54 | 多阶段特征变换存在环依赖，或超参/代码版本变更后静默复用陈旧特征缓存 | 初始化与更新配置时执行 DFS 拓扑环检测，并以「代码版本 + 配置哈希 + 契约摘要 + 上游摘要」构造失效键 | `src/freight_lane_features/dual_schema_migrator/service.py` | `tests/test_dual_schema_migrator.py::TestDualSchemaMigrator::test_trap54_cycle_in_transform_graph_is_rejected`、`tests/test_dual_schema_migrator.py::TestDualSchemaMigrator::test_trap54_cache_invalidates_when_scale_param_changes` |
| TRAP-55 | 并发报价时同一返程单被两笔去程同时锁定，返程货超卖 | 配对表对 `return_order_id` 与 `request_id` 建双 UNIQUE；claim 事务 `BEGIN IMMEDIATE` 内复核生命周期并原子插入+置 LOCKED，捕获 `IntegrityError` 转 `ReturnOrderAlreadyLocked`；服务层可重入锁 + 落败后重裁选下一档/回退实价；跨连接 8 线程与服务内 16 线程双场景验证仅 1 把锁 | `src/freight_lane_features/round_trip_pairing/service.py`（`RoundTripPairingLedger.create_pairing_lock`、`RoundTripPairingService.quote_outbound`）、`src/freight_lane_features/http_server.py`（409 映射） | `tests/test_round_trip_pairing.py::TestRoundTripConcurrency::test_trap55_threads_same_return_only_one_outbound_lock`、`tests/test_round_trip_pairing.py::TestRoundTripConcurrency::test_trap55_cross_connection_unique_constraint_serializes_claims`、`tests/test_round_trip_pairing.py::TestRoundTripHTTPAPI::test_routes_health_and_full_quote_cancel_settle_flow` |
| TRAP-56 | 晚到撤单记录到达后新报价仍使用该返程货；或已锁价去程被撤单连带改价/拒结 | 撤单记录（事件时间+接收时间）入 `rt_cancellations` 并把返程单置 CANCELLED，新评估立即判 `RETURN_CANCELLED` 不可用；已锁行只打 `return_cancelled_after_lock` 标记，价格/结算列不可变，结算恒返回锁定价；撤单入库幂等 | `src/freight_lane_features/round_trip_pairing/service.py`（`record_cancellation`、`settle_lock`）、`src/freight_lane_features/pipeline.py`（`ingest_round_trip_cancellation`、`settle_round_trip_pairing`） | `tests/test_round_trip_pairing.py::TestLateCancellationAndSettlement::test_trap56_late_cancellation_excludes_new_quotes_but_lock_settles_original`、`tests/test_round_trip_pairing.py::TestRoundTripHTTPAPI::test_routes_health_and_full_quote_cancel_settle_flow` |
| TRAP-57 | 临发车时为未确定返程货先报折扣，返程落空导致赔运费；或一味等待返程误车 | 裁定矩阵同时校验接驳可行性与 `lead_minutes <= near_departure_minutes`：临发车+PENDING 只报 discount=0 的去程实价且不占返程单，仅附指示性往返价；时间充裕+PENDING 只出不锁的指示价；仅 CONFIRMED 且可接才锁真实折扣价；精排通过 `quote_overrides` 只用裁定允许的可兑现运价 | `src/freight_lane_features/round_trip_pairing/service.py`（`adjudicate_round_trip_quote`、`realizable_carrier_quote`）、`src/freight_lane_features/tariff_feature_join/service.py`（`join_batch(quote_overrides=...)`）、`configs/ranking_runtime.json`（`round_trip`） | `tests/test_round_trip_pairing.py::TestRoundTripAdjudication::test_trap57_near_departure_pending_return_withholds_discount`、`tests/test_round_trip_pairing.py::TestRoundTripAdjudication::test_near_window_boundary_uses_less_or_equal`、`tests/test_round_trip_pairing.py::TestPipelineRoundTripIntegration::test_rank_batch_uses_realizable_rate_and_records_pairing` |
