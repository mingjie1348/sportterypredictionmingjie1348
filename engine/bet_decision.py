# -*- coding: utf-8 -*-
"""engine.bet_decision — 模拟投注口径的唯一来源 (方案 B)

口径与原 v215_simulate.py 完全一致, 本模块只是把它抽出来供 simulate 与 guide 共用:
  - 选场: 星级择优。横向比较 primary_bet 与 HHAD 方向的置信度, 取高者;
          最低 ★★ 才考虑, 赔率缺失/≤1.0 的场次直接不入注
  - 方向: primary_bet(概率≥30% 且置信度不低于 HHAD 半星) > HHAD 方向 > HAD 方向
  - 串数: 由选中场次的最低星级决定 (全5★→5串1, ≥4★→4串1, ≥3★→3串1, 否则2串1,
          上限 5 场)
  - 金额: 每注固定 20 元 (体彩每注 2 元 × 10 倍)
  - 官方单关: betting_single=True 且 ★★★★+ 的场次可单场投注, 每场 20 元 (最多 2 场)
  - 容错串关: 3场≥★★★½→3串4 / 4场≥★★★★→4串5 / 5场≥★★★★½→5串6,
             命中第一条即止 (容1错)
  - 缺失处理: 赔率/概率/星级取不到时一律 None, 该场不入注, 不用固定值兜底
  - 风险画像: 每票附 rho / p_win / ev / roi (模型自评, 不影响选场与出票优先级)
  - 敞口上限: 每日总投入 300 元、高赔玩法合计 100 元; 先砍高赔、再砍容错

60/30/10 三票方案已停用: 常量与校验仍保留在 domain/rules.py 不动, 但本模块不再产出
三票(稳胆/平衡/高命中), 注单结构回到「单关 + 主串 + 容错串」。

票内去重 (通用规则): 容错串会剔除其中的「全串注」(size == 场数), 即 4串5 → 4串4
(4注3串1)、3串4 → 3串3、5串6 → 5串5, 避免与主串 M串1 重复投同一组合;
bet_type 按剔除后的实际结构命名, 结算仍可直接按 M串N 表解析。
"""

import re
from math import comb
from itertools import combinations

from msn_simulator import parlay_rho, simulate_combo

# 体彩每注金额与倍数 (原 v215_simulate 同值)
BET_UNIT = 2
STAKE = 20
MULTIPLIER = STAKE // BET_UNIT

# 星级→数值 (用于排序和串关决策)
STAR_SCORE = {
    '★★★★★': 5.0, '★★★★½': 4.5, '★★★★': 4.0, '★★★½': 3.5,
    '★★★': 3.0, '★★½': 2.5, '★★': 2.0, '★½': 1.5, '★': 1.0,
}

# M串N 容错串关表: 每种玩法 = 若干"关数"的组合, 注数 = Σ C(M, size)
PARLAY_FOLDS = {
    2: {'2串1': [2]},
    3: {'3串1': [3], '3串3': [2], '3串4': [2, 3]},
    4: {'4串1': [4], '4串4': [3], '4串5': [3, 4], '4串6': [2], '4串11': [2, 3, 4]},
    5: {'5串1': [5], '5串5': [4], '5串6': [4, 5], '5串10': [2],
        '5串16': [3, 4, 5], '5串20': [2, 3], '5串26': [2, 3, 4, 5]},
}

# 容错串关触发规则: (场数, 最低星级) → 玩法
COVERAGE_RULES = [
    (5, 4.5, '5串6'),   # 5场全★★★★½+: 5个4串1 + 1个5串1, 容1错
    (4, 4.0, '4串5'),   # 4场全★★★★+:  4个3串1 + 1个4串1, 容1错
    (3, 3.5, '3串4'),   # 3场全★★★½+:  3个2串1 + 1个3串1, 容1错
]

MAX_LEGS = 5        # 主串最多取前 5 场
MIN_STAR = 2.0      # 最低 ★★ 才考虑
SINGLE_MIN_STAR = 4.0   # 官方单关最低 ★★★★
SINGLE_MAX = 2      # 单关最多 2 场
DAILY_STAKE_LIMIT = 300     # 每日总投入上限 (元)
SPECIAL_STAKE_LIMIT = 100   # 每日高赔玩法合计投入上限 (元)


