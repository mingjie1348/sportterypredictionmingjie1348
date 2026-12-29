# 预测—验证—校准—星级/概率 数据评估与展示方案

> 版本：`evaluation.design.v1` · 日期：2026-12-29 · 状态：与现行生产链路逐项对齐的设计规范
> 范围：竞彩足球 HAD / HHAD 主链及其附带的比分、总进球、半全场评估；适用于自动流水线、只读门户与后续复用。
> 边界：遵循 `CRITICAL_RULES.md` RULE-012（全数据模式，不生成 PDF/HTML 报告文件）与 RULE-014（缺失标 `None`，严禁填 0 占位）；不引入金额、ROI、投注或人工入口。

---

## 0. 设计目标与四条硬约束

| 目标 | 落地约束 |
| --- | --- |
| **可解释** | 每个星级都能追溯到「概率 → 基础分档 → 调节/封顶 → 口径 → 展示文本」；每条评估指标给出公式、样本量与置信区间。 |
| **可比较** | 同一市场、同一口径、同一分档定义下跨批次比较；禁止把 `pre_swot` 与 `post_swot` 混算，禁止把不同分档函数混用。 |
| **可复用** | 字段、词表、阈值、权重各有单一真相源；提供版本化评估记录 schema，消费端只读 JSON / SQLite / Parquet。 |
| **可自愈** | 缺失、非法、小样本、数值病态、链路断链一律显式标记并降级，不阻断自动流水线，不污染生产参数。 |

**单一真相源清单（现行）**

| 契约 | 文件 | 职责 |
| --- | --- | --- |
| 星级/概率词表与解析 | `engine/formatting.py` (`STAR_SCORE`, `format_stars`, `stars_to_score`, `normalize_odds`) | 0.5–5.0 半星 10 档文本 ⇄ 分数；赔率合法性 |
| 置信度枚举 | `domain/enums.py` (`ConfidenceLevel`) | 与 `STAR_SCORE` 完全一致的 10 档枚举 |
| 星级分档与权重 | `engine/thresholds.py` | 三套分档函数、难度权重、意图分歧、杯赛封顶 |
| 星级口径词表 | `data/pred_log.py` (`STARS_CALIBERS`) | `pre_swot` / `post_swot` / `unknown` |
| 基础星级计算 | `engine/confidence.py` (`compute_confidence`) | 生产落库口径 `pre_swot` 的唯一计算入口 |
| SWOT 后调整 | `swot_fusion_v3.py` (`apply_swot_conf_adjust`) | 仅改写预测文件 `HAD.conf`，原值存 `conf_old` |
| 校准周期契约 | `scripts/calibration_cycle.py` (`calibration.cycle.v2`) | 6 份参数文件契约 + 周期门控健康 |
| 晋升门控 | `recalibrate_model.py` | 时间留出 + 整群 bootstrap + 7 项检查 |
| 展示构建 | `storage/store.py` → `scripts/build_site.py` | `portal.db` → `site/assets/data.json` → 只读门户 |

---

## 1. 端到端数据链路与口径总览

```
[预测生成] v215_e2e.py + engine/confidence.py (pre_swot)
      │  pred_*.json (HAD.conf/conf_old, HHAD.conf, p, odds, 质量/诊断)
      ├──> data/pred_log.py  pred_snapshots / star_snapshots (stars_caliber=pre_swot)
      ├──> swot_fusion_v3.py 回写 pred_*.json HAD.conf (post_swot), conf 原值→conf_old
      │
[赛果验证] v215_verify.py + verification/core.py + verification/stats.py
      │  逐场命中 / Brier / RPS / LogLoss / ECE / Wilson CI / 显著性 / CUSUM
      ├──> predictions/regression.db.verify_history (pred_had_conf=post_swot)
      ├──> predictions/drift_state.json (CUSUM 权重乘数 + 星级分布监控)
      │
[校准闭环] scripts/calibration_cycle.py --run (每 7 天) → recalibrate_model.py
      │  6 份参数文件 (static/gated) ← 400 样本时间留出门控 ← 原子晋升/回滚
      │
[展示输出] storage/store.py → portal.db (v5) → site/assets/data.json → 只读门户
      └──> storage/lake/full.py → data/lake/databases/**/data.parquet (DuckDB 直读)
```

**星级口径矩阵（必须先确定口径再解释数值）**

| 数据位置 | HAD 星级口径 | HHAD 星级口径 | 说明 |
| --- | --- | --- | --- |
| `pred_snapshots` / `star_snapshots`（生产落库） | `pre_swot` | `pre_swot` | `compute_confidence` 在 Phase 5 SWOT 之前调用 |
| `predictions/pred_*.json`（融合后） | `post_swot`（`conf_old` 为 `pre_swot`） | `pre_swot` | SWOT 只改 `HAD.conf` |
| `regression.db.verify_history.pred_had_conf` | `post_swot` | `pre_swot` | 校准分档、星级漂移监控以此为口径 |
| `portal.db.matches.conf` / `hhad_conf` | `post_swot` | `pre_swot` | 门户逐场展示，页脚显式标注 |
| 历史回填行（`BACKFILL`） | `unknown` | `unknown` | 无法证明时点，不参与口径敏感统计 |

