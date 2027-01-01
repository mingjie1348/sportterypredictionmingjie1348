# 预测链路审计报告 (2027-01-01)

范围: predict.py 入口 → v215_e2e.py 编排层 → engine/predict.py 九步链 → 输出落盘 → 验证回路。
前次已审计模块 (fusion_pipeline / calibration / markets / math / matrix / quality / accuracy_improvements) 不重复展开, 仅覆盖其与其他模块的接口。

---

## 一、链路全景与模块职责

```
predict.py (runpy 委托)
└─ v215_e2e.py main() — 编排层 (4614 行)
   ├─ Phase 0    CLI/模式解析, 记忆注入 (铁律召回可中止)
   ├─ Phase 1    fetch_sporttery_matches (官方 Calculator API + 结果API回退)
   │             + enrich_sporttery_extra + fetch_sporttery_fixed_bonus (4线程)
   ├─ Phase 1.3  qiumiwu 前瞻 (近况/交锋/伤停/排名) → qiumiwu_enhancements
   ├─ Phase 1.5  nowscore 主力辅助源
   ├─ Phase 2-3  500.com 仅对 nowscore 失败场次降级 (fixture_id 映射 + 3线程并行)
   │             + sporttery 保底 (双失败场次不丢弃, 显式 fallback_reason)
   │             + _check_data_source_policy 策略自检
   ├─ Phase 4    逐场 predict_match (单场失败不中断, 记入 batch_status)
   ├─ 输出       atomic_write_json(pred_*.json) + 三路快照落库 (pre_swot 口径标注)
   └─ Phase 5    SWOT 自动获取 + 融合回写文件 (失败不影响预测)

engine/predict.py — 九步链 (每步独立模块, runtime 注入回调):
  1. data_extract       盘口提取 + 市场盘口推断 (初赔AJAX → daxiao → 历史库场均)
  2. odds_pipeline      Shin去水 P0 + 方向确定 + 近况衰减 + 区间/变动校准
  3. market_data        五玩法专有特征 (CRS/TTG/HAFU/HHAD线基率), 缺失为 None
  4. lambda_pipeline    load_team_context → compute_lambdas → 场景修正 → TTG偏差
  │                     → goal_bias 在线修正 → compute_scores (矩阵)
  5. score_calibration  0-0 低估校准 (只改比分展示, 隔离 poisson_wdl)
  6. fusion_pipeline    四源融合 (前次审计覆盖)
  7. score_predictions  HAFU/TTG/goals 装配
  8. hhad_pipeline      HHAD 三/四/五源融合 + 让平校准 + 可靠性降权
  9. confidence_calc + result_builder  置信度/庄家意图/证据/最终装配

验证回路: v215_verify.py (2306行, 取数迁 data/ 包) → regression.db
  → calibration_cycle 门控 / drift_state CUSUM / 记忆库 → 下轮预测
```

契约设计: `RuntimeConfig` (frozen dataclass, 入口一次校验) + `ProbState` (只写不读) + 各 pipeline ctx dict。整体架构清晰, 数据流单向。

---

## 二、验证通过项 (数值/代码确认)

| 项 | 结论 |
|---|---|
| 盘口推断不伪造 | 缺失一律 None + "不参与计算", 无 2.5 占位; 历史库推断有 clamp(1.5,4.5) |
| HAD 缺失语义 | 三项任一缺失不补 0, 不参与 Shin 融合; 降级路径显式 flag (market_anchor_degraded) |
| HHAD 跳过语义 | 盘口未知显式跳过, probs=None 不补 0; 记录层 None 而非 0 |
| 赔率-方向对齐 | hhad_pipeline 按最终主推方向重选赔率, 缺失保留 None (不伪装热门赔率) |
| cross_market 防御 | `_prob_vec(x) if x else None` 守卫 HHAD 跳过场景; 伪单选覆盖分析正确 |
| score_predictions 口径 | over_under 显式 `expected_vs_line` 标注; 盘口未知不做大小方向 |
| result_builder 渲染 | 赔率缺失显示 '—' / "(赔率以盘口为准)", 不出现 @0/@None |
| 编排层健壮性 | 空批次保护 / 单场失败隔离 / policy 自检 / 原子写 / 版本归档 / 快照失败不阻断 |
| 0-0 校准隔离 | 不回写 poisson_wdl (HAD/HHAD 源保持原口径), 只改比分展示链路 |
| HHAD 线基率 | n_eff 衰减 + k_shrink 收缩 + weight_cap 0.15 + side 折减, 数学正确 |
| 网络层 | 429 限流统计 + Retry-After + classify_response 分类诊断; 限速 _pace |
| RuntimeConfig | frozen dataclass 回调/Mapping/[0,1] 值域一次校验, 未知键进 _extras |

---

## 三、发现的问题 (全部实测复现或代码级确认)

