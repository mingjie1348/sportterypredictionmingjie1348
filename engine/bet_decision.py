# -*- coding: utf-8 -*-
"""engine.bet_decision — 模拟投注口径的唯一来源 (方案 B)

口径与原 v215_simulate.py 完全一致, 本模块只是把它抽出来供 simulate 与 guide 共用:
  - 选场: 星级择优。横向比较 primary_bet 与 HHAD 方向的置信度, 取高者;
          最低 ★★ 才考虑, 赔率缺失/≤1.0 的场次直接不入注
  - 方向: primary_bet(概率≥30% 且置信度不低于 HHAD 半星) > HHAD 方向 > HAD 方向
  - 串数: 由选中场次的最低星级决定 (全5★→5串1, ≥4★→4串1, ≥3★→3串1, 否则2串1,
          上限 5 场)
  - 官方单关: betting_single=True 且 ★★★★+ 的场次可单场投注 (最多 2 场)
  - 容错串关: 3场≥★★★½→3串4 / 4场≥★★★★→4串5 / 5场≥★★★★½→5串6,
             命中第一条即止 (容1错)
  - 缺失处理: 赔率/概率/星级取不到时一律 None, 该场不入注, 不用固定值兜底
  - 风险画像: 每票附 rho / p_win / ev / roi
    ev 为固定 1 单位/注的期望盈亏(不是金额), roi 为百分比; 两者均不依赖资金配置
  - 金额: 本模块只生成注单结构, 金额字段保持 None; 模拟层默认每注100元

星级口径 (重要, 不混读):
  build_candidates 直接读结果里的 conf 字符串 —— 对已落盘的预测文件,
  HAD.conf 是 SWOT 融合后 (post_swot), HHAD.conf 是 SWOT 融合前 (pre_swot);
  对生产运行内存中的同一份结果 (Phase 5 之前), 两者都是 pre_swot。
  因此同一场在"预测时点内存"与"落盘文件"上可能选中不同候选, 这是口径差,
  不是随机差异。归档时记录运行的 ticket_caliber: 生产内存归档 pre_swot,
  常规文件归档 mixed (HAD post_swot + HHAD pre_swot), 无法判定 unknown;
  与生产归档 (pre_swot) 口径不同的票单不可直接对比。
  pred_snapshots.stars/probs 只记录 SWOT 前 (pre_swot), 不参与本模块选场;
  其 probs_caliber 与 stars_caliber 独立标注, 同行可能不同时点。

资金与注额由模拟层配置 (默认每注100元), 不影响选场/方向/串关结构。

票内去重 (通用规则): 容错串会剔除其中的「全串注」(size == 场数), 即 4串5 → 4串4
(4注3串1)、3串4 → 3串3、5串6 → 5串5, 避免与主串 M串1 重复投同一组合;
bet_type 按剔除后的实际结构命名, 结算仍可直接按 M串N 表解析。
"""

import re
from math import comb

from engine.formatting import STAR_SCORE as STAR_SCORE, stars_to_score
from msn_simulator import parlay_rho, simulate_combo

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


def _meets_relative_star_gate(score, reference):
    if score is None:
        return False
    return reference is None or score >= reference - 0.5