> `verification/core.py` 常量 `PRED_HAD_STAR_CALIBER='post_swot'`、`PRED_HHAD_STAR_CALIBER='pre_swot'` 为验证侧口径声明；`data/pred_log.py` 为归档侧口径声明，两者词表一致、场景不同。

---

## 2. 预测结果的输入字段规范

### 2.1 字段分组与语义（以最新 `pred_*.json` 与 `portal.db.matches` 为准）

**A. 身份与批次**

| 字段 | 类型 | 取值/单位 | 来源 | 缺失语义 |
| --- | --- | --- | --- | --- |
| `batch_id` / `file` | str | `pred_YYYYMMDD_周X.json` | 预测文件 | 不可缺失，主键之一 |
| `no` | str | 9 位体彩编号 `YYMMDD+NNN` | 体彩官方 | 不可缺失，主键之一（RULE-001） |
| `match_date` / `match_time` | str | 比赛日 / 开赛时间 | 体彩官方 | 缺失则无法进入时间留出与验证关联 |
| `league` / `home` / `away` | str | 联赛、主客队名 | 体彩 / nowscore | 缺失显示 `-`，联赛反馈跳过 |
| `saved_at` / `engine_version` | str | 生成时间 / 引擎版本 | 预测文件 | 用于批次排序与结果溯源 |

**B. 方向与概率**

| 字段 | 类型 | 取值/单位 | 用途 |
| --- | --- | --- | --- |
| `HAD.dir` | str | `胜` / `平` / `负` | 主市场预测方向 |
| `HAD.p` | str | `73%/18%/9%`（胜/平/负，整数百分比） | Brier / RPS / LogLoss / ECE / 市场分歧 |
| `HAD.prob_argmax_prob` | float | 百分比 | `dir` 与 argmax 一致性检查 |
| `HAD.odds` | float | 十进制赔率 | 市场隐含概率 `1/odds`、热度/价值陷阱护栏 |
| `HHAD.dir` | str | `让胜` / `让平` / `让负` | 让球市场方向（末字归一化为胜/平/负） |
| `HHAD.handicap` | float | 盘口（负=主让，正=主受让） | 方向归一化与验证 |
| `HHAD.p` | str | `42%/27%/32%`（整数百分比舍入，和为 101% 时须归一化为 `0.415842/0.267327/0.316832` 再计算概率指标） | HHAD 校准命中率与概率评估 |
| `HHAD.odds` | float | 十进制赔率 | HHAD 黄金窗口 |
| `score.top3` / `score.wdl` | str | `2-0:14.6 1-0:12.1 …` / `82.7/13.8/3.5` | 比分 Top3 验证与泊松一致性 |
| `half_full.main` / `total_goals.main` | str | `胜胜(55.7%)` / `3球(23.8%)` | 半全场、总进球验证 |
| `lam` / `goals.total_expected` | str / float | `2.4/0.4` / 期望进球 | xG 与进球数诊断 |

**C. 星级与口径（评估核心）**

| 字段 | 类型 | 取值/单位 | 说明 |
| --- | --- | --- | --- |
| `HAD.conf` / `HHAD.conf` | str | `STAR_SCORE` 10 档之一或 `null` | 展示星级；HAD 融合后为 `post_swot` |
| `HAD.conf_old` | str | 同上 | 首次 SWOT 融合前原值，二次融合不覆盖 |
| `HAD.conf_hit_rate` / `HHAD.conf_hit_rate` | float | 百分比 | 基础校准命中率（`calibrate_*_hit_rate` 输出） |
| `had_conf_score` / `hhad_conf_score` | float | 0.5–5.0 半星 | 调节/封顶后的数值分，用于分档与监控 |
| `had_hit_rate` / `hhad_hit_rate` | float | 0–1 | 校准命中率（星级映射前） |
| `had_delta` / `hhad_delta` | float | 概率差 | 最大与次大概率之差，用于 ECE 期望命中 |
| `stars_caliber` / `probs_caliber` | str | `pre_swot`/`post_swot`/`unknown` | 归档侧时点声明 |
| `difficulty` | float | 0–100 | 可预测性评分，<30 封顶 3.0★，<40 封顶 3.5★ |
| `golden_hit` | bool | true/false | 黄金窗口加码标记 |

**D. 质量、信号与诊断**

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `data_quality.score` / `quality` | int / str | <50 触发 -0.5★ 且封顶 3.0★；≥80 为顶档硬条件之一 |
| `model_agreement` / `js_agreement` | float | 模型一致性与 JS 一致性；<0.5 触发 -0.5★ |
| `market_first` / `lam_calibration` | object | 市场锚 λ、模型/市场分歧 pp |
| `bookmaker_intent` | object | 庄家意图档位与 `conf_delta` |
| `cup_leg_penalty` | object | 杯赛首回合封顶 `conf_cap` |
| `xg_data` / `_xg_is_proxy` / `_xg_home` / `_xg_away` | object / bool | xG 交叉验证质量、代理标记与超额表现 |
| `historical_feedback` | object | 联赛/方向/高置信历史命中率与校准告警 |
| `initial` / `intent` / `market_gl_source` | object / str | 初赔→即时、意图档位、大小球盘来源 |
| `consistency_alerts` / `notes` / `flags` | array / object | 规则触发日志与可解释性证据 |

