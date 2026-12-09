# 本地运行

当前项目为 Python 3.11 纯标准库工程（零第三方依赖），当前执行环境不提供 Docker，无需创建 `.venv`，也不要运行 `pip` / `uv install` 或 `docker compose`。

直接运行测试（0 秒启动）：

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

若当前环境已预装 `pytest`，也可直接运行：

```sh
PYTHONPATH=src python3 -m pytest -q
```

请优先使用仓库自带的 CLI 子命令（如 `demo`/`run`、`bench`、`fuzz`/`fault-replay`）进行终端探测、压测与对抗验证；启动服务时直接沿用 README 里的本地命令，去掉 `docker compose exec -T app`。

高峰混批调度与温控回执（本次新增 `mixer_dispatch` 子系统）：

```sh
# 只出分组/先出顺序与基线双指标对比
PYTHONPATH=src python3 -m asphalt_mixer_feats.cli dispatch --action plan --input sample_data/peak_dispatch_jobs.json
# 钉版运行：拼批 vs 逐锅复算对齐 + 逐锅温控回执（写入 SQLite dispatch_receipts）
PYTHONPATH=src python3 -m asphalt_mixer_feats.cli dispatch --action run --input sample_data/peak_dispatch_jobs.json
# 按锅查分组理由与生效契约
PYTHONPATH=src python3 -m asphalt_mixer_feats.cli dispatch --action receipts --pot-id POT-20261209-006
# 同负载朴素单批 vs 长度感知调度的耗时/峰值内存对比
PYTHONPATH=src python3 -m asphalt_mixer_feats.cli bench --input sample_data/peak_dispatch_jobs.json
# 随机空槽/乱序/跨仓不变量 + 并发升版回滚 churn 对抗
PYTHONPATH=src python3 -m asphalt_mixer_feats.cli fuzz --rounds 20 --workers 4
```

服务侧新增 `POST /api/dispatch/plan|run|bench` 与 `GET /api/dispatch/receipts?pot_id=...`；核心保证是每次运行只钉一个契约 `config_hash`，同批不混新旧油石比参数，逐锅向量与同版逐算误差 `< 1e-6`（实测为 0）。
