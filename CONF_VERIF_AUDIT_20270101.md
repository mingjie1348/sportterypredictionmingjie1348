# 预测/验证/校准/星级模块审计报告 (2027-01-01)

范围: 预测链路 (engine/predict.py 九步链) · 验证 (verification/) · 校准 (engine/calibration*.py,
advanced_calibration.py, odds_calibration.py, calibration_ttl.py) · 星级/概率 (engine/confidence*.py,
intent.py, formatting.py, accuracy_improvements.py, hhad_pipeline.py, score_predictions.py)。
前次已审计并修复的模块 (泊松 P1-P6 / 融合 F1-F9 / 编排 P1-A~P2-D, 提交 6b49191/e3887d3/0cde21d)
不重复展开, 仅覆盖其接口。

方法: 全文逐行审读 + 最小实验实测复现 (E1-E9) + 全量测试回归。

---

## 一、总体结论

架构与统计实现质量高: 三态判定语义 (True/False/None 不计分母)、RULE-014 禁止伪造、
TTL 门禁、Wilson CI/贝叶斯后验/Murphy 分解等统计口径均正确。全量测试 816 通过 / 0 失败。
本轮发现 4 个实测问题 (2 个概率逻辑 bug、1 个口径不一致、1 个自相矛盾步骤) 与若干防御缺口。

---

## 二、已实测证实的问题

### V1 (中) 数据质量惩罚不对称 — dq<50 时 HHAD 不封顶 ⚠️ 实测 E1
`engine/confidence.py` L161-164:
```python
if dq['score'] < 50:
    had_conf_score = max(1.0, had_conf_score - 0.5)
    hhad_conf_score = _hhad_step(-0.5, floor=1.0)
    had_conf_score = min(had_conf_score, 3.0)   # ← 只封 HAD, HHAD 漏封
```
实测 dq=45, 基础分 HAD 3.5/HHAD 4.5 → 输出 HAD 3.0★ / **HHAD 4.0★** (对照 dq=85: 3.0/4.5)。
**影响**: 数据质量差的场次, HHAD 腿仍可保持 ≥4★ 进入单关/串关候选, 违背"DQ 低降置信"的设计意图。
**修复**: `hhad_conf_score = _hhad_step(-0.5, floor=1.0, cap=3.0)` 需扩展 `_hhad_step` 支持 floor+cap
同用 (现签名支持, 直接传即可), 并补双向断言测试: dq<50 ⇒ had/hhad 最终分均 ≤3.0。
**验收**: E1 场景 HHAD ≤3.0; dq≥50 场景分数不变 (快照对照)。

### V2 (中) 衰减 H2H 先验在旧 H2H 缺失时静默 no-op, notes 却声称已应用 ⚠️ 实测 E3
`engine/advanced_calibration.py` L380-408 (6b): 只有 `if _h2h_old and _h2h_old['total'] >= 2:`
分支内才应用衰减先验; `h2h_fn` 无数据时整个增量块被跳过, 但 notes 仍追加
`'H2H(衰减): 2.0W-0.5D-0.7L...'`。实测: 输入 [0.45,0.28,0.27] → 输出逐位相同, notes 显示已应用。
**影响**: (a) qiumiwu 有交锋数据而 adv 库无 H2H 的场次丢失先验; (b) notes/落库证据误导回放审计。
**修复**: `else` 分支完整应用衰减先验 (w = min(0.15, decayed_total*0.03), 不乘 0.4 blend);
notes 仅在概率实际变化时追加。
**验收**: E3 场景输出概率变化且 pw 向 0.7 先验移动; 有旧 H2H 场景结果与现状逐位一致。

### V3 (中高) HHAD 让平校准 Step11 无条件下修, 突破 Step7 floor ⚠️ 实测 E8
`engine/calibration.py` post_fusion_hhad_draw_calibration: Step7 保证 `pd ≥ target*0.75`、
Step8 上限 0.40, 但 Step11 (L508-534) 以**固定目标 0.20** (51 场小样本回归) 无条件下修
`pd -= 0.5*(pd-0.20)`。实测 target=0.40 (floor=0.30) 时:
入参让平 0.20/0.25/0.30 → 出参 0.2624/0.2828/0.2901, **全部低于 floor 0.30**。
**影响**: 让平率天然偏高的盘口 (-1/-2 深盘、强强对话) 的让平概率被系统性压回,
重新引入 Step1-8 刚修正的低估; 下游 HHAD 门槛 (<0.35 封顶★½) 判定随之失真。
方向 argmax 通常不变 (让平极少 argmax), 但概率校准与星级分档受影响。
**修复**: Step11 改为有条件下修 — 仅当 `pd_new > max(0.20, target_draw)` 时触发,
或目标改为 `min(0.20, target_draw*0.75)`; 并在 Step11 后重新执行 floor 检查。
**验收**: target=0.40 场景出参 ≥0.30; 51 场回归样本 Brier 不劣化 (data/offline_replay 消融)。