**E. 验证侧赛果输入（`verify_prediction` / `verify_history`）**

| 字段 | 类型 | 缺失语义 |
| --- | --- | --- |
| `had_result` / `hhad_result` | str | 缺失 → `had_hit`/`hhad_hit` 为 `None`，不写 0 |
| `home_score` / `away_score` | float | 任一缺失 → `actual_score='数据未获取'`，`score_hit=None` |
| `half_home` / `half_away` | float | 缺失 → `hf_hit=None`，禁止按 `0:0` 处理 |
| `total_goals` / `goal_line` | float / str | `total_goals` 缺失 → `tg_hit`/`tg_top3_hit=None` |
| `had_odds` | float | 市场对照与显著性基线 |

### 2.2 标准化评估记录 Schema（建议复用契约，`evaluation.v1`）

现有产物（`pred_*.json` + `verify_history` + `site/assets/data.json`）已覆盖评估所需字段；为保证后续跨批次/跨工具复用，建议对外消费统一封装为只读视图：

```json
{
  "schema": "sporttery.evaluation.v1",
  "identity": {"batch_id": "pred_20261230_周二", "no": "261230006", "match_date": "2026-12-30",
               "league": "...", "home": "...", "away": "..."},
  "prediction": {
    "market": "HAD", "dir": "胜", "odds": 1.24,
    "probs": {"胜": 0.73, "平": 0.18, "负": 0.09}, "probs_caliber": "pre_swot",
    "stars": "★★★½", "star_score": 3.5, "stars_caliber": "post_swot",
    "conf_old": "★★★", "conf_hit_rate": 73.0
  },
  "verification": {
    "status": "verified|unverified|unjudgeable",
    "actual": {"had": "胜", "hhad": "让胜", "score": "2-0", "total_goals": 2},
    "hit": {"had": true, "hhad": true, "score_top3": true},
    "scores": {"brier": 0.1134, "rps": 0.0405, "log_loss": 0.3147}
  },
  "attribution": {"had_conf_score": 3.5, "had_delta": 0.512, "difficulty": 80.6,
                  "data_quality": 79, "notes": ["[星级护栏] ..."]}
}
```

- `status=unjudgeable` 时 `hit.*` 必须为 `null`，不得填 `false`；
- `stars_caliber` 与 `probs_caliber` 必须成对出现；
- 上例 `scores` 复算依据：`probs=[0.73,0.18,0.09]`、`actual.had=胜` → Brier `=(0.73−1)²+0.18²+0.09²=0.1134`；RPS `=½[(0.73−1)²+(0.91−1)²]=0.0405`；LogLoss `=−ln(0.73)=0.3147`。
- 本 schema 为**只读封装建议**，不改动现行生产文件与 `portal.db` v5 结构。

---

## 3. 验证方法与指标

### 3.1 逐场判定规则

| 验证对象 | 判定方法 | 不可判定条件 |
| --- | --- | --- |
| **HAD** | `pred_had_dir == actual_had`（均为 `胜/平/负`） | 预测方向或赛果缺失/非法 → `had_hit=None` |
| **HHAD** | `cmp_dir(pred_hhad_dir, actual_hhad)`，将 `让胜/受让胜→胜`、`让平/受让平→平`、`让负/受让负→负` 归一化后比较 | 盘口/让球赛果缺失或无法归一 → `hhad_hit=None` |
| **比分 Top3** | 从 `score.top3` 解析 `(\d+-\d+):\d+\.\d`，判断实际比分是否在 Top3 | 主客比分任一缺失或 Top3 为空 → `score_hit=None` |
| **半全场** | 由半场比分得上半场方向，拼接 `actual_had` 得实际组合；与前两个字比较 | 半场比分缺失 → `hf_hit=None` |
| **总进球** | 实际总进球 `≥7` 归一为 `7+`，与 `total_goals.main` 及 Top3 比较 | `total_goals` 缺失 → `None` |
| **主推方向** | `recompute_primary_hit` 按 `cross_market.primary_bet` 市场与双选组合判定 | 主推字段缺失 → `None` |

> 核心原则：**不可判定 ≠ 未命中**。`None` 不进入命中率分母，也不写成 `0`。

### 3.2 指标体系（三层）

**第一层：核心展示指标（进门户与批次条）**

| 指标 | 公式/口径 | 样本要求 | 解释 |
| --- | --- | --- | --- |
| HAD / HHAD / 比分命中率 | `hits / n`（`n` 仅含可判定场次） | `n>0` | 配 Wilson 95% CI；与 1/3 基线对照 |
| Brier（3 类） | `(1/N)ΣΣ(p_j − a_j)²`，基于 `HAD.p` 归一化 | 概率合法且赛果可判定 | 越低越好；概率质量主指标 |
| RPS | `(1/(r−1))Σ_{i=1}^{r−1}(Σ_{j≤i}p_j − Σ_{j≤i}a_j)²`，`r=3` | 同上 | 利用胜/平/负有序性；<0.15 优秀 / <0.20 良好 / <0.25 一般 / ≥0.25 需改进 |
| LogLoss | `−(1/N)Σ log(max(p_actual, 1e−10))` | 同上 | 对极端错判更敏感 |
| 星级分档命中率 | 按 `star_tier_calibration` 三档统计实际命中率、Wilson CI、平均预测概率 `mean_pred`、偏差 `gap` | 每档 `n>0`，告警需 `n≥10` | 检查「星级是否与实际胜率单调一致」 |
| 分档加权 ECE（`tier_ece`） | `Σ n_t·|actual_t − mean_pred_t| / Σ n_t`（仅含可解析概率档） | 有概率样本 | 星级与概率联合校准误差 |

