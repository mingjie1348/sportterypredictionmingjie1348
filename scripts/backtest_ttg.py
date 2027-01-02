"""scripts/backtest_ttg.py — 总进球(TTG)回测器

在 predictions/historical_odds.db 上复算每场 λ, 复用生产链路
(load_team_context 的等价查询 + compute_lambdas + apply_ttg_bias_adjustment)
→ compute_total_goals 得到"模型概率", 再与历史 TTG 临场赔率(Shin)融合,
评估 f_model 网格 / 4+ 尾部修正对 LogLoss / Brier / Top1 / 大小球2.5 的影响。

设计原则:
  - 数据库只读 (file:...?mode=ro&immutable=1), 不写任何库;
  - 中间产物 (λ+模型概率缓存) 写 %TEMP%;
  - 融合与校准步骤在脚本内复刻, 但会与生产 compute_total_goals 做逐场一致性校验;
  - 训练/验证按日期切分, 避免用全样本挑选 f_model。

用法:
  python scripts/backtest_ttg.py --limit 200 --check-parity
  python scripts/backtest_ttg.py                # 全量 8347 场 + 网格
  python scripts/backtest_ttg.py --xg-boost-ab --json  # 代理xG权重开/关影子A/B
"""
from __future__ import annotations

import argparse
import bisect
import contextlib
import io
import json
import math
import os
import json
import sys
import tempfile
from collections import defaultdict

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from engine.markets import compute_total_goals          # noqa: E402
from engine.matrix import LEAGUE_R_N                   # noqa: E402
from engine.lambda_model import compute_lambdas        # noqa: E402
from engine.lambda_adjust import apply_ttg_bias_adjustment  # noqa: E402
from engine.form import exponential_decay_form         # noqa: E402
from engine.math import shin_method                    # noqa: E402
from engine.rule_gates import FORWARD_MIN_N           # noqa: E402
from verification.db_utils import latest_verified_history_filter  # noqa: E402

# 阶段②: 可选 Parquet 湖仓只读数据源 (默认仍走 SQLite, 零行为变化)
_LAKE = None

DB_PATH = os.path.join(os.environ.get('SPORTTERY_WORKSPACE', ROOT),
                       'predictions', 'historical_odds.db')
REG_DB = os.path.join(os.environ.get('SPORTTERY_WORKSPACE', ROOT),
                      'predictions', 'regression.db')
POOLS_CALIB_PATH = os.path.join(os.environ.get('SPORTTERY_WORKSPACE', ROOT),
                                'predictions', 'sporttery_pools_calibration.json')
LEAGUE_PAT_PATH = os.path.join(os.environ.get('SPORTTERY_WORKSPACE', ROOT),
                               'predictions', 'league_patterns_analysis.json')
CACHE_PATH = os.path.join(tempfile.gettempdir(), 'ttg_bt_cache.pkl')
PRED_DUMP = os.path.join(tempfile.gettempdir(), 'ttg_bt_preds.csv')

LABELS = [f'{k}球' for k in range(7)] + ['7+球']
VAL_SPLIT_DATE = '2026-06-01'   # 验证集起点(留出最近约 5 个月)

LEAGUE_HOME_ADV_DEFAULT = {
    '韩职': 1.05, '韩K': 1.05, '日职': 1.21, '日乙': 1.15,
    '英超': 1.11, '西甲': 1.20, '德甲': 1.05, '意甲': 1.05, '法甲': 1.06,
    '英冠': 1.09, '瑞超': 1.10, '挪超': 1.18, '芬超': 1.12,
    '美职': 1.09, '美职联': 1.09, '巴甲': 1.23, '中超': 1.20, '亚冠': 1.15,
}


# ============================================================
# 数据装载
# ============================================================
def _ro(path):
    from storage.sqlite import connect as _db_connect
    return _db_connect(path, read_only=True)


def _query(sql, params=()):
    """统一只读查询入口: _LAKE 非空时走 Parquet 湖仓, 否则 SQLite。"""
    if _LAKE is not None:
        return [tuple(r.values()) for r in _LAKE.query(sql, params)]
    con = _ro(DB_PATH)
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


def load_matches(limit=0):
    sql = """SELECT id, match_date, league, home_team, away_team,
                    home_score, away_score, sp_had_h, sp_had_d, sp_had_a
             FROM historical_matches
             WHERE home_score IS NOT NULL AND away_score IS NOT NULL
             ORDER BY match_date, id"""
    if limit:
        sql += f' LIMIT {int(limit)}'
    rows = _query(sql)
    matches = []
    for (mid, d, lg, h, a, hs, as_, oh, od, oa) in rows:
        matches.append({'id': mid, 'date': d, 'league': lg, 'home': h, 'away': a,
                        'hs': hs, 'as': as_, 'total': int(hs) + int(as_),
                        'had': (oh, od, oa)})
    return matches


def load_ttg_odds():
    """每场取 MAX(seq) 的 TTG 快照 → {0..7: odds}; 与 fetch_sporttery_fixed_bonus 同口径(仅 o>1)"""
    rows = _query("""SELECT match_db_id, seq, ttg_data FROM odds_change_history
                 WHERE odds_type='ttg' AND ttg_data IS NOT NULL AND ttg_data != ''
                 ORDER BY match_db_id, seq""")
    last = {}
    for mid, seq, raw in rows:
        last[mid] = raw
    out = {}
    for mid, raw in last.items():
        try:
            d = json.loads(raw)
        except Exception:
            continue
        ttg = {}
        for k in range(8):
            v = d.get(f's{k}')
            try:
                if v and float(v) > 1:
                    ttg[k] = float(v)
            except (TypeError, ValueError):
                continue
        if len(ttg) >= 6:
            out[mid] = ttg
    return out


def load_team_xg():
    """team_xg → {team: [(date, league, xg_for, xg_against, gf, ga, ppda_for, ppda_against)]}"""
    rows = _query("""SELECT home_team, away_team, match_date, league,
                            home_xg, away_xg, home_goals, away_goals,
                            home_ppda, away_ppda, is_result
                     FROM team_xg
                     WHERE home_xg IS NOT NULL AND away_xg IS NOT NULL
                       AND home_goals IS NOT NULL AND away_goals IS NOT NULL
                     ORDER BY match_date, home_team, away_team""")
    idx = defaultdict(list)
    for (h, a, d, lg, hx, ax, hg, ag, hp, ap, isr) in rows:
        if isr is not None and not isr:
            continue
        idx[h].append((d, lg, float(hx), float(ax), hg, ag, hp, ap))
        idx[a].append((d, lg, float(ax), float(hx), ag, hg, ap, hp))
    for t in idx:
        idx[t].sort(key=lambda r: (r[0], r[1], r[2], r[3], r[4], r[5],
                                   str(r[6]), str(r[7])))
    return idx


def load_rolling():
    """team_rolling_stats(post) → {team: [(date, sporttery_id, gf, ga, games, wr, form)]} 升序"""
    rows = _query("""SELECT team_name, match_date, sporttery_match_id,
                            avg_gf_overall_post, avg_ga_overall_post, games_total_post,
                            form_wr_post, form_string_post
                     FROM team_rolling_stats
                     WHERE avg_gf_overall_post IS NOT NULL
                     ORDER BY team_name, match_date, sporttery_match_id""")
    idx = defaultdict(list)
    for (t, d, sid, gf, ga, g, wr, form) in rows:
        idx[t].append((d, str(sid or ''), gf, ga, g, wr, form))
    for t in idx:
        idx[t].sort(key=lambda r: r[:6] + (str(r[6]),))
    return idx