def _f(v):
    """转 float; 缺失/非法/非正数一律 None (不做固定值兜底)"""
    try:
        f = float(v)
        return f if f > 0 else None
    except (TypeError, ValueError):
        return None


def _direction_prob(market_data, bet_dir):
    """从 HAD/HHAD 的三项概率文本中取所选方向, 返回百分数"""
    values = re.findall(r'(\d+(?:\.\d+)?)\s*%', (market_data or {}).get('p', ''))
    idx = {'胜': 0, '平': 1, '负': 2,
           '让胜': 0, '让平': 1, '让负': 2,
           '受让胜': 0, '受让平': 1, '受让负': 2}.get(bet_dir)
    if idx is None or len(values) != 3:
        return None
    return float(values[idx])


def stars_to_score(stars_str):
    """星级字符串转数值; 未知/缺失星级返回 None"""
    return STAR_SCORE.get(stars_str)


def _gate_score(score):
    """星级门控比较用: 缺失星级按 0 参与比较 (仅内部判定, 不写回任何输出字段)"""
    return score if score is not None else 0.0


def parlay_bets_count(bet_type, m):
    """M串N 的注数 = Σ C(M, size)"""
    folds = PARLAY_FOLDS.get(m, {}).get(bet_type)
    if not folds:
        return 0
    return sum(comb(m, s) for s in folds)


def decide_max_legs(matches):
    """根据选中场次的最低置信度决定最大串数

    全部 ★★★★★ → 最多5串1
    全部 ★★★★+ → 最多4串1
    全部 ★★★+  → 最多3串1
    其他        → 2串1
    """
    if not matches:
        return 2
    min_score = min(_gate_score(m.get('star_score')) for m in matches)
    if min_score >= 5.0:
        return min(5, len(matches))
    if min_score >= 4.0:
        return min(4, len(matches))
    if min_score >= 3.0:
        return min(3, len(matches))
    return 2


def _strip_market(option):
    """'HHAD让胜' → '让胜'; 'HAD胜' → '胜'; 去掉'双选'标记"""
    if option.startswith('HHAD'):
        return option[4:].replace('双选', '')
    if option.startswith('HAD'):
        return option[3:].replace('双选', '')
    return option.replace('双选', '')


def build_candidates(results, meta):
    """星级择优选场: 返回按置信度降序的候选注单场次

    每场字段: key/home/away/league/match_date/match_time/betting_single/
             market/option/bet_dir/odds/conf/star_score
    赔率缺失(≤1.0)或星级低于 ★★ 的场次不入候选。
    """
    candidates = []
    for key, r in (results or {}).items():
        r = r or {}
        m = (meta or {}).get(key, {}) or {}
        had = r.get('HAD') or {}
        hhad = r.get('HHAD') or {}
        cm = r.get('cross_market') or {}

        # 1. primary_bet vs HHAD 方向: 比较置信度取高者
        pb = cm.get('primary_bet') or {}
        pb_prob = _f(pb.get('prob'))
        pb_odds = _f(pb.get('odds'))
        pb_option = pb.get('option') or ''

        hhad_dir = hhad.get('dir') or ''
        hhad_odds = _f(hhad.get('odds'))
        hhad_conf = hhad.get('conf') or ''
        hhad_score = _gate_score(stars_to_score(hhad_conf))

        if pb_option and pb_odds:
            pb_conf = hhad_conf if '让' in pb_option else (had.get('conf') or '')
            pb_score = _gate_score(stars_to_score(pb_conf))
        else:
            pb_score = 0.0

        use_primary = bool(pb_option and pb_odds and pb_prob is not None
                           and pb_prob >= 30 and pb_score >= hhad_score - 0.5)

        if use_primary:
            option = pb_option
            odds = pb_odds
            market = 'HHAD' if option.startswith('HHAD') else 'HAD'
            conf = pb_conf
            bet_dir = _strip_market(option)
            prob = pb_prob
        else:
            # 回退: 取 HHAD 方向 (通常置信度更高), 缺失再回退 HAD 方向
            option = f'HHAD{hhad_dir}'
            odds = hhad_odds
            conf = hhad_conf
            market = 'HHAD'
            bet_dir = hhad_dir
            prob = _direction_prob(hhad, bet_dir)
            if not bet_dir or not odds:
                option = f"HAD{had.get('dir') or ''}"
                odds = _f(had.get('odds'))
                conf = had.get('conf') or ''
                market = 'HAD'
                bet_dir = had.get('dir') or ''
                prob = _direction_prob(had, bet_dir)

        if not bet_dir or odds is None or odds <= 1.0:
            continue

        star_score = stars_to_score(conf)
        if star_score is None or star_score < MIN_STAR:
            continue

        candidates.append({
            'key': key,
            'home': m.get('home', ''),
            'away': m.get('away', ''),
            'league': m.get('league', ''),
            'match_date': m.get('match_date', ''),
            'match_time': m.get('match_time', ''),
            'betting_single': bool(m.get('betting_single', False)),
            'market': market,
            'option': option,
            'bet_dir': bet_dir,
            'odds': odds,
            'conf': conf,
            'prob': prob,
            'star_score': star_score,
        })

    candidates.sort(key=lambda x: x['star_score'], reverse=True)
    return candidates


