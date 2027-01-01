# 泊松相关实现审计报告 (2027-01-01)

范围: engine/math.py, engine/matrix.py, engine/stats.py(dynamic_dc_rho), engine/bayes_had.py, model_upgrades.py(bp_matrix), engine/markets.py(TTG/大小球)

## 一、验证通过的项

| 项 | 结论 |
|---|---|
| `poisson()` 基本公式 | 与 lgamma 参考实现最大误差 9.7e-17 (λ=2.7, k≤10) |
| `negbin_pmf` | lgamma 实现正确, k=0..399 累加和 = 1.0000000000 (λ=0.5/2.7/5.0, r=10) |
| `skellam_pmf` 公式 | `I_|k|(2√(λhλa))·e^(-(λh+λa))·(λh/λa)^(k/2)` 正确; λ=(2.7,1.3) 归一=1.0000000000 |
| `_iv` 级数 | 递推正确, 收敛判据合理 |
| `bp_matrix` 卷积 | Karlis & Ntzoufras 公式正确(无组合数因子✓); 对角质量 0.1716 vs 独立泊松 0.1666, 方向正确 |
| DC tau 符号 | engine/matrix 与 bayes_had 两处一致, 与标准 DC 一致 |
| 采样 | 全链路解析矩阵求和, 无 Monte Carlo, 无随机偏差; calibrate/bayesian.py 的 LHS/GP 与泊松无关且实现无问题 |
| 性能 | compute_dc_matrix 0.06-0.10ms, bp_matrix 0.10ms — 非瓶颈 |

## 二、发现的问题

### P1 (真实 bug, 建议修复): 大小球 0.25/0.75 盘口口径偏离标准
`engine/markets.py` 的 `over_prob()`:
- 0.25 线: 代码 = P(≥int+1) + 0.5·P(==int) — 把整注推记为半胜, 标准口径应为 0.25·P(==int)(两半注平均)
- 0.75 线: 代码 = P(≥int+2) + 0.5·P(==int+1) — 漏掉了 2.5 那半注的 P(≥int+1)

实测 (λ=1.4/1.3): gl=2.25 代码 0.6319 vs 标准 0.5691 (+6.3pp); gl=2.75 代码 0.3961 vs 0.4513 (-5.5pp); gl=3.25 (+5.5pp)。双向系统性偏差。

标准公式:
- 0.25 线 = 0.5·[P(≥n+1) + 0.5·P(==n)] + 0.5·P(≥n+1)
- 0.75 线 = 0.5·P(≥n+1) + 0.5·[P(≥n+2) + 0.5·P(==n+1)]

### P2 (潜伏边界 bug): engine/matrix.py DC tau 无下限截断
`probs['0-1'] *= (1 + lam_h*rho)` — league 模式 rho 下限 -0.20, λ主 > 5.0 时 tau<0 → 负概率进入归一化, 污染全矩阵。
bayes_had.score_matrix 有 `max(tau, 1e-9)` 保护, engine/matrix.py 没有。当前联赛 rho 收缩拟合值未触发, 属潜伏风险。
修复: 三个 tau 格加 `max(..., 0.0)` (或对齐 1e-9), 并加回归测试: λ=(5.5,0.8) + league rho=-0.20 → 全格 ≥0。

### P3 (口径不一致): HHAD Skellam 边 vs DC 矩阵边
margin_probs 用独立泊松 Skellam, 比分矩阵经 DC 修正。实测平局格差 -0.33pp (λ=2.7/1.3)。
升级#8 (hhad_same_source) 已解决, 但生效条件是 `hhad_same_source AND bivariate_poisson` 两个开关同时开 — 单开 hhad_same_source 无效, 建议解耦。
另: compute_dc_matrix 默认 use_negbin=True, 主链路传 False — negbin 矩阵与泊松 Skellam 边并存时口径差异更大。

### P4 (数值稳定性, 低优先级): skellam 极端 λ 下溢
λ=(400,400) 时 skellam_pmf(0) 返回 0 (理论 ≈0.014): e^(-800) 下溢为 0, 乘以 I_0(800)≈1.07e89 得 0。足球 λ 范围(≤5)无影响。
另: `except: bessel_val=0.0` 静默吞错 → 概率变 0, 掩盖 bug。建议改 log-space 或 scipy.special.ive, 并移除静默 except。

### P5 (文档错误): bayes_had.score_matrix docstring
"rho>0 抬高低比分平局" 与其 tau 符号相反 — 标准 DC 中 rho>0 降低 0-0/1-1 (rho<0 才抬)。误导后续调参。

### P6 (代码卫生)
- bp_matrix 中 `p * math.exp(-0)` 是死代码
- engine/math.poisson 用 `lam**k / factorial(k)`, 建议统一 lgamma 实现以支持更大 k (max_goals 将来扩展)
- compute_dc_matrix 每次 100 个 f-string key 的 dict + markets.py 反复 split('-') 解析, 小额浪费(可忽略)

## 三、改进方案(可验证)

1. over_prob 0.25/0.75 改标准口径 + 数值对照测试(与解析两半注枚举差异 <1e-9)
2. engine/matrix.py tau 加下限 + 负格回归测试
3. 统一 poisson 为 lgamma 版: `exp(-lam + k*log(lam) - lgamma(k+1))`, 与旧版最大误差 <1e-12
4. hhad_same_source 解耦双开关 AND
5. skellam log-space 化(可选), 移除静默 except
6. WSL 系统 python3 无 pytest, 建议 `.wbtest_venv/bin/pip install pytest` 使 tests/ 可跑

## 四、遗留观察

- fit_rho 的分母口径: m = max(MAX_GOALS, 观测进球), 与 score_matrix 固定 MAX_GOALS 不完全一致(观测>上限时), 影响极小
- TTG 7+ 修正(poisson_ccdf_7 触发阈值 1.05, 0.5 系数)为启发式, 逻辑自洽(correction 恒>0, scale 恒>0)
- 审计脚本: /tmp/poisson_audit.py (数值验证, 7 组检查全部可复现)

## 五、修复执行记录 (2027-01-01 16:40)

全部 P1-P6 已按方案修复，tests/test_poisson_audit_fixes.py 新增 39 个用例全过。

| 修复点 | 文件 | 内容 |
|---|---|---|
| P1 | engine/markets.py | over_prob 抽为模块级 over_prob_for_gl, 0.25/0.75 线改两半注平均(推球计半胜), 0.5/整数盘行为不变 |
| P2 | engine/matrix.py | DC tau 四格加 max(·,0) 截断; 入口 λ 负值/非有限值钳 0 |
| P3 | engine/markets.py | hhad_same_source 解耦 bivariate_poisson 依赖 (生产双开, 行为不变) |
| P4 | engine/math.py | skellam x>500 走 log 渐近式, 移除静默 except |
| P5 | engine/bayes_had.py | docstring 符号语义修正 |
| P6 | engine/math.py, bayes_had.py, model_upgrades.py | poisson 统一 lgamma; 移除 exp(-0) 死代码 |

验证: py_compile 全过; 新增 39 用例全过; 全量套件 9 failed / 756 passed — 9 个失败经 git stash A/B 对照确认与本次改动无关(原始代码同样失败, 系缺 xgboost 等环境问题)。改动未提交, 待用户确认后 commit。
