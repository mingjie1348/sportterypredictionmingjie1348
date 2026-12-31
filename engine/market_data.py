"""engine.market_data — 五玩法专有数据基础

每个玩法独立取数与特征构造, 缺失一律 None (不使用 0/均值/固定值兜底)。

数据来源:
  HAD : 维持现有四源融合 (市场/幂法/DC矩阵/Elo), 本模块不重复构造
  HHAD: historical_matches.sp_goal_line + 实际比分 → 让球线历史基率
  CRS : 竞彩 CRS/CRS_OTHER 官方赔率 → Shin 市场分布
  TTG : 竞彩 TTG 官方赔率 + 球队历史总进球倾向
  HAFU: 竞彩 HAFU 官方赔率 + 球队半场/全场比分 + 联赛 HT→FT 转移

设计原则:
  - 每个特征只服务一个玩法的预测目标, 不再五玩法共用同一套输入
  - 样本不足 / 数据缺失 → None, 由调用方跳过该源, 不做任何估算兜底
"""
from __future__ import annotations

import re
from datetime import date as _date

from .math import shin_method

# 各特征的最小样本门槛 (低于门槛 → None)
MIN_LINE_N = 60          # 让球线历史基率 (联赛 × 盘口线)
MIN_TEAM_N = 10          # 球队级总进球/半场比例
MIN_TRANSITION_N = 30    # 联赛 HT→FT 转移的每个半场方向样本

_HT_CODES = ('H', 'D', 'A')


def _fetch(conn_fn, sql, params):
    """执行只读查询; 连接/表缺失一律返回空列表。"""
    if not conn_fn:
        return []
    try:
        conn = conn_fn()
        if conn is None:
            return []
        return list(conn.execute(sql, params).fetchall())
    except Exception:
        return []


def _shin(odds):
    """赔率列表 → Shin 去水概率; 无效或不足两项返回 None。"""
    vals = []
    for o in odds:
        try:
            v = float(o)
        except (TypeError, ValueError):
            return None
        if v <= 1.0:
            return None
        vals.append(v)
    if len(vals) < 2:
        return None
    try:
        probs = shin_method(vals)
    except Exception:
        return None
    if not probs or abs(sum(probs) - 1.0) > 0.05:
        return None
    return probs


def _team_names(team, variants_fn):
    if not team:
        return []
    if variants_fn:
        try:
            vs = variants_fn(team)
            if vs:
                return list(vs)
        except Exception:
            pass
    return [team]


def _placeholders(n):
    return ','.join('?' for _ in range(n))


def _match_day(value):
    """只接受 YYYY-MM-DD 前缀; 无法确认比赛日 → None (避免把未来场次算进历史)。"""
    m = re.match(r'(\d{4}-\d{2}-\d{2})', str(value or ''))
    return m.group(1) if m else None


# ---------------------------------------------------------------- HHAD

def build_hhad_prior(line, league, match_date, conn_fn, params=None):
    """让球盘口线历史基率 — HHAD 专有。

    取同联赛、同盘口线的历史场次, 计算 (主队净胜球 + 盘口线) 的胜/平/负频率。
    同线样本不足时退到同侧(让球/受让)盘口, 作为弱先验 (见 pipeline 权重折减)。

    B-P1-3 (2026-12-31):
      - 时间衰减可选: 每场按 w = 0.5 ** (age_days / half_life_days) 加权;
        walk-forward 消融 (scripts/backtest_hhad_prior.py) 显示衰减对本先验
        Brier 单调变差 (365d/730d 分别 +0.0008/+0.0002), 故默认 half_life_days=0
        关闭衰减, 保留参数供后续联赛级重标定;
      - 同侧回退: 实测"按当前线平移判定"会显著变差 (side Brier 0.650→0.709),
        故保留各场自身盘口线口径, 但由 pipeline 视为弱先验 (权重折减);
      - 返回 n (原始样本数) 与 n_eff (衰减后有效样本数), 供 pipeline 按
        n_eff/(n_eff+k) 给权重; 样本不足 → None (不使用 0/均值兜底)。
    """
    from engine.bayesian_config import load_bayesian_params
    cfg = params or load_bayesian_params()['hhad_prior']
    min_n = int(cfg.get('min_n', MIN_LINE_N))
    half_life = float(cfg.get('half_life_days', 0.0))
    day = _match_day(match_date)
    if line is None or not league or not day:
        return None
    try:
        line = float(line)
        day_ord = _date.fromisoformat(day).toordinal()
    except (TypeError, ValueError):
        return None
    rows = _fetch(
        conn_fn,
        "SELECT match_date, home_score, away_score, sp_goal_line FROM historical_matches "
        "WHERE league=? AND match_date<? AND home_score IS NOT NULL "
        "AND away_score IS NOT NULL AND sp_goal_line IS NOT NULL "
        "ORDER BY match_date DESC LIMIT 1200",
        (league, day))
    if not rows:
        return None

    def _decay(date_value):
        if half_life <= 0:
            return 1.0
        d = _match_day(date_value)
        if not d:
            return 0.0
        try:
            age = max(0, day_ord - _date.fromisoformat(d).toordinal())
        except ValueError:
            return 0.0
        return 0.5 ** (age / half_life)

    exact = [r for r in rows if abs(float(r[3]) - line) < 1e-6]
    scope = 'exact'
    selected = exact
    if len(exact) < min_n:
        same_side = [r for r in rows if (float(r[3]) > 0) == (line > 0)]
        if len(same_side) < min_n:
            return None
        selected = same_side
        scope = 'side'

    hw = hd = hl = 0.0
    sw = 0.0
    for date_value, hs, as_, gl in selected:
        w = _decay(date_value)
        if w <= 0:
            continue
        sw += w
        gl_used = line if scope == 'exact' else float(gl)
        margin = float(hs) - float(as_) + gl_used
        if margin > 0:
            hw += w
        elif margin == 0:
            hd += w
        else:
            hl += w
    n = len(selected)
    if n <= 0 or sw <= 0:
        return None
    return {'probs': [hw / sw, hd / sw, hl / sw], 'n': n,
            'n_eff': round(sw, 2), 'line': line, 'scope': scope,
            'half_life_days': half_life}


