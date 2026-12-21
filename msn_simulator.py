#!/usr/bin/env python3
"""M串N 容错过关模拟器 (Ultra 6.5)

严格按竞彩官方规则:
  - 32种合法M串N组合 (不可自定义), 子注构成 C(M,k)
  - 单注奖金 = 2元 × 各场固定奖金(SP)连乘
  - 总奖金 = 中奖子注之和 × 倍数, 未中子注无奖金
  - 关数上限: 胜平负/让球8关, 总进球6关, 比分/半全场4关 (本模拟器用HAD, 8关内合法)

计算方法:
  - 每场取预测文件中的 HAD 主推方向 (SWOT融合后概率 × 官方SP)
  - 命中场数X的分布: rho=0 时用泊松二项分布DP (各场独立);
    P6 起使用等相关 probit 模型 (默认按同联赛/跨联赛实测 rho), 见 PARLAY_RHO_* 常量
  - 每个M串N组合: 中奖概率=P(X≥最小关数), 期望奖金=Σ子注 P(子注全中)×子注奖金
  - EV/ROI = 期望奖金/成本 - 1, 成本=注数×2元×倍数

用法: python msn_simulator.py <pred文件> [--top N] [--unit 2]
"""

import json
import math
import os
import re
import sys
from itertools import combinations

from engine.formatting import format_stars, stars_to_score

# ===== 竞彩官方 32 种 M串N 组合表 (JINGCAI_RULES.md) =====
# {M: {名称: [子注关数k列表]}}
def _build_combo_table():
    fixed = {
        3: {'3串3': [2, 2, 2], '3串4': [2, 2, 2, 3]},
        4: {'4串4': [3, 3, 3, 3], '4串5': [3, 3, 3, 3, 4], '4串6': [2] * 6,
            '4串11': [2] * 6 + [3] * 4 + [4]},
        5: {'5串5': [4] * 5, '5串6': [4] * 5 + [5], '5串10': [2] * 10,
            '5串16': [3] * 10 + [4] * 5 + [5], '5串20': [2] * 10 + [3] * 10,
            '5串26': [2] * 10 + [3] * 10 + [4] * 5 + [5]},
        6: {'6串6': [5] * 6, '6串7': [5] * 6 + [6], '6串15': [2] * 15,
            '6串20': [3] * 20, '6串22': [4] * 15 + [5] * 6 + [6],
            '6串35': [2] * 15 + [3] * 20, '6串42': [3] * 20 + [4] * 15 + [5] * 6 + [6],
            '6串50': [2] * 15 + [3] * 20 + [4] * 15,
            '6串57': [2] * 15 + [3] * 20 + [4] * 15 + [5] * 6 + [6]},
        7: {'7串7': [6] * 7, '7串8': [6] * 7 + [7], '7串21': [5] * 21,
            '7串35': [4] * 35, '7串120': [2] * 21 + [3] * 35 + [4] * 35 + [5] * 21 + [6] * 7 + [7]},
        8: {'8串8': [7] * 8, '8串9': [7] * 8 + [8], '8串28': [6] * 28,
            '8串56': [5] * 56, '8串70': [4] * 70,
            '8串247': [2] * 28 + [3] * 56 + [4] * 70 + [5] * 56 + [6] * 28 + [7] * 8 + [8]},
    }
    # 校验子注数 = 名称中的N
    for m, combos in fixed.items():
        for name, folds in combos.items():
            n_declared = int(name.split('串')[1])
            assert len(folds) == n_declared, f"{name} 子注数不符: {len(folds)} != {n_declared}"
    return fixed

COMBO_TABLE = _build_combo_table()

# ===== P6 (2026-11-11): 串关相关性修正 =====
# 各场命中并不独立: 同批预测存在共同冲击 (模型系统性偏差、同轮联赛环境), 且同联赛场次
# 相关性显著更高。实测 (regression.db + archive, 150 场 / 5 个比赛日, 命中残差等相关):
#   同联赛场对 0.179 (314 对) | 跨联赛场对 0.019 (2590 对) | 全样本 0.036
#   按日期聚类 bootstrap: 均值 0.043, 95%CI [0.018, 0.127], P(rho<=0)=0
# 独立假设会同时低估"全中"与"全错"的尾部概率, 使串关中奖率/EV 失真。
PARLAY_RHO_CROSS = 0.019        # 跨联赛场对
PARLAY_RHO_SAME_LEAGUE = 0.179  # 同联赛场对
PARLAY_RHO_MAX = 0.15           # 等效 rho 上限 (CI 右尾 0.127 之上取整, 防极端外推)