### P1-A 大小球 0.25/0.75 口径分叉 — score_calibration 残留旧实现 ⚠️ 真实
`engine/score_calibration._over_prob_for` 仍是 0.25/0.75 线的**旧口径** (与泊松审计 P1 修复前的 markets.py 相同的错法)。实测同一分布:

| 盘口 | score_calibration(旧) | markets.over_prob_for_gl(新) | 差 |
|---|---|---|---|
| 2.25 | 0.3948 | 0.3441 | **+5.1pp** |
| 2.75 | 0.2227 | 0.2581 | **-3.5pp** |
| 3.25 | 0.2227 | 0.1874 | **+3.5pp** |

**触发路径**: 0-0 低估校准触发时 (实测生产可触发, flags['zero_zero_fix']), `over_ml`/`over_mh`/`main_dir`/`high_dir` 全部用旧口径重算 → 与未触发场次、以及 markets.py 主路径**同一字段两种语义**。
**修复**: 删除本地实现, 改为 `from engine.markets import over_prob_for_gl` 复用; 补对照测试 (两函数同 gl 同矩阵差 < 1e-12)。

### P1-B lam_total 过期传递 — fusion λ 重分配后未重算 ⚠️ 真实
`engine/predict.py` L118: `lam_total = lam_h + lam_a` 在融合前计算; fusion_pipeline λ 方向冲突重分配后 `lam_h/lam_a` 已更新 (L158-159), 但 `lam_total` **未重算**, 以旧值传入 `_hhad_ctx['lam_total']` → `calibrate_fn(source='poisson', lam_total=stale, lam_h=new, lam_a=new)`。
实测: lam_h+lam_a=2.4 但 lam_total=4.2 时, 平局概率差 **-1.1pp**。
**佐证**: 同文件影子路径 (L240) 正确重算 `_sh_lam_h + _sh_lam_a` — 生产路径漏改。
**影响面**: 仅 λ 冲突重建场景 (lam_recalibrated=True), 频率低但方向性偏差。
**修复**: fusion 返回后 `lam_total = _fp['lam_h'] + _fp['lam_a']`; 补 λ 冲突场景回归测试。

### P2-C RR ouzhi 全零 → ZeroDivisionError ⚠️ 实测
`odds_pipeline.py` 返还率分支: `rs = rw+rd+rl; pw5 = rw/rs` — fetch_ouzhi_json 只做 `float()` 成功校验, API 返回 `[0,0,0]` 时 rs=0 → **ZeroDivisionError**, 该场预测失败 (批次内单场隔离, 不中断)。
**修复**: `rs <= 1e-9` 视为无效数据, 回退默认锚 + `market_anchor_degraded` flag。

### P2-D odds_pipeline 防御缺口组合 (实测崩溃, 当前上游守卫掩盖)
三个理论路径, 上游解析当前恰好挡住, 但任何数据源行为变化即触发:
- **B1**: HAD dict 缺键 (如只有 'h') → `had['d']` KeyError。生产 `_odds_triplet`/bonus 回填恒含三键, 但 `extract_market_data` 用 `sp['HAD']` 直取 + odds_pipeline 直索引, 契约未显式声明
- **B3**: avg_odds 值 ≤0 → `pw5` UnboundLocalError (shuju 解析当前守卫 >1.0)
- **B4**: ouzhi.latest_w=None (键存在值 None) → `ow > 0` TypeError (fetch 当前恒 float)

**修复**: odds_pipeline 入口统一防御 — `_had_ok` 已有; `had_min_idx` 分支改用 `_valid_had` 或 `.get()`; `pw5/pd5/pl5` 初始化为 None 并在 `ow>0` 判断中显式处理; `_pos()` 已有, 统一使用。

### P3 (可维护性/卫生)
1. **静默异常**: v215_e2e.py 62 处 `except Exception`, 其中 17 处 bare `except: pass` (如固定奖金回填 L4033、cup leg cache 清理) — 失败无痕。建议至少打 debug 级日志
2. **每场重复磁盘读**: `hhad_pipeline` 内 `load_bayesian_params()` 每场调用 (贝叶斯参数 JSON 全量读); 类似的 `_MU`/标定已在 runtime 常量化, 此处漏了。建议 runtime 注入或 lru_cache
3. **编排层体量**: v215_e2e.py 4614 行中 Phase 1-3 抓取函数 (~2000 行) 与编排混在一起; verify 已迁 data/ 包, predict 侧可同构迁移 (fetch_sporttery/500/nowscore → data/), main() 收敛为纯编排
4. **meta 口径**: `'fid': m.get('fixture_id', 0)` 用 0 占位 — 与全项目"缺失用 None"的口径约定不一致
5. **_check_data_source_policy 只告警不落盘**: violations 进了 pred_data['policy_violations'] ✓ 但无 drift/记忆联动, 长期违规率不可见 (可加进 verify 回路统计)

---

## 四、性能分析

