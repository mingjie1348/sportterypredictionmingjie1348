"""verification.stats_skills — 从 verification.stats 按主题拆分的纯统计函数。"""

import math
import re
from engine.formatting import parse_pct_triple, stars_to_score
from verification.directions import norm_dir as _norm_dir
from engine.bayesian_stats import (  # noqa: F401
    _beta_cdf, _beta_pdf, _beta_ppf, _betacf, bayesian_hit_rate, beta_cdf,
)
from verification.stats_common import _CAL_DIRS, _CAL_HDIRS  # noqa: F401
from verification.stats_diagnostics import _chi2_sf, _norm_cdf
from verification.stats_significance import _bh_fdr

def logistic_factor_analysis(verified_matches):
    """逻辑回归因子分析 (Ultra 6.1)

    用梯度下降拟合逻辑回归模型, 识别哪些因素显著影响预测命中率。
    这超越了简单的分组统计, 能同时控制多个变量的影响。

    模型:
        P(hit) = σ(β₀ + β₁·odds + β₂·conf_score + β₃·difficulty + β₄·agreement)
        其中 σ(x) = 1/(1+e^(-x))

    输出:
        各因子的回归系数和方向(正/负影响)
        因子重要性排序
        模型整体拟合度(伪R²)

    应用:
        1. 若odds系数显著为负 → 高赔率预测更易错, 应降级
        2. 若difficulty系数显著为负 → 高难度比赛应更保守
        3. 若conf_score系数不显著 → 置信度评级可能不准, 需校准

    参数:
        verified_matches: 验证结果列表
    返回:
        {'coefficients': dict, 'importance': list, 'pseudo_r2': float,
         'interpretation': str}
    """
    # 构建特征矩阵
    features = []
    labels = []
    for v in verified_matches:
        pred = v.get('prediction', {})
        if not isinstance(pred, dict):
            continue

        try:
            odds = float(v.get('pred_had_odds'))
            difficulty = float(pred.get('difficulty'))
            agreement = float(pred.get('model_agreement'))
        except (TypeError, ValueError):
            continue
        conf_score = stars_to_score(v.get('pred_had_conf'))
        had_hit = v.get('had_hit')

        if odds <= 0 or conf_score is None or had_hit is None:
            continue

        # 标准化特征
        features.append([odds, conf_score, difficulty, agreement])
        labels.append(1 if had_hit else 0)

    n = len(labels)
    if n < 10:
        return {'coefficients': {}, 'importance': [], 'pseudo_r2': 0,
                'interpretation': f'样本不足({n}<10), 无法拟合回归模型'}

    # 标准化 (Z-score) — 先算mean和std, 再一次性标准化
    n_feat = 4
    means = [0] * n_feat
    stds = [1] * n_feat
    for f in features:
        for j in range(n_feat):
            means[j] += f[j]
    for j in range(n_feat):
        means[j] /= n
    for j in range(n_feat):
        var = sum((f[j] - means[j]) ** 2 for f in features) / n
        stds[j] = math.sqrt(max(var, 1e-10))
    for f in features:
        for j in range(n_feat):
            f[j] = (f[j] - means[j]) / max(stds[j], 0.01)

    # 梯度下降
    lr = 0.01
    n_epochs = 500
    beta = [0.0] * (n_feat + 1)  # 截距 + 4个系数

    for epoch in range(n_epochs):
        gradients = [0.0] * (n_feat + 1)
        for i in range(n):
            z = beta[0]
            for j in range(n_feat):
                z += beta[j + 1] * features[i][j]
            pred = 1.0 / (1.0 + math.exp(-max(-50, min(50, z))))
            error = pred - labels[i]
            gradients[0] += error
            for j in range(n_feat):
                gradients[j + 1] += error * features[i][j]
        for j in range(n_feat + 1):
            beta[j] -= lr * gradients[j] / n

    # 计算伪R² (McFadden)
    ll_null = 0.0
    p_mean = sum(labels) / n
    for y in labels:
        if y == 1:
            ll_null += math.log(max(p_mean, 1e-10))
        else:
            ll_null += math.log(max(1 - p_mean, 1e-10))

    ll_model = 0.0
    for i in range(n):
        z = beta[0]
        for j in range(n_feat):
            z += beta[j + 1] * features[i][j]
        pred = 1.0 / (1.0 + math.exp(-max(-50, min(50, z))))
        if labels[i] == 1:
            ll_model += math.log(max(pred, 1e-10))
        else:
            ll_model += math.log(max(1 - pred, 1e-10))

    pseudo_r2 = 1 - ll_model / ll_null if ll_null != 0 else 0

    # 因子名称和方向
    feat_names = ['赔率', '置信度', '难度', '模型一致性']
    coefficients = {}
    importance = []
    for j in range(n_feat):
        name = feat_names[j]
        coef = beta[j + 1]
        coefficients[name] = round(coef, 4)
        direction = '正影响(提高命中率)' if coef > 0 else '负影响(降低命中率)'
        importance.append((name, abs(coef), direction))
    importance.sort(key=lambda x: x[1], reverse=True)

    # ---- Ultra 18.0: Wald 推断 + 整体似然比检验 ----
    # Fisher 信息矩阵 = X'WX, 其逆的对角线即系数方差
    def _matrix_inverse(mat):
        n_ = len(mat)
        aug = [list(mat[i]) + [1.0 if i == j else 0.0 for j in range(n_)]
               for i in range(n_)]
        for col in range(n_):
            pivot = max(range(col, n_), key=lambda r: abs(aug[r][col]))
            if abs(aug[pivot][col]) < 1e-12:
                return None
            aug[col], aug[pivot] = aug[pivot], aug[col]
            div = aug[col][col]
            aug[col] = [v / div for v in aug[col]]
            for r in range(n_):
                if r == col:
                    continue
                factor = aug[r][col]
                aug[r] = [aug[r][k] - factor * aug[col][k]
                          for k in range(2 * n_)]
        return [row[n_:] for row in aug]

    design = [[1.0] + row for row in features]
    fisher = [[0.0] * (n_feat + 1) for _ in range(n_feat + 1)]
    fitted = []
    for row in design:
        z = sum(b * x for b, x in zip(beta, row))
        fitted.append(1.0 / (1.0 + math.exp(-max(-50, min(50, z)))))
    for row, pred in zip(design, fitted):
        w = max(pred * (1 - pred), 1e-10)
        for i in range(n_feat + 1):
            for j in range(n_feat + 1):
                fisher[i][j] += w * row[i] * row[j]
    cov = _matrix_inverse(fisher)

    factor_stats = []
    pvals = []
    for j in range(n_feat):
        se = math.sqrt(max(cov[j + 1][j + 1], 0.0)) if cov else 0.0
        z = (beta[j + 1] / se) if se > 0 else 0.0
        pval = 2 * (1 - _norm_cdf(abs(z)))
        pvals.append(pval)
        factor_stats.append({
            'factor': feat_names[j],
            'coef': round(beta[j + 1], 4),
            'odds_ratio': round(math.exp(beta[j + 1]), 4),
            'se': round(se, 4),
            'z': round(z, 4),
            'p': round(pval, 6),
            'ci95': ([round(beta[j + 1] - 1.96 * se, 4),
                      round(beta[j + 1] + 1.96 * se, 4)] if se > 0 else None),
        })
    for stat, adj in zip(factor_stats, _bh_fdr(pvals)):
        stat['p_bh'] = round(adj, 6)
        stat['significant'] = adj < 0.05

    significant_factors = [s['factor'] for s in factor_stats if s['significant']]

    # 整体检验: H0 所有系数为0, LR ~ chi2(n_feat)
    lr_stat = max(0.0, 2 * (ll_model - ll_null))
    lr_p = _chi2_sf(lr_stat, n_feat)
    lr_test = {'lr_stat': round(lr_stat, 4), 'df': n_feat,
               'p': round(lr_p, 6), 'significant': lr_p < 0.05}

    # 解释
    top_factor = importance[0] if importance else ('无', 0, '')
    interp = f"伪R²={pseudo_r2:.3f}, 最重要因子: {top_factor[0]}({top_factor[2]})"
    if significant_factors:
        interp += f", 整体LR p={lr_p:.4f}, 显著因子: {'、'.join(significant_factors)}"
    else:
        interp += f", 整体LR p={lr_p:.4f}, BH校正后无显著因子"

    return {
        'coefficients': coefficients,
        'importance': [(name, round(imp, 4), direction) for name, imp, direction in importance],
        'pseudo_r2': round(pseudo_r2, 4),
        'sample_size': n,
        'interpretation': interp,
        'factor_stats': factor_stats,
        'lr_test': lr_test,
        'significant_factors': significant_factors,
        'n_significant': len(significant_factors),
    }


