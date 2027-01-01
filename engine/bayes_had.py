"""engine.bayes_had — HAD 贝叶斯层级影子模型 (纯函数, 无 IO)

DEPRECATED (2026-11-22 已停用): 本模型仅保留为研究/影子回测资产, 不接入生产
预测链路, 也不得被 engine 生产模块导入 (仅 scripts/shadow_bayes_had.py 与
tests/test_bayes_had.py 使用)。生产 HAD 概率以 engine.fusion_pipeline 融合
链路为准; 若需重启影子评估, 请直接使用 scripts/shadow_bayes_had.py。

结构:
  1) 赔率先验: 由 1X2 赔率反解市场 λ主/λ客 (独立 Poisson 拟合 1X2 概率)
  2) 球队后验: Gamma-Poisson 层级收缩
       log λ主 = log base主(联赛) + log A主 + log D客
       log λ客 = log base客(联赛) + log A客 + log D主
     A/D 带 Gamma(k, k) 先验 (均值1, 强度 k 场), 时间半衰期加权;
     跨联赛球队共享 A/D, 联赛基准率向全局收缩。
  3) 后验组合: log λ = (1-κ)·log λ模型 + κ·log λ市场
     κ = var市场 / (var模型 + var市场)  (总进球残差精度加权, 经验贝叶斯)
  4) HAD 输出: Dixon-Coles 修正的比分矩阵边缘化

本模块不读库、不写库、不被生产链路导入; 由 scripts/shadow_bayes_had.py 调用。
"""
from __future__ import annotations

import math
from datetime import date as _date

MAX_GOALS = 8
LAM_MIN = 0.12
LAM_MAX = 4.8


def _ord(d):
    if isinstance(d, _date):
        return d.toordinal()
    return _date.fromisoformat(str(d)[:10]).toordinal()


def _clamp(x, lo=LAM_MIN, hi=LAM_MAX):
    return max(lo, min(hi, x))


def poisson_pmf(k, lam):
    if lam <= 0:
        return 1.0 if k == 0 else 0.0
    return math.exp(-lam + k * math.log(lam) - math.lgamma(k + 1))


def score_matrix(lam_h, lam_a, rho=0.0, max_goals=MAX_GOALS):
    """Dixon-Coles 修正后的比分矩阵 (归一化)。

    标准 DC 符号: rho<0 抬高 0-0/1-1 低比分平局 (rho>0 降低);
    grid 拟合 (fit_rho) 会按数据自行确定符号, 传入前勿按 "正=抬平局" 的错误直觉取值。
    """
    lam_h = max(1e-6, float(lam_h))
    lam_a = max(1e-6, float(lam_a))
    ph = [poisson_pmf(i, lam_h) for i in range(max_goals + 1)]
    pa = [poisson_pmf(j, lam_a) for j in range(max_goals + 1)]
    mat = [[0.0] * (max_goals + 1) for _ in range(max_goals + 1)]
    for i in range(max_goals + 1):
        for j in range(max_goals + 1):
            tau = 1.0
            if i == 0 and j == 0:
                tau = 1.0 - lam_h * lam_a * rho
            elif i == 0 and j == 1:
                tau = 1.0 + lam_h * rho
            elif i == 1 and j == 0:
                tau = 1.0 + lam_a * rho
            elif i == 1 and j == 1:
                tau = 1.0 - rho
            mat[i][j] = ph[i] * pa[j] * max(tau, 1e-9)
    total = sum(sum(row) for row in mat)
    if total <= 0:
        return [[0.0] * (max_goals + 1) for _ in range(max_goals + 1)]
    for i in range(max_goals + 1):
        for j in range(max_goals + 1):
            mat[i][j] /= total
    return mat


def matrix_to_had(mat):
    """比分矩阵 → (主胜, 平, 客胜), 超过矩阵上界的尾部忽略 (已归一)。"""
    n = len(mat)
    h = d = a = 0.0
    for i in range(n):
        for j in range(n):
            if i > j:
                h += mat[i][j]
            elif i == j:
                d += mat[i][j]
            else:
                a += mat[i][j]
    s = h + d + a
    if s <= 0:
        return None
    return (h / s, d / s, a / s)


def implied_probs(odds_h, odds_d, odds_a):
    """去水前的隐含概率 (归一化 1/赔率); 非法返回 None。"""
    try:
        o = [float(odds_h), float(odds_d), float(odds_a)]
    except (TypeError, ValueError):
        return None
    if any(x <= 1.0 for x in o):
        return None
    inv = [1.0 / x for x in o]
    s = sum(inv)
    return (inv[0] / s, inv[1] / s, inv[2] / s)


def _had_from_lams(lam_h, lam_a):
    return matrix_to_had(score_matrix(lam_h, lam_a, 0.0, max_goals=6))