**第二层：诊断/研究指标（用于回归与门控，不直接上主 KPI）**

| 指标 | 来源 | 用途 |
| --- | --- | --- |
| 贝叶斯命中率 | `verification.stats.bayesian_hit_rate` | 小样本平滑点估计 |
| 分层显著性 + BH-FDR | `stratified_significance`, `_bh_fdr` | 多档多重比较校正 |
| 对市场 McNemar | `mcnemar_vs_market`（Shin 去水隐含概率） | 检验是否显著优于市场 |
| 校准 ECE / MCE / 分箱 | `_calibration_core`（等频 5 箱 + 自适应箱） | ECE<0.05 优秀 / <0.10 良好 / <0.15 一般 / ≥0.15 需校准 |
| 校准斜率 / 截距 / H-L / Spiegelhalter Z | `_calibration_slope_intercept`, `_hosmer_lemeshow`, `_spiegelhalter_z` | 整体校准显著性判定（斜率不收敛返回 `None`） |
| Bootstrap CI | `bootstrap_confidence_interval`, `bootstrap_metrics` | 命中率/指标不确定性 |
| CUSUM 漂移 + 星级分布监控 | `gen_drift_state.py` | 权重响应与高档空转监控 |

ROI/Kelly/旧四档已彻底删列退役（`portal` v5 / `verification` v1 为当前干净基线），不再存在兼容读取层。

### 3.3 三套星级分档与用途（禁止跨套混算）

| 函数 | 分档 | 边界 | 使用模块 |
| --- | --- | --- | --- |
| `star_tier_calibration` | `高(4.0+)` / `中(2.5-3.5)` / `低(<2.5)` | ≥4.0 / ≥2.5 / <2.5（含 ½） | `verification.core.calibrate_confidence` |
| `star_tier_band` | `>=4★` / `3-4★` / `<3★` | ≥4.0 / ≥3.0 / <3.0 | `scripts/eval_had_e2e.py` |
| `star_tier_stratified` | `★★★★+` / `★★★` / `★★` / `★` / `无星级` | ≥4.0 / ≥3.0 / ≥2.0 / ≥0.5 / 缺失或非法 | `verification.stats`, `verification.lessons`, `data.feedback` |

> `CALIBRATION_EXPECTED` 的期望门槛：`高(4.0+) ≥60%`、`中(2.5-3.5) ≥45%`、`低(<2.5) <50%`；判定 `status=good/warn`，并附 `ci95`、`mean_pred`、`gap`、`significant` 以区分统计显著与样本波动。

---

## 4. 校准流程及判定标准

### 4.1 概率校准参数分层（`calibration.cycle.v2`）

| 类别 | 文件 | 必需顶层键 | 判定方式 |
| --- | --- | --- | --- |
| `gated` | `model_calibration.json` | `version`, `overall`, `probability_correction` | 契约校验 + 周期门控健康；时间戳仅溯源 |
| `gated` | `model_upgrades_params.json` | `dc_model` | 同上，由 `train_all()` 晋升 |
| `static` | `advanced_calibration.json` | `total_matches`, `ht_ft_transition` | 一次性历史快照标定，存在+可解析+键完整即 ok |
| `static` | `odds_movement_calibration.json` | `total_matches_analyzed`, `overall`, `calibration` | 同上 |
| `static` | `odds_change_analysis_calibration.json` | `total_had_sample`, `draw_change` | 同上 |
| `static` | `sporttery_pools_calibration.json` | `ttg`, `hafu`, `crs` | 同上 |

**不再使用「距 `generated_at`/`trained_at` >45 天」判过期**：静态标定无在线生成器；门控参数在样本不足时按设计冻结，属受控状态而非断链。

### 4.2 周期门控与晋升标准

```
每日桥接 scripts/daily_fetch_bridge.py
  └─ scripts/calibration_cycle.py --run
       ├─ 距上次评估 <7 天 → skipped（不触碰生产参数）
       └─ 到期 → recalibrate_model.py
            ├─ 按 match_date 时间排序，末 25% 作留出，按比赛日切分不跨日
            ├─ 总样本 <400 或留出 <200 → insufficient_data（受控冻结）
            └─ 生成候选 → 7 项门控检查 → 全通过才原子晋升 + 备份
```

| 门控检查 | 判定标准 |
| --- | --- |
| `holdout_samples` | 留出可判定样本 ≥ 200（按比赛日切分，同日不跨两侧） |
| `applied_buckets` | 候选参数至少 1 个概率桶 `applied=true` |
| `brier_gain` | `Brier(候选) − Brier(基线) ≤ −0.002` |
| `rps_gain` | `RPS(候选) − RPS(基线) ≤ −0.001` |
| `log_loss_non_inferior` | `LogLoss(候选) − LogLoss(基线) ≤ +0.005` |
| `hit_rate_non_inferior` | `命中率(候选) − 命中率(基线) ≥ −0.01` |
| `brier_gain_ci` | 1000 次按比赛日整群 bootstrap，Brier 增益 95% CI 下界 > 0 |

