# 深度设计登记（AI/ML - 搜索与推荐）

- 领域方向：`AI/ML - 搜索与推荐`
- 核心环节：精排重排与多样性-时效约束（农忙跨区农机作业派单调度）
- 运行形态：纯后端 CLI + 标准库 `ThreadingHTTPServer` HTTP API + SQLite WAL 持久化
- 版本传播主链：作物成熟窗版本与爽约校准参数写入 `tractor_dispatch_log` → 启动与更新时传播至 `harvest_task_intake`、`noshow_calibrator`、`crop_window_ranker`、`fleet_mix_reranker` 与 `county_balance_guard` → 触发缓存自动失效并固化派单回执

## 功能模块

| 模块编号 | 子包名称 | 职责边界 | 核心源码位置 | 独立测试位置 |
|---|---|---|---|---|
| M1 | `harvest_task_intake` | 跨区收割派单接入、半开成熟窗 `[start, end)` 解析、Decimal 面积/亩产/费用精确累加与脏单隔离 | `src/farm_machinery_rerank/harvest_task_intake/contracts.py`, `src/farm_machinery_rerank/harvest_task_intake/service.py` | `tests/test_harvest_task_intake.py` |
| M2 | `route_cost_estimator` | 跨区转场距离、油费与过路费估算，仅用历史窗口与 Out-of-Fold 拟合延误先验防未来穿越 | `src/farm_machinery_rerank/route_cost_estimator/contracts.py`, `src/farm_machinery_rerank/route_cost_estimator/service.py` | `tests/test_route_cost_estimator.py` |
| M3 | `noshow_calibrator` | 农机手爽约概率估计、温度缩放校准降低 ECE 与特征距离/能量 OOD 显式拒识 | `src/farm_machinery_rerank/noshow_calibrator/contracts.py`, `src/farm_machinery_rerank/noshow_calibrator/service.py` | `tests/test_noshow_calibrator.py` |
| M4 | `crop_window_ranker` | 三路异构分位数/RRF 融合精排、IPS 曝光位置去偏与空候选集/全负桶安全评估 | `src/farm_machinery_rerank/crop_window_ranker/contracts.py`, `src/farm_machinery_rerank/crop_window_ranker/service.py` | `tests/test_crop_window_ranker.py` |
| M5 | `fleet_mix_reranker` | 联合收割机/烘干车/运粮车多样性重排、计算图 DAG 环检测与版本绑定缓存自动失效 | `src/farm_machinery_rerank/fleet_mix_reranker/contracts.py`, `src/farm_machinery_rerank/fleet_mix_reranker/service.py` | `tests/test_fleet_mix_reranker.py` |
| M6 | `county_balance_guard` | 县域乡镇农机台次与补贴亩数配额最大余额法分摊，执行精确守恒校验与盈缺调剂建议 | `src/farm_machinery_rerank/county_balance_guard/contracts.py`, `src/farm_machinery_rerank/county_balance_guard/service.py` | `tests/test_county_balance_guard.py` |
| M7 | `tractor_dispatch_log` | SQLite WAL 派单与版本台账持久化、激活版本恢复及临时文件+fsync 原子 JSON 快照导出 | `src/farm_machinery_rerank/tractor_dispatch_log/contracts.py`, `src/farm_machinery_rerank/tractor_dispatch_log/service.py` | `tests/test_tractor_dispatch_log.py` |

## 陷阱与边界登记（TRAP）