def implied_market_lambdas(odds_h, odds_d, odds_a):
    """由 1X2 赔率反解市场 λ主/λ客 + 隐含概率。

    嵌套二分: 固定 λ总 时, 主胜占比 s 单调决定 P(主胜)-P(客胜);
    外层 λ总 单调决定平局率。无解时返回边界值 (仍比拒绝更有信息)。
    """
    target = implied_probs(odds_h, odds_d, odds_a)
    if target is None:
        return None
    t_diff = target[0] - target[2]

    def _probs(lt, s):
        return _had_from_lams(lt * s, lt * (1 - s))

    def _solve_s(lt):
        lo, hi = 0.06, 0.94
        for _ in range(12):
            mid = (lo + hi) / 2
            p = _probs(lt, mid)
            if p is None or p[0] - p[2] < t_diff:
                lo = mid
            else:
                hi = mid
        return (lo + hi) / 2

    lo_t, hi_t = 1.5, 4.5
    s = 0.5
    for _ in range(12):
        lt = (lo_t + hi_t) / 2
        s = _solve_s(lt)
        p = _probs(lt, s)
        if p is not None and p[1] > target[1]:
            lo_t = lt
        else:
            hi_t = lt
    lt = (lo_t + hi_t) / 2
    s = _solve_s(lt)
    return _clamp(lt * s), _clamp(lt * (1 - s)), target


def fit_hierarchical(matches, cutoff, window_days=730, half_life_days=180,
                     prior_strength=12.0, iterations=5, league_prior_matches=25.0,
                     rho_sample=1500):
    """时间衰减的 Gamma-Poisson 层级拟合 (只用 cutoff 之前 window 内的比赛)。

    matches: [{'date','league','home','away','home_score','away_score'}] (可带 odds)
    返回模型 dict: base_home/base_away (按联赛), attack/defense (按球队),
                   rho, global_home/away, n_train, cutoff。
    """
    cut = _ord(cutoff)
    lo = cut - int(window_days)
    rows = []
    for m in matches:
        try:
            d = _ord(m['date'])
        except (KeyError, TypeError, ValueError):
            continue
        if not (lo <= d < cut):
            continue
        try:
            yh = int(m['home_score'])
            ya = int(m['away_score'])
        except (KeyError, TypeError, ValueError):
            continue
        if yh < 0 or ya < 0:
            continue
        w = 0.5 ** ((cut - d) / float(half_life_days))
        rows.append((m.get('league') or '?', m.get('home'), m.get('away'),
                     yh, ya, w, d))
    if not rows:
        return {'base_home': {}, 'base_away': {}, 'attack': {}, 'defense': {},
                'rho': 0.0, 'global_home': 1.35, 'global_away': 1.10,
                'n_train': 0, 'cutoff': str(cutoff)[:10]}

    sw = sum(r[5] for r in rows)
    g_home = sum(r[3] * r[5] for r in rows) / sw
    g_away = sum(r[4] * r[5] for r in rows) / sw

    agg = {}
    for lg, _, _, yh, ya, w, _d in rows:
        s = agg.setdefault(lg, [0.0, 0.0, 0.0])
        s[0] += w
        s[1] += w * yh
        s[2] += w * ya
    kp = float(league_prior_matches)
    base_home, base_away = {}, {}
    for lg, (w, syh, sya) in agg.items():
        base_home[lg] = (syh + kp * g_home) / (w + kp)
        base_away[lg] = (sya + kp * g_away) / (w + kp)

    attack = {t: 1.0 for r in rows for t in (r[1], r[2])}
    defense = dict(attack)
    k = float(prior_strength)

    for _ in range(max(1, iterations)):
        num_a, den_a, num_d, den_d, wsum = {}, {}, {}, {}, {}
        for lg, h, a, yh, ya, w, _d in rows:
            bh = base_home.get(lg, g_home)
            ba = base_away.get(lg, g_away)
            ah, aa = attack.get(h, 1.0), attack.get(a, 1.0)
            dh, da = defense.get(h, 1.0), defense.get(a, 1.0)
            num_a[h] = num_a.get(h, 0.0) + w * yh
            den_a[h] = den_a.get(h, 0.0) + w * bh * da
            num_a[a] = num_a.get(a, 0.0) + w * ya
            den_a[a] = den_a.get(a, 0.0) + w * ba * dh
            num_d[a] = num_d.get(a, 0.0) + w * yh
            den_d[a] = den_d.get(a, 0.0) + w * ba * ah
            num_d[h] = num_d.get(h, 0.0) + w * ya
            den_d[h] = den_d.get(h, 0.0) + w * bh * aa
            wsum[h] = wsum.get(h, 0.0) + w
            wsum[a] = wsum.get(a, 0.0) + w
        for t in attack:
            attack[t] = (num_a.get(t, 0.0) + k) / (den_a.get(t, 0.0) + k)
            defense[t] = (num_d.get(t, 0.0) + k) / (den_d.get(t, 0.0) + k)

    # 可辨识化: A/D 加权均值归 1, 基准率吸收尺度 (预测不变)
    tw = sum(wsum.values()) or 1.0
    mean_a = sum(attack[t] * wsum.get(t, 0.0) for t in attack) / tw
    mean_d = sum(defense[t] * wsum.get(t, 0.0) for t in defense) / tw
    if mean_a > 0 and mean_d > 0:
        for t in attack:
            attack[t] /= mean_a
            defense[t] /= mean_d
        scale = mean_a * mean_d
        base_home = {lg: v * scale for lg, v in base_home.items()}
        base_away = {lg: v * scale for lg, v in base_away.items()}
        g_home *= scale
        g_away *= scale

    model = {
        'base_home': base_home, 'base_away': base_away,
        'attack': attack, 'defense': defense,
        'rho': 0.0, 'global_home': g_home, 'global_away': g_away,
        'n_train': len(rows), 'cutoff': str(cutoff)[:10],
    }
    model['rho'] = fit_rho(rows, model, sample=rho_sample)
    return model


