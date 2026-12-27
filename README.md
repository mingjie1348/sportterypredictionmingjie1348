<div align="center">

# ⚽ 竞彩足球预测系统 (sporttery-prediction)

**以体彩（sporttery.cn）为核心的端到端竞彩足球预测引擎**

多源数据融合 · 五大玩法全覆盖 · 概率模型校准 · 赛果验证闭环 · 模拟投注

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

</div>

---

## 📌 项目简介

本项目是一套**端到端、全自动**的竞彩足球预测系统。它以中国体育彩票（sporttery.cn）竞彩足球开盘场次为唯一预测目标，自动获取体彩官方赔率与多方统计数据，通过多源概率融合模型生成 **胜平负（HAD）/ 让球胜平负（HHAD）/ 比分 / 总进球 / 半全场** 五大玩法预测，融合 SWOT 情报增强，输出带推荐策略的 PDF 报告，并支持赛果验证闭环与模拟投注。

> ⚠️ **免责声明**：本项目仅供研究学习参考，不构成任何投注建议。所有预测严格遵循体彩竞彩足球官方规则。

---

## 🚀 快速开始

### 环境

- Python 3.9+（Windows / macOS / Linux）
- 可选：Node.js + `npm install`（仅 SWOT 高级情报抓取用 jsdom，缺失时自动降级）

```bash
pip install -r requirements.txt
```

### 运行方式

本项目为**纯自动流水线**，不提供人工交互入口（无 Web 控制台、无菜单启动器、无手动命令分发）。由 GitHub Actions 定时触发 `scripts/pipeline.py --stage cloud`，完成发现→预测→验证→回测→建库→构建→部署 GitHub Pages 全流程；本地计划任务 `SportteryDailyFetchBridge` 可在境内网络补取数并推送。

环境自检（运维/CI 使用）：

```bash
python run.py doctor --json --offline   # JSON 输出、跳过外网请求；退出码 0 可用 / 1 有致命问题
```

`run.py doctor` 检查 Python 与依赖、关键文件、数据库完整性、重训参数、环境变量与写权限、数据源连通。

存储巡检与恢复演练：

```bash
python scripts/storage_doctor.py --write                 # 只读检查数据库并写健康报告
python scripts/storage_doctor.py --restore-check --json  # 校验最新备份并在临时目录恢复
```

恢复演练不会覆盖生产数据库；最新备份超过 48 小时会告警，备份损坏或恢复失败会使巡检退出码为 1。巡检报告 `storage.health.v3` 同时核对迁移台账结构、指纹格式和各数据库域的代码版本：台账缺失或待迁移为告警，版本断裂、指纹格式损坏或版本高于当前代码为失败；巡检不会自动执行迁移。

存储迁移默认只读，显式执行前逐库自动备份：

```bash
python scripts/storage_migrate.py --json                  # 只读计划，不建备份、不改库
python scripts/storage_migrate.py --write                 # 计划写入 predictions/storage_migration.json
python scripts/storage_migrate.py --apply --yes --write    # 双重确认后执行，逐库备份
```

执行器会核对迁移名称、checksum、连续版本和 `user_version`，并在单个数据库事务内完成迁移、完整性/外键/台账复核。数据库缺失、已有业务表但无台账、台账为空、指纹冲突或版本高于代码时阻塞执行；无台账老库不会被盲目接管。备份默认每库保留 5 份，可用 `--backup-keep` 调整；任一步失败不会把失败报告写成成功。

### 自动流水线

`scripts/pipeline.py` 是唯一业务执行编排器，按阶段串行执行步骤，命令由 `scripts/commands.py` 的白名单构建（argv 列表、不经 shell）：

| 阶段 | 步骤 |
|---|---|
| `cloud` | discover → predict → verify → recheck → v2_backtest → portal → analytics → build |
| `forecast` | discover → predict → portal → analytics → build → publish |
| `review` | verify → recheck → v2_backtest → portal → analytics → build → publish |

运行记录写入 `outputs/scheduler/runs/<run_id>.json|log`。`cloud` 阶段启用 `--soft` 容错：境内数据源失败仅告警，只有关键步骤 `build` 失败才判定整条流水线失败，保证总能产出门户并部署。

`tune_v2_bayes.py` 为离线研究工具：只读历史库，按开发期调参 → 留出确认 → 独立最终测试执行，报告固定标记 `production_action=none_shadow_only`、`production_changed=false`、`promotion_allowed=false`，不写生产参数或模型工件。历史库没有可靠开球时间，`update_time` 仅为赔率更新时间，closing odds 未证明 pre-kickoff，最终测试仍属历史影子验证，不能作为生产切换依据。

### 产物

