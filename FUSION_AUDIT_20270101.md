# 融合实现审计报告 (2027-01-01)

范围: engine/fusion.py, engine/fusion_pipeline.py, engine/bma_weights.py, engine/calibration.py,
engine/accuracy_improvements.py, engine/quality.py, engine/stats.py(ensemble_fuse),
engine/advanced_calibration.py(apply_model_calibration), data/feedback.py(数据映射核对)

方法: 全量代码走读 + 数值验证脚本(/tmp/fusion_audit.py, /tmp/fusion_e2e.py, /tmp/fusion_flip2.py)
+ 管道级端到端冒烟(常规/λ冲突/数据缺失/drift异常/极端概率/model_calib 六场景)。
本次仅审计, 未改动任何代码。

## 一、验证通过的项

| 项 | 结论 |
|---|---|
| 融合主链一致性 | 常规/λ冲突/无HAD/极端概率四场景: fused_probs 与 p1_w/d/l 逐位一致, sum=1, argmax=had_min_idx |
| λ方向冲突重分配 | 1.0/2.8→2.4/1.4 正确触发, shadow 快照保存, clamp [0.3,4.0] 生效 |
| 极端概率封顶 | 0.85 主胜 → 封顶 0.68, 质量守恒(sum=1), 溢出回补平局比例正确 |
| 平局通道 | 扶正后 pd 保持 argmax, 与最高胜负差≤8pp 约束生效 |
| post_fusion_draw_calibration | 300 组随机输入归一化/非负零违规; 边界保护(下限/上限/双端clamp)+归一化链条自洽 |
| dirichlet_ci_from_sources | 单源退化/空输入/零方差(1e-5 下限)处理正确; B-P0-1 以 final 为中心口径清晰 |
| apply_ttg_tail_gate / cap / draw_channel | 阈值常量单一来源, 只改主推不改分布的约定守住了 |
| 性能 | 融合段 O(1)/场; compute_scores 重建最多+2次(~0.1ms/次); 历史 8.5ms/场 verify_history 全表扫已被 feedback.py 进程缓存解决 — 无瓶颈 |

## 二、发现的问题

### F1 (高, API 契约崩溃): run_fusion_pipeline 默认参数即崩溃
不传 `query_draw_bias_fn` 时 `_qdb=None` 传入 `calibrate_probabilities(draw_bias=None)` →
`target_draw += draw_bias` **TypeError**(实测复现)。生产当前总传该回调(query_draw_bias 永返回 float)
所以未触发, 但: ①模块文档口径是"缺省时跳过对应校准块", 与实际行为矛盾; ②feedback.py 注释明确说
缓存语义"仍是「返回 None」"——同文件的 query_historical_feedback/query_goal_bias 就可能返回 None,
任何未来改动或新调用方都会踩雷。
修复: `_qdb = query_draw_bias_fn() if query_draw_bias_fn else 0.0` + calibrate_probabilities 内
`draw_bias = draw_bias or 0.0` 双保险。

### F2 (高, 管道级崩溃): drift_mult 全 0 → ZeroDivisionError
drift_state.json 异常(全零)时 compute_fuse_weights 返回 [0,0,0,0] → ensemble_fuse
`weights = [w/total_w ...]` 除零崩溃(实测, 管道级复现)→ 当天所有预测全挂。
修复: ensemble_fuse 对 total_w<=0 回退均匀权重; compute_fuse_weights 对 drift_mult 值做
有限性/正数 clamp (建议 [0.05, 5.0], 非有限回退 1.0)。

### F3 (中): 负 drift_mult 无校验
负乘数产生负权重(-6.06, 实测)静默进入对数空间加权融合——数学上无意义且不可见。与 F2 同点修复。

### F4 (中, 标定静默失效): handicap float 类型键 miss
post_fusion_hhad_draw_calibration: `str(-1.0)='-1.0'` 匹配不到标定键 '-1' → 整条让平校准
静默 no-op(实测: handicap=-1 与 -1.0 输出不同)。若上游 JSON/重放数据给 float, 校准链失效且无任何提示。
修复: `hcap_key = f'{int(handicap):+d}'`(先 int 归一化), 附诊断 note。