def _mk_legs(selected):
    return [{
        'key': s['key'], 'home': s['home'], 'away': s['away'], 'league': s['league'],
        'market': s['market'], 'option': s['option'], 'bet_dir': s['bet_dir'],
        'odds': s['odds'], 'conf': s['conf'], 'prob': s.get('prob'),
    } for s in selected]


def build_single_bet(candidate):
    """官方单关场次的单场投注 (betting_single=True 且 ★★★★+)"""
    return {
        'legs': 1,
        'bet_type': '单关',
        'n_bets': 1,
        'stake': STAKE,
        'multiplier': MULTIPLIER,
        'total_odds': candidate['odds'],
        'potential_payout': round(BET_UNIT * candidate['odds'] * MULTIPLIER, 2),
        'matches': _mk_legs([candidate]),
    }


def build_main_parlay(candidates):
    """主串关 (M串1): 取置信度最高 5 场, 由最低星级决定串数

    场次不足 2 场时返回 None (无法构建串关)。
    """
    if len(candidates) < 2:
        return None

    pool = candidates[:MAX_LEGS]
    max_legs = decide_max_legs(pool)
    selected = pool[:max_legs]

    total_odds = 1.0
    for s in selected:
        total_odds *= s['odds']

    return {
        'legs': len(selected),
        'bet_type': f'{len(selected)}串1',
        'n_bets': 1,
        'stake': STAKE,
        'multiplier': MULTIPLIER,
        'total_odds': round(total_odds, 4),
        'potential_payout': round(BET_UNIT * total_odds * MULTIPLIER, 2),
        'matches': _mk_legs(selected),
    }


def build_coverage_parlay(selected, bet_type, keep_full=False):
    """构建 M串N 容错串关 (容1错: 错1场仍有奖金)

    票内去重 (通用): 剔除「全串注」(size == 场数)。该注与主串 M串1 完全重合,
    若保留等于同一组合被投两次。剔除后按剩余关数重新命名 (4串5→4串4,
    3串4→3串3, 5串6→5串5), 结算仍可按 M串N 表解析。
    keep_full=True: 保留全串注 (P-46 — 主串 4串1 被去除时使用, 票内无重复)。
    注数 = Σ C(M, size); 每注 2元×10倍=20元; 总投入 = 20×注数
    潜在奖金按全中计算 (各关奖金之和)
    """
    m = len(selected)
    all_folds = PARLAY_FOLDS.get(m, {}).get(bet_type)
    if not all_folds:
        return None
    if keep_full:
        folds = all_folds
    else:
        # 通用去重: 去掉 size == m 的全串注 (与主串重合的那一注)
        folds = [size for size in all_folds if size < m]
    if not folds:
        return None
    n_bets = sum(comb(m, size) for size in folds)
    if n_bets <= 0:
        return None
    if keep_full:
        kept_type = bet_type
    else:
        # 标注改为剔除后的实际结构, 不沿用原 M串N 名称
        kept_type = next((name for name, sizes in PARLAY_FOLDS[m].items() if sizes == folds),
                         f'{m}串{n_bets}')
    total_odds = 1.0
    for s in selected:
        total_odds *= s['odds']
    max_payout = 0.0
    for size in folds:
        for combo in combinations(selected, size):
            co = 1.0
            for s in combo:
                co *= s['odds']
            max_payout += BET_UNIT * co * MULTIPLIER
    return {
        'legs': m,
        'bet_type': kept_type,
        # keep_full 时未做剔除, 不标 orig (展示层的"剔除重合注"文案据此判断)
        'orig_bet_type': None if keep_full else bet_type,
        'n_bets': n_bets,
        'stake': STAKE * n_bets,
        'multiplier': MULTIPLIER,
        'total_odds': round(total_odds, 4),
        'potential_payout': round(max_payout, 2),
        'matches': _mk_legs(selected),
    }