**状态与处置**

| 状态 | 条件 | 动作 |
| --- | --- | --- |
| `promoted` | 7 项全通过且非 dry-run | 备份原文件到 `predictions/backups/calibration/`（保留 10 份）→ 原子替换 `model_calibration.json` |
| `validated_not_applied` | 门控通过但 `--dry-run` | 仅写候选与验证报告 |
| `insufficient_data` | 留出 < 200 | 保留生产参数，记录训练/留出区间 |
| `rejected` | 门控未全通过 | 保留生产参数，候选仅供参考 |
| `error` | 脚本异常 | 写入状态与日志，不推进评估时钟，下次桥接重试；不阻断取数部署 |

**周期链路健康**：`check_cycle_health()` 仅在「无评估记录 / 最近一次失败或退出码非 0 / 距上次评估 >14 天」时告警 `warn`；`doctor` 输出「校准参数契约」+「校准周期链路」两段。

### 4.3 星级校准闭环

1. 基础映射由 `calibrate_hit_rate`（HAD 恒等）与 `calibrate_hhad_hit_rate`（HHAD 三段）把概率映射为校准命中率，再由 `hit_rate_to_score` 映射为基础星级（见 §5）。
2. 历史反馈 `data.feedback` 在联赛/方向/高置信样本达到门槛且命中率偏低时降星或封顶（如高置信命中率 <40% 且 n≥3 封顶 ★★★½）。
3. ECE 封顶（`engine/confidence.py` 第 329 行）依据 `Δ = p_top − p_second` 经 `mu.calibrated_confidence` 得到期望命中，反向限制星级上限。
4. 验证侧 `calibrate_confidence` 按三档回测实际命中率与 `mean_pred` 偏差，产出 `status=good/warn` 与 `tier_ece`，作为星级是否过乐观的判定依据。

### 4.4 漂移响应与星级断崖（分离设计）

| 阶段 | 判定 | 作用 |
| --- | --- | --- |
| CUSUM 检出 | `cusum_drift_detection(stats, threshold=3.0)` | 只产出漂移点与方向 |
| 实测退化护栏 | 漂移前后命中率差 `<2pp` → 解除响应；CUSUM 报「上升」而实测下降 ≥2pp → 方向冲突，解除响应 | 防止噪音与小样本主导 |
| 权重乘数 | `mult = 1 + (base−1) × min(1.5, drift_pp/6.0)`，边界 `[0.50, 1.30]` | 影响 `BASE_MULT` 四项 `market/power/poisson/elo`（poisson 基准 1.00 不变），配合重标定 |
| 星级分布监控 | 按月统计 `post_swot` ≥4★ 占比；最近两月各 ≥20 样本，下降 ≥5pp 或由 ≥5% 跌至 0 → `high_star_cliff=true` | **只监控不调权**，提示高档校准与高置信反馈空转风险 |

> 当前真实状态：`drift_state.json` 显示 2026-11 高星 9.2%(28/303) → 2026-12 0.0%(0/65)，下降 9.2pp，已标记断崖；权重乘数仍为全 1.0。

---

## 5. 星级与概率的映射规则

### 5.1 概率 → 校准命中率 → 基础星级

**HAD（单调恒等）**

```
calibrate_hit_rate(p) = clamp(p, 0, 1)
```

历史依据：15,927 场收盘赔率实测分档命中单调递增，且日度 top1/top3 holdout 与保序拟合表并列最优，取恒等避免过拟合。

**HHAD（三段近似恒等）**

```
p ≥ 0.60 : min(0.95, p × 1.06)
0.40 ≤ p < 0.60 : p × 1.00
p < 0.40 : max(0.0, p × 0.95)
```

**基础星级分档（`hit_rate_to_score`，单调）**

| 校准命中率 | 基础星级 | 分数 | 备注 |
| --- | --- | --- | --- |
| ≥ 0.65 | ★★★★★ | 5.0 | 极稳 |
| [0.58, 0.65) | ★★★★½ | 4.5 | 顶档另需硬护栏 |
| [0.52, 0.58) | ★★★★ | 4.0 | |
| [0.38, 0.52) | ★★★½ | 3.5 | 原 3★/3.5★ 合并，消除排序反转 |
| [0.33, 0.38) | ★★½ | 2.5 | |
| [0.28, 0.33) | ★★ | 2.0 | |
| [0.24, 0.28) | ★½ | 1.5 | |
| < 0.24 | ★ | 1.0 | 基础分档下限 |

> **3.0★ 与 0.5★（½）不出现在基础分档**：3.0★ 由难度/赔率/热度封顶产生；½ 由 HHAD 低概率门槛（`<0.35`）或 SWOT 降星产生，属于合法词表值（`domain.enums.ConfidenceLevel.HALF`）。

### 5.2 星级文本词表与格式化

`STAR_SCORE`（`engine/formatting.py` 与 `scripts/build_site.py` 完全一致）：