- **网络主导**: Phase1/1.5/2/3 为网络 IO, 已用 ThreadPoolExecutor (4/3 workers) + 限速 + 429 退避; 端到端耗时由数据源决定
- **计算毫秒级**: 矩阵/融合/校准均 O(1)~O(grid²), 前次实测 compute_dc_matrix 0.06-0.10ms、bp_matrix 0.10ms, 非瓶颈
- **影子 A/B 开销**: λ 冲突时多跑一次 build_score_predictions + hhad_pipeline (含 stdout 重定向), 仅冲突场次触发, 可接受
- **未实测项**: fetch_xg_rolling_stats (window=40 SQL) 与 load_team_context 依赖 historical_odds.db, 本机无库; 建议在桥机用生产库测一次 per-match 耗时分布

---

## 五、修改建议与优先级

| 优先级 | 建议 | 验收标准 |
|---|---|---|
| **P1** | score_calibration 复用 over_prob_for_gl | 同矩阵同 gl 两实现差 <1e-12; 0-0 校准触发场景 over_ml/mh 与主路径同口径 |
| **P1** | fusion 后重算 lam_total | λ 冲突场景 hhad 校准的 lam_total == lam_h+lam_a; 快照对照非冲突场次逐位不变 |
| **P2** | RR rs=0 守卫 + odds_pipeline 入口防御 (B1-B4) | 4 个边界用例 (全零RR/部分HAD/零avg_odds/None latest) 不再抛异常, 走显式降级 flag |
| **P3** | 17 处 bare except 加诊断日志 | 每处至少 logging.debug 或 fetch_diag.record |
| **P3** | load_bayesian_params 缓存 | lru_cache 或 runtime 注入, 批次内只读一次 |
| **P3** | v215_e2e 抓取函数迁 data/ 包 | main() 只剩编排; 行为快照逐位不变 |
| **P3** | fid=None 口径统一 | meta/输出无 0 占位 |

**执行顺序建议**: P1 两项 + P2 一组 (odds_pipeline 防御) 可一次修复并配测试 (模式同前两次审计: 复现→修复→快照对照); P3 按顺手时机处理。

---

## 附: 审计方法
- 代码级: 通读 engine 九步链全部模块 + v215_e2e 编排 + verify 结构
- 数值级: 验证脚本 V1 (口径对照 5 盘口 × 合成分布; odds_pipeline 4 边界场景注入; calibrate_probabilities lam_total 敏感性)
- 交叉引用: 前两次审计 (泊松 P1-P6 / 融合 F1-F9) 的修复未回迁的残留实现即本次 P1-A 的根因


---

## 六、修复执行记录 (2027-01-01)

按快照对照法一次性修复 P1-A / P1-B / P2-C / P2-D (基线 /tmp/snap_base_keep.json → 修复后逐项 diff):

| 项 | 改动 | 验证 |
|---|---|---|
| P1-A | engine/score_calibration.py 删除旧口径本地实现, `_over_prob_for` 改为薄封装复用 `markets.over_prob_for_gl` (0.25/0.75 两半注平均口径) | 两函数同矩阵同盘口差全 0 (<1e-12); 快照 S1 变化仅限 0.25/0.75 盘口的 over_* 派生字段 (含整数盘场景派生的 1.75/2.25 子盘口), main_dir/high_dir/top3/flags 逐位不变 |
| P1-B | engine/predict.py fusion 返回后 `lam_total = lam_h + lam_a` 重算 (对齐影子路径口径) | 强制冲突场景: 生产路径 lam_total 2.0 == lam_h+lam_a (修复前 stale 3.127); 非冲突场次 + predict_match 契约快照逐位不变 |
| P2-C | odds_pipeline 返还率分支: latest/init 逐项 _pos 校验, rs<=1e-9 视为无效 → note + 落终端兜底 (初赔AJAX→HAD→默认锚+flag); spread<0.05 且 init 无效时回退即时赔率 | rr 全零/latest None 场景不再 ZeroDivision/TypeError; rr 有效路径逐位不变 (raw 比率直用, ow=0, 无 Shin) |
| P2-D | odds_pipeline 锚选择链防御: avg_odds 三值 _pos 校验 (无效→下一锚); non-rr latest None 显式降级; HAD 方向/odds 选择改三键齐全判定 + .get (缺键不再 KeyError) | 4 个边界场景 (全零RR/部分HAD/零avg_odds/None latest) 全部走显式降级 flag/note; 有效锚路径逐位不变 |

- 新增 tests/test_pipeline_audit_fixes.py (17 用例: P1-A 3 / P1-B 2 / P2-C 4 / P2-D 6 + 回归)
- 全量回归: **816 passed / 0 failed** (799 存量含 predict_match 黄金快照 + 17 新增)
- 修复过程中快照对照拦截一次新引入缺陷 (RR 分支 spread>=0.05 时 rw/rd/rl 未赋值), 即改即验