def load_league_maps():
    """复刻 v215_e2e._load_league_calibration 的联赛聚合部分 (只读)"""
    rows = _query("""SELECT league, COUNT(*) n,
                            ROUND(AVG(home_score + away_score), 4) ag,
                            ROUND(AVG(home_score), 4) ahg,
                            ROUND(AVG(away_score), 4) aag
                     FROM historical_matches
                     WHERE home_score IS NOT NULL
                     GROUP BY league HAVING COUNT(*) >= 10
                     ORDER BY league""")
    home_adv = dict(LEAGUE_HOME_ADV_DEFAULT)
    gf_map, goals_map = {}, {}
    for (lg, n, ag, ahg, aag) in rows:
        ahg = ahg if ahg and ahg > 0 else 1.3
        aag = aag if aag and aag > 0 else 1.3
        adv = round((ahg / aag) ** 0.5, 3)
        adv = max(1.05, min(1.35, adv))
        if n >= 20:
            home_adv[lg] = adv
            gf_map[lg] = round(ag / 2, 4)
            goals_map[lg] = ag
    return gf_map, home_adv, goals_map


def lake_parity_check(limit=0):
    """阶段②: 逐个比对回测装载器在 SQLite 与 Parquet 湖仓上的输出。"""
    global _LAKE
    from storage.lake.datasets import compare_values
    from storage.lake.full import FULL_REL
    from storage.lake.full_query import FullLakeReader

    loaders = [
        ('load_matches', lambda: load_matches(limit)),
        ('load_ttg_odds', load_ttg_odds),
        ('load_team_xg', load_team_xg),
        ('load_rolling', load_rolling),
        ('load_league_maps', load_league_maps),
    ]
    all_ok = True
    for name, fn in loaders:
        _LAKE = None
        sq = fn()
        with FullLakeReader(os.path.join(ROOT, FULL_REL)) as lake:
            _LAKE = lake
            dq = fn()
        _LAKE = None
        if isinstance(sq, defaultdict):
            sq = dict(sq)
        if isinstance(dq, defaultdict):
            dq = dict(dq)
        delta, diffs = compare_values(sq, dq)
        ok = not diffs
        all_ok &= ok
        size = (len(sq) if isinstance(sq, (dict, list)) else 1)
        print(f'[lake-parity] {name:<18} {"PASS" if ok else "FAIL"}  '
              f'size={size}  max_delta={delta:.3g}  diffs={len(diffs)}')
        for d in diffs[:5]:
            print(f'  [DIFF] {d}')
    return all_ok


def _load_json(path):
    if not os.path.exists(path):
        return None
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return None


# ============================================================
# λ 复算 (与 v215_e2e.fetch_xg_rolling_stats / load_team_context 同口径)
# ============================================================
def xg_stats(xg_idx, team, date, league, window=40):
    rows = xg_idx.get(team) or []
    if not rows:
        return None
    cut = bisect.bisect_left([r[0] for r in rows], date)   # 严格 < date
    past = rows[:cut]
    if not past:
        return None
    lg_rows = [r for r in past if r[1] == league][-window:] if league else past[-window:]
    if len(lg_rows) >= 3:
        sel = lg_rows
    else:
        sel = past[-window:]
    if not sel:
        return None
    n = len(sel)
    xf = [r[2] for r in sel]
    xa = [r[3] for r in sel]
    gf = [r[4] for r in sel]
    mae = sum(abs(g - x) for g, x in zip(gf, xf)) / n
    avg_xg_for = sum(xf) / n
    cv_quality = 1.0 / (1.0 + mae)
    small_sample = n < 3
    if small_sample:
        cv_quality *= n / 3.0
    # 当前 team_xg 的 fd_shot/ns_shot 均为射门代理: cv 封顶 0.30, is_proxy=True
    cv_quality = min(cv_quality, 0.30)
    return {
        'avg_xg_for': round(avg_xg_for, 2),
        'avg_xg_against': round(sum(xa) / n, 2),
        'avg_ppda': None,
        'ppda_stability': 0.5,
        'overperformance': round(sum(gf) / n - avg_xg_for, 2),
        'cv_quality': round(cv_quality, 3),
        'n_games': n,
        'small_sample': small_sample,
        'xg_kind': 'shots_proxy',
        'is_proxy': True,
        'has_xg': False,
    }


def proxy_xg_stats(matches_by_team_scores, team, date, window=40):
    """team_xg 无数据时, 用 historical_matches 实际进球作 xG 代理 (生产回退路径)"""
    rows = matches_by_team_scores.get(team) or []
    if not rows:
        return None
    cut = bisect.bisect_left([r[0] for r in rows], date)
    sel = rows[max(0, cut - window):cut]
    if not sel:
        return None
    n = len(sel)
    gf = [r[1] for r in sel]
    ga = [r[2] for r in sel]
    avg_for = sum(gf) / n
    mae = 0.0    # 占位 xG = 实际进球 → MAE≈0
    return {
        'avg_xg_for': round(avg_for, 2),
        'avg_xg_against': round(sum(ga) / n, 2),
        'avg_ppda': None,
        'ppda_stability': 0.5,
        'overperformance': 0.0,
        'cv_quality': round(min(1.0 / (1.0 + mae), 0.30), 3),
        'n_games': n,
        'small_sample': n < 3,
        'xg_kind': 'proxy',
        'is_proxy': True,
        'has_xg': False,
    }


def rolling_stats(roll_idx, team, date):
    rows = roll_idx.get(team) or []
    if not rows:
        return None
    cut = bisect.bisect_left([(r[0], r[1]) for r in rows], (date, ''))
    for i in range(cut - 1, -1, -1):
        d, _sid, gf, ga, g, wr, form = rows[i]
        if d < date:
            return {'avg_gf': gf, 'avg_ga': ga, 'games': g,
                    'form_wr': wr or 0.5, 'form_string': form or ''}
    return None