def calculate_brier_score(verified_matches):
    """Brier 分数 — Ultra 16.0 重写

    旧口径(已保留为 legacy): (预测方向概率 - 命中0/1)^2 的二分类 Brier,
    只评 argmax 方向, 忽略概率在其余两个方向的错误分配, 实测把 0.587 的真实
    误差显示成 0.2375 并误判"良好"。

    新主口径(与 bootstrap_metrics 统一): 真正的 3 分类 Brier
        BS = (1/N) Σ_i Σ_k (p_ik - o_ik)^2

    同时输出:
      - BSS (Brier Skill Score): 1 - BS/BS_ref, 基准为气候分布与均匀分布
      - Murphy 分解: BS = REL(校准误差) - RES(区分度) + UNC(不确定性)
        多分类恒等式按"每类二分解后求和"实现, UNC = Σ clim_k(1-clim_k) = BS_clim
      - HHAD(让球胜平负)同口径 Brier + BSS
    """
    DIRS = ['胜', '平', '负']
    HDIRS = ['让胜', '让平', '让负']

    def _parse(p_str, dirs=None):
        """统一严格解析 (P2-1): 复用 parse_pct_triple (0..100 且和 100±2pp), 与 calculate_rps 同口径。"""
        return parse_pct_triple(p_str)

    def _decompose(probs_list, actual_idxs, n_bins=10):
        """Murphy 分解: 对每类做二分类分解后求和 (多分类 BS = Σ 各类 BS)"""
        N = len(actual_idxs)
        clim = [actual_idxs.count(k) / N for k in range(3)]
        rel = res = unc = 0.0
        per_class = {}
        for k in range(3):
            bins = {}
            for p, ai in zip(probs_list, actual_idxs):
                b = min(int(p[k] * n_bins), n_bins - 1)
                bins.setdefault(b, []).append((p[k], 1.0 if ai == k else 0.0))
            rel_k = res_k = 0.0
            for b, items in bins.items():
                nb = len(items)
                p_bar = sum(x[0] for x in items) / nb
                o_bar = sum(x[1] for x in items) / nb
                rel_k += (nb / N) * (p_bar - o_bar) ** 2
                res_k += (nb / N) * (o_bar - clim[k]) ** 2
            unc_k = clim[k] * (1 - clim[k])
            bs_k = sum((p[k] - (1.0 if ai == k else 0.0)) ** 2
                       for p, ai in zip(probs_list, actual_idxs)) / N
            per_class[DIRS[k]] = {'brier': round(bs_k, 4),
                                  'reliability': round(rel_k, 4),
                                  'resolution': round(res_k, 4),
                                  'uncertainty': round(unc_k, 4)}
            rel += rel_k
            res += res_k
            unc += unc_k
        return {'reliability': round(rel, 4), 'resolution': round(res, 4),
                'uncertainty': round(unc, 4), 'climatology': [round(x, 4) for x in clim],
                'per_class': per_class}

    def _block(probs_list, actual_idxs):
        if not probs_list:
            return None
        N = len(probs_list)
        bs = sum(sum((p[k] - (1.0 if ai == k else 0.0)) ** 2 for k in range(3))
                 for p, ai in zip(probs_list, actual_idxs)) / N
        dec = _decompose(probs_list, actual_idxs)
        clim = dec['climatology']
        bs_clim = sum(clim[k] * (1 - clim[k]) for k in range(3))
        return {
            'brier': round(bs, 4),
            'bs_clim': round(bs_clim, 4),
            'bss_clim': round(1 - bs / bs_clim, 4) if bs_clim > 0 else None,
            'bss_uniform': round(1 - bs / (2 / 3), 4),
            'decomposition': dec,
            'n': N,
        }

    had_probs, had_actuals, binary_scores = [], [], []
    hhad_probs, hhad_actuals = [], []
    for v in verified_matches:
        p = _parse(v.get('pred_had_p', ''), DIRS)
        actual = v.get('actual_had')
        if p and actual in DIRS:
            ai = DIRS.index(actual)
            had_probs.append(p)
            had_actuals.append(ai)
            pred_dir = v.get('pred_had_dir', '')
            if pred_dir in DIRS:
                hit = 1.0 if v.get('had_hit') else 0.0
                binary_scores.append((p[DIRS.index(pred_dir)] - hit) ** 2)
        hp = _parse(v.get('pred_hhad_p', ''), HDIRS)
        hactual = v.get('actual_hhad')
        if hp and hactual in HDIRS:
            hhad_probs.append(hp)
            hhad_actuals.append(HDIRS.index(hactual))

    had = _block(had_probs, had_actuals)
    if not had:
        return {'brier': None, 'interpretation': '数据不足'}

    bss = had['bss_clim']
    if bss is None:
        interp = '基准不适用(样本实际结果单一, BSS 无定义)'
    elif bss >= 0.15:
        interp = '优秀(BSS≥0.15)'
    elif bss >= 0.05:
        interp = '良好(0.05≤BSS<0.15)'
    elif bss >= 0:
        interp = '一般(仅略优于气候基准)'
    else:
        interp = '需改进(不如气候基准)'

    hhad = _block(hhad_probs, hhad_actuals)
    dec = had['decomposition']
    return {
        'brier': had['brier'],                       # 主口径: multiclass
        'brier_multi': had['brier'],
        'brier_binary': round(sum(binary_scores) / len(binary_scores), 4) if binary_scores else None,
        'n': had['n'],
        'bs_clim': had['bs_clim'],
        'bss_clim': had['bss_clim'],
        'bss_uniform': had['bss_uniform'],
        'climatology': dec['climatology'],
        'decomposition': {'reliability': dec['reliability'],
                          'resolution': dec['resolution'],
                          'uncertainty': dec['uncertainty']},
        'per_class': dec['per_class'],
        'hhad_brier': hhad['brier'] if hhad else None,
        'hhad_bss': hhad['bss_clim'] if hhad else None,
        'hhad_decomposition': ({'reliability': hhad['decomposition']['reliability'],
                                'resolution': hhad['decomposition']['resolution'],
                                'uncertainty': hhad['decomposition']['uncertainty']} if hhad else None),
        'interpretation': interp,
    }