# ---------------------------------------------------------------- CRS

def build_crs_market(crs_odds, crs_other):
    """竞彩比分官方赔率 → 比分市场分布 (CRS 专有)。

    crs_odds: {'1-0': odds, ...}; crs_other: {'胜其他': odds, ...}
    只有同时拿到足够多的列出比分时才作为市场源; 否则 None。
    other_total 仅在三个"其他"桶齐全时给出, 用于质量守恒融合。
    """
    if not isinstance(crs_odds, dict):
        return None
    listed = {}
    for k, o in crs_odds.items():
        try:
            v = float(o)
        except (TypeError, ValueError):
            continue
        if v > 1.0:
            listed[k] = v
    if len(listed) < 6:
        return None

    others = {}
    if isinstance(crs_other, dict):
        for k, o in crs_other.items():
            try:
                v = float(o)
            except (TypeError, ValueError):
                continue
            if v > 1.0:
                others[k] = v

    keys = list(listed) + list(others)
    probs = _shin([listed[k] for k in keys[:len(listed)]] +
                  [others[k] for k in keys[len(listed):]])
    if not probs or len(probs) != len(keys):
        return None

    market = {k: p for k, p in zip(listed, probs[:len(listed)])}
    other = {k: p for k, p in zip(others, probs[len(listed):])}
    other_total = sum(other.values()) if len(others) == 3 else None
    return {'market': market, 'other': other, 'other_total': other_total,
            'n': len(keys)}


# ---------------------------------------------------------------- TTG

def build_ttg_market(ttg_odds):
    """竞彩总进球官方赔率 → 档位市场分布 (TTG 专有)。

    只使用实际存在的档位 (不再用 get(k, 0) 补齐), 有效档位不足 6 个 → None。
    """
    if not isinstance(ttg_odds, dict):
        return None
    valid = {}
    for k, o in ttg_odds.items():
        try:
            key = int(k)
            v = float(o)
        except (TypeError, ValueError):
            continue
        if v > 1.0:
            valid[key] = v
    if len(valid) < 6:
        return None
    keys = sorted(valid)
    probs = _shin([valid[k] for k in keys])
    if not probs:
        return None
    return {'probs': {('7+球' if k >= 7 else f'{k}球'): p
                      for k, p in zip(keys, probs)},
            'depth': len(keys)}


def _team_total_rows(conn_fn, names, match_date, side):
    if not names:
        return []
    col = 'home_team' if side == 'home' else 'away_team'
    sql = ("SELECT home_score, away_score FROM historical_matches "
           f"WHERE {col} IN ({_placeholders(len(names))}) AND match_date<? "
           "AND home_score IS NOT NULL AND away_score IS NOT NULL "
           "ORDER BY match_date DESC LIMIT 40")
    return _fetch(conn_fn, sql, tuple(names) + (match_date or '9999-12-31',))


def build_ttg_team_profile(home_team, away_team, match_date, conn_fn,
                           variants_fn=None):
    """球队总进球倾向 — TTG 专有。

    主队看主场、客队看客场最近场次的"总进球≥3"比例。
    任一侧样本不足 MIN_TEAM_N → None, 不跨侧/跨队平均补足。
    """
    home_rows = _team_total_rows(
        conn_fn, _team_names(home_team, variants_fn), match_date, 'home')
    away_rows = _team_total_rows(
        conn_fn, _team_names(away_team, variants_fn), match_date, 'away')
    if not match_date or len(home_rows) < MIN_TEAM_N or len(away_rows) < MIN_TEAM_N:
        return None

    def _big_rate(rows):
        big = sum(1 for hs, as_ in rows if float(hs) + float(as_) >= 3)
        return big / len(rows)

    return {'home_big_rate': _big_rate(home_rows),
            'away_big_rate': _big_rate(away_rows),
            'home_n': len(home_rows), 'away_n': len(away_rows)}


# ---------------------------------------------------------------- HAFU