def compute_match_lambda(m, ctx):
    """复算单场 λ: 与 run_lambda_pipeline 中 λ 相关的步骤保持一致"""
    date, league = m['date'], m['league']
    home_stats = rolling_stats(ctx['roll'], m['home'], date)
    away_stats = rolling_stats(ctx['roll'], m['away'], date)
    xg_h = xg_stats(ctx['xg'], m['home'], date, league)
    xg_a = xg_stats(ctx['xg'], m['away'], date, league)
    if xg_h is None:
        xg_h = proxy_xg_stats(ctx['proxy'], m['home'], date)
    if xg_a is None:
        xg_a = proxy_xg_stats(ctx['proxy'], m['away'], date)

    hfc = exponential_decay_form(home_stats['form_string'], decay_rate=0.15) if home_stats else None
    afc = exponential_decay_form(away_stats['form_string'], decay_rate=0.15) if away_stats else None

    p1_w = p1_l = 0.0
    had_min_idx = 1
    if not (home_stats and away_stats):
        # 降级分支需要 p1_w/p1_l + 总基数字段 (历史库无 O/U 盘口 → 用 HAD 市场概率近似)
        had = m['had']
        if not (had and all(o and o > 1 for o in had)):
            return None
        probs = shin_method(list(had))
        p1_w, p1_l = probs[0], probs[2]
        had_min_idx = 0 if p1_w >= probs[1] and p1_w >= p1_l else (
            2 if p1_l >= probs[1] else 1)

    sp = {'home': m['home'], 'away': m['away'], 'league': league, 'match_date': date}
    try:
        lam_h, lam_a, _stab, _notes, _flags = compute_lambdas(
            sp, home_stats, away_stats, xg_home=xg_h, xg_away=xg_a,
            home_form_cache=hfc, away_form_cache=afc,
            p1_w=p1_w, p1_l=p1_l, had_min_idx=had_min_idx,
            market_goal_line=None,
            league_avg_gf_map=ctx['gf'], league_home_adv=ctx['adv'],
            league_avg_goals_map=ctx['goals'])
    except Exception:
        return None
    if not lam_h or not lam_a or lam_h <= 0 or lam_a <= 0:
        return None
    lam_pre_h, lam_pre_a = lam_h, lam_a
    _adj = apply_ttg_bias_adjustment(lam_h, lam_a)
    lam_h, lam_a = _adj['lam_h'], _adj['lam_a']
    _xgc = (xg_h['cv_quality'] + xg_a['cv_quality']) / 2 if (xg_h and xg_a) else None
    return lam_h, lam_a, (xg_h and xg_a), lam_pre_h, lam_pre_a, _xgc


# ============================================================
# TTG 概率: 模型 / 市场 / 融合 / 校准
# ============================================================
def model_probs(lam_h, lam_a, league):
    r = compute_total_goals(lam_h, lam_a, ttg_odds=None, league=league)
    return r['probs']


def market_probs(ttg):
    keys = [k for k in range(8) if ttg.get(k, 0) > 1]
    if len(keys) < 6:
        return None
    probs = shin_method([ttg[k] for k in keys])
    out = {}
    for i, k in enumerate(keys):
        out[f'{k}球' if k < 7 else '7+球'] = probs[i]
    return out


def _normalize(p):
    s = sum(p.values())
    if s > 0:
        for k in p:
            p[k] /= s
    return p


def _apply_pools(p, pools_calib):
    if not pools_calib:
        return p
    ttg_cal = pools_calib.get('ttg', {}).get('direction_calibration', {})
    if not ttg_cal:
        return p
    small_bias = ttg_cal.get('小(0-2球)', {}).get('bias_pp', 0)
    big_bias = ttg_cal.get('大(4+球)', {}).get('bias_pp', 0)
    if not (abs(small_bias) > 1 and abs(big_bias) > 1):
        return p
    sc = small_bias / 100.0 * 0.5
    bc = big_bias / 100.0 * 0.5
    for k in range(3):
        p[f'{k}球'] *= (1.0 + sc)
    for k in range(4, 8):
        p[f'{k}球' if k < 7 else '7+球'] *= (1.0 + bc)
    return _normalize(p)


def _apply_league_patterns(p, league, league_pat):
    if not (league_pat and league):
        return p
    part = league_pat.get('part1_goal_distribution', {})
    dist = part.get(league)
    if not dist:
        import re as _re
        short = _re.sub(r'_\d{4}(-\d{2})?$', '', league)
        if short != league:
            dist = part.get(short)
    if not dist or dist.get('n', 0) < 30:
        return p
    actual_big = dist.get('big_rate_3plus', 0.5)
    pred_big = sum(p.get(f'{k}球', 0) for k in range(3, 8))
    gap = actual_big - pred_big
    if abs(gap) < 0.05:
        return p
    corr = gap * 0.30
    small_total = sum(p.get(f'{k}球', 0) for k in range(3))
    big_factor = 1.0 + corr
    small_factor = 1.0 - corr * (pred_big / small_total) if small_total > 0 else 1.0
    for k in range(3, 8):
        p[f'{k}球' if k < 7 else '7+球'] *= big_factor
    for k in range(3):
        p[f'{k}球'] *= small_factor
    return _normalize(p)


def fuse(model, market, f_model, tail_boost=1.0, pools_calib=None,
         league=None, league_pat=None, tail_factors=None):
    p = dict(model)
    if market:
        for label in p:
            if label in market:
                p[label] = p[label] * f_model + market[label] * (1.0 - f_model)
        _normalize(p)
    if tail_boost != 1.0:
        for label in ('4球', '5球', '6球', '7+球'):
            p[label] *= tail_boost
        _normalize(p)
    if tail_factors:
        for label, fac in tail_factors.items():
            p[label] *= fac
        _normalize(p)
    p = _apply_pools(p, pools_calib)
    p = _apply_league_patterns(p, league, league_pat)
    return p


# ============================================================
# 指标
# ============================================================
def bucket(total):
    return '7+球' if total >= 7 else f'{total}球'


def _p7(p):
    return p.get('7+球', 0.0)


def score(p, actual_label, total):
    p_act = max(p.get(actual_label, 0.0), 1e-12)
    ll = -math.log(p_act)
    br = sum((p.get(k, 0.0) - (1.0 if k == actual_label else 0.0)) ** 2 for k in LABELS)
    top1 = max(LABELS, key=lambda k: p.get(k, 0.0))
    pred_over = sum(p.get(k, 0.0) for k in LABELS[3:])
    over_hit = (pred_over > 0.5) == (total >= 3)
    ou_brier = (pred_over - (1.0 if total >= 3 else 0.0)) ** 2
    p4 = sum(p.get(k, 0.0) for k in ('4球', '5球', '6球', '7+球'))
    b4 = (p4 - (1.0 if total >= 4 else 0.0)) ** 2
    return {'ll': ll, 'brier': br, 'top1': 1 if top1 == actual_label else 0,
            'top1_label': top1, 'over_hit': 1 if over_hit else 0,
            'ou_brier': ou_brier, 'brier4': b4, 'p4': p4, 'p_act': p_act}


def agg(rows):
    n = len(rows) or 1
    return {
        'n': len(rows),
        'll': sum(r['ll'] for r in rows) / n,
        'brier': sum(r['brier'] for r in rows) / n,
        'top1': sum(r['top1'] for r in rows) / n,
        'over_hit': sum(r['over_hit'] for r in rows) / n,
        'ou_brier': sum(r['ou_brier'] for r in rows) / n,
        'brier4': sum(r['brier4'] for r in rows) / n,
        'p4_mean': sum(r['p4'] for r in rows) / n,
    }


# ============================================================
# 主流程
# ============================================================
def build_cache(matches, check_parity=False, parity_n=200):
    ttg = load_ttg_odds()
    ctx = {'xg': load_team_xg(), 'roll': load_rolling(), 'proxy': {}}
    gf, adv, goals = load_league_maps()
    ctx.update({'gf': gf, 'adv': adv, 'goals': goals})

    # historical_matches 的球队进球序列 (xG 代理回退用)
    proxy = defaultdict(list)
    for m in matches:
        proxy[m['home']].append((m['date'], m['hs'], m['as']))
        proxy[m['away']].append((m['date'], m['as'], m['hs']))
    for t in proxy:
        proxy[t].sort(key=lambda r: r[0])
    ctx['proxy'] = proxy

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        out = []
        for i, m in enumerate(matches):
            if (i + 1) % 500 == 0:
                print(f'  λ {i + 1}/{len(matches)}', file=sys.stderr)
            lm = compute_match_lambda(m, ctx)
            if lm is None:
                continue
            lam_h, lam_a, xg_pair, lam_pre_h, lam_pre_a, xgc = lm
            mk = market_probs(ttg.get(m['id']) or {})
            out.append({
                'id': m['id'], 'date': m['date'], 'league': m['league'],
                'home': m['home'], 'away': m['away'], 'total': m['total'],
                'lam_h': lam_h, 'lam_a': lam_a,
                'lam_pre_h': lam_pre_h, 'lam_pre_a': lam_pre_a,
                'xgc': xgc,
                'depth': len(ttg.get(m['id']) or {}),
                'model': model_probs(lam_h, lam_a, m['league']),
                'market': mk,
                'lam_total': lam_h + lam_a,
            })
    return out