def metric_skill_analysis(verified_matches, market_hit=None, window=20,
                          market_model_hit=None, market_n=None):
    """四指标基准技能分 + 时间趋势 — Ultra 17.0

    覆盖 HAD命中率 / HHAD命中率 / RPS / macro-F1:
      - 基准技能分: 多数类、均匀、气候分布、市场(可选)四类基准
      - macro-F1 结构上限: 零预测类(如平)使 F1=0, 上限=(3-零预测类数)/3,
        避免把"结构上限 0.667"误读成"离满分 1.0 还差很远"
      - 时间趋势: 前后半对比 + 非重叠滚动窗口(默认20场)

    HHAD 口径说明(2026-11-12 核查):
      分母 = hhad_hit 非 None 且实际让球方向可归一化的场次, 不因 HAD 概率缺失被剔除。
      覆盖率分母 = 本批至少有一项有效 HAD/HHAD 验证数据的场次。
      受让胜/受让平/受让负 与 让胜/让平/让负 经 _norm_dir 归一化,
      仅按 '让胜/让平/让负' 字面过滤会漏掉受让盘, 得出偏低的命中率。
    """
    DIRS = ['胜', '平', '负']

    def _parse(s):
        try:
            p = [float(x.strip().rstrip('%')) / 100 for x in str(s).split('/')]
        except Exception:
            return None
        if len(p) != 3 or max(p) <= 0:
            return None
        t = sum(p)
        return [x / t for x in p]

    def _rps(p, ai):
        cp = [p[0], p[0] + p[1]]
        co = [1.0 if ai == 0 else 0.0, 1.0 if ai <= 1 else 0.0]
        return sum((a - b) ** 2 for a, b in zip(cp, co)) / 2

    def _macro_f1(cm):
        f1s = []
        for k in range(3):
            tp = cm[k][k]
            pr = sum(cm[k])
            sp = sum(cm[j][k] for j in range(3))
            prec = tp / pr if pr else 0.0
            rec = tp / sp if sp else 0.0
            f1s.append(2 * prec * rec / (prec + rec) if prec + rec else 0.0)
        return f1s

    recs = []
    for v in verified_matches:
        p = _parse(v.get('pred_had_p'))
        actual = v.get('actual_had')
        pred_dir = v.get('pred_had_dir')
        had_valid = bool(p and actual in DIRS and pred_dir in DIRS)
        hhad_hit = v.get('hhad_hit')
        hhad_ai = _norm_dir(v.get('actual_hhad'))
        hhad_valid = hhad_hit is not None and hhad_ai in DIRS
        if not had_valid and not hhad_valid:
            continue
        recs.append({
            'p': p if had_valid else None,
            'ai': DIRS.index(actual) if actual in DIRS else None,
            'pi': DIRS.index(pred_dir) if pred_dir in DIRS else None,
            'hhad_hit': hhad_hit if hhad_valid else None,
            'hhad_ai': hhad_ai,
            'date': str(v.get('verify_date') or v.get('date')
                        or v.get('matchDate') or v.get('match_date') or ''),
        })
    had_recs = [x for x in recs if x['p'] is not None]
    n = len(had_recs)
    if n < 10:
        return {'available': False, 'note': f'样本不足(n={n})'}

    def _block(items):
        had = [x for x in items if x['p'] is not None]
        m = len(had)
        if not m:
            return None
        cm = [[0] * 3 for _ in range(3)]
        for x in had:
            cm[x['pi']][x['ai']] += 1
        f1s = _macro_f1(cm)
        zero_pred = [DIRS[k] for k in range(3) if sum(cm[k]) == 0]
        hh = [x for x in items
              if x['hhad_hit'] is not None and x['hhad_ai'] in DIRS]
        hh_actuals = [x['hhad_ai'] for x in hh]
        actuals = [x['ai'] for x in had]
        maj_n = max(actuals.count(k) for k in range(3))
        clim = [actuals.count(k) / m for k in range(3)]
        rps_v = sum(_rps(x['p'], x['ai']) for x in had) / m
        clim_rps = sum(_rps(clim, x['ai']) for x in had) / m
        uni_rps = sum(_rps([1 / 3] * 3, x['ai']) for x in had) / m
        ceiling = (3 - len(zero_pred)) / 3
        return {
            'n': m,
            'had_hit_rate': round(sum(1 for x in had if x['pi'] == x['ai']) / m, 4),
            'majority_baseline': round(maj_n / m, 4),
            'hhad_n': len(hh),
            'hhad_coverage': round(len(hh) / len(items), 4),
            'hhad_hit_rate': round(sum(1 for x in hh if x['hhad_hit']) / len(hh), 4) if hh else None,
            'hhad_majority': (round(max(hh_actuals.count(k) for k in DIRS) / len(hh_actuals), 4)
                              if hh_actuals else None),
            'rps': round(rps_v, 4),
            'rpss_clim': round(1 - rps_v / clim_rps, 4) if clim_rps > 0 else None,
            'rpss_uniform': round(1 - rps_v / uni_rps, 4),
            'macro_f1': round(sum(f1s) / 3, 4),
            'per_class_f1': [round(x, 4) for x in f1s],
            'zero_pred_classes': zero_pred,
            'macro_f1_ceiling': round(ceiling, 4),
            'macro_f1_ceiling_ratio': round((sum(f1s) / 3) / ceiling, 4) if ceiling > 0 else None,
        }

    overall = _block(recs)
    # 多数类 macro-F1 基准(全猜多数类), 与 HAD 有效样本保持一致
    maj_idx = max(range(3), key=lambda k: sum(1 for x in had_recs if x['ai'] == k))
    cm_maj = [[0] * 3 for _ in range(3)]
    for x in had_recs:
        cm_maj[maj_idx][x['ai']] += 1
    maj_f1 = sum(_macro_f1(cm_maj)) / 3
    overall['macro_f1_majority_baseline'] = round(maj_f1, 4)
    overall['had_delta_majority_pp'] = round(
        (overall['had_hit_rate'] - overall['majority_baseline']) * 100, 2)
    if market_hit is not None:
        # 市场对比优先使用 McNemar 配对样本, 避免总体模型命中率与配对子样本市场命中率混比
        paired_model_hit = (market_model_hit if market_model_hit is not None
                            else overall['had_hit_rate'])
        overall['market_hit_rate'] = market_hit
        overall['market_model_hit_rate'] = paired_model_hit
        overall['market_n'] = market_n
        overall['had_delta_market_pp'] = round((paired_model_hit - market_hit) * 100, 2)
    if overall['hhad_hit_rate'] is not None and overall['hhad_majority'] is not None:
        overall['hhad_delta_majority_pp'] = round(
            (overall['hhad_hit_rate'] - overall['hhad_majority']) * 100, 2)

    # 时间趋势
    dated = [x for x in recs if x['date']]
    trend = {'available': False}
    rolling = []
    if len(dated) >= 20:
        dated.sort(key=lambda x: x['date'])
        dates = sorted(set(x['date'] for x in dated))
        split = dates[len(dates) // 2]
        first = _block([x for x in dated if x['date'] < split])
        second = _block([x for x in dated if x['date'] >= split])
        deltas = {}
        for k in ('had_hit_rate', 'hhad_hit_rate', 'rps', 'macro_f1'):
            a, b = (first or {}).get(k), (second or {}).get(k)
            if a is not None and b is not None:
                # RPS 越低越好, 其余越高越好; 无变化单独标为持平
                if k == 'rps':
                    direction = '改善' if b < a else ('退化' if b > a else '持平')
                else:
                    direction = '改善' if b > a else ('退化' if b < a else '持平')
                deltas[k] = {'first': a, 'second': b, 'delta': round(b - a, 4),
                             'direction': direction}
        trend = {'available': True, 'split_date': split,
                 'first': first, 'second': second, 'deltas': deltas}
        for i in range(0, len(dated), window):
            chunk = dated[i:i + window]
            if len(chunk) < max(10, window // 2):
                continue
            b = _block(chunk)
            if not b:
                continue
            rolling.append({'range': f'{chunk[0]["date"]}~{chunk[-1]["date"]}',
                            'n': b['n'], 'had': b['had_hit_rate'],
                            'hhad': b['hhad_hit_rate'], 'rps': b['rps'],
                            'macro_f1': b['macro_f1']})
    return {'available': True, 'n': n, 'total_n': len(recs), 'overall': overall,
            'trend': trend, 'rolling': rolling}


def _wilson_interval(hits, n, z=1.96):
    """Wilson 得分区间 — 小样本比例区间, 优于正态近似"""
    if z <= 0 or hits < 0 or hits > n:
        raise ValueError(f'Wilson 区间参数非法: hits={hits}, n={n}, z={z}')
    if n <= 0:
        return 0.0, 1.0
    p = hits / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def _num(value, default=0.0):
    """宽松转float — 兼容 '', None, '58%', '1.85'"""
    if value is None or value == '':
        return default
    try:
        number = float(str(value).strip().rstrip('%'))
    except Exception:
        return default
    return number if math.isfinite(number) else default


def _primary_market(v):
    market = str(v.get('primary_market') or v.get('pb_market') or '').strip()
    if market in ('HAD', 'HHAD'):
        return market
    option = v.get('pb_option') or v.get('primary_bet') or ''
    if isinstance(option, str):
        option = option.strip().replace(' ', '')
        if option.startswith('HHAD'):
            return 'HHAD'
        if option.startswith('HAD'):
            return 'HAD'
    return ''


def recompute_primary_hit(v):
    """按最终保存的主推市场、选项和赛果重算三态命中。"""
    market = _primary_market(v)
    if market not in ('HAD', 'HHAD'):
        return None
    option = v.get('pb_option') or v.get('primary_bet')
    if not isinstance(option, str):
        return None
    body = option.strip().replace(' ', '')
    if body.startswith('HHAD'):
        prefix = 'HHAD'
    elif body.startswith('HAD'):
        prefix = 'HAD'
    else:
        prefix = ''
    if prefix and prefix != market:
        return None
    if prefix:
        body = body[len(prefix):]
    actual = v.get('actual_hhad') if market == 'HHAD' else v.get('actual_had')
    predicted = _norm_dir(body)
    result = _norm_dir(actual)
    if predicted is None or result is None:
        return None
    return predicted == result


def _primary_odds(v):
    return _num(v.get('pb_odds'), default=None)


def primary_direction_analysis(verified_matches, min_bin=8):
    """主推方向: 覆盖率 / 命中 / 市场隐含胜率校准分箱

    主推 = 预测文件 cross_market.primary_bet。除命中率外, 以 1/赔率
    作为市场隐含胜率分箱, 对比实际命中率。ROI/Kelly/旧四档已退役。
    """
    total = len(verified_matches)
    primary_candidates = [v for v in verified_matches
                          if v.get('pb_option') or v.get('primary_bet')]
    primary = []
    pb = []
    for v in verified_matches:
        hit = recompute_primary_hit(v)
        if hit is None:
            continue
        market = _primary_market(v)
        row = dict(v)
        row['primary_hit'] = hit
        row['_pb_hit_calc'] = hit
        row['primary_market'] = market
        primary.append(row)
        pb.append(row)

    def _rate(rows, key):
        if not rows:
            return {'n': 0, 'hits': 0, 'rate': None, 'ci95': None}
        hits = sum(1 for v in rows if v.get(key))
        lo, hi = _wilson_interval(hits, len(rows))
        return {'n': len(rows), 'hits': hits, 'rate': round(hits / len(rows), 4),
                'ci95': [round(lo, 4), round(hi, 4)]}

    by_market = {}
    for market in sorted({str(v.get('primary_market') or '') for v in primary} - {''}):
        by_market[market] = _rate(
            [v for v in primary if str(v.get('primary_market') or '') == market], '_pb_hit_calc')

    # 概率校准: 市场隐含胜率分箱 vs 实际命中
    bins = [(0.0, 0.33, '<33%'), (0.33, 0.45, '33-45%'),
            (0.45, 0.60, '45-60%'), (0.60, 1.01, '≥60%')]
    calibration = []
    for low, high, label in bins:
        group = []
        for v in primary:
            odds = _primary_odds(v)
            if odds is None or odds <= 1.0:
                continue
            if low < (1.0 / odds) <= high:
                group.append(v)
        if not group:
            continue
        hits = sum(1 for v in group if v.get('_pb_hit_calc'))
        implied = sum(1.0 / _primary_odds(v) for v in group) / len(group)
        avg_odds = sum(_primary_odds(v) for v in group) / len(group)
        calibration.append({
            'bin': label, 'n': len(group), 'hits': hits,
            'actual': round(hits / len(group), 4),
            'implied': round(implied, 4),
            'avg_odds': round(avg_odds, 4),
        })

    overall_p = _rate(primary, '_pb_hit_calc')
    unresolved = len(primary_candidates) - len(primary)
    if primary:
        interp = (f"主推候选 {len(primary_candidates)}/{total} 场, "
                  f"可判定 {len(primary)} 场, 命中 {(overall_p['rate'] or 0)*100:.1f}% "
                  f"(95%CI {(overall_p['ci95'] or [0, 0])[0]*100:.0f}-"
                  f"{(overall_p['ci95'] or [0, 0])[1]*100:.0f}%)")
        if unresolved:
            interp += f"; {unresolved} 场不可判定, 不计入分母"
    else:
        interp = (f"主推候选 {len(primary_candidates)}/{total} 场, "
                  "暂无可判定赛果, 不计入命中率分母")

    return {
        'available': bool(primary_candidates),
        'n': total,
        'primary': overall_p,
        'pb': _rate(pb, '_pb_hit_calc'),
        'primary_candidates': len(primary_candidates),
        'primary_unresolved': unresolved,
        'coverage': round(len(primary) / total, 4) if total else 0.0,
        'candidate_coverage': round(len(primary_candidates) / total, 4) if total else 0.0,
        'resolved_coverage': round(len(primary) / total, 4) if total else 0.0,
        'by_market': by_market,
        'calibration': calibration,
        'interpretation': interp,
    }


def _poisson_pmf(lam, k):
    if lam <= 0:
        return 1.0 if k == 0 else 0.0
    return math.exp(-lam) * (lam ** k) / math.factorial(k)


def _poisson_nll(lam, y):
    """Poisson 负对数似然 (省略 log(y!) 常数项, 各口径可比)"""
    lam = max(0.05, lam)
    return lam - y * math.log(lam)


def xg_lambda_analysis(verified_matches, max_goal=8, *, xg_fn=None,
                       league_gf_map=None, league_home_adv=None):
    """xG/λ 质量评估 — Ultra 20.1

    对每场已验证比赛, 用赛前滚动统计 (fetch_xg_rolling_stats) 重算
    xG 口径 λ, 与真实比分比较, 输出 proper scoring 指标:
      nll  — Poisson 负对数似然 (越低越好)
      mae  — 场均 |λ-实际进球|
      bias — 场均 (λ-实际进球), 正=高估; 等于"水平偏差/2", 会掩盖主客倾斜
      rps  — 由 λ 推出的 1X2 概率与实际赛果的 Ranked Probability Score

    Ultra 20.1 口径修正 (对齐生产链路):
      λ = 中性λ × 主场优势 (engine/lambda_model.py 的 home_adv 乘除法)。
      旧口径只用中性 λ, 会稳定报出"主队低估/客队高估"的假缺口。
      同时把 bias 拆成两项:
        level_bias — 水平偏差 (总λ-总进球), 反映进球总量口径
        tilt_bias  — 倾角偏差 ((λ主-λ客)-(实际主-实际客)), 反映主客分配
      恒等式: bias_home = level/2 + tilt/2, bias_away = level/2 - tilt/2。

    同时统计 xG 数据来源: real(team_xg) vs proxy(实际进球代理), 用于
    判断"真实 xG 是否已落地"。全部计算只读, 不写库。
    """
    from engine.lambda_model import opponent_adjusted_lambdas
    if xg_fn is None or league_gf_map is None or league_home_adv is None:
        from v215_e2e import fetch_xg_rolling_stats as _default_xg
        try:
            from v215_e2e import LEAGUE_AVG_GF_MAP as _default_gf
            from v215_e2e import LEAGUE_HOME_ADV as _default_ha
        except Exception:
            _default_gf, _default_ha = {}, {}
        xg_fn = xg_fn or _default_xg
        league_gf_map = league_gf_map if league_gf_map is not None else _default_gf
        league_home_adv = league_home_adv if league_home_adv is not None else _default_ha

    acc = {'n': 0, 'nll': 0.0, 'ae': 0.0, 'bias': 0.0, 'rps': 0.0,
           'lam_h': 0.0, 'lam_a': 0.0, 'goals_h': 0, 'goals_a': 0,
           'lam_h0': 0.0, 'lam_a0': 0.0, 'bias_neutral': 0.0,
           'bias_h': 0.0, 'bias_a': 0.0, 'ha': 0.0}
    by_league = {}
    real_n = proxy_n = missing = 0
    for v in verified_matches or []:
        score = str(v.get('actual_score') or '')
        m = re.match(r'^\s*(\d+)\s*[:：-]\s*(\d+)\s*$', score)
        if not m:
            continue
        hs, as_ = int(m.group(1)), int(m.group(2))
        date = str(v.get('match_date') or v.get('verify_date') or '')
        league = str(v.get('league') or '')
        home = str(v.get('home') or '')
        away = str(v.get('away') or '')
        if not (date and home and away):
            continue
        xg_h = xg_fn(home, date, league)
        xg_a = xg_fn(away, date, league)
        if not xg_h or not xg_a:
            missing += 1
            continue
        base = league_gf_map.get(league, 1.3)
        lam_h0, lam_a0, _ = opponent_adjusted_lambdas(xg_h, xg_a, base)
        lam_h0 = max(0.05, min(lam_h0, 5.0))
        lam_a0 = max(0.05, min(lam_a0, 5.0))
        # Ultra 20.1 (口径对齐生产): 生产链路在 engine/lambda_model.py 才乘主场优势,
        # 评估若只用中性 λ, 会稳定报出"主队低估/客队高估"的假缺口 —
        # 大样本实测(1,456 场): 中性口径 bias 主 -0.175(5.2 SE)/客 +0.132,
        # 乘 HA 后收敛到 主 -0.038(1.1 SE)/客 +0.008, 即 HA 本身是校准的。
        _ha = league_home_adv.get(league, 1.15)
        lam_h = max(0.05, min(lam_h0 * _ha, 5.0))
        lam_a = max(0.05, min(lam_a0 / _ha, 5.0))
        # 1X2 概率 (独立 Poisson)
        ph = [_poisson_pmf(lam_h, k) for k in range(max_goal + 1)]
        pa = [_poisson_pmf(lam_a, k) for k in range(max_goal + 1)]
        p_h = p_d = p_a = 0.0
        for i in range(max_goal + 1):
            for j in range(max_goal + 1):
                p = ph[i] * pa[j]
                if i > j:
                    p_h += p
                elif i == j:
                    p_d += p
                else:
                    p_a += p
        tot = p_h + p_d + p_a
        p_h, p_d, p_a = p_h / tot, p_d / tot, p_a / tot
        outcome = 0 if hs > as_ else (1 if hs == as_ else 2)
        o1 = 1.0 if outcome <= 0 else 0.0
        o2 = 1.0 if outcome <= 1 else 0.0
        rps_v = ((p_h - o1) ** 2 + (p_h + p_d - o2) ** 2) / 2.0

        is_real = bool(xg_h.get('has_xg') and xg_a.get('has_xg'))
        if is_real:
            real_n += 1
        else:
            proxy_n += 1

        acc['n'] += 1
        acc['nll'] += _poisson_nll(lam_h, hs) + _poisson_nll(lam_a, as_)
        acc['ae'] += abs(lam_h - hs) + abs(lam_a - as_)
        acc['bias'] += (lam_h - hs) + (lam_a - as_)
        acc['rps'] += rps_v
        acc['lam_h'] += lam_h
        acc['lam_a'] += lam_a
        acc['lam_h0'] += lam_h0
        acc['lam_a0'] += lam_a0
        acc['bias_neutral'] += (lam_h0 - hs) + (lam_a0 - as_)
        acc['bias_h'] += lam_h - hs
        acc['bias_a'] += lam_a - as_
        acc['ha'] += _ha
        acc['goals_h'] += hs
        acc['goals_a'] += as_

        lb = by_league.setdefault(league or '未知', {'n': 0, 'nll': 0.0, 'ae': 0.0, 'rps': 0.0})
        lb['n'] += 1
        lb['nll'] += _poisson_nll(lam_h, hs) + _poisson_nll(lam_a, as_)
        lb['ae'] += abs(lam_h - hs) + abs(lam_a - as_)
        lb['rps'] += rps_v

    n = acc['n']
    if not n:
        return {'available': False, 'n': 0, 'missing': missing,
                'real_n': real_n, 'proxy_n': proxy_n,
                'note': '无可评估场次 (缺赛前球队统计或比分)'}
    out = {
        'available': True,
        'n': n,
        'nll': round(acc['nll'] / (2 * n), 6),
        'mae': round(acc['ae'] / (2 * n), 6),
        # bias = 两侧均值 = 水平偏差/2 (含主场优势的生产口径)
        'bias': round(acc['bias'] / (2 * n), 6),
        'bias_neutral': round(acc['bias_neutral'] / (2 * n), 6),
        'bias_home': round(acc['bias_h'] / n, 6),
        'bias_away': round(acc['bias_a'] / n, 6),
        'level_bias': round((acc['lam_h'] + acc['lam_a']
                             - acc['goals_h'] - acc['goals_a']) / n, 6),
        'tilt_bias': round((acc['lam_h'] - acc['lam_a']
                            - acc['goals_h'] + acc['goals_a']) / n, 6),
        'home_adv_mean': round(acc['ha'] / n, 4),
        'rps': round(acc['rps'] / n, 6),
        'lam_mean_home': round(acc['lam_h'] / n, 4),
        'lam_mean_away': round(acc['lam_a'] / n, 4),
        'lam_mean_home_neutral': round(acc['lam_h0'] / n, 4),
        'lam_mean_away_neutral': round(acc['lam_a0'] / n, 4),
        'goals_mean_home': round(acc['goals_h'] / n, 4),
        'goals_mean_away': round(acc['goals_a'] / n, 4),
        'real_n': real_n, 'proxy_n': proxy_n,
        'real_share': round(real_n / n, 4),
        'missing': missing,
        'by_league': {},
    }
    for lg, d in sorted(by_league.items(), key=lambda kv: -kv[1]['n'])[:8]:
        out['by_league'][lg] = {
            'n': d['n'],
            'nll': round(d['nll'] / (2 * d['n']), 4),
            'mae': round(d['ae'] / (2 * d['n']), 4),
            'rps': round(d['rps'] / d['n'], 4),
        }
    if real_n:
        out['note'] = f"xG 来源: 真实 {real_n} 场 / 代理 {proxy_n} 场"
    else:
        out['note'] = ('xG 全为实际进球代理 (team_xg 无数据): '
                       'overperformance/PPDA 两段修正未生效, 结果仅反映攻防口径')
    return out