def _norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_ppf(p):
    """标准正态分位数 (Acklam 近似, 相对误差 <1.2e-9)"""
    if p <= 0.0:
        return -8.0
    if p >= 1.0:
        return 8.0
    a = [-3.969683028665376e+01, 2.209460984245205e+02, -2.759285104469687e+02,
         1.383577518672690e+02, -3.066479806614716e+01, 2.506628277459239e+00]
    b = [-5.447609879822406e+01, 1.615858368580409e+02, -1.556989798598866e+02,
         6.680131188771972e+01, -1.328068155288572e+01]
    c = [-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e+00,
         -2.549732539343734e+00, 4.374664141464968e+00, 2.938163982698783e+00]
    d = [7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e+00,
         3.754408661907416e+00]
    plow = 0.02425
    if p < plow:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c[0]*q+c[1])*q+c[2])*q+c[3])*q+c[4])*q+c[5]) / \
               ((((d[0]*q+d[1])*q+d[2])*q+d[3])*q+1.0)
    if p > 1.0 - plow:
        q = math.sqrt(-2.0 * math.log(1.0 - p))
        return -(((((c[0]*q+c[1])*q+c[2])*q+c[3])*q+c[4])*q+c[5]) / \
                ((((d[0]*q+d[1])*q+d[2])*q+d[3])*q+1.0)
    q = p - 0.5
    r = q * q
    return (((((a[0]*r+a[1])*r+a[2])*r+a[3])*r+a[4])*r+a[5])*q / \
           (((((b[0]*r+b[1])*r+b[2])*r+b[3])*r+b[4])*r+1.0)


def _quad_norm(n=48, span=4.5):
    """标准正态求积节点/权重 (中点法, 权重归一到 1)

    归一化保证 rho=0 时积分恒等于独立连乘 (与旧实现逐位一致), 不引入近似偏差。
    """
    h = 2.0 * span / n
    raw = []
    for i in range(n):
        x = -span + (i + 0.5) * h
        raw.append((x, math.exp(-0.5 * x * x) * h / math.sqrt(2.0 * math.pi)))
    s = sum(w for _, w in raw)
    return [(x, w / s) for x, w in raw]


_QUAD = _quad_norm()


def parlay_rho(leagues, cap=PARLAY_RHO_MAX):
    """候选串关的等效相关系数 = 全部场对 rho 的均值 (同联赛对取高值)"""
    n = len(leagues)
    if n < 2:
        return 0.0
    tot = 0.0
    for i in range(n):
        for j in range(i + 1, n):
            same = leagues[i] and leagues[i] == leagues[j]
            tot += PARLAY_RHO_SAME_LEAGUE if same else PARLAY_RHO_CROSS
    return min(tot / (n * (n - 1) / 2.0), cap)


def _cell_probs(probs, rho):
    """等相关 probit 模型: 每个"恰好命中该子集"的单元概率, 下标为命中掩码

    Z_i = sqrt(rho)·G + sqrt(1-rho)·E_i, G/E_i 独立标准正态;
    给定 G=g 时各场条件独立, 对 g 求积即得单元概率 (和为 1)。
    """
    M = len(probs)
    s0 = math.sqrt(min(max(rho, 0.0), 0.95))
    s1 = math.sqrt(1.0 - s0 * s0)
    zs = [_norm_ppf(p) for p in probs]
    cells = [0.0] * (1 << M)
    for g, w in _QUAD:
        cond = [_norm_cdf((z - s0 * g) / s1) for z in zs]
        for mask in range(1 << M):
            pr = w
            for i in range(M):
                pr *= cond[i] if mask >> i & 1 else (1.0 - cond[i])
            cells[mask] += pr
    return cells


def _superset_sums(cells, M):
    """joint[mask] = P(mask 内各场全部命中) = 所有超集单元概率之和"""
    joint = list(cells)
    for i in range(M):
        bit = 1 << i
        for mask in range(1 << M):
            if not mask & bit:
                joint[mask] += joint[mask | bit]
    return joint


def poisson_binomial_probs(probs, rho=0.0):
    """命中场数X的分布 [P(X=0)..P(X=M)]

    rho=0: 各场独立 (泊松二项 DP, 原实现)
    rho>0: 等相关 probit 模型 (P6) — 尾部概率变厚, 中间概率变薄
    """
    if rho > 0:
        cells = _cell_probs(list(probs), rho)
        dist = [0.0] * (len(probs) + 1)
        for mask, pc in enumerate(cells):
            dist[bin(mask).count('1')] += pc
        return dist
    dist = [1.0]
    for p in probs:
        new = [0.0] * (len(dist) + 1)
        for i, d in enumerate(dist):
            new[i] += d * (1 - p)
            new[i + 1] += d * p
        dist = new
    return dist


