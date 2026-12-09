# 数学与数据契约规范 · asphalt_mixer_feats

## 1. 传感器流与特征契约字段定义

| 字段名 | 类型 | 物理单位与合理范围 | 所属生成代别 |
|---|---|---|---|
| `fines_0075_pct` | `float` | `0.075 mm` 筛孔通过率（`%`，`[0.0, 25.0]`） | `v3`（`v1`: `fines_band`，`v2`: `agg_0075`） |
| `mid_236_pct` | `float` | `2.36 mm` 筛孔通过率（`%`，`[0.0, 75.0]`） | `v3`（`v1`: `mid_band`，`v2`: `agg_236`） |
| `coarse_475_pct` | `float` | `4.75 mm` 筛孔通过率（`%`，`[0.0, 95.0]`） | `v3`（`v1`: `coarse_band`，`v2`: `agg_475`） |
| `bitumen_ratio` | `float` | 沥青油石比小数（`[0.01, 0.12]`） | `v3`（`v1`: `bitumen_band`，`v2`: `asphalt_pct / 100`） |
| `discharge_temp_c` | `float` | 混合料出料红外测温（`°C`，`[60.0, 260.0]`） | `v3`（`v1`: `temp_tier`，`v2`: `ir_temp_c`） |
| `mixer_current_a` | `float` | 拌合锅主电机电流（`A`，`[0.0, 650.0]`） | `v3`（`v1`: `current_band`，`v2`: `pot_amp`） |

## 2. 核心数学与算子规约

### 2.1 因果时间截断规约

对每条原始遥测记录 $r$ 与决策时刻 $t_{\text{dec}}$：
1. 统一解析为 UTC 秒级时间戳 $t_{\text{evt}} = \text{UTC}(r.\text{event\_ts})$；
2. 仅当 $t_{\text{evt}} \le \min(t_{\text{dec}}, \text{UTC}(r.\text{decision\_ts}))$ 时保留该帧，否则计入 `rejected_frame_ids` 并附带 `FUTURE_EVENT_TRUNCATED`；
3. 若载荷包含 `compaction_density`、`post_paving_voids`、`core_sample_grade`、`marshall_stability_kn` 或任意 `future_*` 键，则无条件剥离并记录 `FUTURE_LABEL_STRIPPED`。

### 2.2 Welford 单趟归约与 Chan 并行归并

给定样本序列 $\{x_1, \dots, x_n\}$，初值 $\mu_0 = 0, M_{2,0} = 0$：
$$\delta_k = x_k - \mu_{k-1}, \quad \mu_k = \mu_{k-1} + \frac{\delta_k}{k}, \quad M_{2,k} = M_{2,k-1} + \delta_k (x_k - \mu_k)$$
总体方差 $\sigma^2 = \max(0, M_{2,n} / n)$。对标准化输出：
$$z_i = \begin{cases} 0.0, & \text{if } x_{\max} = x_{\min} \text{ or } M_{2,n} \le 10^{-18} \\ \dfrac{x_i - \mu_n}{\sqrt{\sigma^2 + \varepsilon}}, & \text{otherwise } (\varepsilon = 10^{-12}) \end{cases}$$
对两个独立分片状态 $(n_A, \mu_A, M_{2,A})$ 与 $(n_B, \mu_B, M_{2,B})$：
$$n = n_A + n_B, \quad \Delta = \mu_B - \mu_A, \quad \mu = \mu_A + \Delta \frac{n_B}{n}, \quad M_2 = M_{2,A} + M_{2,B} + \Delta^2 \frac{n_A n_B}{n}$$

### 2.3 三级红外断流优先级仲裁

来源优先级固定为：`live_sensor (0) < nearest_valid (1) < unit_sliding_baseline (2) < plant_global_default (3)`。
其中 `nearest_valid` 须同时满足 $0 \le t_{\text{dec}} - t_{\text{cand}} \le L_{\max}$（默认 $45\text{ s}$），超时或超前候选均被拒绝；所有合法候选按 `(priority, lag_s, source, value)` 字典序择小胜出，保证结果与候选输入顺序无关。

### 2.4 拼批掩码隔离与批不变性

对批内第 $b$ 条样本序列 $\{(x_{b,t}, m_{b,t})\}_{t=1}^{T}$，所有统计量仅对 $m_{b,t} = \text{True}$ 的步长集合 $V_b$ 独立归约，填充槽位 $m_{b,t} = \text{False}$ 即使填充极端值也不参与任何加权或最大/方差计算，满足：
$$\max_{b, j} \left| F_{\text{single}}(x_b)_j - F_{\text{batch}}(X, M)_{b,j} \right| < 10^{-6}$$
若 $V_b = \emptyset$（全掩码行），显式置 `all_masked = true` 并输出全零向量。

### 2.5 分布漂移 PSI / JS 散度与空正样本安全评估

对分箱概率向量 $p_{\text{base}}$ 与 $p_{\text{curr}}$（经 $\varepsilon = 10^{-6}$ 平滑后归一化使 $\sum p_i = 1$）：
$$\text{PSI} = \sum_{i} (p_{\text{curr},i} - p_{\text{base},i}) \ln \frac{p_{\text{curr},i}}{p_{\text{base},i}}, \quad \text{JS} = \frac{1}{2} \sum_{i} \left( p_{\text{base},i} \log_2 \frac{p_{\text{base},i}}{m_i} + p_{\text{curr},i} \log_2 \frac{p_{\text{curr},i}}{m_i} \right)$$
其中 $m_i = \frac{1}{2}(p_{\text{base},i} + p_{\text{curr},i})$。当基线与当前序列均退化为同一常数时，显式标记 `is_zero_variance = true` 且 $\text{PSI} = 0.0, \text{JS} = 0.0$。