| 文本 | ½ | ★ | ★½ | ★★ | ★★½ | ★★★ | ★★★½ | ★★★★ | ★★★★½ | ★★★★★ |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 分数 | 0.5 | 1.0 | 1.5 | 2.0 | 2.5 | 3.0 | 3.5 | 4.0 | 4.5 | 5.0 |

- `format_stars(score)`：非有限/缺失 → `None`；有效值裁剪到 `[0.5, 5.0]` 后 `round(value*2)/2` 取半星；
- `stars_to_score(text)`：严格查表，占位符/非法串 → `None`；
- 全链路只允许这两个函数互转，禁止正则替换或字符串拼接造星。

### 5.3 基础星级之后的调节与封顶流水线（顺序即契约）

`compute_confidence` 与 `apply_swot_conf_adjust` 的有序阶段：

1. **基础分档**（HAD 恒等 / HHAD 三段 → `hit_rate_to_score`）
2. **数据与模型质量调节**：`dq<50` 降星并封顶 3.0★；代理 xG 封顶 4.0★；联赛专项封顶（韩职 3.0★、欧冠/欧罗巴 HHAD 3.5★）；xG 交叉验证质量 ≥0.45 加 0.5★；平局概率 >25% 且非预测平局封顶 4.0★
3. **一致性检验**：HAD-Poisson 不一致 −0.5★；`model_agreement<0.5` −0.5★；HAD-HHAD 弱一致/分歧 −0.5★
4. **难度与历史反馈**：`match_difficulty_score` 权重 `gap:0.30 / consistency:0.25 / dq:0.25 / concentration:0.20`；`difficulty<30` 封顶 3.0★、`<40` 封顶 3.5★；联赛/方向/高置信历史反馈与 xG 超额表现降星
5. **庄家意图与杯赛**：`bookmaker_intent.conf_delta` ±星；杯赛首回合分差封顶 `CUP_CONF_CAP={1:4.5, 2:4.0, 3:3.5}`、≥4 球 `CUP_CONF_CAP_MIN=3.0`
6. **赔率价值/热度陷阱（统一「先加星、后封顶」）**：
   - 先以 `_pre_factor = had_conf_score` 判定封顶条件，初始化 `_had_cap = 5.0`；
   - `odds>2.5` → 封顶 2.5★（≤3.0）或 2.0★（>3.0）；
   - `_pre_factor ≥4.0 且 odds<1.8` → `_had_cap=2.5`；
   - `_pre_factor ≥3.5 且 odds≤2.0` → −0.5★，`_had_cap=3.0`；
   - `odds≤1.5 且主队 xG 超额>0.3` → `_had_cap=2.0`；
   - 黄金窗口加码（HAD 负且 `odds<1.5`）只允许 `min(score+0.5, _had_cap)`，最后统一 `min(score, _had_cap)`；
   - 该设计杜绝「加星反降星」（3.5★ 被推过 4.0★ 后反触发 2.5★ 陷阱）。
7. **ECE 封顶与顶档硬护栏**：`≥4.5★` 必须同时满足 `1.0<odds≤2.20`、模型-市场分歧 `≤5pp`（`STRONG_DISAGREEMENT_PP`）、`dq≥80`，否则封顶 4.0★
8. **HHAD 低概率门槛**：`max(hhad_final_probs)<0.35` 封顶 1.5★；`<0.40` 封顶 2.0★
9. **SWOT 融合后调整（仅预测文件 HAD.conf）**：`_SWOT_CONF_DELTA={'+1★':1.0, '+0.5★':0.5, '-0.5★':-0.5, '无调整':0.0}`，裁剪 `[0.5,5.0]`；`new_score≥4.0 且 odds<1.8` 封顶 2.5★，否则 `new_score≥3.5 且 odds≤2.0` 封顶 3.0★；`new_score≥4.5` 须满足 `1.0<odds≤2.20` 且 `dq≥80`（模型-市场分歧≤5pp 已在 pre_swot 阶段执行，此处不重复检查），否则封顶 4.0★；首次融合保存 `conf_old`，二次融合不覆盖
10. **杯赛融合后封顶**：`cup_leg_penalty.conf_cap` 再次约束

### 5.4 星级与概率的边界（解释时必须遵守）

| 规则 | 说明 |
| --- | --- |
| **非一一对应** | 星级 = 概率基础分档 + 质量/一致性/赔率/意图/杯赛/ECE/SWOT 调节与封顶；同星级可对应不同概率，同概率可因质量或赔率得到不同星级 |
| **不可逆推** | 禁止由星级反推精确胜率；命中率解释必须直接用 `HAD.p` / `HHAD.p` |
| **成对展示** | 逐场展示同时给出「星级 + 概率 + 赔率」，并标注 `HAD=post_swot` / `HHAD=pre_swot` |
| **口径隔离** | 跨口径统计必须先按 `stars_caliber` 分组；`unknown` 只做展示，不参与口径敏感的校准评估 |
| **日志可追溯** | 每次调星/封顶写入 `notes`，日志中的扣星前星级取 `_pre_factor`，保证日志与规则轨迹一致 |

---

## 6. 展示方式与可复用输出

### 6.1 展示层级与载体