def _extract_market_bet(r, key, meta, market):
    """从单场比赛提取 HAD 或 HHAD 主推

    market: 'HAD' 或 'HHAD'
    返回 bet dict 或 None
    """
    md = r.get(market, {})
    if not md.get('dir') or not md.get('odds'):
        return None
    # Ultra 7.10: HAD未开盘时跳过
    if market == 'HAD' and md.get('had_open') is False:
        return None
    m = re.findall(r'(\d+(?:\.\d+)?)%', md.get('p', ''))
    if len(m) != 3:
        return None
    # HAD dir: 胜/平/负, HHAD dir: 让胜/让平/让负 → 统一映射
    raw_dir = md['dir']
    dir_map = {'胜': 0, '平': 1, '负': 2,
               '让胜': 0, '让平': 1, '让负': 2}
    idx = dir_map.get(raw_dir)
    if idx is None:
        return None
    # Ultra 9.0: 提取EV(期望值)用于市场选择
    ev = r.get('kelly', {}).get(market, {}).get('ev')
    bet = {
        'key': key,
        'home': meta.get('home', ''),
        'away': meta.get('away', ''),
        'league': meta.get('league', ''),
        'dir': raw_dir,
        'prob': float(m[idx]) / 100.0,
        'odds': float(md['odds']),
        'conf': md.get('conf'),
        'market': market,
        'ev_pct': float(ev) if ev is not None else None,
    }
    if market == 'HHAD':
        bet['handicap'] = md.get('handicap', 0)
    return bet


def extract_had_bets(pred_file):
    """从预测文件提取每场最优主推 (HAD/HHAD 取命中率更高者, Ultra 11.33)

    竞彩规则: 胜平负/让球胜平负均可串关最多8关, 不可同场混玩法。
    本函数对每场比赛比较 HAD 和 HHAD 主推概率, 取命中率更高者参与串关。
    命中率(模型概率)第一优先, EV仅作展示参考 (用户铁律, Ultra 11.23/11.24)。
    """
    with open(pred_file, 'r', encoding='utf-8') as f:
        data = json.load(f)
    bets = []
    for key, r in data.get('results', {}).items():
        meta = data.get('meta', {}).get(key, {})
        had_bet = _extract_market_bet(r, key, meta, 'HAD')
        hhad_bet = _extract_market_bet(r, key, meta, 'HHAD')
        # Ultra 11.33: 按命中率(prob)选市场, EV仅作标注 (ERR-20260810-009)
        # 铁律: "命中率第一优先, EV仅参考" — 选场方向必须看概率, 不看EV
        if hhad_bet and (not had_bet or hhad_bet['prob'] > had_bet['prob']):
            bets.append(hhad_bet)
        elif had_bet:
            bets.append(had_bet)
    return bets


def simulate_combo(bets, folds, unit=2.0, rho=0.0):
    """模拟一个M串N组合

    bets: 每场的 {prob, odds}
    folds: 子注关数列表 (如 [2,2,2,3])
    rho: 等效相关系数 (P6); 0 = 各场独立 (原行为, 逐位不变)
    返回: dict(注数/成本/中奖概率/期望奖金/期望盈利/ROI/保底回收分布)
    """
    M = len(bets)
    probs = [b['prob'] for b in bets]
    odds = [b['odds'] for b in bets]
    joint = None
    if rho > 0:
        cells = _cell_probs(probs, rho)
        joint = _superset_sums(cells, M)
        dist = [0.0] * (M + 1)
        for mask, pc in enumerate(cells):
            dist[bin(mask).count('1')] += pc
    else:
        dist = poisson_binomial_probs(probs)  # P(X=x)

    n_bets = len(folds)
    cost = n_bets * unit

    # 期望奖金: 枚举每个子注 (fold k -> C(M,k) 个组合)
    exp_return = 0.0
    for k in set(folds):
        # combinations(range(M), k) 已枚举全部 C(M,k) 个子注, 与组合表注数一致, 无需再乘
        for idxs in combinations(range(M), k):
            p_sub = 1.0
            o_sub = 1.0
            for i in idxs:
                p_sub *= probs[i]
                o_sub *= odds[i]
            if joint is not None:
                p_sub = joint[sum(1 << i for i in idxs)]
            exp_return += p_sub * o_sub * unit

    min_fold = min(folds)
    p_any_win = sum(dist[x] for x in range(min_fold, M + 1))

    # 期望回收 (含未中小于min_fold时=0): exp_return已含全部子注期望
    roi = exp_return / cost - 1.0 if cost > 0 else 0.0

    return {
        'n_bets': n_bets,
        'cost': cost,
        'min_fold': min_fold,
        'p_any_win': p_any_win,
        'exp_return': exp_return,
        'exp_profit': exp_return - cost,
        'roi': roi,
        'dist': dist,
        'rho': rho,
    }