def predict_lambdas(model, league, home, away):
    """模型 λ主/λ客 (未融合市场先验)。"""
    bh = model['base_home'].get(league, model['global_home'])
    ba = model['base_away'].get(league, model['global_away'])
    ah = model['attack'].get(home, 1.0)
    aa = model['attack'].get(away, 1.0)
    dh = model['defense'].get(home, 1.0)
    da = model['defense'].get(away, 1.0)
    return _clamp(bh * ah * da), _clamp(ba * aa * dh)


def fit_rho(rows, model, sample=1500, grid=None):
    """在最近 sample 场上网格搜索 DC rho, 最大化加权比分对数似然。

    B-P2-3 (2026-12-31): 闭式计算单场比分概率, 不再为每个 rho 重建并归一化
    (M+1)x(M+1) 比分矩阵。score_matrix 中只有 4 个 Dixon-Coles 修正格
    ((0,0),(0,1),(1,0),(1,1)) 的 tau 依赖 rho, 其余格为 Poisson 乘积, 故
        p[yh][ya] = ph[yh]*pa[ya]*tau(yh,ya) / Z,
        Z = S_ph*S_pa + Σ_{4 格} ph_i*pa_j*(max(tau_ij, 1e-9) - 1)
    与 score_matrix 口径一致 (p=0 或 Z<=0 时该场不贡献)。
    """
    if not rows:
        return 0.0
    if grid is None:
        grid = [i * 0.03 for i in range(-4, 5)]
    recent = sorted(rows, key=lambda r: r[6], reverse=True)[:sample]
    prepared = []
    for lg, h, a, yh, ya, w, _d in recent:
        lh, la = predict_lambdas(model, lg, h, a)
        m = max(MAX_GOALS, yh, ya)
        ph = [poisson_pmf(i, lh) for i in range(m + 1)]
        pa = [poisson_pmf(j, la) for j in range(m + 1)]
        prepared.append((lh, la, yh, ya, w, ph, pa, sum(ph), sum(pa)))
    best_rho, best_ll = 0.0, -1e18
    for rho in grid:
        ll = 0.0
        for lh, la, yh, ya, w, ph, pa, sph, spa in prepared:
            t00 = 1.0 - lh * la * rho
            t01 = 1.0 + lh * rho
            t10 = 1.0 + la * rho
            t11 = 1.0 - rho
            total = (sph * spa
                     + ph[0] * pa[0] * (max(t00, 1e-9) - 1.0)
                     + ph[0] * pa[1] * (max(t01, 1e-9) - 1.0)
                     + ph[1] * pa[0] * (max(t10, 1e-9) - 1.0)
                     + ph[1] * pa[1] * (max(t11, 1e-9) - 1.0))
            if total <= 0:
                continue
            if yh == 0 and ya == 0:
                tau = t00
            elif yh == 0 and ya == 1:
                tau = t01
            elif yh == 1 and ya == 0:
                tau = t10
            elif yh == 1 and ya == 1:
                tau = t11
            else:
                tau = 1.0
            p = ph[yh] * pa[ya] * max(tau, 1e-9) / total
            if p > 0:
                ll += w * math.log(p)
        if ll > best_ll:
            best_rho, best_ll = rho, ll
    return best_rho


def blend_lambdas(model_h, model_a, mkt_h, mkt_a, kappa):
    """log 空间精度加权: κ=0 纯模型, κ=1 纯市场。"""
    k = max(0.0, min(1.0, float(kappa)))
    lh = math.exp((1 - k) * math.log(_clamp(model_h)) + k * math.log(_clamp(mkt_h)))
    la = math.exp((1 - k) * math.log(_clamp(model_a)) + k * math.log(_clamp(mkt_a)))
    return _clamp(lh), _clamp(la)


def precision_kappa(residuals):
    """residuals: [(模型λ总, 市场λ总, 实际总进球)] → κ=var_mkt/(var_mod+var_mkt)。"""
    if not residuals:
        return 0.5
    vm = sum((y - lm) ** 2 for lm, lk, y in residuals) / len(residuals)
    vk = sum((y - lk) ** 2 for lm, lk, y in residuals) / len(residuals)
    if vm + vk <= 0:
        return 0.5
    return max(0.0, min(1.0, vk / (vm + vk)))