def decide_max_legs(matches):
    """根据选中场次的最低置信度决定最大串数

    全部 ★★★★★ → 最多5串1
    全部 ★★★★+ → 最多4串1
    全部 ★★★+  → 最多3串1
    其他        → 2串1
    """
    if not matches:
        return 2
    scores = [m.get('star_score') for m in matches]
    if any(score is None for score in scores):
        return 2
    min_score = min(scores)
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
        # 未开盘 HAD 的 dir/conf/odds 只是缺省锚展示值, 不能作为投注方向
        _had_closed = had.get('had_open') is False

        # 1. primary_bet vs HHAD 方向: 比较置信度取高者
        pb = cm.get('primary_bet') or {}
        pb_prob = _f(pb.get('prob'))
        pb_odds = _f(pb.get('odds'))
        pb_option = pb.get('option') or ''

        hhad_dir = hhad.get('dir') or ''
        hhad_odds = _f(hhad.get('odds'))
        hhad_conf = hhad.get('conf')
        hhad_score = stars_to_score(hhad_conf)

        if pb_option and pb_odds:
            pb_conf = hhad_conf if '让' in pb_option else had.get('conf')
            pb_score = stars_to_score(pb_conf)
        else:
            pb_score = None

        use_primary = bool(pb_option and pb_odds and pb_prob is not None
                           and pb_prob >= 30
                           and _meets_relative_star_gate(pb_score, hhad_score))
        if use_primary and _had_closed and not pb_option.startswith('HHAD'):
            use_primary = False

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
                # 未开盘: 不回退 HAD 缺省锚, 该场直接不入注
                if _had_closed:
                    continue
                option = f"HAD{had.get('dir') or ''}"
                odds = _f(had.get('odds'))
                conf = had.get('conf')
                market = 'HAD'
                bet_dir = had.get('dir') or ''
                prob = _direction_prob(had, bet_dir)

        if not bet_dir or odds is None or odds <= 1.0:
            continue

        star_score = stars_to_score(conf)
        if star_score is None or star_score < MIN_STAR:
            continue

        conf_hit_rate = had.get('conf_hit_rate') if market == 'HAD' \
            else hhad.get('conf_hit_rate')

        # 展示层护栏: primary_bet 概率明显更高却因星级/口径差落选时, 把候选带给页面
        primary_alt = None
        if (not use_primary and pb_option and pb_odds and pb_prob is not None
                and prob is not None and pb_prob > prob + 5.0):
            primary_alt = {
                'option': pb_option,
                'odds': pb_odds,
                'prob': pb_prob,
                'ev_pct': pb.get('ev_pct'),
                'conf': pb_conf,
                'conf_hit_rate': had.get('conf_hit_rate') if '让' not in pb_option
                else hhad.get('conf_hit_rate'),
            }

        # 陷阱/数据质量只做展示, 不改变选场结果 (选场规则的 A/B 仍在影子层)
        trap_risk = False
        trap_note = ''
        if market == 'HHAD':
            _hhad_src = cm.get('hhad_primary_bet') or {}
            _hhad_opt = _hhad_src.get('option') or ''
            if _hhad_src.get('trap_risk') and (
                    _hhad_opt == option or _hhad_opt.endswith(bet_dir)):
                trap_risk = True
                trap_note = _hhad_src.get('trap_note') or ''
        elif market == 'HAD':
            _had_src = cm.get('primary_bet') or {}
            if _had_src.get('trap_risk') and (
                    _had_src.get('option') == option or _had_src.get('option', '').endswith(bet_dir)):
                trap_risk = True
                trap_note = _had_src.get('trap_note') or ''

        data_quality = []
        if had.get('had_open') is False:
            data_quality.append('HAD未开盘')
        if (r.get('v611_flags') or {}).get('market_anchor_degraded'):
            data_quality.append('市场锚降级')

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
            'conf_hit_rate': conf_hit_rate,
            'prob': prob,
            'star_score': star_score,
            'trap_risk': trap_risk,
            'trap_note': trap_note,
            'data_quality': data_quality,
            'primary_alt': primary_alt,
        })

    candidates.sort(key=lambda x: x['star_score'], reverse=True)
    return candidates


def _leg_ev_pct(prob, odds):
    """逐腿 EV% = p*odds - 1; 概率缺失时 None (不补 0)"""
    try:
        p = float(prob) / 100.0
        o = float(odds)
    except (TypeError, ValueError):
        return None
    if not 0.0 <= p <= 1.0 or o <= 1.0:
        return None
    return round((p * o - 1.0) * 100.0, 1)


def _mk_legs(selected):
    return [{
        'key': s['key'], 'home': s['home'], 'away': s['away'], 'league': s['league'],
        'market': s['market'], 'option': s['option'], 'bet_dir': s['bet_dir'],
        'odds': s['odds'], 'conf': s['conf'], 'prob': s.get('prob'),
        'conf_hit_rate': s.get('conf_hit_rate'),
        'ev_pct': _leg_ev_pct(s.get('prob'), s['odds']),
        'trap_risk': bool(s.get('trap_risk')),
        'trap_note': s.get('trap_note') or '',
        'data_quality': list(s.get('data_quality') or []),
        'primary_alt': s.get('primary_alt'),
    } for s in selected]


def build_single_bet(candidate):
    """官方单关场次的单场投注 (betting_single=True 且 ★★★★+)"""
    return {
        'legs': 1,
        'bet_type': '单关',
        'n_bets': 1,
        'stake': None,
        'multiplier': None,
        'total_odds': candidate['odds'],
        'potential_payout': None,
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
        'stake': None,
        'multiplier': None,
        'total_odds': round(total_odds, 4),
        'potential_payout': None,
        'matches': _mk_legs(selected),
    }


