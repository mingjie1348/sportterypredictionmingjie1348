"""V2 历史样本构建器 (只读, 缺失不补值)。

口径:
  - 赔率: 每场每市场最后一期有效快照 (closing); 历史库无开球时间, 不声称已证明 pre-kickoff。
  - 滚动/Elo/休息: 只取 match_date 严格早于本场的记录。
  - xG: 默认读取存储 proxy; strict_xg_asof 时逐比赛日重新拟合, 且同日/未来赛果不参与。
  - 目标: HAD 胜/平/负; HHAD 让胜/让平/让负 (主队 adjusted margin = 净胜球 + goalLine)。
  - 任何必要字段缺失的样本直接跳过, 不用 0/均值/估算填充。
"""
from __future__ import annotations

import bisect
import os
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
from types import SimpleNamespace

from engine.math import shin_method

FEATURE_NAMES = (
    'market_shin_h', 'market_shin_d', 'market_shin_a',
    'market_norm_h', 'market_norm_d', 'market_norm_a', 'market_overround',
    'elo_home', 'elo_away', 'elo_diff',
    'roll6_gf_home', 'roll6_ga_home', 'roll6_gf_away', 'roll6_ga_away',
    'roll10_gf_home', 'roll10_ga_home', 'roll10_gf_away', 'roll10_ga_away',
    'form_home', 'form_away', 'rest_home', 'rest_away',
    'xg_for_diff', 'xg_against_diff', 'roll_games_home', 'roll_games_away',
)
DIRS = ('H', 'D', 'A')
HHAD_DIRS = ('让胜', '让平', '让负')


@dataclass(frozen=True)
class MarketSample:
    match_id: int
    match_key: str
    date: str
    league: str
    home: str
    away: str
    market: str
    odds: tuple[float, float, float]
    market_probs: tuple[float, float, float]
    target: int
    goal_line: float | None
    features: tuple[float | None, ...]
    feature_asof: str | None
    snapshot_seq: int
    snapshot_time: str | None


@dataclass(frozen=True)
class Dataset:
    samples: tuple[MarketSample, ...]
    metadata: dict


def parse_goal_line(raw):
    if raw is None:
        return None
    try:
        v = float(str(raw).replace('+', ''))
    except (TypeError, ValueError):
        return None
    return v if v != 0 else None


def had_target(home_score, away_score):
    if home_score is None or away_score is None:
        return None
    return 0 if home_score > away_score else (2 if home_score < away_score else 1)


def hhad_target(home_score, away_score, goal_line):
    if home_score is None or away_score is None or goal_line is None:
        return None
    adjusted = (home_score - away_score) + goal_line
    return 0 if adjusted > 0 else (2 if adjusted < 0 else 1)


def _index_rows(conn, sql):
    idx = defaultdict(lambda: ([], []))
    for row in conn.execute(sql):
        idx[row['team_name']][0].append(row['match_date'])
        idx[row['team_name']][1].append(row)
    for dates, rows in idx.values():
        order = sorted(range(len(dates)), key=lambda i: (dates[i], rows[i]['id']))
        dates[:] = [dates[i] for i in order]
        rows[:] = [rows[i] for i in order]
    return idx


def _before(idx, team, date):
    entry = idx.get(team)
    if not entry:
        return None
    dates, rows = entry
    i = bisect.bisect_left(dates, date) - 1
    return rows[i] if i >= 0 else None


def _index_xg_rows(rows):
    idx = defaultdict(lambda: ([], []))
    for row_id, row in enumerate(rows, 1):
        date = row.match_date if hasattr(row, 'match_date') else row.date
        home = row.home_team if hasattr(row, 'home_team') else row.home
        away = row.away_team if hasattr(row, 'away_team') else row.away
        for team, xf, xa in ((home, row.home_xg, row.away_xg),
                             (away, row.away_xg, row.home_xg)):
            idx[team][0].append(date)
            idx[team][1].append({'id': row_id, 'match_date': date,
                                 'xf': xf, 'xa': xa})
    for dates, entries in idx.values():
        order = sorted(range(len(dates)), key=lambda i: (dates[i], entries[i]['id']))
        dates[:] = [dates[i] for i in order]
        entries[:] = [entries[i] for i in order]
    return idx


def _xg_index(conn):
    rows = conn.execute(
        'SELECT match_date, home_team, away_team, home_xg, away_xg '
        'FROM team_xg WHERE home_xg IS NOT NULL AND away_xg IS NOT NULL '
        'ORDER BY match_date, home_team, away_team'
    ).fetchall()
    return _index_xg_rows([SimpleNamespace(**dict(row)) for row in rows])