def build_anchored_models(rows):
    """λ 总进球向市场TTG期望回流 (复刻生产用 O/U 盘口锚定总λ的 0.65/0.35 混合)"""
    for r in rows:
        if not r['market']:
            r['model_anchored'] = r['model']
            continue
        e_mkt = sum((k if k < 7 else 7.5) * r['market'].get(f'{k}球' if k < 7 else '7+球', 0)
                    for k in range(8))
        tot = r['lam_pre_h'] + r['lam_pre_a']
        if tot <= 0.3:
            r['model_anchored'] = r['model']
            continue
        scale = (0.65 * tot + 0.35 * e_mkt) / tot
        scale = max(0.80, min(1.25, scale))
        lh, la = r['lam_pre_h'] * scale, r['lam_pre_a'] * scale
        _adj = apply_ttg_bias_adjustment(lh, la)
        r['model_anchored'] = model_probs(_adj['lam_h'], _adj['lam_a'], r['league'])



def load_ou_lines():
    """读已落库的大小球盘口 (odds_type='ou'), 键=(date, home, away)"""
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     'predictions', 'historical_odds.db')
    out = {}
    try:
        from storage.sqlite import connect as _db_connect
        conn = _db_connect(p, read_only=True)
        for d, h, a, gl in conn.execute(
                "SELECT match_date, home_team, away_team, goal_line "
                "FROM odds_change_history WHERE odds_type='ou'"):
            try:
                out[(d, h, a)] = float(gl)
            except (TypeError, ValueError):
                pass
        conn.close()
    except Exception as e:
        print(f'[O/U] 读取失败: {e}')
    return out


def build_anchor_grid(rows, weights=(0.0, 0.15, 0.25, 0.35, 0.5, 0.65, 0.8, 1.0)):
    """λ 总量向市场 TTG 期望锚定的权重网格 (生产用 O/U 盘口, 历史库无 O/U 赔率, 故以 TTG 隐含期望等价替代)"""
    for r in rows:
        grid = {}
        e_mkt = None
        if r['market']:
            e_mkt = sum((k if k < 7 else 7.5) * r['market'].get(f'{k}球' if k < 7 else '7+球', 0)
                        for k in range(8))
        tot = r['lam_pre_h'] + r['lam_pre_a']
        for w in weights:
            if e_mkt is None or tot <= 0.3:
                grid[w] = r['model']
                continue
            scale = ((1 - w) * tot + w * e_mkt) / tot
            scale = max(0.80, min(1.25, scale))
            _adj = apply_ttg_bias_adjustment(r['lam_pre_h'] * scale, r['lam_pre_a'] * scale)
            grid[w] = model_probs(_adj['lam_h'], _adj['lam_a'], r['league'])
        r['anchor_grid'] = grid


def prod_f(r, xg_boost_coefficient=0.12):
    """复刻生产 f_model 动态公式；系数参数只供离线 A/B 使用。"""
    xgc = r.get('xgc') or 0.0
    xg_boost = min(0.10, xgc * xg_boost_coefficient)
    _r_n = LEAGUE_R_N.get(r['league'], 0)
    rsb = 0.05 if _r_n >= 100 else (0.03 if _r_n >= 50 else 0.0)
    pen = 0.05 if r.get('depth', 8) < 7 else 0.0
    return min(0.85, max(0.50, 0.45 + xg_boost + rsb - pen))


def parity_check(rows, ttg_raw, pools_calib, league_pat):
    """脚本内融合/校准复刻 vs 生产 compute_total_goals 逐场对比"""
    n_bad = 0
    max_diff = 0.0
    for r in rows:
        ttg = ttg_raw.get(r['id'])
        if not ttg or not r['market']:
            continue
        ref = compute_total_goals(r['lam_h'], r['lam_a'], ttg_odds=ttg, league=r['league'],
                                  xg_cv_quality=r.get('xgc'), pools_calib=pools_calib,
                                  league_patterns_calib=league_pat)['probs']
        mine = fuse(r['model'], r['market'], prod_f(r), 1.0, pools_calib,
                    r['league'], league_pat)
        d = max(abs(ref.get(k, 0) - mine.get(k, 0)) for k in LABELS)
        max_diff = max(max_diff, d)
        if d > 1e-9:
            n_bad += 1
    print(f'[一致性] 对比 {len(rows)} 场, 超差 {n_bad} 场, 最大差 {max_diff:.2e}')


def paired(base_scores, cand_scores):
    """逐场配对差值: 返回 (Δ均值, 标准误, t) — Δ<0 表示候选更好"""
    n = len(base_scores)
    if n < 2:
        return 0.0, 0.0, 0.0
    d = [c['ll'] - b['ll'] for b, c in zip(base_scores, cand_scores)]
    mean = sum(d) / n
    var = sum((x - mean) ** 2 for x in d) / (n - 1)
    se = math.sqrt(var / n)
    return mean, se, (mean / se if se > 0 else 0.0)


def _paired_delta(base, candidate, bootstrap, seed=42):
    base = np.asarray(base, dtype=float)
    candidate = np.asarray(candidate, dtype=float)
    if len(base) == 0:
        return {}
    delta = candidate - base
    rng = np.random.default_rng(seed)
    out = {}
    for index, name in enumerate(('nll', 'brier')):
        differences = delta[:, index]
        if np.max(differences) - np.min(differences) < 1e-12:
            lo = hi = None
        else:
            picks = rng.integers(0, len(differences), size=(bootstrap, len(differences)))
            lo, hi = np.quantile(differences[picks].mean(axis=1), [0.025, 0.975])
        out[name] = {
            'baseline': round(float(base[:, index].mean()), 6),
            'candidate': round(float(candidate[:, index].mean()), 6),
            'delta_candidate_minus_baseline': round(float(differences.mean()), 6),
            'delta_ci95': [round(float(lo), 6) if lo is not None else None,
                           round(float(hi), 6) if hi is not None else None],
        }
    return out