def build_coverage_parlay(selected, bet_type, keep_full=False):
    """构建 M串N 容错串关 (容1错: 错1场仍有奖金)

    票内去重 (通用): 剔除「全串注」(size == 场数)。该注与主串 M串1 完全重合,
    若保留等于同一组合被投两次。剔除后按剩余关数重新命名 (4串5→4串4,
    3串4→3串3, 5串6→5串5), 结算仍可按 M串N 表解析。
    keep_full=True: 保留全串注 (P-46 — 主串 4串1 被去除时使用, 票内无重复)。
    注数 = Σ C(M, size); 金额由模拟层配置, 本模块不写入 stake / multiplier / potential_payout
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
    return {
        'legs': m,
        'bet_type': kept_type,
        # keep_full 时未做剔除, 不标 orig (展示层的"剔除重合注"文案据此判断)
        'orig_bet_type': None if keep_full else bet_type,
        'n_bets': n_bets,
        'stake': None,
        'multiplier': None,
        'total_odds': round(total_odds, 4),
        'potential_payout': None,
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
                'odds': odds, 'conf': None, 'prob': prob,
                'ev_pct': _leg_ev_pct(prob, odds),
            })
        if len(legs) < 4:
            continue
        legs.sort(key=lambda x: x['prob'], reverse=True)
        sel = legs[:4]
        total_odds = 1.0
        for s in sel:
            total_odds *= s['odds']
        bet = {
            'legs': 4,
            'bet_type': '4串5',
            'n_bets': 5,
            'stake': None,
            'multiplier': None,
            'total_odds': round(total_odds, 2),
            'potential_payout': None,
            'matches': _mk_legs(sel),
            'kind': 'special',
            'special_market': label,
        }
        bets.append(bet)
    return bets


def add_risk_profile(bet):
    """附加模型自评风险画像: rho / p_win(%) / ev / roi

    p_win 是「至少中一注」概率 (M串1 时等价于全部命中), 不等于盈利概率。
    ev 为固定 1 单位/注的期望盈亏 (单位数, 不是金额), roi 为百分比;
    两者都不依赖资金配置, 不写 stake/multiplier/potential_payout。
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
    if not legs or any(p is None for p in probs) or not sizes:
        bet['p_win'] = bet['ev'] = bet['roi'] = None
        return bet

    # simulate_combo 的 folds 必须逐个子注展开, 不能只传关数种类。
    folds = [size for size in sizes for _ in range(comb(len(legs), size))]
    sim = simulate_combo(
        [{'prob': p, 'odds': leg['odds']} for p, leg in zip(probs, legs)],
        folds, unit=1.0, rho=rho,
    )
    bet['p_win'] = round(sim['p_any_win'] * 100.0, 1)
    # unit=1: cost=n_bets 单位; ev 为整票期望盈亏(单位), roi 为百分比。
    # 金额字段(stake/multiplier/potential_payout)仍保持 None。
    bet['ev'] = round(sim['exp_profit'], 2)
    bet['roi'] = round(sim['roi'] * 100.0, 1)
    return bet


def build_all_bets(candidates, results=None, meta=None):
    """唯一注单编排: 官方单关 → 主串 → 容错串

    返回 list[dict], 每项含 kind('single'|'main'|'coverage'|'special') 供展示层区分;
    其余字段与 sim_bets 落库字段一致 (bet_type/legs/stake/multiplier/total_odds/
    potential_payout/matches), 另加 n_bets(注数)及模型自评风险画像。
    stake/multiplier/potential_payout 在本模块一律为 None, 由模拟层按每注金额补齐。
    容错串关按 COVERAGE_RULES 顺序命中第一条即止 (与原 v215_simulate 一致)。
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
        return [add_risk_profile(bet) for bet in bets]
    main['kind'] = 'main'

    legs = main['legs']
    # P-46: 主串为 4串1 且 4 场容错触发时, 不再单独出 4串1 主串票;
    #       容错串恢复完整 4串5 (保留全串注 — 主串已去除, 不存在重复投注),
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
        sample_scores = [m.get('star_score') for m in sample]
        if any(score is None for score in sample_scores):
            continue
        min_star = min(sample_scores)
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

    return [add_risk_profile(bet) for bet in bets]
