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

### 启动

Windows 双击 `启动.bat` 进入菜单；命令行等效：

```bash
python launcher.py                     # 交互菜单
python run.py doctor                   # 环境自检 (依赖/数据库/参数/数据源)
```

`run.py doctor` 输出 6 项检查（Python 与依赖、关键文件、数据库完整性、重训参数、环境变量与写权限、数据源连通），退出码 0 即可用。

### 常用命令

```bash
python run.py predict 261102周一001-005   # 指定周几 + 场次范围
python run.py predict 261101              # 只给开盘日期 = 该销售批次全部场次
python run.py guide                       # 重新生成投注指南 (自动选最新预测)
python run.py verify 261101               # 赛果验证 (写回归库前自动备份)
python run.py update 2026-08-15 001,002   # 增量更新, 与上次预测比对
python run.py simulate                    # 模拟投注 (自动选最新预测)
python run.py -- model_upgrades.py        # 重训 odds_calibrator / dc_model
```

非 git 仓库、未配置 origin 远端或未安装 git 时同步自动跳过；网络不可达时降级为警告、不阻塞主流程；结构性失败（如本地与远端分叉）仍会阻塞。也可显式加 `--no-sync`。

### 产物

| 文件 | 说明 |
|---|---|
| `predictions/pred_<开盘日>_<周X>.json` | 结构化预测结论（HAD/HHAD/比分/总进球/半全场），仍在 `predictions/` |
| `outputs/pred_pdf/pred_<日期>_<周X>.pdf` | 预测报告（手机阅读优化） |
| `outputs/bet_guide/bet_guide_<日期>_<周X>.html` | 四档主推 + 三票方案（稳胆 60% / 平衡 30% / 高命中 10%） |
| `outputs/verify/verify_<日期>.pdf`、`outputs/verify/verify_analysis_<日期>.html` | 赛果验证报告与逐场分析 |

`outputs/` 整体不入库（见 `.gitignore`），只读的历史基线保存在 `baseline/`（如 `baseline/20261105/`）。

### 工程结构

| 目录 / 文件 | 职责 |
|---|---|
| `v215_e2e.py` | 预测主入口（取数 → 多源融合 → 七步预测 → 写 JSON + PDF） |
| `v215_verify.py` | 验证/复盘入口（取赛果 → 比对 → 写回归库 → 出报告） |
| `engine/` | 预测算法分层：`math`、`stats`、`scenario`、`matrix`、`markets`、`form`、`odds`、`fusion`、`fusion_pipeline`、`hhad_pipeline`、`lambda_model`、`lambda_adjust`、`lambda_pipeline`、`odds_pipeline`、`odds_change`、`odds_calibration`、`score_predictions`、`score_calibration`、`calibration`、`advanced_calibration`、`confidence`、`confidence_calc`、`cross_market`、`data_extract`、`quality`、`intent`、`formatting`；`engine/predict.py` 提供 `predict_match` |
| `data/` | 数据源封装与反馈：`sporttery`、`fetch500`、`nowscore`、`leisu`、`base`、`cache`、`feedback`、`history` |
| `presentation/` | 展示层：`report_pdf`、`report_html`、`formatters`、`result_builder` |
| `config/` | 配置与标定加载：`settings`、`calibration_loader` |
| `domain/` | 领域模型与规则：`models`、`enums`、`rules` |
| `calibrate/` | 训练入口：`trainer` |

### 文档

- [ABOUT.md](ABOUT.md)：架构、算法、数据源策略、快速上手
- [CRITICAL_RULES.md](CRITICAL_RULES.md)：不可违背的铁律（资金配比、5% 强分歧阈值、PDF 样式等）
- [AGENT.md](AGENT.md)：目录结构、开发约定

---

## 📜 许可

本项目代码基于 [MIT License](LICENSE) 开源（Copyright (c) 2026 yiyievil），可自由使用、修改、分发。

> ⚠️ 本项目仅供研究学习参考，不构成投资或投注建议。数据来源于公开渠道，版权归各平台所有。

**投注有风险，参与需谨慎。**
