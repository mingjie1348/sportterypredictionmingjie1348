"""严格 as-of 重建射门代理 xG，仅供离线影子回测使用。"""
from __future__ import annotations

from collections import defaultdict
from itertools import groupby
from typing import NamedTuple

import numpy as np


MAJOR_LEAGUES = frozenset({'英超', '西甲', '意甲', '德甲', '法甲'})


class XgRow(NamedTuple):
    date: str
    league: str
    home: str
    away: str
    home_goals: int
    away_goals: int
    home_xg: float
    away_xg: float
    home_xg_shot: float
    away_xg_shot: float
    source: str
    home_shots: int
    away_shots: int
    home_sot: int
    away_sot: int

    @property
    def key(self):
        return self.date, self.league, self.home, self.away, self.source


def valid_raw_row(row):
    values = (row.home_goals, row.away_goals, row.home_shots, row.away_shots,
              row.home_sot, row.away_sot)
    return (all(value is not None for value in values)
            and min(values) >= 0
            and row.home_sot <= row.home_shots
            and row.away_sot <= row.away_shots)


def fit_coefficients(rows):
    """无截距 OLS: goals = a*射正 + b*(射门-射正); 秩不足时拒绝拟合。"""
    if not rows:
        return None
    x = np.asarray([
        feature
        for row in rows
        for feature in ((row.home_sot, row.home_shots - row.home_sot),
                        (row.away_sot, row.away_shots - row.away_sot))
    ], dtype=float)
    y = np.asarray([
        goal
        for row in rows
        for goal in (row.home_goals, row.away_goals)
    ], dtype=float)
    coef, _residuals, rank, _singular = np.linalg.lstsq(x, y, rcond=None)
    if rank < 2 or not np.isfinite(coef).all():
        return None
    return float(coef[0]), float(coef[1])


def league_scale(rows, coefficients, min_matches):
    """只用传入的历史行计算联赛水平校准；预测总和为 0 时拒绝校准。"""
    if len(rows) < min_matches:
        return None
    a, b = coefficients
    goals = sum(row.home_goals + row.away_goals for row in rows)
    predicted = sum(
        max(0.0, a * row.home_sot + b * (row.home_shots - row.home_sot))
        + max(0.0, a * row.away_sot + b * (row.away_shots - row.away_sot))
        for row in rows
    )
    return goals / predicted if predicted > 0 else None


def reconstruct_asof(rows, *, min_fit_matches=200, min_scale_matches=30):
    """逐比赛日冻结代理特征；同日赛果只在该日所有特征计算完后入历史。

    fd_shot 回归使用此前全部 fd_shot；ns_shot 回归使用此前五大联赛 fd_shot，
    与各自现有构建口径一致。联赛 scale 始终只使用同来源、同联赛的历史行。
    """
    if min_fit_matches < 2 or min_scale_matches < 1:
        raise ValueError('min_fit_matches 必须 >=2，min_scale_matches 必须 >=1')

    rows = list(rows)
    ordered = sorted((row for row in rows if valid_raw_row(row)),
                     key=lambda row: (row.date, row.source, row.home, row.away))
    fd_prior = []
    fd_major_prior = []
    fd_by_league = defaultdict(list)
    ns_by_league = defaultdict(list)
    rebuilt = []
    skipped = defaultdict(int)

    for _date, day_rows in groupby(ordered, key=lambda row: row.date):
        day = list(day_rows)
        fd_coef = fit_coefficients(fd_prior) if len(fd_prior) >= min_fit_matches else None
        ns_coef = fit_coefficients(fd_major_prior) if len(fd_major_prior) >= min_fit_matches else None

        for row in day:
            if row.source == 'fd_shot':
                coefficients = fd_coef
                prior = fd_by_league[row.league]
            elif row.source == 'ns_shot':
                coefficients = ns_coef
                prior = ns_by_league[row.league]
            else:
                skipped['unknown_source'] += 1
                continue
            if coefficients is None:
                skipped['fit_unavailable'] += 1
                continue
            scale = league_scale(prior, coefficients, min_scale_matches)
            if scale is None:
                skipped['scale_unavailable'] += 1
                continue
            a, b = coefficients
            home_shot_xg = max(0.0, a * row.home_sot + b * (row.home_shots - row.home_sot))
            away_shot_xg = max(0.0, a * row.away_sot + b * (row.away_shots - row.away_sot))
            rebuilt.append(row._replace(
                home_xg_shot=round(home_shot_xg * scale, 4),
                away_xg_shot=round(away_shot_xg * scale, 4),
            ))

        for row in day:
            if row.source == 'fd_shot':
                fd_prior.append(row)
                fd_by_league[row.league].append(row)
                if row.league in MAJOR_LEAGUES:
                    fd_major_prior.append(row)
            elif row.source == 'ns_shot':
                ns_by_league[row.league].append(row)

    source_counts = defaultdict(int)
    for row in rebuilt:
        source_counts[row.source] += 1
    diagnostics = {
        'input_rows': len(rows),
        'valid_raw_rows': len(ordered),
        'output_rows': len(rebuilt),
        'skipped_invalid_raw': len(rows) - len(ordered),
        'skipped_unknown_source': skipped['unknown_source'],
        'skipped_fit_unavailable': skipped['fit_unavailable'],
        'skipped_scale_unavailable': skipped['scale_unavailable'],
        'output_by_source': dict(sorted(source_counts.items())),
        'fd_fit_matches_at_end': len(fd_prior),
        'ns_fit_matches_at_end': len(fd_major_prior),
        'min_fit_matches': min_fit_matches,
        'min_scale_matches': min_scale_matches,
        'same_day_excluded': True,
        'future_excluded': True,
    }
    return rebuilt, diagnostics