# P-45: 高赔玩法 4串5 容错串 (总进球/半全场/比分) — 每场取该玩法 top1 选项
# (pool_key, 展示名, top1概率下限%) — 概率过低的高赔玩法不设星级门槛, 用概率下限过滤
SPECIAL_POOLS = (
    ('ttg', '总进球', 15.0),
    ('hafu', '半全场', 30.0),
    ('crs', '比分', 6.0),
)


def build_special_parlays(results, meta=None):
    """高赔玩法 4串5 容错串: 总进球/半全场/比分各出一张

    每场取 sporttery_pools 中该玩法 prob 最高的选项, 按 prob 降序取前 4 场。
    结构 = 4注3串1 + 1注4串1 (容1错)。这三个玩法没有对应主串,
    故全串注保留 (与 HAD/HHAD 容错串的票内去重不同), 共 5 注。
    候选不足 4 场的玩法不出票。
    """
    bets = []
    meta = meta or {}
    for pool_key, label, min_prob in SPECIAL_POOLS:
        legs = []
        for key, r in (results or {}).items():
            r = r or {}
            pool = (r.get('sporttery_pools') or {}).get(pool_key) or []
            if not pool:
                continue
            top = max(pool, key=lambda o: _f(o.get('prob')) or 0.0)
            prob = _f(top.get('prob'))
            odds = _f(top.get('odds'))
            if prob is None or prob < min_prob or not odds or odds <= 1.0:
                continue
            m = meta.get(key, {}) or {}
            legs.append({
                'key': key, 'home': m.get('home', ''), 'away': m.get('away', ''),
                'league': m.get('league', ''),
                'market': label, 'option': top.get('option', ''),
                'bet_dir': top.get('option', ''),
                'odds': odds, 'conf': f"{prob:.1f}%", 'prob': prob,
            })
        if len(legs) < 4:
            continue
        legs.sort(key=lambda x: x['prob'], reverse=True)
        sel = legs[:4]
        # 4串5: 4注3串1 + 1注4串1, 每注 2元×10倍
        max_payout = 0.0
        for size in (3, 4):
            for combo in combinations(sel, size):
                co = 1.0
                for s in combo:
                    co *= s['odds']
                max_payout += BET_UNIT * co * MULTIPLIER
        total_odds = 1.0
        for s in sel:
            total_odds *= s['odds']
        bet = {
            'legs': 4,
            'bet_type': '4串5',
            'n_bets': 5,
            'stake': STAKE * 5,
            'multiplier': MULTIPLIER,
            'total_odds': round(total_odds, 2),
            'potential_payout': round(max_payout, 2),
            'matches': _mk_legs(sel),
            'kind': 'special',
            'special_market': label,
        }
        bets.append(bet)
    return bets


def add_risk_profile(bet):
    """附加模型自评风险画像: rho / p_win(%) / ev(元) / roi(%)

    p_win 对串关表示“任一子注中奖”概率, 不等于盈利概率; EV/ROI 仅用于风险展示,
    不参与选场或出票优先级。概率缺失时保留 None, 不用固定值兜底。
    """
    legs = bet.get('matches') or []
    rho = parlay_rho([leg.get('league', '') for leg in legs])
    bet['rho'] = round(rho, 3)
    probs = []
    for leg in legs:
        try:
            p = float(leg.get('prob')) / 100.0
        except (TypeError, ValueError):
            p = None
        if p is not None and not 0.0 <= p <= 1.0:
            p = None
        probs.append(p)

    sizes = [1] if bet.get('bet_type') == '单关' else \
        PARLAY_FOLDS.get(len(legs), {}).get(bet.get('bet_type'))
    stake = _f(bet.get('stake'))
    multiplier = _f(bet.get('multiplier'))
    if not legs or any(p is None for p in probs) or not sizes or not stake or not multiplier:
        bet['p_win'] = bet['ev'] = bet['roi'] = None
        return bet

    # simulate_combo 的 folds 必须逐个子注展开, 不能只传关数种类。
    folds = [size for size in sizes for _ in range(comb(len(legs), size))]
    sim = simulate_combo(
        [{'prob': p, 'odds': leg['odds']} for p, leg in zip(probs, legs)],
        folds, unit=BET_UNIT, rho=rho,
    )
    ev = sim['exp_return'] * multiplier - stake
    bet['p_win'] = round(sim['p_any_win'] * 100.0, 1)
    bet['ev'] = round(ev, 1)
    bet['roi'] = round(ev / stake * 100.0, 1)
    return bet