| 文件 | 说明 |
|---|---|
| `predictions/pred_<开盘日>_<周X>.json` | 结构化预测结论（HAD/HHAD/比分/总进球/半全场），仍在 `predictions/` |
| `outputs/pred_pdf/pred_<日期>_<周X>.pdf` | 预测报告（手机阅读优化） |
| `outputs/bet_guide/bet_guide_<日期>_<周X>.html` | 星级口径注单（单关/主串/容错串）；金额未配置时显示 — |
| `outputs/verify/verify_<日期>.pdf`、`outputs/verify/verify_analysis_<日期>.html` | 赛果验证报告与逐场分析 |

`outputs/` 整体不入库（见 `.gitignore`），只读的历史基线保存在 `baseline/`（如 `baseline/20261105/`）。

预测入口以退出码向调度器报告结果：完整批次为 `0`；参数不合法、记忆纠偏中止、核心接口空批次、请求场次缺失或单场预测失败均为 `1`。部分成功仍会保存可用结果，JSON 的 `batch_status` 记录 `requested`、`fetched`、`predicted`、`missing`、`prediction_failed`、`prediction_errors`、`complete` 与 `note`；`update` 模式保留失败场次的上次结果，但不会把本次失败报告为成功。零结果批次不生成文件，自动流水线也会将非零退出码标记为失败。

### 工程结构

| 目录 / 文件 | 职责 |
|---|---|
| `predict.py` / `verify.py` / `update.py` / `simulate.py` | 去版本号入口 wrapper（按 `__file__` 定位目标脚本，任意工作目录可运行） |
| `v215_e2e.py` | 预测主入口（取数 → 多源融合 → 七步预测 → 写 JSON + PDF） |
| `v215_verify.py` | 验证/复盘 CLI（取赛果 → 比对 → 写回归库 → 出报告） |
| `verification/` | 验证拆分包（行为不变）：`core`（单场验证/ROI/校准）、`stats`（统计/显著性/贝叶斯/技能分）、`settlement`（模拟投注结算）、`report`（HTML/SVG 报告）、`directions`/`paths`/`db_utils` |
| `engine/` | 预测算法分层：`predict`、`math`、`stats`、`scenario`、`matrix`、`markets`、`form`、`odds`、`fusion`、`fusion_pipeline`、`hhad_pipeline`、`lambda_model`、`lambda_adjust`、`lambda_pipeline`、`odds_pipeline`、`odds_change`、`odds_calibration`、`score_predictions`、`score_calibration`、`calibration`、`advanced_calibration`、`confidence`、`confidence_calc`、`cross_market`、`data_extract`、`quality`、`intent`、`formatting`、`history_features`、`result_builder`、`bma_weights`、`thresholds`、`prob_state` |
| `data/` | 数据源封装与反馈：`sporttery`、`fetch500`、`nowscore`、`leisu`、`base`、`cache`、`feedback`、`pred_log`、`hhad_log`、`offline_replay`、`fetch_diag` |
| `presentation/` | 展示层：`report_pdf`、`report_html`、`formatters`、`result_builder`（兼容壳，逻辑在 `engine/result_builder.py`） |
| `config/` | 配置与标定加载：`settings`、`calibration_loader` |
| `domain/` | 领域模型与规则：`models`、`enums`、`rules` |
| `tests/` | pytest 回归网：契约测试 + golden snapshot + 分层守卫（`python -m pytest tests -q`） |
| `scripts/pipeline.py` / `scripts/commands.py` | 自动流水线编排器与内部动作白名单（参数校验、argv 命令构建） |
| `src/` | 采集器与配置（`config`/`data_collectors`，供 `run_pipeline.py`、队名映射使用；不参与预测主链） |
| `lab/` | 实验性 ML 管线（features/models/ensemble，非主流程，保留作研究参考） |
| `prediction_v2/` | 市场锚定影子模型、严格时间外回测与贝叶斯超参数寻优（不接生产） |
| `calibrate/` | 训练层接口：`trainer` 当前 re-export `model_upgrades`；`bayesian` 提供纯标准库高斯过程寻优器 |

### 文档

- [ABOUT.md](ABOUT.md)：架构、算法、数据源策略、快速上手
- [CRITICAL_RULES.md](CRITICAL_RULES.md)：不可违背的铁律（5% 强分歧阈值、数据源优先级、PDF 样式等）
- [AGENT.md](AGENT.md)：目录结构、开发约定

---

## 📜 许可

本项目代码基于 [MIT License](LICENSE) 开源（Copyright (c) 2026 yiyievil），可自由使用、修改、分发。

> ⚠️ 本项目仅供研究学习参考，不构成投资或投注建议。数据来源于公开渠道，版权归各平台所有。

**投注有风险，参与需谨慎。**