def _strict_xg_index(conn, *, min_fit_matches, min_scale_matches):
    from scripts.xg_asof import XgRow, reconstruct_asof

    raw = conn.execute('''
        SELECT match_date, league, home_team, away_team, home_goals, away_goals,
               home_xg, away_xg, home_xg_shot, away_xg_shot, source,
               home_shots, away_shots, home_sot, away_sot
        FROM team_xg
        WHERE home_goals IS NOT NULL AND away_goals IS NOT NULL
          AND home_xg_shot IS NOT NULL AND away_xg_shot IS NOT NULL
          AND home_shots IS NOT NULL AND away_shots IS NOT NULL
          AND home_sot IS NOT NULL AND away_sot IS NOT NULL
          AND source IS NOT NULL
        ORDER BY match_date, source, home_team, away_team
    ''').fetchall()
    rebuilt, diagnostics = reconstruct_asof(
        [XgRow(*row) for row in raw],
        min_fit_matches=min_fit_matches,
        min_scale_matches=min_scale_matches,
    )
    blended = [
        row._replace(
            home_xg=round(0.5 * row.home_xg_shot + 0.5 * row.home_goals, 4),
            away_xg=round(0.5 * row.away_xg_shot + 0.5 * row.away_goals, 4),
        )
        for row in rebuilt
    ]
    diagnostics.update({
        'feature_mode': 'strict_asof_proxy',
        'is_real_xg': False,
        'shot_proxy_blend_weight': 0.5,
    })
    return _index_xg_rows(blended), diagnostics


def _xg_mean(idx, team, date, n=6):
    entry = idx.get(team)
    if not entry:
        return None, None, None
    dates, rows = entry
    i = bisect.bisect_left(dates, date)
    part = rows[max(0, i - n):i]
    if not part:
        return None, None, None
    return (sum(r['xf'] for r in part) / len(part),
            sum(r['xa'] for r in part) / len(part), part[-1]['match_date'])


def _team_dates(conn):
    idx = defaultdict(list)
    for row in conn.execute(
            'SELECT home_team, away_team, match_date FROM historical_matches '
            'ORDER BY match_date, id'):
        idx[row['home_team']].append(row['match_date'])
        idx[row['away_team']].append(row['match_date'])
    for dates in idx.values():
        dates.sort()
    return idx


def _rest(team_idx, team, date):
    dates = team_idx.get(team) or []
    i = bisect.bisect_left(dates, date) - 1
    if i < 0:
        return None, None
    prev = dates[i]
    try:
        days = (datetime.strptime(date, '%Y-%m-%d') -
                datetime.strptime(prev, '%Y-%m-%d')).days
    except ValueError:
        return None, None
    return days, prev


def _team_features(conn, rolling_idx, elo_idx, xg_idx, team_idx, row):
    home, away, date = row['home_team'], row['away_team'], row['match_date']
    rh, ra = _before(rolling_idx, home, date), _before(rolling_idx, away, date)
    eh, ea = _before(elo_idx, home, date), _before(elo_idx, away, date)
    xgh, xga, xgh_date = _xg_mean(xg_idx, home, date)
    xah, xaa, xga_date = _xg_mean(xg_idx, away, date)
    rest_h, rest_h_date = _rest(team_idx, home, date)
    rest_a, rest_a_date = _rest(team_idx, away, date)

    def v(obj, key):
        return obj[key] if obj is not None and key in obj.keys() else None

    elo_h, elo_a = v(eh, 'elo_pre_k30'), v(ea, 'elo_pre_k30')
    feats = (
        elo_h, elo_a, (elo_h - elo_a) if elo_h is not None and elo_a is not None else None,
        v(rh, 'avg_gf_overall_post'), v(rh, 'avg_ga_overall_post'),
        v(ra, 'avg_gf_overall_post'), v(ra, 'avg_ga_overall_post'),
        v(rh, 'avg_gf_overall_10_post'), v(rh, 'avg_ga_overall_10_post'),
        v(ra, 'avg_gf_overall_10_post'), v(ra, 'avg_ga_overall_10_post'),
        v(rh, 'form_wr_post'), v(ra, 'form_wr_post'), rest_h, rest_a,
        (xgh - xah) if xgh is not None and xah is not None else None,
        (xga - xaa) if xga is not None and xaa is not None else None,
        v(rh, 'games_total_post'), v(ra, 'games_total_post'),
    )
    asofs = [x for x in (v(rh, 'match_date'), v(ra, 'match_date'),
                         v(eh, 'match_date'), v(ea, 'match_date'),
                         xgh_date, xga_date, rest_h_date, rest_a_date) if x]
    return feats, max(asofs) if asofs else None


def _latest_odds_sql(markets):
    marks = ','.join('?' for _ in markets)
    return f'''
        WITH ranked AS (
          SELECT o.*, ROW_NUMBER() OVER (
            PARTITION BY o.match_db_id, o.odds_type
            ORDER BY o.update_time DESC, o.id DESC) AS rn
          FROM odds_change_history o
          WHERE o.odds_type IN ({marks})
            AND o.h > 1 AND o.d > 1 AND o.a > 1
        )
        SELECT m.id, m.sporttery_match_id, m.match_date, m.league,
               m.home_team, m.away_team, m.home_score, m.away_score,
               m.sp_match_num, r.odds_type, r.h, r.d, r.a, r.goal_line,
               r.seq, r.update_time
        FROM ranked r JOIN historical_matches m ON m.id = r.match_db_id
        WHERE r.rn = 1 AND m.home_score IS NOT NULL AND m.away_score IS NOT NULL
        ORDER BY m.match_date, m.id, r.odds_type
    '''