### F5 (中): calibrate_probabilities 输入无校验
- NaN 输入 → `_logit` 的 clamp 链把 NaN 变成 0.999 → 输出 0.588 垃圾概率(实测), 静默;
- 字符串赔率 draw_odds='3.2' → TypeError(实测)。
修复: 入口 isfinite 检查(非有限回退输入或报诊断), `draw_odds = float(draw_odds)` try 包裹。

### F6 (中, 方向一致性): apply_model_calibration 负 bias 可翻转 argmax, had_min_idx 不重算
实测: [0.44,0.31,0.25] 主推"胜", bias_pp=-25 下修后输出 [0.315,0.36,0.325] argmax→"平",
而 fusion_pipeline 的 model_calib 分支不重算 had_min_idx → 推荐方向与最终概率 argmax 脱节,
state.set_had_decided 存档的方向也是旧的。当前生产标定表受控冻结(331<1000)未触发, 解冻即真实风险。
修复: model_calib 分支后重算 `had_min_idx = fused_probs.index(max(fused_probs))`
(或 gate 侧限制单次修正幅度保证不翻转, 但重算是更稳的口径)。

### F7 (中): 状态写入异常处理不一致
set_had_sources / Dirichlet CI 有 try/except(降级+note), 但 set_had_draw_calib /
set_had_probs('model_pre_anchor'/'market_anchor'/'final') / set_had_anchor / record_rule /
set_had_decided 全裸调 — 状态库故障会让整场预测崩溃, 与"诊断可降级"的设计意图矛盾。
修复: 统一 safe wrapper (_safe_state(fn, note)), 失败记 note 继续。

### F8 (中): 裸赔率比较与防御风格不一致
Ultra 8.0 `1 < away_odds_val < 3.0` 直接用 had.get('a') 原值 — 若上游给字符串 → TypeError;
`_draw_odds_for_cal` 同样直传 had.get('d')。同文件已有 _pos/_triple_ok 防御工具但此处未用。
cup_leg_penalty `except Exception: pass` 完全静默 — 失败不可见(至少应记 note)。

### F9 (低): 输入校验/语义小问题
- match_difficulty_score: len(had_probs)<2 → IndexError(实测), 无守卫;
- ensemble_fuse n=1 返回源列表对象本身(别名泄漏, 实测确认), 权重长度不匹配 → IndexError 非友好报错;
- quality.py: "HAD完整(15分)"只检查 'h' 不检查 d/a; 文档写 init 25 分实际 24 分, 总分上限 99 非 100
  (对 dq 过渡带 40-75 无实际影响, 文档失真);
- draw_channel pd 已是 argmax 时仍返回 triggered=True 且概率未变 — 语义可接受但 flags/notes 会
  记录一次"未生效"的通道触发, 复盘时可能误导。

## 三、可维护性问题

1. **双份状态源**: run_fusion_pipeline(~300行)顺序变异 p1_w/d/l 与 fused_probs 两份状态,
   本次审计逐一核对了 6 处 unpack 点均一致, 但任何新分支忘记同步就是隐性 bug。
   建议: 以单一 probs 列表为唯一状态源, p1_* 只在函数出口解包一次。
2. **print() 日志**混在库代码(fusion_pipeline 4 处), 建议换 logging 并带 match_num 上下文。
3. **魔法数散落**: Ultra 8.0 的 0.65/0.40/0.03/0.015、_p_cal 的 0.66/1.00/1.15/1.30 等内联,
   thresholds.py 只收编了部分 — 建议统一收编并命名。
4. **两套赔率分箱真源**: calibration.py 内联 (2.5,3.0,...) 分箱表 vs engine/odds.odds_bin, 并存。
5. league 变量重复提取(_league_for_cal 与 league), 小冗余。

## 四、改进方向(可验证, 按优先级)