def xg_boost_ab(rows, pools_calib=None, league_pat=None, valid_from=VAL_SPLIT_DATE,
                min_pairs=FORWARD_MIN_N, bootstrap=1000):
    """比较当前代理 xG boost 与关闭 boost；只产出影子结论，不改生产。"""
    if bootstrap < 2:
        raise ValueError('bootstrap 必须 >=2')
    selected = [r for r in rows if r['date'] >= valid_from and r.get('market')]
    base_scores, candidate_scores = [], []
    for r in selected:
        actual = bucket(r['total'])
        base = fuse(r['model'], r['market'], prod_f(r), 1.0, pools_calib,
                    r['league'], league_pat)
        candidate = fuse(r['model'], r['market'], prod_f(r, 0.0), 1.0, pools_calib,
                         r['league'], league_pat)
        base_scores.append(score(base, actual, r['total']))
        candidate_scores.append(score(candidate, actual, r['total']))

    n = len(selected)
    metrics = _paired_delta(
        [[s['ll'], s['brier']] for s in base_scores],
        [[s['ll'], s['brier']] for s in candidate_scores], bootstrap)
    if n:
        for name in ('top1', 'over_hit'):
            base_value = sum(s[name] for s in base_scores) / n
            candidate_value = sum(s[name] for s in candidate_scores) / n
            metrics[name] = {
                'baseline': round(base_value, 6),
                'candidate': round(candidate_value, 6),
                'delta_candidate_minus_baseline': round(candidate_value - base_value, 6),
            }
        nll = metrics['nll']
        if n < max(2, min_pairs):
            verdict = 'insufficient_sample'
            text = f'样本不足 n={n}<{max(2, min_pairs)}: 只记录，不上线'
        elif nll['delta_ci95'][0] is None:
            verdict = 'zero_variance'
            text = '配对差无方差，无法估计 CI: 只记录，不上线'
        elif nll['delta_ci95'][1] < 0:
            verdict = 'candidate_better_shadow_only'
            text = '关闭代理 xG boost 的 NLL 显著改善: 仅影子结论，仍需人工复核'
        elif nll['delta_ci95'][0] > 0:
            verdict = 'candidate_worse'
            text = '关闭代理 xG boost 的 NLL 显著变差: 维持当前生产口径'
        else:
            verdict = 'no_significant_difference'
            text = 'NLL 无显著差异: 维持当前生产口径'
    else:
        verdict = 'no_samples'
        text = '无可用样本: 维持当前生产口径'

    return {
        'baseline': 'current_proxy_xg_boost',
        'candidate': 'proxy_xg_boost_off',
        'valid_from': valid_from,
        'n': n,
        'boost_affected': sum(1 for r in selected if (r.get('xgc') or 0.0) > 0),
        'min_pairs': min_pairs,
        'bootstrap': bootstrap,
        'metrics': metrics,
        'verdict': verdict,
        'verdict_text': text,
        'production_action': 'none_shadow_only',
        'ttg_market_included': True,
        'limitations': [
            'xG 与球队滚动按比赛日前缀；联赛均值及 pools/league 校准含全样本信息，A/B 同口径相对比较，不是严格前向验证',
            '当前 team_xg 为射门代理，结论不可外推真实 xG',
        ],
    }


def validate_verify_history(rows, pools_calib, league_pat):
    """与生产存档 verify_history 对齐: 同一批比赛上比较 Top1 命中与生产记录"""
    if not os.path.exists(REG_DB):
        return
    con = _ro(REG_DB)
    c = con.cursor()
    try:
        c.execute("""SELECT match_date, home, away, pred_tg_main, actual_tg, tg_hit
                     FROM verify_history
                     WHERE tg_hit IS NOT NULL AND actual_tg IS NOT NULL AND """
                  + latest_verified_history_filter())
        hist = c.fetchall()
    except Exception:
        con.close()
        return
    con.close()
    idx = {(r['date'], r['home'], r['away']): r for r in rows}
    print('\n' + '=' * 92)
    print('与生产存档 verify_history 对齐校验')
    print('=' * 92)
    print(f"{'f':>6}{'n':>6}{'Top1命中':>12}{'生产tg_hit':>12}")
    pairs = []
    for (d, h, a, pred_tg, act_tg, hit) in hist:
        r = idx.get((d, h, a))
        if r is None:
            continue
        pairs.append((r, pred_tg, act_tg, hit))
    if not pairs:
        print('  无可对齐样本')
        return
    prod_hit = sum(1 for _r, _p, _a, hh in pairs if hh) / len(pairs)
    for f in (0.55, 0.70, 0.85):
        ok = 0
        for r, _p, _a, _h in pairs:
            p = fuse(r['model'], r['market'], f, 1.0, pools_calib, r['league'], league_pat)
            if max(LABELS, key=lambda k: p.get(k, 0)) == bucket(r['total']):
                ok += 1
        print(f"{f:>6.2f}{len(pairs):>6}{ok / len(pairs) * 100:>11.1f}%{prod_hit * 100:>11.1f}%")




def load_cache(tag):
    """读取 JSON λ/概率缓存 (tag 不匹配或文件损坏返回 None)。"""
    if not os.path.exists(CACHE_PATH):
        return None
    try:
        with open(CACHE_PATH, encoding='utf-8') as f:
            blob = json.load(f)
        return blob['rows'] if blob.get('tag') == tag else None
    except (OSError, ValueError, TypeError, KeyError):
        return None


def save_cache(tag, rows):
    """原子写入 JSON 缓存, 避免使用 pickle 反序列化。"""
    tmp = CACHE_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump({'tag': tag, 'rows': rows}, f, ensure_ascii=False)
    os.replace(tmp, CACHE_PATH)