def _snapshot_schema_evidence(conn):
    names = {'kickoff', 'kickoff_time', 'match_time', 'start_time', 'starttime'}

    def candidates(table):
        return [
            row['name'] for row in conn.execute(f'PRAGMA table_info({table})')
            if row['name'].lower() in names
        ]

    return {
        'historical_matches_kickoff_columns': candidates('historical_matches'),
        'odds_change_history_kickoff_columns': candidates('odds_change_history'),
        'update_time_semantics': 'odds_update_time_not_kickoff',
    }


def build_dataset(db_path, markets=('HAD', 'HHAD'), *, strict_xg_asof=False,
                  min_xg_fit_matches=200, min_xg_scale_matches=30):
    """构建历史样本; 返回 Dataset。数据库始终只读。"""
    if not os.path.isfile(db_path):
        raise FileNotFoundError(db_path)
    uri = 'file:' + os.path.abspath(db_path).replace('\\', '/') + '?mode=ro&immutable=1'
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        snapshot_schema_evidence = _snapshot_schema_evidence(conn)
        rolling_idx = _index_rows(conn, 'SELECT * FROM team_rolling_stats')
        elo_idx = _index_rows(conn, 'SELECT * FROM team_elo_history')
        if strict_xg_asof:
            xg_idx, xg_diagnostics = _strict_xg_index(
                conn, min_fit_matches=min_xg_fit_matches,
                min_scale_matches=min_xg_scale_matches,
            )
        else:
            xg_idx, xg_diagnostics = _xg_index(conn), None
        team_idx = _team_dates(conn)
        rows = conn.execute(_latest_odds_sql(tuple(m.lower() for m in markets)),
                            tuple(m.lower() for m in markets)).fetchall()
        samples = []
        skipped = Counter()
        for row in rows:
            market = row['odds_type'].upper()
            gl = parse_goal_line(row['goal_line']) if market == 'HHAD' else None
            target = (hhad_target(row['home_score'], row['away_score'], gl)
                      if market == 'HHAD' else
                      had_target(row['home_score'], row['away_score']))
            if target is None:
                skipped['bad_target'] += 1
                continue
            odds = (float(row['h']), float(row['d']), float(row['a']))
            norm = [1.0 / o for o in odds]
            s = sum(norm)
            norm = [p / s for p in norm]
            shin = tuple(shin_method(odds))
            team_feats, asof = _team_features(
                conn, rolling_idx, elo_idx, xg_idx, team_idx, row)
            feats = shin + tuple(norm) + (s - 1.0,) + team_feats
            if len(feats) != len(FEATURE_NAMES):
                raise RuntimeError('V2 feature contract mismatch')
            samples.append(MarketSample(
                match_id=row['id'],
                match_key=row['sp_match_num'] or str(row['sporttery_match_id']),
                date=row['match_date'], league=row['league'],
                home=row['home_team'], away=row['away_team'], market=market,
                odds=odds, market_probs=shin, target=target, goal_line=gl,
                features=feats, feature_asof=asof,
                snapshot_seq=row['seq'], snapshot_time=row['update_time'],
            ))
    finally:
        conn.close()

    samples = tuple(sorted(samples, key=lambda s: (s.date, s.match_id, s.market)))
    by_market = Counter(s.market for s in samples)
    targets = {m: dict(Counter(s.target for s in samples if s.market == m))
               for m in markets}
    meta = {
        'source': os.path.abspath(db_path),
        'snapshot_mode': 'closing',
        'snapshot_pre_kickoff_verified': False,
        'snapshot_pre_kickoff_status': 'unverifiable_full_history',
        'snapshot_schema_evidence': snapshot_schema_evidence,
        'snapshot_note': (
            '历史库无可靠开球时间; update_time 仅为赔率更新时间; '
            '预测 JSON/CSV 只能部分关联, 不用于全量 pre-kickoff 证明'
        ),
        'xg_feature_mode': ('strict_asof_proxy' if strict_xg_asof
                            else 'stored_proxy_unverified_asof'),
        'xg_asof': xg_diagnostics,
        'n_samples': len(samples),
        'n_matches': len({s.match_id for s in samples}),
        'markets': dict(by_market),
        'target_counts': targets,
        'skipped': dict(skipped),
        'date_range': ([samples[0].date, samples[-1].date] if samples else None),
        'feature_names': list(FEATURE_NAMES),
    }
    return Dataset(samples=samples, metadata=meta)
