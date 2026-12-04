# 数据契约与接口规范

## 1. 配置文件契约

- `configs/dispatch_policy.json`：定义当前成熟窗版本（`window_version`）、历史特征截断时间（`cutoff_timestamp`）、路程油费参数（`route_cost`）、温度缩放与 OOD 门限（`noshow_calibration`）、三路融合与 IPS 参数（`ranking`）、机型多样性约束（`fleet_mix`）及县域台次/补贴预算（`county_balance`）。
- `configs/machinery_catalog.json`：定义合法机型目录（`combine_harvester`、`grain_dryer`、`grain_hauler`）的油耗、小时作业效率、指导单价以及县域下辖各乡镇坐标与抢收权重。

## 2. 候选派单输入契约

单条候选记录位于 `candidates` 数组中，必填字段如下：

| 字段名 | 类型 | 约束说明 |
|---|---|---|
| `order_id` | string | 批次内唯一，重复记录转入 `quarantined_orders`（`DUPLICATE_ORDER_ID`） |
| `crew_id` / `crew_name` | string | 非空跨区机队编号与名称 |
| `machine_type` | string | 必须存在于 `machinery_catalog.json` 允许机型列表 |
| `township_id` | string | 必须存在于县域乡镇目录 |
| `origin_lat` / `origin_lon` / `target_lat` / `target_lon` | float | 纬度 ∈ `[-90, 90]`，经度 ∈ `[-180, 180]` |
| `area_mu` / `yield_kg_per_mu` / `unit_fee_cny` | string / Decimal | 面积与亩产须严格大于 `0`，按 `0.01` 最小刻度 `ROUND_HALF_UP` 量化 |
| `window_start` / `window_end` | ISO-8601 string | 必须携带时区偏移，构成半开区间 `[window_start, window_end)` 且 `window_end > window_start` |
| `rain_probability` / `prior_cancel_rate` | float | 须位于 `[0.0, 1.0]` |
| `exposure_rank` | int | 历史曝光位置，须 `>= 1` |

## 3. 依赖拓扑与版本传播

8 个独立子包构成严格无环依赖图（DAG）：

`harvest_task_intake` → `route_cost_estimator` → `noshow_calibrator` → `dispatch_barrier_guard` → `crop_window_ranker` → `fleet_mix_reranker` → `county_balance_guard` → `tractor_dispatch_log`

- `dispatch_barrier_guard` 消费校准产物（高危爽约标记）与持久化禁入/解封事件，在精排前完成停派范围裁定；其结果以 `blocked_order_ids` 入参形式注入 `crop_window_ranker`，被禁入候选不参与排序与缓存指纹。
- 当调用 `POST /api/v1/policy/update` 或 CLI `update-policy` 更新 `window_version` / `calibration_version` / `temperature` 时，新版本立即写入 SQLite WAL `policy_versions` 表并停用旧版本。
- 后续派单读取最新版本号与哈希并透传至 `fleet_mix_reranker` 缓存键，确保参数变化后旧缓存自动失效并重新计算；进程重启后从 SQLite 恢复激活版本状态与禁入/解封事件。

## 3.1 禁入处置与派单回执契约（`dispatch_barrier_guard`）

- 候选载荷可选携带 `operator_roster`（当班机手名单），每条含 `crew_id`、`operator_id`（可空）、`operator_name`、`on_duty`。
- 禁入通知 `POST /api/v1/barrier/notice` 与解封记录 `POST /api/v1/barrier/reinstate` 分别以 `notification_id`、`reinstatement_id` 幂等；同一份通知重试只生效一次，返回 `duplicated=true`。
- 资格裁决以事件 `effective_at` 为准：仅当解封生效时间**严格晚于**该机队最新禁入的生效时间才恢复资格；禁入生效后晚到但时间戳更旧的解封记录不恢复资格。
- 共用机手连坐：以机手为边对机队图做 BFS 传播，与禁入机队共享同一当班机手的车辆一并停派并保留 `blocking_crew_chain`；机手独立的机队不受牵连。
- 名单缺项：提供了名单但某机队无记录/不在岗/`operator_id` 为空时记录 `roster_gaps`，按 `barrier_guard.roster_gap_conservative_hold` 保守停派；完全未提供名单不产生缺项。
- 派单回执 `dispatch_receipt` 写清 `dispatch_decision`、`fleet_complete`、`blocked_order_ids`、`roster_gap_crew_ids`、各机型 `fleet_type_required/available/gap` 与 `gap_detail`，调度照回执安排发车。

## 4. 状态码与故障退化约定

- `OK`：存在合法且通过 OOD 门限的候选单，完成精排、重排与配额守恒校验，且机型配比齐套。
- `EMPTY_CANDIDATES`：输入候选为空或全部被脏单隔离；不抛异常，返回空派单列表与安全指标 `0.0`。
- `ALL_OOD_REJECTED`：所有合法候选均触发 OOD 拒识门限；保留 `ood_rejected_order_ids` 追溯列表。
- `ALL_BARRIER_BLOCKED`：合法候选全部命中生效禁入/连坐/名单缺项停派，无任何可发车机队；回执 `dispatch_decision=hold_all`。
- `INCOMPLETE_FLEET`：补位后仍有车型配比缺口（如缺烘干车），禁止按齐套发车；回执 `fleet_type_gap` 写清实际缺口。
- `NO_POSITIVE_LABELS`：离线排序评估中无正样本（全负桶），`ndcg_at_k`、`pr_auc`、`macro_f1` 显式置 `0.0` 且 `empty_query_count = 1`。

## 5. SQLite WAL 与原子导出规范

- 数据库初始化强制开启 `PRAGMA journal_mode = WAL` 与 `PRAGMA foreign_keys = ON`，核心表包括 `policy_versions`、`dispatch_batches`、`dispatch_items`、`township_allocations`、`barrier_notifications` 与 `reinstatement_records`；旧库通过 additive `ALTER TABLE` 迁移补挂 `barrier_blocked_count`/`dispatch_decision`/`fleet_complete` 列。
- `barrier_notifications.notification_id` 与 `reinstatement_records.reinstatement_id` 建 UNIQUE 约束，作为重试幂等的持久化兜底；进程重启后禁入/解封事件可从两表完整恢复并重新裁决资格。
- 快照导出先写入目标同目录隐藏临时文件，调用 `flush()` 与 `os.fsync()` 落盘后通过 `os.replace()` 原子替换，并返回含 `sha256` 与 `byte_size` 的回执。