### V4 (低-中) 星级顶档护栏市场隐含概率未去水, 与 intent.py 口径不一致 ⚠️ 实测 E9
`engine/confidence.py` L350: `_mkt_p = 1.0 / odds` (裸含水); 而 intent.py L70-72 用
`raw_imp/imp_sum` 归一化去水。实测 Shin 去水差: odds=1.5 → +1.7pp / 2.0 → +1.9pp / 2.2 → +1.3pp。
护栏阈值 5pp, 该偏差占阈值 25-40%, 顶档 ★★★★½ 的"模型-市场分歧≤5pp"条件被系统性收紧 (偏保守误伤)。
**影响**: 不放行错误顶档 (保守向), 但与市场分歧判定全项目口径不统一。
**修复**: 护栏改用 Shin 去水隐含概率 (与 intent/odds_pipeline 同源), 或统一抽
`engine.markets.implied_probs_devig(odds_triple)` 供三处共用。
**验收**: 同赔率同模型 p 下新分歧 ≤ 旧分歧; 顶档放行率变化 ≤5% (holdout 抽查)。

---

## 三、代码级确认的防御缺口 / 口径问题 (未实测生产触发)

### V5 (低-中) HHAD 未开盘路径跳过 calibrate_probabilities
`engine/hhad_pipeline.py` L186-191: 让球赔率缺失时直接用原始 `hhad_wdl` (未经平局 Logit 校准),
开盘路径经 calibrate_fn。实测同分布: 让平 0.24 → 0.2693。未开盘场次 HHAD 概率与星级门槛
(<0.35/<0.40) 用未校准口径。**建议**: 未开盘路径同样过 calibrate_fn (无赔率信号参数传 None),
或显式声明口径差异并记录 flag。

### V6 (低) 跨市场信号 d/a 缺失时 2-way 归一化虚高 implied_h
`engine/advanced_calibration.py` L307: `1/o if o and o>0 else 0.0` — d 缺失→0,
implied_h 实测 0.667 vs 补齐后 0.528, `home_fav_had > 0.45` 判定可能翻转。当前上游
`_odds_triplet`/bonus 回填恒三键 (同 PIPELINE P2-D 模式), 属潜伏缺口。**建议**: 任一腿缺失
→ 跳过该子校准并记 note (与 RULE-014 一致), 不做 2-way 归一化。

### V7 (卫生) 静默异常
- `hhad_pipeline.py` L236-237: odds_change 可靠性降权整段 `except Exception: pass`
- `confidence.py` L343-344: ECE 封顶 `except: pass`
- v215_e2e.py 17 处 bare `except: pass` (前审计 P3-1 已列, 未修)
失败无痕, 排障困难。**建议**: 至少 `logging.debug` 或写入 v611_notes; ECE 封顶失败记 flag。

### V8 (低) 小口径
- `calibrate_hhad_hit_rate` (confidence.py L43-56): p=0.60 边界跳变 +3.6pp (0.5999→0.60);
  p≥0.896 平顶 0.95。影响 4.5★ 档边界样本的微小不一致。建议平滑 (如连续单调拟合)。
- `score_predictions.py` L66: λ合计 == 盘口线时 over_under 判 '小'。建议相等时返回 None
  或标注 '平线不判'。
- `hhad_pipeline.py` L98: `handicap is None and '盘口未知' or '让球矩阵缺失'` — and/or 惯用法
  此处碰巧正确, 建议改显式 if-else 防误读。

---

## 四、验证通过项 (抽样实测/逐行确认)

| 模块 | 结论 |
|---|---|
| verification/core.py | 三态判定一致; None 不入分母; 比分/半全场/总进球缺失走 '数据未获取'/None (RULE-014 合规); top3 regex 对生产格式 '2-1:10.9 ...' 实测兼容 |
| verification/metrics.py | multiclass Brier/RPS/NLL/ECE/Wilson/bootstrap/per_sample_losses 数学正确; RPS 序 (胜,平,负) 平局居中有效; conf=1.0 分桶越界已 clamp |
| verification/stats.py | Murphy 分解/精确 Beta 分位数/McNemar/CUSUM/BCa bootstrap 实现正确; 扫描的分母均有守卫 (v215_verify.py 6 处除法全带 if 守卫) |
| calibration_ttl.py | 无法判龄→stale=True 保守降级; 时区/naive 处理一致 |
| engine/confidence.py 映射链 | calibrate_hit_rate 恒等映射、hit_rate_to_score 分档与注释一致; format_stars 半星取整正确; ctx['odds'] 为主推方向赔率 (hhad_pipeline L86-87 重选), 黄金窗口语义成立 |
| intent.py | 市场隐含概率去水口径正确; 五档 delta 与 13.15 实证注解一致 |
| prob_state / score_predictions | 纯写入快照语义干净; overperformance 恒为 float (无 None 比较风险) |
| 全量测试 | 816 passed / 0 failed (exit 0) |