| 层级 | 载体 | 内容 | 更新方 |
| --- | --- | --- | --- |
| 原始预测 | `predictions/pred_*.json` | 全量字段、诊断、notes/flags | `v215_e2e.py` / `v215_update.py` |
| 归档快照 | `predictions/star_snapshots.db` 等 | `pre_swot` 星级与 `pred_row_archive`，带 `stars_caliber` | `data/pred_log.py`, `data/snapshot_archive.py` |
| 验证主库 | `predictions/regression.db` | `verify_history`, `verify_stats`, `verify_stats.lessons` | `v215_verify.py`, `verification/` |
| 门户主库 | `predictions/portal.db` (v6) | `matches`(含 `conf`, `hhad_conf`), `verify_detail`, `verify_stats`, `v2_backtest`, `analytics` | `storage/store.py` |
| 门户数据 | `site/assets/data.json` | `batches`, `backtest`, `analytics`, `db`, `siteName`, `generatedAt` | `storage/store.py` |
| 只读门户 | `site/`（由 `scripts/build_site.py` 生成） | 逐场 14 列 + 批次验证条 + KPI + 校准/回测表 | `scripts/build_site.py` |
| OLAP 湖仓 | `data/lake/databases/**/data.parquet` | 全库全表 Parquet，DuckDB `FullLakeReader` 直读 | `storage/lake/full.py` |

### 6.2 逐场展示规范

- **14 列**：编号、联赛、对阵、胜平负、赔率、信心、概率、让球、比分 TOP3、大小球、实际赛果、HAD、HHAD、比分；前 9 列预测，后 5 列回测验证。
- **表头卡片区**：同时展示 `信心 <HAD.conf>` 与 `让球信心 <HHAD.conf>`；无 HHAD 时不显示让球信心。
- **口径脚注（固定）**：`信心口径: HAD 为 SWOT 融合后 (post_swot), 让球为融合前 (pre_swot)`；`信号行: 初赔(欧赔/亚盘/大小球) → 即时 · 庄家意图档位`；`回测列: 实际赛果 · HAD/HHAD/比分命中`。
- **命中标记**：`✓`（hit）、`✗`（miss）、`—`（不可判定，`hadHit==null`）。
- **缺失文案统一**：星级缺失 → `星级缺失`；赔率缺失 → `赔率缺失`；比分/概率/盘口缺失 → `-` 或 `—`，严禁 `None`、`NaN`、`0-0`。
- **初赔/意图行**：仅当 `initial` 或 `intent.tier` 存在时渲染，展示欧赔/亚盘/大小球初→即时与五档意图徽章。

### 6.3 统计与校准展示规范

- 批次验证条：已验证场次、HAD 命中率、HHAD 命中率、比分命中率、平均 RPS；无验证数据时显示「该批次暂无逐场验证数据（赛果未回写 / 待验证）」。
- 顶层 KPI：平均 HAD 命中率 + 平均 Brier；V2 回测与维度聚合展示 RPS / LogLoss，不再展示 ROI 列、KPI、趋势图或脚注。
- 校准分档表建议字段：`分档 / n / 命中 / 实际命中率 / Wilson 95% CI / 平均预测概率 / gap / 期望 / 状态`；小样本时状态标 `样本不足` 而非 `未达标`。

### 6.4 状态语义与配色

| 语义 | 标记 | 展示 |
| --- | --- | --- |
| 命中 / 达标 | `hit` / `good` | 红色强调（命中率、达标率） |
| 未命中 / 未达标 | `miss` / `warn` | 灰色或警示色，附 CI 与样本量解释 |
| 不可判定 / 缺失 | `na` | `—` / `星级缺失` / `赔率缺失`，不计分母 |
| 受控冻结 | `insufficient_data` | 文案说明样本门槛，不报故障 |
| 断链 / 损坏 | `error` / `degraded` | 仅出现在自检与状态页，不改写生产参数 |

---

## 7. 异常处理逻辑（按场景）