def main():
    # 解析 --top N 参数, 并剔除所有 -- 开头的参数, 剩下的才是预测文件
    # 修复: top_n 原解析后被忽略(死参数); 现在真正用于限制场次, 上限8关
    top_n = 8
    positional = []
    argv = sys.argv[1:]
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == '--top' and i + 1 < len(argv):
            try:
                top_n = max(3, min(8, int(argv[i + 1])))
            except ValueError:
                pass
            i += 2
            continue
        if not a.startswith('--'):
            positional.append(a)
        i += 1
    pred_file = positional[0] if positional else None
    if not pred_file or not os.path.exists(pred_file):
        print("用法: python msn_simulator.py <pred文件> [--top N]")
        return

    bets = extract_had_bets(pred_file)
    M = len(bets)
    print(f"场次: {M}场 (HAD/HHAD最优主推, 概率=SWOT融合后, SP=官方固定奖金)")
    for b in bets:
        mkt = b.get('market', 'HAD')
        hc = f" 让{b['handicap']}" if 'handicap' in b else ''
        conf = format_stars(stars_to_score(b.get('conf'))) or '星级缺失'
        print(f"  {b['key']} {b['home']} vs {b['away']} | [{mkt}]{hc} {b['dir']}@{b['odds']} P={b['prob']:.0%} {conf}")

    if M < 3:
        print("场次不足3场, M串N至少需3场")
        return
    if M > top_n:
        print(f"⚠️ {M}场超过{top_n}场上限, 取概率前{top_n}场")
        bets = sorted(bets, key=lambda b: b['prob'], reverse=True)[:top_n]
        M = top_n

    combos = COMBO_TABLE.get(M, {})
    leagues = [b.get('league', '') for b in bets]
    rho = parlay_rho(leagues)
    n_pairs = M * (M - 1) // 2
    n_same = sum(1 for i in range(M) for j in range(i + 1, M)
                 if leagues[i] and leagues[i] == leagues[j])
    print(f"\n{'=' * 84}")
    print(f"相关性修正: rho={rho:.3f} (同联赛 {n_same}/{n_pairs} 对; "
          f"独立假设会低估全中/全错尾部)")
    print(f"{'过关方式':<7}{'注数':>4}{'成本':>5}   {'中奖概率 独立→修正':<20}{'期望盈亏 独立→修正':<20}{'ROI 独立→修正'}")
    print(f"{'=' * 84}")

    rows = []
    # M串1 基线
    rows.append((f'{M}串1', simulate_combo(bets, [M]), simulate_combo(bets, [M], rho=rho)))
    for name, folds in combos.items():
        rows.append((name, simulate_combo(bets, folds), simulate_combo(bets, folds, rho=rho)))

    # 按修正后ROI排序输出
    rows.sort(key=lambda x: x[2]['roi'], reverse=True)
    for name, r, c in rows:
        print(f"{name:<7}{r['n_bets']:>4}{r['cost']:>5.0f}   "
              f"{r['p_any_win']:>7.1%}→{c['p_any_win']:<11.1%}"
              f"{r['exp_profit']:>+8.1f}→{c['exp_profit']:<+11.1f}"
              f"{r['roi']:>+7.1%}→{c['roi']:<+7.1%}")

    print(f"{'=' * 84}")
    # 命中场数分布
    dist = poisson_binomial_probs([b['prob'] for b in bets], rho=rho)
    print("命中场数分布(相关性修正): " + ' '.join(f"{x}场:{dist[x]:.0%}" for x in range(M + 1)))

    best_roi = rows[0]
    best_hit = max(rows, key=lambda x: x[2]['p_any_win'])
    print(f"\n按目标选择 (以修正值为准):")
    print(f"  最高ROI:   {best_roi[0]} | 中奖概率{best_roi[2]['p_any_win']:.0%} | 期望盈亏{best_roi[2]['exp_profit']:+.1f}元 | ROI{best_roi[2]['roi']:+.1%}")
    print(f"  最高命中率: {best_hit[0]} | 中奖概率{best_hit[2]['p_any_win']:.0%} | 期望盈亏{best_hit[2]['exp_profit']:+.1f}元 | ROI{best_hit[2]['roi']:+.1%}")
    print(f"  均衡(容错1): 选 {M}串{M+1} 或 {M}串{M} (错1场仍保大部分奖金)")
    print("注: EV线性原理下各组合ROI接近, 选择本质是[命中率 vs 单注奖金]的权衡;")
    print("    期望值为模型概率下的长期均值, 实际奖金以出票时刻SP为准")


if __name__ == '__main__':
    main()