---

## 五、环境限制 (非代码问题)

`predictions/regression.db`、`historical_odds.db` (16302 场)、`league_patterns_analysis.json`
仅存在于取数桥机 (见 .workbuddy_log.txt 17:30 记录)。本机验证回路的回归入库与
McNemar-vs-market 检验不可运行; doctor 对 regression.db 报 FAIL 属预期。

---

## 六、修复优先级

| 优先级 | 项 | 验收标准 |
|---|---|---|
| P1 | V3 Step11 突破 floor | target=0.40 场景 pd ≥ 0.30; 离线消融 Brier 不劣化 |
| P1 | V1 dq<50 HHAD 漏封 | E1 场景 HHAD ≤3.0; dq≥50 快照逐位不变 |
| P2 | V2 衰减 H2H no-op | E3 场景概率实际变化; notes 与实际一致 |
| P2 | V4 护栏去水统一 | 三处口径同源; 顶档放行率变化 ≤5% |
| P3 | V5/V6/V7/V8 | 防御测试覆盖; 静默 except 改 debug 日志 |

---

## 七、修复记录 (2027-01-01, 全部已实施)

全部 8 项已按 P1→P2→P3 顺序修复, 新增回归测试 `tests/test_conf_verif_audit_fixes.py`
(25 项), 全量 841 通过 / 0 失败 (原 816 + 新 25)。

| 项 | 文件 | 改动 | 验收结果 |
|---|---|---|---|
| V1 | engine/confidence.py | dq<50: `_hhad_step(-0.5, floor=1.0, cap=3.0)` | dq=45 → HAD/HHAD 均 3.0; dq=85 → HHAD 4.5 不变 ✅ |
| V2 | engine/advanced_calibration.py | 6b 补 else 分支完整应用衰减先验 (不乘 0.4 blend); notes 仅在概率实际变化时追加 | E3: pw 0.45→0.4706 向 0.7 先验移动; note 与实际一致 ✅ |
| V3 | engine/calibration.py | Step11 改有条件下修: 仅 `pd_new > max(0.20, target_draw)` 触发, 下修后重新钳制 `draw_floor` | E8: target=0.40 时出参 ≥0.30 ✅。target_draw≤0.20 时阈值与原实现相同 → 51 场回归样本行为不变 (Brier 等价) ✅ |
| V4 | engine/math.py + confidence.py + confidence_calc.py + intent.py + advanced_calibration.py | 新增公共 `implied_probs_devig()` (比例归一化去水); 护栏优先用 ctx['had'] 三腿去水 (缺失回退裸 1/odds); intent/跨市场三处同源 | 单测: devig 归一化/拒残缺腿; 护栏 note 数值随口径切换 ✅; intent 数学等价 (div_pp 0/10.0) ✅ |
| V5 | engine/hhad_pipeline.py | 未开盘路径同样过 `calibrate_fn` (draw_odds/draw_bias=None), 开盘/未开盘口径统一 | 实测 [0.40,0.24,0.36] → [0.3846,0.2693,0.3461] (与审计预期一致); 盘口未知仍显式跳过 ✅ |
| V6 | engine/advanced_calibration.py | 跨市场信号: 三赔率不完整 → 跳过子校准 + note, 禁止 2-way 归一化 | d/a 缺失 → '三赔率不完整' note, 概率不受跨市场影响; 三腿完整路径回归通过 ✅ |
| V7 | engine/confidence.py + hhad_pipeline.py + v215_e2e.py | ECE 失败记 `flags['ece_cap_failed']`+note; HHAD 可靠性降权异常记 notes+print; v215_e2e 17 处 `except Exception: pass` + 1 处裸 `except:` → `logging.debug` | 单测三处覆盖; v215_e2e 无残留静默 pass (grep 断言) ✅ |
| V8 | engine/confidence.py + score_predictions.py + hhad_pipeline.py | `calibrate_hhad_hit_rate` 连续分段线性 (f(0.40)=0.38, f(0.60)=0.636, 单调); 总进球 λ合计==盘口线 → 不判 (None); and/or 惯用法改显式 if-else | 边界跳变 ≤0.5pp; 单调性/端点单测通过; 平线/大/小/无盘口四态单测通过 ✅ |

注: V3 的离线 Brier 消融需取数桥机上的 regression.db (本机不可用, 见第五节),
以 "target_draw<=0.20 行为逐位等价" 作为等价性论证; ~~桥机侧可用
`data/offline_replay` 复跑复核。~~
**已于 2027-01-01 复核通过**: 用桥机生产库只读快照 `baseline/20261105/regression.db`
(52 场存档批次) 本地复算 — 35 场同输入 A/B, 新版 Brier 0.6785 ≤ 旧版 0.6841
(不劣化); 33 场逐位一致, 仅 2 场 target>0.20 深盘有差异且实际赛果均为让平、
新版 Brier 均更优。详见 `V3_ABLATION_RECHECK_20270101.md`。
