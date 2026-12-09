# 工程设计文档 · asphalt_mixer_feats

## 1. 业务背景与架构总览

市政沥青拌合站在连续生产 AC-16 等级配沥青混合料时，在线推理与离线训练面临三类常见工程风险：不同年代拌合楼上位机上报的特征格式跨代混杂（早期离散分箱与新版连续物理量并存）、现场红外测温仪或称重传感器偶发断流、以及离线样本拼接时未来压实度标签混入当前拌合特征帧。

本工程采用 Python 3.11 纯标准库构建，划分为 9 个物理独立的领域子包与顶层协调器（`feat_coordinator.py`）、SQLite WAL 存储层（`asphalt_wal_db.py`）、CLI（`cli.py`）与 HTTP 服务（`server.py`），不依赖任何第三方运行时包。

## 2. 子包划分与无环依赖（DAG）

9 个独立子包均位于 `src/asphalt_mixer_feats/` 下，且各自包含 `contracts.py` 与 `service.py` 公开门面：

1. `asphalt_stream_guard`（叶子模块）：执行 `event_ts <= decision_ts` 因果截断、未来压实度回检字段剥离、物理越界过滤与同 `frame_id` 确定性去重。
2. `aggregate_welford_stat`（叶子模块）：单趟 Welford 在线归约与 Chan 并行归并计算骨料筛分质量序列均值、方差、变异系数及恒定通道安全标准化。
3. `bitumen_schema_bridge`（独立桥接模块）：将 `v1` 分箱编码与 `v2` 别名物理量映射至 `v3` 连续特征，对 `feature_dag` 执行三色 DFS 环检测与 Kahn 拓扑编译，并维护 `config_hash` 绑定缓存。
4. `pyrometer_outage_mux`（独立兜底模块）：在测温/油石比/电流缺失时执行三级降级兜底，按显式优先级表仲裁候选来源，并绑定 `config_hash` 缓存。
5. `mixer_batch_packer`（依赖 `aggregate_welford_stat.service`）：把单条推理帧与混长短序列拼批进行逐样本掩码隔离计算，保证单条与拼批输出严格一致。
6. `paving_feat_audit`（叶子模块）：维护按 `config_hash` 与 `prev_hash` 串联的 SHA-256 特征帧审计链，支持 `fsync + os.replace` 原子 JSON 导出与不可写路径降级回退。
7. `asphalt_contract_vault`（依赖 `asphalt_wal_db` 及 `bitumen_schema_bridge.service`、`pyrometer_outage_mux.service`、`paving_feat_audit.service`）：在 SQLite WAL `BEGIN IMMEDIATE` 事务内执行乐观锁版本发布/回滚，并向上述三个下游模块同步广播缓存失效通知。
8. `asphalt_drift_probe`（叶子模块）：离线计算特征分布 PSI 与 Jensen-Shannon 散度，评估告警 Precision、Recall、F1 与 ECE，并安全处理零方差分桶与空正样本集。
9. `mixer_dispatch`（依赖 `mixer_batch_packer.service` 与 `asphalt_wal_db`，经 `asphalt_contract_vault` 读取契约修订）：高峰混批凑批调度器（`planner.py` 的确定性候选搜索与成本模型）、每运行单契约钉版（`ContractPin`）、拼批/逐锅双路径对齐执行、逐锅温控回执账本（内存索引 + `dispatch_receipts` WAL 表）与 `fuzz.py` 随机/并发对抗探针；另提供 `paving_dispatch`、`mixer_batch_dispatch`、`batch_dispatch`、`peak_mixer_dispatch` 四个薄别名包与 `python -m asphalt_mixer_feats.mixer_dispatch` 入口。

所有跨模块引用均严格呈有向无环图（DAG），不存在循环导入或跨子包私有文件穿透。

## 3. 关键算法与工程防护机制

- **因果时间截断与未来标签过滤**：`asphalt_stream_guard` 将输入时间戳统一换算为 UTC Epoch 秒，拒绝任何 `event_ts > min(decision_ts, record.decision_ts)` 的记录，并主动剥离 `compaction_density`、`post_paving_voids` 及 `future_*` 前缀字段。
- **循环依赖拦截与图编译**：`bitumen_schema_bridge` 在执行前通过三色深度优先搜索识别任意自环或跨节点环路，立即抛出携带完整环路径的 `CyclicFeatureGraphError`，并通过 Kahn 算法生成确定性拓扑求值序。
- **高偏移数值稳定归约**：`aggregate_welford_stat` 使用中心化增量递推维护 `M2`，并将微小平滑项置于 `sqrt(var + eps)` 根号内；遇到零方差恒定序列时跳过除法直接返回 `0.0` 标准化偏移。
- **顺序无关的三级来源仲裁**：`pyrometer_outage_mux` 为四类来源指定唯一整数优先级，在校验时滞窗口 `0 <= decision_epoch - cand_epoch <= max_neighbor_lag_s` 后按 `(priority, lag, source, value)` 全序择优，彻底消除候选数组排列顺序对结果的影响。
- **逐样本掩码隔离打包**：`mixer_batch_packer` 对填充槽位注入极端哨兵值并置 `valid_mask=False`，计算过程中逐层过滤无效槽位且禁止跨样本聚合，确保 `batch=1` 与混合批处理最大误差低于 `1e-6`。

## 4. 持久化、乐观锁与缓存失效传播

`asphalt_wal_db.py` 使用 `PRAGMA journal_mode=WAL` 与 `isolation_level=None` 手工控制 `BEGIN IMMEDIATE` 事务：
- 每次契约发布或回滚均在写锁事务内比对 `expected_version == active_version`，不匹配则立即回滚事务并抛出 `StaleContractVersionError`。
- 提交成功后生成新的 16 位十六进制 `config_hash`，由 `asphalt_contract_vault` 依次调用 `bitumen_schema_bridge.invalidate_cache(...)`、`pyrometer_outage_mux.invalidate_cache(...)` 与 `paving_feat_audit.invalidate_cache(...)`，清空旧版本计算图、断流决策与审计摘要缓存。
- `paving_feat_audit` 在导出 JSON 时先写入同目录临时文件、执行 `flush + os.fsync` 后调用 `os.replace` 原子替换；若目标父路径不可写（例如父路径为普通文件或无写入权限），自动降级为内存审计载体并返回结构化降级报告。

## 5. 运行接口与验证体系

- **CLI**：通过 `python3 -m asphalt_mixer_feats.cli` 提供 `demo`、`degraded`、`extract`、`contract`、`probe`、`dispatch`（`plan/run/receipts/bench`）、`bench`、`fuzz`/`fault-replay` 子命令，支持离线全链路自检、同负载压测对比与并发对抗验证。
- **HTTP JSON API**：通过 `http.server.ThreadingHTTPServer` 在容器 `8000` 端口（宿主机映射 `19617`）暴露 `/healthz`、`/routes` 及特征提取、桥接、兜底、契约管理、漂移评估、审计链与高峰调度/回执接口；对格式错误、陈旧版本、图成环、空锅集等非法请求统一返回 HTTP `400` 结构化 JSON。