对告警二分类评估，若 $TP + FN = 0$（空正样本集），`empty_positive_set = true`、`recall = null`、`recall_status = "EMPTY_POSITIVE_SET"`；若 $TP + FP = 0$，则 `precision = null`、`precision_status = "NO_POSITIVE_PREDICTIONS"`，禁止 `0/0` 异常或伪造 `1.0`。

### 2.6 SQLite WAL 乐观锁与 SHA-256 哈希链

契约发布与回滚在 `BEGIN IMMEDIATE` 事务中校验 `expected_version == active_version`；提交后递增 `version` 并计算 16 位十六进制 `config_hash`，同步广播失效 `bitumen_schema_bridge`、`pyrometer_outage_mux`、`paving_feat_audit` 缓存。审计链第 $k$ 条记录满足：
$$H_k = \text{SHA256}(\text{seq}_k \,\|\, \text{event\_ts}_k \,\|\, \text{station\_id}_k \,\|\, \text{mixer\_id}_k \,\|\, \text{config\_hash}_k \,\|\, \text{frame\_digest}_k \,\|\, H_{k-1})$$
其中 $H_0 = 0^{64}$。

### 2.7 高峰混批凑批调度、契约钉版与温控回执（`mixer_dispatch`）

**锅次模型**：每锅 $i$ 含长度 $L_i = |\text{steps}_i|$ 的温控步序列（含 `valid_mask=False` 空槽，空槽仍占张量位），其中有效步 $V_i = \#\{t: m_{i,t}=\text{True}\}$，归属料仓 $s_i$。

**分组成本模型**（与 `mixer_batch_packer` 填充布局严格一致）：组 $g$ 含 $n_g$ 锅、拼批深度 $T_g = \max_{i\in g} L_i$，槽位量 $S_g = n_g T_g$；
- 组出料屏障耗时 $D_g = C_{\text{cycle}} + \Delta_{\text{step}} T_g$（最长锅决定组内节奏，短锅组内等待 $\Delta_{\text{step}}\sum_{i\in g}(T_g-L_i)$）；
- 顺序出料计划总耗时（makespan）$T_{\text{plan}} = \sum_g D_g$；
- 峰值内存信号 $M_{\text{peak}} = \max_g S_g \cdot B_{\text{slot}}$（默认 $B_{\text{slot}}=64$ 字节/槽），并同时报告确定性槽位数 $\max_g S_g$；
- 计划还统计总等待、平均出锅延迟、填充槽数与跨料仓组数。

**分组决策**：`length_aware` 策略在确定性候选族（到达顺序切块、长度降序定容切块、长度容差桶、以基线峰值槽位为预算及 0.75/0.5 倍预算的槽位贪心拆组）上，按 `0.40·耗时比 + 0.35·峰值内存比 + 0.15·等待比 + 0.10·组数比` 打分，并优先选择对到达顺序基线同时满足 $T_{\text{plan}}\le T_{\text{base}}$ 与 $M_{\text{peak}}\le M_{\text{base}}$ 的 Pareto 改进候选；出料顺序默认 `shortest_first`（短批先出）。`silo_policy=same` 时按料仓独立分组，任何组不得跨仓；`cross`（默认）允许跨仓凑批补满容量。每个锅次的分组理由带稳定代码（`LENGTH_HOMOGENEOUS_BUCKET`、`CROSS_SILO_POOL_FILL`、`MEMORY_BUDGET_SPLIT`、`CAPACITY_SLOT_FILL`、`SILO_AFFINITY_GROUP`、`SOLO_LONG_POT`、`SOLO_RESIDUAL_GROUP`、`ARRIVAL_ORDER_CHUNK`）与中文说明及量化因子。

**契约钉版隔离**：每次 `run_dispatch` 在计算前获取且仅获取一个不可变 `ContractPin`（激活版或 `contract_version` 指定的历史修订版，负载深拷贝）；该次运行的所有组、所有锅、拼批与逐锅复算共用同一 `contract_version`/`config_hash` 及由契约 `temp_bounds_c`、`bitumen_ratio_bounds`、`current_bounds_a.target` 与可选 `dispatch_control.ema_alpha/step_duration_s/...` 导出的 `ThermalControlParams`。并发发布/回滚只改变 WAL 激活指针，不影响已钉版运行；回执中每锅记录同一 `config_hash` 与控制参数指纹。

**同版逐算对齐**：每组以钉版参数构造一个 `MixerBatchPackerService`，先 `pack_batch` 得到拼批向量，再对每锅用同一实例 `pack_single` 做同版逐锅复算；逐锅记录
$$e_i = \max_j |F^{\text{batch}}_{i,j} - F^{\text{single}}_{i,j}|,\qquad \text{alignment\_ok} = e_i < 10^{-6}.$$
空槽/哨兵与输入乱序不改变逐锅向量（按 `pot_id` 归位，与拼批内同伴无关）。

**温控回执**：每锅一条 `TemperatureReceipt`（`receipt_id` 由 `plan_id|pot_id|config_hash|向量` 的 SHA-256 前 8 位确定性生成），含锅/搅拌器/料仓、组号与组内位置、全局出料序号、分组理由代码与文本及因子、生效契约版本/哈希/参数指纹、6 维特征向量与逐算向量、契约绑定温控指标（`control_action ∈ {HEAT_UP,HOLD,COOL_DOWN}`、`temp_status`、`thermal_margin_score`、油石比偏差/状态、峰值电流比等）、对齐误差与回执摘要；回执写入内存索引与 SQLite `dispatch_receipts` 表（按 `pot_id`/`receipt_id`/`run_id` 查询，跨进程持久）。