| 陷阱编号 | 业务风险场景 | 防护实现方案 | 代码处理位置 | 专项测试位置 |
|---|---|---|---|---|
| TRAP-10 | 大批量收割派单面积与费用采用二进制浮点累加产生 0.01 级漂移 | 全程使用 `Decimal` + `ROUND_HALF_UP` 按最小刻度 `0.01` 量化累计亩数、预估总产与作业费用 | `src/farm_machinery_rerank/harvest_task_intake/service.py` | `tests/test_harvest_task_intake.py::TestHarvestTaskIntake::test_trap_10_decimal_exact_accumulation_over_1000_orders` |
| TRAP-23 | 相邻作物成熟时间窗临界端点被两端重复计入或遗漏 | 强制采用半开区间 `[start, end)`（`start <= ts < end`）归属判定与重叠槽位拦截 | `src/farm_machinery_rerank/harvest_task_intake/contracts.py`, `src/farm_machinery_rerank/harvest_task_intake/service.py` | `tests/test_harvest_task_intake.py::TestHarvestTaskIntake::test_trap_23_half_open_window_boundary_no_overlap_or_drop` |
| TRAP-24 | 县域各乡镇农机台次或补贴亩数分别四舍五入后总和不等于预算总额 | 采用最大余额法分摊整数台次与最小刻度 `Decimal` 配额，并执行强制守恒断言 | `src/farm_machinery_rerank/county_balance_guard/service.py` | `tests/test_county_balance_guard.py::TestCountyBalanceGuard::test_trap_24_integer_largest_remainder_conserves_exact_total_slots`, `tests/test_county_balance_guard.py::TestCountyBalanceGuard::test_trap_24_decimal_largest_remainder_eliminates_rounding_drift` |
| TRAP-42 | 路线延误与拥堵统计量误用未来时刻或验证折样本导致特征穿越 | 拟合器严格限定 `record_time < cutoff_timestamp`，并提供历史折 Out-of-Fold 目标编码 | `src/farm_machinery_rerank/route_cost_estimator/service.py` | `tests/test_route_cost_estimator.py::TestRouteCostEstimator::test_trap_42_future_mutation_never_alters_historical_priors`, `tests/test_route_cost_estimator.py::TestRouteCostEstimator::test_trap_42_oof_delay_features_ignore_own_fold_and_future_samples` |
| TRAP-43 | 空候选集、全 OOD 拒识或全负样本评估桶下 `NDCG/PR-AUC/F1` 除零崩溃 | 显式定义 `EMPTY_CANDIDATES` / `NO_POSITIVE_LABELS` / `ALL_OOD_REJECTED` 状态码与空集计数，零分母安全返回 `0.0` | `src/farm_machinery_rerank/crop_window_ranker/service.py` | `tests/test_crop_window_ranker.py::TestCropWindowRanker::test_trap_43_empty_candidates_returns_safe_status_without_zero_division`, `tests/test_crop_window_ranker.py::TestCropWindowRanker::test_trap_43_all_negative_bucket_returns_no_positive_labels_safely` |
| TRAP-44 | 未校准 Logits 过自信放行高危爽约单或对分布外跨省离群单给出高置信度 | 历史数据优化温度缩放参数降低 ECE 与 NLL，并叠加标准化特征距离与物理/能量门限触发显式 OOD 拒识 | `src/farm_machinery_rerank/noshow_calibrator/service.py` | `tests/test_noshow_calibrator.py::TestNoShowCalibrator::test_trap_44_temperature_scaling_reduces_ece_on_overconfident_logits`, `tests/test_noshow_calibrator.py::TestNoShowCalibrator::test_trap_44_synthetic_ood_sample_triggers_explicit_rejection` |
| TRAP-50 | 成熟紧迫度、路线经济性与履约可靠度量纲悬殊直接相加导致单路垄断，且忽略首屏位置偏置 | 先做单路分位数与 RRF 秩融合保证尺度不变性，再叠加稳定化 IPS 逆倾向加权提升尾部高质农机手排序 | `src/farm_machinery_rerank/crop_window_ranker/service.py` | `tests/test_crop_window_ranker.py::TestCropWindowRanker::test_trap_50_channel_scaling_invariance_preserves_fused_ranking`, `tests/test_crop_window_ranker.py::TestCropWindowRanker::test_trap_50_ips_debiasing_lifts_low_exposure_high_quality_tail_candidate` |
| TRAP-54 | 多阶段重排计算图存在隐式环依赖，或上游成熟窗/校准参数修改后仍静默复用旧缓存 | 执行 Kahn 拓扑环检测拦截环图；缓存键强绑定代码版本、策略哈希、成熟窗版本与校准参数哈希实现自动失效重算 | `src/farm_machinery_rerank/fleet_mix_reranker/service.py` | `tests/test_fleet_mix_reranker.py::TestFleetMixReranker::test_trap_54_cyclic_stage_dag_is_rejected`, `tests/test_fleet_mix_reranker.py::TestFleetMixReranker::test_trap_54_upstream_param_or_version_change_invalidates_stale_cache` |
