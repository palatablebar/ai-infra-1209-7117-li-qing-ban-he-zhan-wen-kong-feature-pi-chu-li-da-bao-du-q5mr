> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# asphalt_mixer_feats

沥青拌合站级配控温特征版本桥接与红外测温断流兜底引擎（Python 3.11 纯标准库）。

## 核心能力

- **时序因果截断（`asphalt_stream_guard`）**：解析骨料筛分档、沥青油石比、出料温度与拌合锅电流传感器流，按 `event_ts <= decision_ts` 严格截断并剥离未来压实度回检标签。
- **多代特征契约桥接与 DAG 校验（`bitumen_schema_bridge`）**：将 `v1` 离散分箱与 `v2` 别名字段桥接至 `v3` 连续特征，采用三色 DFS 与拓扑排序拒绝循环依赖，并绑定 `config_hash` 缓存。
- **Welford 在线级配统计（`aggregate_welford_stat`）**：单趟在线归约与 Chan 并行归并，防止 `1e5` 大常数偏移下的方差灾难性抵消与全常数特征除零。
- **三级红外断流兜底（`pyrometer_outage_mux`）**：红外测温仪或称重传感器断流时，按显式来源优先级仲裁（`live_sensor` → `nearest_valid` → `unit_sliding_baseline` → `plant_global_default`），结果与候选传入顺序无关。
- **批不变性序列打包（`mixer_batch_packer`）**：对 `batch=1` 与混长短/填充序列实行逐样本掩码隔离计算，保证单条与拼批输出向量误差 `< 1e-6`。
- **乐观锁契约发布与缓存失效（`asphalt_contract_vault`）**：基于 SQLite WAL `BEGIN IMMEDIATE` 校验 `expected_version == active_version` 发布与回滚契约，同步刷新 `config_hash` 并失效三个下游模块缓存。
- **SHA-256 哈希链审计与原子导出（`paving_feat_audit`）**：维护防篡改审计链并支持 `fsync + os.replace` 原子 JSON 导出（含不可写路径降级回退）。
- **离线漂移与告警质量探测（`asphalt_drift_probe`）**：计算 PSI/JS 散度与 Precision/Recall/ECE，显式区分空正样本集与零方差桶。
- **高峰混批凑批调度与温控回执（`mixer_dispatch`）**：对长短差大、跨料仓、到达乱序且含空槽的锅次做长度档/槽位预算/料仓亲和的确定性分组与最短批先出排序；每次调度运行只钉住一个油石比契约版本（`ContractPin` 快照），并发升版/回滚不混用新旧参数；每组以同一钉版 `MixerBatchPackerService` 走拼批与逐锅复算双路径，误差 `< 1e-6`；逐锅出具含分组理由码/中文理由、`contract_version`、`config_hash` 与温控动作的 `TemperatureReceipt`，落 SQLite 并可按锅查询；`bench` 给出同负载下出料耗时与峰值内存的基线对比，`fuzz`/`fault-replay` 做随机不变量与并发契约 churn 对抗验证。

## 快速运行

### 运行标准库单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### CLI 子命令

```bash
PYTHONPATH=src python3 -m asphalt_mixer_feats.cli demo
PYTHONPATH=src python3 -m asphalt_mixer_feats.cli degraded
PYTHONPATH=src python3 -m asphalt_mixer_feats.cli extract --input sample_data/asphalt_sensor_stream.json
PYTHONPATH=src python3 -m asphalt_mixer_feats.cli contract --action state
PYTHONPATH=src python3 -m asphalt_mixer_feats.cli probe --input sample_data/asphalt_drift_eval.json
PYTHONPATH=src python3 -m asphalt_mixer_feats.cli dispatch --action run --input sample_data/peak_dispatch_jobs.json
PYTHONPATH=src python3 -m asphalt_mixer_feats.cli dispatch --action receipts --pot-id POT-20261209-006
PYTHONPATH=src python3 -m asphalt_mixer_feats.cli bench --input sample_data/peak_dispatch_jobs.json
PYTHONPATH=src python3 -m asphalt_mixer_feats.cli fuzz --rounds 20 --workers 4
```

`dispatch` 子命令支持 `--action {plan,run,receipts,bench}` 与 `--strategy {length_aware,length_sorted,arrival_chunk,single_batch}`、`--silo-policy {cross,same}`、`--discharge-order {shortest_first,longest_first,plan_order}`、`--max-group-size`、`--contract-version`（钉住历史修订版）。`fuzz` 的别名是 `fault-replay`。

### 启动 HTTP 服务与 Docker Compose

```bash
docker compose up --build -d
curl -s http://127.0.0.1:19617/healthz
curl -s http://127.0.0.1:19617/routes
```

## HTTP API 路由

| 方法 | 路径 | 用途 |
|---|---|---|
| `GET` | `/healthz` | 服务健康与当前激活契约 `config_hash` 检查 |
| `GET` | `/routes` | 查询全部可用 API 路由清单 |
| `POST` | `/api/asphalt/extract` | 执行因果截断、断流兜底、跨代桥接、Welford 与拼批打包 |
| `POST` | `/api/asphalt/bridge` | 执行多代 Schema 桥接与 DAG 无环校验 |
| `POST` | `/api/asphalt/fallback` | 执行三级红外测温/称重断流优先级仲裁 |
| `GET` | `/api/contract/state` | 查询当前契约版本、历史修订与下游缓存纪元 |
| `POST` | `/api/contract/publish` | 乐观锁发布新特征契约并广播失效下游缓存 |
| `POST` | `/api/contract/rollback` | 乐观锁回滚至历史契约版本并广播失效下游缓存 |
| `POST` | `/api/eval/drift` | 计算分布漂移 PSI/JS 散度与告警 Precision/Recall |
| `GET` | `/api/audit/chain` | 查询 SHA-256 哈希链审计日志并支持原子 JSON 导出 |
| `POST` | `/api/dispatch/plan` | 长度感知跨料仓凑批分组、先出顺序与基线双指标对比 |
| `POST` | `/api/dispatch/run` | 钉住单版契约、拼批/逐锅对齐计算并出具逐锅温控回执 |
| `POST` | `/api/dispatch/bench` | 同负载下全量单批 vs 调度分组的耗时与峰值内存对比 |
| `GET` | `/api/dispatch/receipts` | 按 `pot_id`/`receipt_id` 查询每锅分组理由与生效契约 |
