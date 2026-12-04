> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 农忙跨区农机作业重排引擎（`farm_machinery_rerank`）

面向县域农机合作社调度员的夏收跨区农机派单精排、机型多样性重排、高危爽约禁入处置与乡镇配额守恒后端服务。系统完全基于 **Python 3.11 纯标准库** 实现，零第三方依赖，内置 `argparse` CLI、`http.server.ThreadingHTTPServer` HTTP API 与 `sqlite3` WAL 版本台账。

## 适用场景与核心能力

在小麦抢收农忙季，县域合作社需要综合考虑地块成熟窗口、跨区转场油费/过路费、农机手爽约风险以及联合收割机/移动烘干车/田间运粮车的协同机型配比。本引擎完成以下八段式流水线：

1. **派单接入与脏单隔离（`harvest_task_intake`）**：解析半开成熟时间窗 `[start, end)`，使用 `Decimal` 精确累计作业亩数、预估总产与作业费用，隔离倒挂时间窗、负亩数、未知机型和重复单号。
2. **转场路程与油费估算（`route_cost_estimator`）**：基于 Haversine 球面距离与公路迂回系数估算油费与跨县过路费，并严格按历史时间窗与 Out-of-Fold 方式拟合路线延误先验，杜绝未来数据穿越。
3. **爽约风险温度缩放校准与 OOD 拒识（`noshow_calibrator`）**：按历史样本拟合最优温度参数降低 ECE，对极端跨省/超负荷离群单执行显式 OOD 拒识。
4. **高危爽约禁入处置与停派裁定（`dispatch_barrier_guard`）**：把校准出的高危爽约机手在精排前自动纳入禁入；禁入/解封通知按生效时间戳裁决且重试幂等；沿当班机手名单 BFS 连坐停派共用机手车辆、保留独立机手机队；名单缺项保守裁定；补位后仍缺烘干车则回执 `INCOMPLETE_FLEET` 不齐套发车并写清实际缺口。
5. **多路异构融合精排与位置去偏（`crop_window_ranker`）**：对成熟紧迫度、转场经济性、履约可靠度三路异构信号做分位数/RRF 融合，并引入 IPS 逆倾向加权提升尾部高质农机手曝光机会；在空候选集或全负样本桶下返回约定状态码，不发生除零异常。
6. **机型多样性重排与版本缓存门禁（`fleet_mix_reranker`）**：平衡联合收割机、烘干车、运粮车配比下限并惩罚连续同机型；内置多阶段 DAG 环检测与基于「代码版本 + 策略哈希 + 成熟窗版本 + 校准哈希」的自动失效缓存。
7. **县域乡镇配额守恒校验（`county_balance_guard`）**：使用最大余额法分配各乡镇农机台次与补贴亩数配额，保证分摊总和精确等于总额，并输出缺口/超额调剂建议。
8. **版本台账持久化与原子导出（`tractor_dispatch_log`）**：在 SQLite WAL 中持久化激活的成熟窗版本、校准参数哈希、禁入/解封事件、派单明细和乡镇配额记录，支持临时文件 + `fsync` + `os.replace` 原子 JSON 快照导出。

## 快速运行

### 1. 运行单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. CLI 正常数据与脏数据演示

```bash
# 正常跨区收割派单全链路重排并导出原子快照
PYTHONPATH=src python3 -m farm_machinery_rerank \
  --db ./data/demo.sqlite3 \
  rank \
  --input sample_data/wheat_harvest_requests.json \
  --quota sample_data/county_township_quotas.json \
  --export-json ./data/exports/run_normal.json

# 脏数据与极端 OOD 样本隔离演示
PYTHONPATH=src python3 -m farm_machinery_rerank \
  --db ./data/demo.sqlite3 \
  rank \
  --input sample_data/dirty_dispatch_batch.json

# 高危爽约禁入、共用机手连坐与齐套缺口回执演示（含当班机手名单）
PYTHONPATH=src python3 -m farm_machinery_rerank \
  --db ./data/demo.sqlite3 \
  rank \
  --input sample_data/barrier_dispatch_batch.json

# 人工下发禁入通知（同 notification_id 重试幂等）与解封裁决
PYTHONPATH=src python3 -m farm_machinery_rerank \
  --db ./data/demo.sqlite3 \
  barrier --notification-id NOTICE-001 --crew-id CREW-DR-201 \
  --effective-at "2026-06-05T06:00:00+08:00"
PYTHONPATH=src python3 -m farm_machinery_rerank \
  --db ./data/demo.sqlite3 \
  reinstate --reinstatement-id REINSTATE-001 --crew-id CREW-DR-201 \
  --effective-at "2026-06-06T09:00:00+08:00"

# 更新成熟窗版本与校准参数（持久化写入 SQLite 并使下游缓存失效）
PYTHONPATH=src python3 -m farm_machinery_rerank \
  --db ./data/demo.sqlite3 \
  update-policy \
  --window-version wheat-maturation-2026-w24 \
  --temperature 2.15
```

### 3. 启动 HTTP API 服务

```bash
PYTHONPATH=src python3 -m farm_machinery_rerank serve --host 127.0.0.1 --port 8000
```

或使用 Docker Compose 映射宿主机 `18330` 端口：

```bash
docker compose up --build
```

可用端点：
- `GET /healthz`：健康检查与 SQLite WAL / 激活版本状态
- `GET /routes`：列出全部 HTTP 路由
- `POST /api/v1/intake`：候选派单接入与脏单隔离校验
- `POST /api/v1/dispatch/rank`：执行全链路精排重排、配额守恒并写入台账
- `POST /api/v1/dispatch/calibrate`：按历史数据重新拟合温度校准参数
- `POST /api/v1/policy/update`：更新成熟窗版本、校准参数或策略配置
- `POST /api/v1/barrier/notice`：登记高危爽约禁入通知（`notification_id` 幂等，重试只生效一次）
- `POST /api/v1/barrier/reinstate`：登记解封记录并按生效时间裁决是否恢复资格
- `GET /api/v1/dispatch/ledger`：查询最近派单台账与激活版本记录
- `POST /api/v1/dispatch/export`：原子导出指定批次的 JSON 快照

## 文档索引

- 模块架构与陷阱验证表：`docs/DEPTH.md`
- 接口契约与数据规范：`docs/SPEC.md`