def main():
    global _LAKE
    ap = argparse.ArgumentParser()
    ap.add_argument('--limit', type=int, default=0, help='只跑前 N 场(冒烟)')
    ap.add_argument('--check-parity', action='store_true')
    ap.add_argument('--no-cache', action='store_true')
    ap.add_argument('--xg-boost-ab', action='store_true', help='代理xG boost开/关影子A/B')
    ap.add_argument('--json', action='store_true', help='配合 --xg-boost-ab 输出纯JSON')
    ap.add_argument('--bootstrap', type=int, default=1000)
    ap.add_argument('--min-pairs', type=int, default=FORWARD_MIN_N)
    ap.add_argument('--lake', action='store_true', help='阶段②: 从 Parquet 湖仓只读加载回测数据')
    ap.add_argument('--lake-parity', action='store_true',
                    help='阶段②: 逐装载器比对 SQLite 与 Parquet 湖仓输出后退出')
    args = ap.parse_args()
    if args.bootstrap < 2 or args.min_pairs < 1:
        ap.error('bootstrap 必须 >=2，min-pairs 必须 >=1')

    if args.lake_parity:
        return 0 if lake_parity_check(args.limit) else 1
    if args.lake:
        import atexit
        from storage.lake.full import FULL_REL
        from storage.lake.full_query import FullLakeReader
        _LAKE = FullLakeReader(os.path.join(ROOT, FULL_REL))
        atexit.register(_LAKE.close)

    matches = load_matches(args.limit)
    print(f'比赛样本: {len(matches)} 场 ({matches[0]["date"]} ~ {matches[-1]["date"]})'
          + (' [lake]' if args.lake else ''), file=sys.stderr)

    cache_tag = f'v4_{len(matches)}_{args.limit}_{"lake" if args.lake else "sqlite"}'
    rows = None
    if not args.no_cache:
        rows = load_cache(cache_tag)
        if rows is not None:
            print('[缓存] 命中 λ/模型概率缓存', file=sys.stderr)
    if rows is None:
        rows = build_cache(matches, args.check_parity)
        save_cache(cache_tag, rows)
    if rows and 'model_anchored' not in rows[0]:
        build_anchored_models(rows)
        save_cache(cache_tag, rows)
    if rows and 'model_pre' not in rows[0]:
        # 不做 TTG_BIAS_ADJ 的 λ 口径 (用于检验"总λ加性修正是否仍然必要")
        for r in rows:
            r['model_pre'] = model_probs(r['lam_pre_h'], r['lam_pre_a'], r['league'])
        save_cache(cache_tag, rows)
    if rows and 'model_prod' not in rows[0]:
        # 把 λ 总量整体缩放到生产实测水平(2.375+0.35=2.725), 检验结论对 λ 水平的敏感性
        mean_post = sum(r['lam_total'] for r in rows) / max(len(rows), 1)
        k = 2.725 / mean_post
        for r in rows:
            r['model_prod'] = model_probs(r['lam_h'] * k, r['lam_a'] * k, r['league'])
        save_cache(cache_tag, rows)
        print(f'[λ缩放] k={k:.4f} (使总λ均值={mean_post * k:.3f})', file=sys.stderr)
    if rows and len(rows[0].get('anchor_grid') or {}) < 8:
        build_anchor_grid(rows)
        save_cache(cache_tag, rows)
    print(f'有效样本: {len(rows)} 场 (λ 可复算)', file=sys.stderr)

    ttg_raw = load_ttg_odds()
    pools_calib = _load_json(POOLS_CALIB_PATH)
    league_pat = _load_json(LEAGUE_PAT_PATH)
    if args.check_parity:
        parity_check(rows[:200], ttg_raw, pools_calib, league_pat)

    if args.xg_boost_ab:
        report = xg_boost_ab(rows, pools_calib, league_pat, min_pairs=args.min_pairs,
                             bootstrap=args.bootstrap)
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(f'代理xG boost影子A/B: n={report["n"]}, 受影响={report["boost_affected"]}')
            for name, values in report['metrics'].items():
                print(f'{name}: {values}')
            print(report['verdict_text'])
        return 0

    n_mkt = sum(1 for r in rows if r['market'])
    print(f'市场TTG可用: {n_mkt} 场 ({n_mkt / max(len(rows), 1) * 100:.1f}%)', file=sys.stderr)

    train = [r for r in rows if r['date'] < VAL_SPLIT_DATE]
    valid = [r for r in rows if r['date'] >= VAL_SPLIT_DATE]

    def run(rows_, mode, f, tail_boost=1.0, tail_factors=None):
        return [score(fuse(r[mode], r['market'], f, tail_boost, pools_calib,
                           r['league'], league_pat, tail_factors),
                      bucket(r['total']), r['total']) for r in rows_]

    def line(tag, a):
        print(f"{tag:<26}{a['n']:>6}{a['ll']:>10.4f}{a['brier']:>10.4f}"
              f"{a['top1'] * 100:>8.1f}%{a['over_hit'] * 100:>10.1f}%{a['p4_mean']:>9.3f}")

    # ---------- 基线 ----------
    print('\n' + '=' * 92)
    print('基线对照 (全样本)')
    print('=' * 92)
    print(f"{'方案':<26}{'n':>6}{'LogLoss':>10}{'Brier':>10}{'Top1':>9}{'大小球':>11}{'P(4+)':>9}")
    line('市场Shin only', agg([score(r['market'], bucket(r['total']), r['total'])
                              for r in rows if r['market']]))
    line('现网模型 仅模型(f=1)', agg(run(rows, 'model', 1.0)))
    line('生产动态权重 f(当前默认)', agg([score(
        fuse(r['model'], r['market'], prod_f(r), 1.0, pools_calib, r['league'], league_pat),
        bucket(r['total']), r['total']) for r in rows]))
    for mode, name in (('model_pre', 'λ无TTG修正'), ('model', 'λ=本库复算'),
                       ('model_anchored', 'λ+市场锚定')):
        line(f'{name} f=0.70', agg(run(rows, mode, 0.70)))
        line(f'{name} f=0.55', agg(run(rows, mode, 0.55)))

    # ---------- λ 锚定权重网格 (O/U 等价: TTG 隐含总进球) ----------
    ANCHOR_W = [0.0, 0.15, 0.25, 0.35, 0.5, 0.65, 0.8, 1.0]
    for split_name, split in (('验证', valid), ('训练', train)):
        print('\n' + '=' * 92)
        print(f'λ 锚定权重网格 [{split_name}集 n={len(split)}] — 生产用 O/U 盘口, 历史库无 O/U 赔率, '
              f'以 TTG 隐含期望替代')
        print('=' * 92)
        print(f"{'方案':<26}{'n':>6}{'LogLoss':>10}{'Brier':>10}{'Top1':>9}{'大小球':>11}"
              f"{'P(4+)':>9}{'ΔBrier':>10}{'t':>7}")
        base_bs = None
        for w in ANCHOR_W:
            per = [score(fuse(r['anchor_grid'][w], r['market'], prod_f(r), 1.0,
                              pools_calib, r['league'], league_pat),
                         bucket(r['total']), r['total']) for r in split]
            bs = [x['brier'] for x in per]
            if base_bs is None:
                base_bs = bs
            d = [b - b0 for b, b0 in zip(bs, base_bs)]
            md = sum(d) / len(d)
            se = (sum((x - md) ** 2 for x in d) / (len(d) - 1) / len(d)) ** 0.5
            a = agg(per)
            print(f"{f'λ锚定 w={w:.2f}':<26}{a['n']:>6}{a['ll']:>10.4f}{a['brier']:>10.4f}"
                  f"{a['top1'] * 100:>8.1f}%{a['over_hit'] * 100:>10.1f}%{a['p4_mean']:>9.3f}"
                  f"{md:>+10.4f}{(md / se if se > 0 else 0):>7.2f}")

    # ---------- O/U 盘口锚定网格 (已落库 82 场) ----------
    ou_map = load_ou_lines()
    for split_name, split in (('验证', valid), ('训练', train)):
        sub = [r for r in split if (r['date'], r['home'], r['away']) in ou_map]
        if len(sub) < 30:
            print(f'\n[O/U] {split_name}集可用样本 {len(sub)} 场, 跳过')
            continue
        print('\n' + '=' * 92)
        print(f'O/U 盘口锚定网格 [{split_name}集 n={len(sub)}] — 目标 = 盘口线+0.1 (生产口径)')
        print('=' * 92)
        print(f"{'方案':<26}{'n':>6}{'LogLoss':>10}{'Brier':>10}{'Top1':>9}{'大小球':>11}"
              f"{'P(4+)':>9}{'ΔBrier':>10}{'t':>7}")
        base_bs = None
        for w in [0.0, 0.35, 0.5, 0.65, 1.0]:
            per = []
            for r in sub:
                tot = r['lam_pre_h'] + r['lam_pre_a']
                tgt = ou_map[(r['date'], r['home'], r['away'])] + 0.1
                scale = max(0.80, min(1.25, ((1 - w) * tot + w * tgt) / tot)) if tot > 0.3 else 1.0
                _adj = apply_ttg_bias_adjustment(r['lam_pre_h'] * scale, r['lam_pre_a'] * scale)
                pm = model_probs(_adj['lam_h'], _adj['lam_a'], r['league'])
                per.append(score(fuse(pm, r['market'], prod_f(r), 1.0, pools_calib,
                                      r['league'], league_pat), bucket(r['total']), r['total']))
            bs = [x['brier'] for x in per]
            if base_bs is None:
                base_bs = bs
            d = [b - b0 for b, b0 in zip(bs, base_bs)]
            md = sum(d) / len(d)
            se = (sum((x - md) ** 2 for x in d) / (len(d) - 1) / len(d)) ** 0.5
            a = agg(per)
            print(f"{f'O/U锚定 w={w:.2f}':<26}{a['n']:>6}{a['ll']:>10.4f}{a['brier']:>10.4f}"
                  f"{a['top1'] * 100:>8.1f}%{a['over_hit'] * 100:>10.1f}%{a['p4_mean']:>9.3f}"
                  f"{md:>+10.4f}{(md / se if se > 0 else 0):>7.2f}")

    # ---------- f_model 网格 ----------
    grid = [0.40, 0.45, 0.50, 0.55, 0.60, 0.65, 0.70, 0.75, 0.80, 0.85]
    for mode, name in (('model_pre', 'λ无TTG修正'), ('model', 'λ=本库复算'),
                       ('model_anchored', 'λ+市场锚定'), ('model_prod', 'λ缩放到生产水平 2.725')):
        print('\n' + '=' * 92)
        print(f'f_model 网格 [{name}] (pools/league 校准开启; 训练 <{VAL_SPLIT_DATE} / 验证 >=)')
        print('=' * 92)
        print(f"{'f':>6}{'train_LL':>10}{'train_Br':>10}{'train_T1':>10}"
              f"{'val_LL':>10}{'val_Br':>10}{'val_T1':>10}{'val_OU':>10}")
        for f in grid:
            at = agg(run(train, mode, f))
            av = agg(run(valid, mode, f))
            print(f"{f:>6.3f}{at['ll']:>10.4f}{at['brier']:>10.4f}{at['top1'] * 100:>9.1f}%"
                  f"{av['ll']:>10.4f}{av['brier']:>10.4f}{av['top1'] * 100:>9.1f}%"
                  f"{av['over_hit'] * 100:>9.1f}%")

    # ---------- 尾部修正网格 (两个方向) ----------
    for mode, name in (('model', 'λ=本库复算'), ('model_anchored', 'λ+市场锚定'),
                       ('model_prod', 'λ缩放到生产水平 2.725')):
        print('\n' + '=' * 92)
        print(f'尾部修正网格 [{name}] (f=0.70, 仅验证集; factor>1 放大该桶)')
        print('=' * 92)
        print(f"{'修正':<22}{'val_LL':>10}{'val_Br':>10}{'val_T1':>10}{'Brier4+':>10}{'P(4+)':>9}{'P(7+)':>8}")
        cands = [('无', None, 1.0)]
        for tb in (0.80, 0.90, 1.05, 1.10):
            cands.append((f'4+ ×{tb:.2f}', None, tb))
        for tf in (0.70, 0.80, 0.90):
            cands.append((f'6球&7+ ×{tf:.2f}', {'6球': tf, '7+球': tf}, 1.0))
        for tag, facs, tb in cands:
            va = run(valid, mode, 0.70, tb, facs)
            av = agg(va)
            p7_mean = sum(_p7(fuse(r[mode], r['market'], 0.70, tb, pools_calib, r['league'],
                                   league_pat, facs)) for r in valid) / max(len(valid), 1)
            print(f"{tag:<22}{av['ll']:>10.4f}{av['brier']:>10.4f}{av['top1'] * 100:>9.1f}%"
                  f"{av['brier4']:>10.4f}{av['p4_mean']:>9.3f}{p7_mean:>8.3f}")

    # ---------- 结构诊断 ----------
    print('\n' + '=' * 92)
    print('结构诊断 (全样本平均预测分布)')
    print('=' * 92)
    act = [0] * 8
    for r in rows:
        act[min(r['total'], 7)] += 1
    n = len(rows)
    cols = {
        'f=0.70': ('model', 0.70, 1.0, None),
        'f=0.55': ('model', 0.55, 1.0, None),
        '锚定f=0.70': ('model_anchored', 0.70, 1.0, None),
        '仅市场': (None, 0.0, 1.0, None),
    }
    sums = {k: [0.0] * 8 for k in cols}
    for r in rows:
        for name, (mode, f, tb, facs) in cols.items():
            p = r['market'] if mode is None else fuse(r[mode], r['market'], f, tb,
                                                     pools_calib, r['league'], league_pat, facs)
            for k in range(8):
                sums[name][k] += p.get(f'{k}球' if k < 7 else '7+球', 0) / n
    header = ''.join(f'{k:>10}' for k in cols)
    print(f"{'球数':>6}{'实际':>8}{header}")
    for k in range(8):
        row = ''.join(f'{sums[k2][k] * 100:>9.1f}%' for k2 in cols)
        print(f"{k if k < 7 else '7+':>6}{act[k] / n * 100:>7.1f}%{row}")
    lam_mean = sum(r['lam_total'] for r in rows) / n
    lam_pre = sum(r['lam_pre_h'] + r['lam_pre_a'] for r in rows) / n
    act_mean = sum(r['total'] for r in rows) / n
    print(f"\nλ总: 修正前={lam_pre:.3f}  修正后={lam_mean:.3f}  实际={act_mean:.3f}"
          f"  偏差={lam_mean - act_mean:+.3f}")

    # ---------- Top1 选择规则对比 ----------
    print('\n' + '=' * 92)
    print('Top1 选择规则对比 (生产动态权重 f; 双选阈值单位=百分点)')
    print('=' * 92)
    THRS = [0.5, 1.0, 1.5, 2.0, 3.0]

    def _rules(rows_):
        st = {'argmax': [0, 0.0], 'median': [0, 0.0]}
        for t in THRS:
            st[f'dual@{t}'] = [0, 0.0]   # [命中场次, 注数]
        gaps = []
        for r in rows_:
            p = fuse(r['model'], r['market'], prod_f(r), 1.0, pools_calib,
                     r['league'], league_pat)
            act = bucket(r['total'])
            s = sorted(LABELS, key=lambda k: p.get(k, 0.0), reverse=True)
            gaps.append((p[s[0]] - p[s[1]]) * 100)
            st['argmax'][0] += 1 if s[0] == act else 0
            st['argmax'][1] += 1
            acc, med = 0.0, 0
            for k in range(8):
                acc += p.get(f'{k}球' if k < 7 else '7+球', 0.0)
                if acc >= 0.5:
                    med = k
                    break
            st['median'][0] += 1 if (f'{med}球' if med < 7 else '7+球') == act else 0
            st['median'][1] += 1
            for t in THRS:
                pick = [s[0], s[1]] if (p[s[0]] - p[s[1]]) * 100 < t else [s[0]]
                st[f'dual@{t}'][0] += 1 if act in pick else 0
                st[f'dual@{t}'][1] += len(pick)
        return st, gaps

    for tag, sub in (('全样本', rows), ('验证集', valid)):
        st, gaps = _rules(sub)
        n_ = len(sub)
        print(f'\n[{tag}] n={n_}  argmax/次优概率差中位数={sorted(gaps)[n_ // 2]:.2f}pp'
              f'  <1.0pp 占比={sum(1 for g in gaps if g < 1.0) / n_ * 100:.1f}%')
        print(f"{'规则':<16}{'覆盖场次':>10}{'覆盖率':>9}{'注数':>8}{'每注命中':>10}{'vs argmax':>11}")
        base_cov = st['argmax'][0]
        for k, (hit, picks) in st.items():
            print(f"{k:<16}{hit:>10}{hit / n_ * 100:>8.1f}%{picks:>8.0f}"
                  f"{hit / max(picks, 1) * 100:>9.1f}%{(hit - base_cov) / n_ * 100:>10.1f}pp")

    # ---------- Brier 改进实验: 向气候基准对数线性收缩 ----------
    print('\n' + '=' * 92)
    print('Brier 改进实验: q ∝ p^(1-w) × base^w  (base=训练集实际进球分布, w=0 即现状)')
    print('=' * 92)

    def _probs(rows_):
        out = []
        for r in rows_:
            p = fuse(r['model'], r['market'], prod_f(r), 1.0, pools_calib,
                     r['league'], league_pat)
            out.append(({k: max(p.get(k, 0.0), 1e-9) for k in LABELS}, bucket(r['total'])))
        return out

    tr_p, va_p = _probs(train), _probs(valid)
    clim = {k: 1.0 for k in LABELS}
    for _, act in tr_p:
        clim[act] += 1.0
    tot_clim = sum(clim.values())
    clim = {k: v / tot_clim for k, v in clim.items()}

    def _eval(pp, w):
        bs = ll = 0.0
        for p, act in pp:
            q = {k: (p[k] ** (1.0 - w)) * (clim[k] ** w) for k in LABELS}
            s = sum(q.values())
            q = {k: v / s for k, v in q.items()}
            bs += sum((q[k] - (1.0 if k == act else 0.0)) ** 2 for k in LABELS)
            ll -= math.log(q[act])
        return bs / len(pp), ll / len(pp)

    print(f"{'w':>6}{'训练Brier':>12}{'验证Brier':>12}{'验证LogLoss':>13}{'vs w=0':>10}")
    b0, l0 = _eval(va_p, 0.0)
    best = (b0, 0.0)
    for w in [i * 0.05 for i in range(9)]:
        btr, _ = _eval(tr_p, w)
        bva, lva = _eval(va_p, w)
        print(f"{w:>6.2f}{btr:>12.4f}{bva:>12.4f}{lva:>13.4f}{bva - b0:>+10.4f}")
        if bva < best[0]:
            best = (bva, w)
    print(f'最优: w={best[1]:.2f}  验证Brier {b0:.4f} -> {best[0]:.4f} '
          f'({(best[0] - b0) * 100:+.2f} 百分点)')

    # 分桶校准诊断 + 4+ 尾部收缩 (Brier 口径)
    pred_sum = {k: 0.0 for k in LABELS}
    act_cnt = {k: 0 for k in LABELS}
    for p, a in va_p:
        for k in LABELS:
            pred_sum[k] += p[k]
        act_cnt[a] += 1
    nv = len(va_p)
    print(f"\n{'桶':<8}{'预测均值':>10}{'实际频率':>10}{'偏差':>9}")
    for k in LABELS:
        print(f"{k:<8}{pred_sum[k] / nv * 100:>9.1f}%{act_cnt[k] / nv * 100:>9.1f}%"
              f"{(pred_sum[k] - act_cnt[k]) / nv * 100:>+8.1f}pp")

    TAIL = set(LABELS[4:])   # 4球..7+球

    def _brier_one(p, a, g):
        q = {k: (p[k] * g if k in TAIL else p[k]) for k in LABELS}
        s = sum(q.values())
        return sum((q[k] / s - (1.0 if k == a else 0.0)) ** 2 for k in LABELS)

    print(f"\n{'尾部系数':>10}{'训练Brier':>12}{'验证Brier':>12}{'ΔBrier':>10}"
          f"{'t':>8}{'验证LogLoss':>13}")
    diffs0 = [_brier_one(p, a, 1.0) for p, a in va_p]
    for g in [1.0, 0.95, 0.9, 0.85, 0.8, 0.7]:
        bs = ll = 0.0
        for p, a in va_p:
            q = {k: (p[k] * g if k in TAIL else p[k]) for k in LABELS}
            s = sum(q.values())
            q = {k: v / s for k, v in q.items()}
            bs += sum((q[k] - (1.0 if k == a else 0.0)) ** 2 for k in LABELS)
            ll -= math.log(q[a])
        btr = sum(_brier_one(p, a, g) for p, a in tr_p) / len(tr_p)
        d = [_brier_one(p, a, g) - d0 for (p, a), d0 in zip(va_p, diffs0)]
        md = sum(d) / len(d)
        se = (sum((x - md) ** 2 for x in d) / (len(d) - 1) / len(d)) ** 0.5
        t = md / se if se > 0 else 0.0
        print(f"{g:>10.2f}{btr:>12.4f}{bs / nv:>12.4f}{md:>+10.4f}{t:>8.2f}{ll / nv:>13.4f}")

    # ---------- 配对显著性检验 ----------
    print('\n' + '=' * 92)
    print('配对显著性检验 (验证集, 基线=现网 f=0.70 + pools/league)')
    print('=' * 92)
    base = run(valid, 'model', 0.70)
    cases = [(f'f={f:.2f}', mode, f, 1.0, None)
             for f in (0.40, 0.50, 0.55, 0.60, 0.80)
             for mode in ('model',)]
    cases += [('λ无TTG修正 f=0.70', 'model_pre', 0.70, 1.0, None),
              ('λ无TTG修正 f=0.55', 'model_pre', 0.55, 1.0, None),
              ('λ缩放生产 f=0.70', 'model_prod', 0.70, 1.0, None),
              ('λ缩放生产 f=0.55', 'model_prod', 0.55, 1.0, None),
              ('λ缩放生产 f=0.80', 'model_prod', 0.80, 1.0, None),
              ('4+ ×0.80', 'model', 0.70, 0.80, None),
              ('6球&7+ ×0.80', 'model', 0.70, 1.0, {'6球': 0.8, '7+球': 0.8}),
              ('4+ ×0.80 + f=0.55', 'model', 0.55, 0.80, None)]
    print(f"{'候选':<24}{'ΔLL':>10}{'SE':>9}{'t':>8}{'结论':>12}")
    for tag, mode, f, tb, facs in cases:
        cs = run(valid, mode, f, tb, facs)
        m, se, t = paired(base, cs)
        verdict = '显著更优' if t < -1.96 else ('显著更差' if t > 1.96 else '无显著差异')
        print(f"{tag:<24}{m:>+10.4f}{se:>9.4f}{t:>8.2f}{verdict:>12}")

    validate_verify_history(rows, pools_calib, league_pat)

    # ---------- 逐场落盘 ----------
    with open(PRED_DUMP, 'w', encoding='utf-8') as f:
        f.write('date,league,home,away,total,lam_h,lam_a,top1_f70,p_act_f70\n')
        for r in rows:
            p = fuse(r['model'], r['market'], 0.70, 1.0, pools_calib, r['league'], league_pat)
            s = score(p, bucket(r['total']), r['total'])
            f.write(f"{r['date']},{r['league']},{r['home']},{r['away']},{r['total']},"
                    f"{r['lam_h']:.3f},{r['lam_a']:.3f},{s['top1_label']},{s['p_act']:.4f}\n")
    print(f'\n逐场结果: {PRED_DUMP}')


if __name__ == '__main__':
    main()