def apply_exposure_limits(bets):
    """执行每日敞口上限: 先砍高赔票, 再砍容错串; 单关与主串不动"""
    limited = []
    special_stake = 0.0
    for bet in bets:
        if bet.get('kind') == 'special':
            if special_stake + bet['stake'] > SPECIAL_STAKE_LIMIT:
                continue
            special_stake += bet['stake']
        limited.append(bet)

    while sum(bet['stake'] for bet in limited) > DAILY_STAKE_LIMIT:
        # 从后往前移除, 保留各票种原有优先顺序。
        idx = next((i for i in range(len(limited) - 1, -1, -1)
                    if limited[i].get('kind') == 'special'), None)
        if idx is None:
            idx = next((i for i in range(len(limited) - 1, -1, -1)
                        if limited[i].get('kind') == 'coverage'), None)
        if idx is None:
            break
        limited.pop(idx)
    return limited


def build_all_bets(candidates, results=None, meta=None):
    """唯一注单编排: 官方单关 → 主串 → 容错串

    返回 list[dict], 每项含 kind('single'|'main'|'coverage'|'special') 供展示层区分;
    其余字段与 sim_bets 落库字段一致 (bet_type/legs/stake/multiplier/total_odds/
    potential_payout/matches), 另加 n_bets(注数)及模型自评风险画像。
    容错串关按 COVERAGE_RULES 顺序命中第一条即止 (与原 v215_simulate 一致)。
    最后执行每日总投入/高赔玩法敞口上限, 被裁减的注单不落库、不展示。
    """
    bets = []

    singles = [c for c in candidates
               if c.get('betting_single') and c['star_score'] >= SINGLE_MIN_STAR]
    for c in singles[:SINGLE_MAX]:
        bet = build_single_bet(c)
        bet['kind'] = 'single'
        bets.append(bet)

    main = build_main_parlay(candidates)
    if main is None:
        return [add_risk_profile(bet) for bet in apply_exposure_limits(bets)]
    main['kind'] = 'main'

    legs = main['legs']
    # P-46: 主串为 4串1 且 4 场容错触发时, 不再单独出 4串1 主串票;
    #       容错串恢复完整 4串5 (保留全串注 — 主串已去除, 不存在重复投注),
    #       总投入不变 (4串1=20元 + 4串4=80元 → 4串5=100元)。
    #       并标注 merged_main: 展示层合并显示为一张「主串+容错 4串5」。
    # P-47: 3串1 无条件不再单独出票 — 容错(3串4)触发时按 P-46 同规则合并,
    #       不触发时主串直接为空 (3串1 赔率偏低且容错串已覆盖其投注价值)。
    drop_main = False
    _no_3x1 = (main['bet_type'] == '3串1')
    cov_bet = None
    for need_legs, need_star, cov_type in COVERAGE_RULES:
        if legs < need_legs:
            continue
        sample = candidates[:need_legs]
        if not sample:
            continue
        min_star = min(_gate_score(m.get('star_score')) for m in sample)
        if min_star >= need_star:
            _keep_full = (main['bet_type'] == f'{need_legs}串1' and need_legs in (3, 4))
            cov_bet = build_coverage_parlay(sample, cov_type, keep_full=_keep_full)
            if cov_bet:
                cov_bet['kind'] = 'coverage'
                drop_main = _keep_full
                if _keep_full:
                    cov_bet['merged_main'] = True
                    cov_bet['merged_main_type'] = main['bet_type']
            break

    if not drop_main and not _no_3x1:
        bets.append(main)
    if cov_bet:
        bets.append(cov_bet)

    # P-45: 高赔玩法 4串5 (总进球/半全场/比分), 与 HAD/HHAD 注单独立
    if results:
        bets.extend(build_special_parlays(results, meta))

    return [add_risk_profile(bet) for bet in apply_exposure_limits(bets)]
