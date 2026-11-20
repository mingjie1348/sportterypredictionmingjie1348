# Spec：记录层改造（缺失值标记 / 验证可追溯 / 逐场分口径指标）

- 状态：已获用户确认（1、2、3 全做；采用「最新表 + archive 只追加表」；只加 `primary_source`/`primary_source_available`；Kelly 缺失返回 0 仓位且数值不变）
- 范围：仅记录层（预测 JSON 字段、regression.db 表结构与写入）
- 严格边界：不改任何权重、不改 5% 强分歧阈值、不改 2/3/5 串关结构、不改预测算法数值逻辑；不 git commit；不联网跑 predict/verify。（注：60/30/10 资金结构已于 2026-11-20 移除）

---

## 0. 已完成的只读诊断（事实基础）

### 0.1 备份（已完成，非 0 字节）
- 路径：`predictions/backups/regression_backup_20261108_120529_pre_recordschema.db`
- 大小：53248 B（与源库同大小）
- sha256：`E3A38A9DE9ED5DA9BB9CBF788B649D5DC21BE62CD41E2EECE43D01B0A7820956`

### 0.2 写 0 的代码路径（已定位）
- [engine/hhad_pipeline.py](file:///d:/footballnew/sporttery-prediction-master/engine/hhad_pipeline.py#L65-L89)：`hhad_odds_list=None` 分支把 `hhad_odds_val` 置为 `0`。
- [engine/hhad_pipeline.py](file:///d:/footballnew/sporttery-prediction-master/engine/hhad_pipeline.py#L124-L129)：融合后再次赋值，未开盘分支保留 0。
- [presentation/result_builder.py](file:///d:/footballnew/sporttery-prediction-master/presentation/result_builder.py#L216-L230)：`'odds': hhad_odds_val` 直接写入结果 JSON；`kelly_fn(p, hhad_odds_val, ...)`。

### 0.3 None 安全性核查（关键风险）
| 消费方 | 位置 | 对 None 的行为 | 结论 |
|---|---|---|---|
| `kelly_criterion` | [engine/math.py](file:///d:/footballnew/sporttery-prediction-master/engine/math.py#L145-L155) | `b = odds - 1` → `TypeError` | **必须加保护**，否则整场预测异常被丢弃 |
| `gen_report_v2.score_option` | [gen_report_v2.py](file:///d:/footballnew/sporttery-prediction-master/gen_report_v2.py#L109) | `if odds > 0` → `TypeError` | 需改为 `if odds and odds > 0`（仅展示层） |
| `gen_pred_pdf` | [gen_pred_pdf.py](file:///d:/footballnew/sporttery-prediction-master/gen_pred_pdf.py#L217-L218) | `raw if raw else '以盘口为准'` | 已安全 |
| `v215_simulate` | [v215_simulate.py](file:///d:/footballnew/sporttery-prediction-master/v215_simulate.py#L162-L204) | `if not bet_dir or not odds` → 回退 HAD | 与 0 时行为一致 |
| `engine/confidence.py` | [confidence.py](file:///d:/footballnew/sporttery-prediction-master/engine/confidence.py#L266-L268) | 真值判断短路 | 已安全 |
| `engine/cross_market.py` | 使用 `hhad` 字典而非 `hhad_odds_val` | 不受影响 | 已安全 |
| `v215_e2e` 摘要行 | [v215_e2e.py](file:///d:/footballnew/sporttery-prediction-master/v215_e2e.py#L3265) | `@{hhad_info['odds']}` 会打印 `@None` | 仅展示，需加兜底 |
| 验证入库 | [v215_verify.py](file:///d:/footballnew/sporttery-prediction-master/v215_verify.py#L2519-L2521) | `float(...) if not in (None,'')` | 安全，但 `0` 仍会入库 |

**主链路影响判定**：`hhad_odds_val` 只用于结果 JSON 展示、Kelly 计算与验证入库。把 0 换成 None 后，`kelly_criterion` 会在“HHAD 未开盘”场次抛异常。因此必须同时加一个**行为等价**的保护（odds 缺失时返回与 0 时相同的 `{'stake_pct':0,'ev':0,'value':False}`），不改任何数值算法。

### 0.4 取数来源字段现状
- [v215_e2e.py](file:///d:/footballnew/sporttery-prediction-master/v215_e2e.py#L3215-L3223)：`meta` 已有 `data_source`、`fallback_reason`。
- 来源赋值：nowscore → [L2794](file:///d:/footballnew/sporttery-prediction-master/v215_e2e.py#L2794)；500.com → [L3086](file:///d:/footballnew/sporttery-prediction-master/v215_e2e.py#L3086)；sporttery 保底 → [L3130-L3132](file:///d:/footballnew/sporttery-prediction-master/v215_e2e.py#L3130-L3132)。
- 策略常量 [L101-L107](file:///d:/footballnew/sporttery-prediction-master/v215_e2e.py#L101-L107)：主源辅助 = `nowscore`。
- `v215_update.py` 另有缓存 meta 写入 [L866-L880](file:///d:/footballnew/sporttery-prediction-master/v215_update.py#L866-L880)。

### 0.5 验证库现状
- [v215_verify.py](file:///d:/footballnew/sporttery-prediction-master/v215_verify.py#L2387-L2477) `init_db()`：`verify_history` UNIQUE(`verify_date`,`match_key`)；`verify_stats` UNIQUE(`verify_date`)；`brier_score`/`rps_score`/`log_loss` 列已存在（`safe_alter`）。
- [v215_verify.py](file:///d:/footballnew/sporttery-prediction-master/v215_verify.py#L2480-L2675) `save_to_db()`：逐场 `INSERT OR REPLACE` + 多次 `UPDATE`；汇总 `INSERT OR REPLACE INTO verify_stats`。
- 批量口径：[calculate_brier_score L1631-L1677](file:///d:/footballnew/sporttery-prediction-master/v215_verify.py#L1631-L1677) 公式 `(p_所选方向 - 是否命中)^2`，均值；[calculate_rps L884-L940](file:///d:/footballnew/sporttery-prediction-master/v215_verify.py#L884-L940) 三分类累积差。
- 读侧（均不带 run 过滤，默认读“当前表”）：[gen_verify_analysis_html.py L69-L78](file:///d:/footballnew/sporttery-prediction-master/gen_verify_analysis_html.py#L69-L78)、`cusum_recheck.py L60/L93`、`gen_drift_state.py L48/L64/L78`、`data/feedback.py L46/L108+`、`model_upgrades.py L507+`、`recalibrate_model.py L63`。

---

## 1. 目标与方案决策

### 1.1 目标
1. 预测 JSON 不出现“赔率缺失=0”，缺失写 `null`，并记录取数来源/是否降级/降级原因。
2. `verify_history` 停止“覆盖即丢失”：同一 `verify_date` 的多次 run 可追溯，旧读取代码零改动仍读最新 run。
3. 逐场写入 `brier_score`（二选向口径）与 `rps_score`（三分类口径），公式注释清楚，与批次 `verify_stats` 对齐。

### 1.2 方案：latest 表 + append-only 归档表（不做视图切换）
- `verify_history` / `verify_stats` **保持现状**（仍是“最新 run”），所有现有读取路径无需改动。
- 新增 `verify_history_archive` / `verify_stats_archive`（结构与主表一致，含新列），只 `INSERT`，不 `UPDATE`/`DELETE`。
- 每次 `save_to_db` 先归档该 `verify_date` 下**非本次 run** 的行，再执行原有 upsert。
- 新增列：`run_id`、`engine_version`、`verified_at`（两表都加）。
- `run_id` 生成：`f"{date_str}-{strftime('%Y%m%dT%H%M%S')}-{uuid4().hex[:6]}"`。
- `engine_version`：复用 `v215_e2e.ENGINE_VERSION`（`v215_verify` 已导入该模块）。
- 兼容性说明：`gen_verify_analysis_html.py` 仍 `SELECT * ... WHERE verify_date=?`（读主表=最新 run），`verify_stats` 仍按 `verify_date` 读；报告照常生成。

---

## 2. 精确改动清单

### 2.1 `engine/hhad_pipeline.py`
- [L87](file:///d:/footballnew/sporttery-prediction-master/engine/hhad_pipeline.py#L87)：`hhad_odds_val = 0` → `hhad_odds_val = None`
- [L126-L129](file:///d:/footballnew/sporttery-prediction-master/engine/hhad_pipeline.py#L124-L129)：`else:` 分支显式 `hhad_odds_val = None`
- 注释：`# 记录层: 赔率缺失写 None 不写 0 (0 会被误当有效赔率)`

### 2.2 `presentation/result_builder.py`
- [L225-L230](file:///d:/footballnew/sporttery-prediction-master/presentation/result_builder.py#L225-L230)：HHAD Kelly 增加 `hhad_odds_val and hhad_odds_val > 0` 判断，缺失时返回 `{'stake_pct': 0, 'ev': 0, 'value': False}`（与 odds=0 时完全等价）。
- `'odds': hhad_odds_val` 保持原样，自然写 `None`。

### 2.3 `v215_e2e.py`
- [L3215-L3223](file:///d:/footballnew/sporttery-prediction-master/v215_e2e.py#L3215-L3223) `meta` 增加三字段：
  - `'primary_source': 'nowscore'`
  - `'primary_source_available': m.get('data_source') == 'nowscore'`
  （`data_source`/`fallback_reason` 原样保留；不臆造 500/sporttery 可用性，因为代码中没有可靠的逐源状态位；不新增可推导的 `degraded` 字段。）
- [L3265](file:///d:/footballnew/sporttery-prediction-master/v215_e2e.py#L3265)：摘要行 HHAD 赔率增加 `f"@{_hho}" if _hho else "(赔率以盘口为准)"` 兜底，避免 `@None`。

### 2.4 `v215_update.py`
- [L866-L880](file:///d:/footballnew/sporttery-prediction-master/v215_update.py#L866-L880) 缓存/输出 meta 增加同样的 `primary_source` / `primary_source_available` 两字段（更新链路写入的 JSON 与首次预测保持同口径）。

### 2.5 `v215_verify.py`
1. 顶部 import：`uuid`；`from v215_e2e import stars_to_score, ENGINE_VERSION`。
2. `init_db()`（[L2387-L2477](file:///d:/footballnew/sporttery-prediction-master/v215_verify.py#L2387-L2477)）追加：
   - `safe_alter(verify_history/verify_stats, run_id/engine_version/verified_at)`
   - `CREATE TABLE IF NOT EXISTS verify_history_archive AS SELECT * FROM verify_history WHERE 0`
   - `CREATE TABLE IF NOT EXISTS verify_stats_archive AS SELECT * FROM verify_stats WHERE 0`
   - 归档表索引：`run_id`、`verify_date`
3. 新增内部函数 `_archive_previous_run(c, run_id, verify_date)`：对两表执行
   `INSERT INTO {tbl}_archive SELECT * FROM {tbl} WHERE verify_date=? AND (run_id IS NULL OR run_id<>?)`。
4. `save_to_db()`（[L2480-L2675](file:///d:/footballnew/sporttery-prediction-master/v215_verify.py#L2480-L2675)）：
   - 生成 `_run_id`；`_engine_version = ENGINE_VERSION`；`verified_at = now`。
   - 写入前调用 `_archive_previous_run`。
   - 逐场 `INSERT OR REPLACE` 增加三列。
   - 赔率入库统一 `_odds_or_none(x)`：非数字或 `<=0` → `None`（had / hhad 两侧一致）。
   - 逐场指标 UPDATE 增加 `brier_score=?`：
     - 公式注释：`brier = (p_所选项 - hit)^2`；`p_所选项` 取 `pred_had_p` 中 `pred_had_dir` 对应位置；`hit = 1 if had_hit else 0`（与 `calculate_brier_score` 完全同口径）。
     - RPS 沿用现有逐场计算（三分类累积差），仅补注释。
   - `verify_stats` 的 `INSERT OR REPLACE` 增加三列。
5. 不改 `verify_stats` 的既有统计字段计算方式；`brier_score` 批次值仍来自 `calculate_brier_score`，与逐场均值口径一致。

### 2.6 `gen_report_v2.py`
- [L109](file:///d:/footballnew/sporttery-prediction-master/gen_report_v2.py#L109)：`if odds > 0` → `if odds and odds > 0`（仅防 None 崩溃，不改变数值）。

### 2.7 `gen_verify_analysis_html.py`
- 不改读取逻辑（兼容方式即“主表=最新 run + stats 按日期”）。仅在文件头注释补充“新增 `verify_history_archive` 供历史 run 追溯，报告仍读最新 run”。

---

## 3. 明确不做 / 不确认
- 不做 git commit、不配 git 身份。
- 不跑联网 `v215_e2e.py` / `v215_verify.py` 主流程，不调用任何网络 API。
- 不改任何权重、阈值、资金/串关结构、算法公式。
- 不把 `nowscore/500/sporttery` 逐源可用性伪造成布尔字段（代码里没有可靠状态位）；仅记录 `primary_source_available`/`degraded`/`data_source`/`fallback_reason`。
- 不删除/不重建现有 `verify_history` 数据；不迁移历史 52 行到 archive（历史行保持 `run_id=NULL`，作为“未知旧 run”）。

---

## 4. 离线验证方案（全部在临时工作区，不碰真实库）
1. 复制 `predictions/regression.db` 到临时 `predictions/`，设置 `SPORTTERY_WORKSPACE=<temp>`、`SPORTTERY_DB_BACKUP=0`，再导入 `v215_verify`。
2. `init_db()` → 检查新列/归档表存在。
3. 从库内 52 行构造 `verified_matches`（三批日期各一次），调用 `save_to_db` 两次：
   - 断言 `verify_history` 行数不减少（旧 52 行不丢）；
   - 断言 `run_id`/`engine_version`/`verified_at` 非空；
   - 断言 `brier_score`/`rps_score` 有值（有概率的场次）；
   - 断言第二次调用后 `verify_history_archive` 增加第一批行数；
   - 断言逐场 brier 均值 == `verify_stats.brier_score`（对齐）。
4. 在临时工作区调用 `gen_verify_analysis_html.generate()`（monkeypatch `REPORT_DIR` 到临时目录），确认报告能生成。
5. `python -m compileall` 全仓 exit 0。
6. 真实 `predictions/regression.db` 不做任何写入；仅新增代码。

## 5. 需要用户批准的决策点
1. `hhad_odds_val` 0→None 会触发 `kelly_criterion` 异常；本 spec 采用“缺失时返回零值”等价保护（不改变任何数值结果）。请确认允许此保护。
2. 采用“主表=最新 run + archive 归档表”方案（不新建视图、不改现有读侧 SQL）。
3. 预测 JSON 只新增 `primary_source` / `primary_source_available` / `degraded` 三字段，不伪造 nowscore/500/sporttery 三源逐一状态。