| # | 场景 | 检测点 | 处理动作 | 展示/输出 | 阻断 |
| --- | --- | --- | --- | --- | --- |
| 1 | 概率字段缺失/非法/不归一 | `_cal_parse_probs`, `calculate_rps` | 跳过该场概率类指标，分母只含合法样本 | Brier/RPS/ECE 标注有效样本数 | 否 |
| 2 | 星级缺失或非法值/非半星 | `stars_to_score`, `format_stars` | 返回 `None`；不参与分档与星级监控；健康检查记 `*_invalid_stars` | `星级缺失` | 否 |
| 3 | 星级口径非法/缺失/冲突 | `storage/health.py` 6 项检查 | 标记 `star_snapshots_invalid_caliber`、`star_caliber_conflict` 等告警 | 自检 WARN；消费端按口径分组 | 否 |
| 4 | 历史回填无法证明时点 | `BACKFILL` 行 | `stars_caliber=unknown` | 仅展示，不进入口径敏感统计 | 否 |
| 5 | 赛果/比分/半场/总进球缺失 | `verify_prediction`, RULE-014 | 对应 `*_hit=None`，比分写 `数据未获取`，半场写 `''`（入库 NULL） | `—` / `数据未获取` | 否 |
| 6 | HAD 未开盘或方向非法 | `verify_prediction` | `had_hit=None` | `—` | 否 |
| 7 | HHAD 盘口/让球赛果缺失或方向不可归一 | `_norm_dir`, `_cmp_dir` | `hhad_hit=None`、`hhad_conf=None`；`_hhad_step` 保持 None | 隐藏让球信心 / `—` | 否 |
| 8 | SWOT 二次融合 | `apply_swot_conf_adjust` | `conf_old` 仅在首次保存，后续不覆盖 | 保留 pre_swot 原星级 | 否 |
| 9 | 更新模式重算 | `pre_swot_snapshot_view` | 仅落本次重算场次；`compare_and_adjust_for_update` 只输出变化日志，不另起调星规则 | 日志说明变化 | 否 |
| 10 | 校准分档小样本 | `calibrate_confidence`, `star_distribution_monitor` | 分档 `n<10` 不触发高估告警；断崖监控需最近两月各 ≥20 | `样本不足` / `高星占比无显著断崖` | 否 |
| 11 | 校准斜率数值病态 | `_calibration_slope_intercept` | 阻尼步长裁剪 + 最小 Hessian 行列式 + 参数边界 + 收敛/标准误校验；不收敛返回 `None` | 斜率显示 `N/A`，其余指标照常 | 否 |
| 12 | 校准文件缺失/损坏/缺关键键 | `check_freshness` | `status=missing/corrupt`，列入 `problems`，整体 `degraded` | doctor 告警 | 否 |
| 13 | 周期评估断链/失败 | `check_cycle_health` | 无记录、失败或 >14 天未评估 → `warn`；失败不推进评估时钟 | doctor 告警，下次桥接重试 | 否 |
| 14 | 门控未通过/样本不足 | `evaluate_candidate`, `split_rows` | 保留生产参数，写 `model_calibration.validation.json`；支持 `--rollback` | `insufficient_data` / `rejected` | 否 |
| 15 | 漂移方向冲突/退化 <2pp | `gen_drift_state.py` | 解除响应，写全 1.0 乘数，保留 `cusum_flagged`/`direction_conflict` 轨迹 | 状态说明冲突原因 | 否 |
| 16 | 星级高星断崖 | `star_distribution_monitor` | `high_star_cliff=true`，仅监控不调权 | `drift_state.json.star_distribution` 与说明 | 否 |
| 17 | 主数据源降级 | `_pred_degraded_from_meta` | 标记 `primary_source_unavailable:<source>`，不猜测默认 | 溯源字段 | 否 |
---

## 8. 一致性校验、验收与复用指引

### 8.1 现行验收基线

| 检查 | 命令 | 当前结果 |
| --- | --- | --- |
| 自检 | `python3 run.py doctor --json --offline` | 19 OK / 0 WARN / 0 FAIL / 1 SKIP |
| 存储健康 | `python3 scripts/storage_doctor.py` | `overall=ok`, `warn=0`, `backup_status=ok` |
| 湖仓新鲜度/对账 | `python3 scripts/lake_all.py --fresh` / `--reconcile` | FRESH；35 表逐字段对账 PASS |
| 前端语法 | `~/.local/bin/node --check site/assets/app.js` | OK |
| 测试与静态检查 | `python3 -m compileall -q . && ruff check . && pytest -q` | 521 passed |
| 校准契约 | `python3 scripts/calibration_cycle.py` | `status=ok`，周期链路 ok（门控 `insufficient_data` 属受控冻结） |

### 8.2 复用与扩展步骤

1. **新增评估指标**：公式与口径写入 `verification/stats.py` 或 `verification/core.py`；阈值集中到 `engine/thresholds.py`；展示指标同步更新 `storage/store.py` 与 `scripts/build_site.py`；补单测到 `tests/test_star_rating_consistency.py` 或对应测试文件。
2. **新增星级调节规则**：必须遵守「先加星、后封顶」与 `_pre_factor`/`_had_cap` 单调性约束；日志记扣星前真实星级；离线回归 631 条历史输入检查星级分布单调性；不新增第二套更新模式调星规则。
3. **新增校准参数文件**：在 `scripts/calibration_cycle.py::CALIBRATION_FILES` 声明 `static` 或 `gated` 及必需顶层键；不要以日历天数判过期。
4. **消费端读取**：只读 `site/assets/data.json` 或 `FullLakeReader`；读取星级必须同时读取 `stars_caliber`；读取命中必须区分 `None` 与 `False`；禁止写回生产库。
5. **契约版本**：本方案为 `evaluation.design.v1`；若字段、分档或口径变更，必须同步更新 `engine/thresholds.py`、`engine/formatting.py`、`domain/enums.py`、`storage/health.py` 与 `tests/test_star_rating_consistency.py`，并递增对应 schema 版本。

### 8.3 已知观察项（非本方案阻塞）

- P1-4 中段校准链（`odds_calibrator` / `advanced_calibration` / `odds_change`）精确拆分需补前向逐步埋点；现有 95%CI 均跨 0，生产概率链保持不变。
- `recalibrate_model.py` 等待验证库留出样本 ≥200（总样本 ≥400）后才会自动晋升生产参数。
- 高星断崖已纳入监控；若需恢复高星供给或重新校准高档阈值，需单独评估，不在本方案内改权。
- `cron-job.org` 任务 `9169796` 与 Windows 计划任务 `SportteryDailyFetchBridge` 的执行历史可按运维需要另行复核。