| # | 改动 | 验收标准 |
|---|---|---|
| 1 | ensemble_fuse 防御: total_w<=0 回退均匀权; 权重长度校验; n=1 返回拷贝 | drift_mult 全0/负值不再崩溃, 旧场景逐位不变 |
| 2 | compute_fuse_weights: drift_mult 值 clamp [0.05,5.0]+isfinite 回退 1.0 | 负/零/NaN 乘数均产出正常权重 |
| 3 | run_fusion_pipeline: _qdb None→0.0; state 写入统一 safe wrapper; cup_leg except 记 note | 默认参数可跑通; state 抛错只记 note 不崩 |
| 4 | model_calib 分支后重算 had_min_idx | 负 bias 翻转场景: had_min_idx == argmax(fused) |
| 5 | hcap_key 用 int 归一化; calibrate_probabilities isfinite + draw_odds float | handicap=-1.0 与 -1 输出一致; NaN/字符串输入不产生垃圾/不崩 |
| 6 | match_difficulty_score len<2 守卫; quality.py 文档/检查项修正 | 边界输入返回 0+note |
| 7 | 重构: probs 单一状态源; print→logging; 魔法数收编; 分箱真源统一 | 行为逐位不变(快照对照), 代码行数/复杂度下降 |
| 8 | 上述每项配 pytest 用例(复现→修复→常规回归) | 全量套件通过 |

## 五、遗留观察

- production model_calibration.json 当前受控冻结(gated.v2, 331<1000), F6 暂未触发, 解冻前必须先落 #4
- drift_state.json 的生成端(gen_drift_state.py)未审计乘数取值范围, F2/F3 修复建议同时在生成端加界
- 平局通道/偏离门槛/低置信让位的策略链路顺序(锚→封顶→通道→豁免→门槛→让位)逻辑自洽,
  触发条件互斥性人工核对通过, 但建议补一条端到端策略序列快照测试防回归

## 五、修复执行记录 (2027-01-01 17:20)

方案 #1-#6、#8 全部落地; #7 完成低风险部分 (logging/魔法数收编/单一概率状态源), 分箱表收编为模块常量。

| 修复点 | 文件 | 内容 |
|---|---|---|
| F1/F5 | engine/calibration.py | calibrate_probabilities: 非有限/非法输入回退中性均匀分布, draw_bias None→0.0, draw_odds 容错转 float |
| F1 | engine/fusion_pipeline.py | _qdb 缺省/None→0.0, 默认参数可跑通 |
| F2/F3 | engine/stats.py | ensemble_fuse: 权重非有限/负值钳0, 总和<=0 回退均匀权重, 长度不匹配 ValueError, n=1 返回拷贝 |
| F2/F3 | engine/fusion.py | compute_fuse_weights: drift_mult 钳位 [0.05,5.0], 非有限回退 1.0 |
| F4 | engine/calibration.py | hcap_key int 归一化 (-1.0≡-1), 非整数盘口不参与; 分箱表收编为 D_ODDS_BINS/HCAP_H_ODDS_BINS 常量 |
| F6 | engine/fusion_pipeline.py | model_calib 后重算主推方向 (规则让位生效时规则方向优先, 保护改2/改4 语义) |
| F7 | engine/fusion_pipeline.py | state 写入统一 _safe_state wrapper, 故障只记 [诊断] note |
| F8 | engine/fusion_pipeline.py | 杯赛惩罚 except 记诊断; _pos 收紧为数值类型判定 (字符串赔率不再穿透到 power_method 崩溃); _draw_odds_for_cal/Ultra8.0 赔率 float 防护 |
| F9 | engine/fusion.py, engine/quality.py | match_difficulty_score len<2 守卫返回0+note; quality HAD/HHAD 检查对齐 h/d/a 三项口径, 文档修正 (满分99) |
| 重构#7 | engine/fusion_pipeline.py | probs 单一状态源 (p1_* 仅出口解包); print→logging; Ultra8.0/低置信魔法数收编为模块常量 |
| #8 | tests/test_fusion_audit_fixes.py | 新增 34 用例全过 (复现→修复→回归) |

验证:
- py_compile 全过
- 快照对照: 57 场景 (17 确定性 + 30 随机扫 + 纯函数) 原代码 vs 修复后逐项 diff, 非 23 处差异均为预期修复项 (原崩溃→正常、F6 方向重算), 其余逐位一致
- 新增 34 用例全过; 全量 9 failed / 790 passed, 9 个失败经 git stash A/B 对照确认与原始代码完全一致 (存量环境问题)
- 改动未提交, 待用户确认后 commit