def _team_half_rows(conn_fn, names, match_date, side):
    if not names:
        return []
    col = 'home_team' if side == 'home' else 'away_team'
    sql = ("SELECT home_score, away_score, half_home_score, half_away_score "
           "FROM historical_matches "
           f"WHERE {col} IN ({_placeholders(len(names))}) AND match_date<? "
           "AND half_home_score IS NOT NULL AND half_away_score IS NOT NULL "
           "AND home_score IS NOT NULL AND away_score IS NOT NULL "
           "ORDER BY match_date DESC LIMIT 40")
    return _fetch(conn_fn, sql, tuple(names) + (match_date or '9999-12-31',))


def _ht_ratio(rows, side):
    if len(rows) < MIN_TEAM_N:
        return None
    if side == 'home':
        ht = sum(float(r[2]) for r in rows)
        ft = sum(float(r[0]) for r in rows)
    else:
        ht = sum(float(r[3]) for r in rows)
        ft = sum(float(r[1]) for r in rows)
    if ft <= 0:
        return None
    ratio = ht / ft
    # 物理边界: 半场占比必须在 (0,1) 内, 极端值视为数据不可用
    if ratio <= 0.0 or ratio >= 1.0:
        return None
    return ratio


def build_hafu_team_ratios(home_team, away_team, match_date, conn_fn,
                           variants_fn=None):
    """球队半场进球占比 — HAFU 专有。

    主队主场半场/全场进球比、客队客场半场/全场进球比。
    单侧不足 MIN_TEAM_N → 该侧 None (由调用方决定是否用联赛比例)。
    """
    home_rows = _team_half_rows(
        conn_fn, _team_names(home_team, variants_fn), match_date, 'home')
    away_rows = _team_half_rows(
        conn_fn, _team_names(away_team, variants_fn), match_date, 'away')
    if not match_date:
        return None
    home_ratio = _ht_ratio(home_rows, 'home')
    away_ratio = _ht_ratio(away_rows, 'away')
    if home_ratio is None and away_ratio is None:
        return None
    return {'home_ratio': home_ratio, 'away_ratio': away_ratio,
            'home_n': len(home_rows), 'away_n': len(away_rows)}


def build_hafu_transition(adv_calib, league):
    """联赛 HT→FT 转移 — HAFU 专有。

    结构: {'H': {'H':p,'D':p,'A':p,'sample':n}, 'D':..., 'A':...}
    任一半场方向样本 < MIN_TRANSITION_N → None。
    """
    if not league or not isinstance(adv_calib, dict):
        return None
    table = adv_calib.get('ht_ft_transition') or {}
    row = table.get(league)
    if not row:
        short = re.sub(r'_\d{4}(-\d{2})?$', '', league)
        if short != league:
            row = table.get(short)
    if not isinstance(row, dict):
        return None

    out = {}
    min_n = None
    for code in _HT_CODES:
        cell = row.get(code)
        if not isinstance(cell, dict):
            return None
        n = cell.get('sample')
        if n is None or n < MIN_TRANSITION_N:
            return None
        vals = {k: cell.get(k) for k in _HT_CODES}
        if any(v is None for v in vals.values()):
            return None
        s = sum(float(v) for v in vals.values())
        if s <= 0:
            return None
        out[code] = {k: float(v) / s for k, v in vals.items()}
        min_n = n if min_n is None else min(min_n, n)
    return {'probs': out, 'n': int(min_n)}


def build_hafu_market(hafu_odds):
    """竞彩半全场官方赔率 → 九格市场分布 (HAFU 专有)。

    九格必须齐全, 任一缺失/停售 → None (不把缺失格当 0)。
    """
    if not isinstance(hafu_odds, dict):
        return None
    keys = ['胜胜', '胜平', '胜负', '平胜', '平平', '平负', '负胜', '负平', '负负']
    if any(k not in hafu_odds for k in keys):
        return None
    probs = _shin([hafu_odds[k] for k in keys])
    if not probs:
        return None
    return {k: p for k, p in zip(keys, probs)}


# ---------------------------------------------------------------- 汇总

def build_market_features(sp, *, league='', match_date='',
                          home_team='', away_team='', hhad=None,
                          adv_calib=None, conn_fn=None, variants_fn=None):
    """一次性构造五玩法中四个玩法 (HAD 使用现有四源) 的专有数据。

    返回嵌套 dict; 任一子项缺失即为 None, 调用方必须跳过而不是补值。
    """
    bonus = (sp or {}).get('sporttery_bonus') or {}
    line = None
    if isinstance(hhad, dict):
        line = hhad.get('goalLine')
    return {
        'hhad': {'prior': build_hhad_prior(line, league, match_date, conn_fn)},
        'crs': build_crs_market(bonus.get('crs'),
                                bonus.get('crs_other')),
        'ttg': {
            'market': build_ttg_market(bonus.get('ttg')),
            'team': build_ttg_team_profile(home_team, away_team, match_date,
                                           conn_fn, variants_fn),
        },
        'hafu': {
            'market': build_hafu_market(bonus.get('hafu')),
            'team': build_hafu_team_ratios(home_team, away_team, match_date,
                                           conn_fn, variants_fn),
            'transition': build_hafu_transition(adv_calib, league),
        },
    }
