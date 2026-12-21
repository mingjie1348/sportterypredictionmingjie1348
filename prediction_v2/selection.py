"""V2 数值选场核心 (纯函数, 影子策略; 不接生产注单)。"""
from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class SelectionPolicy:
    min_probability: float = 0.50
    min_ev: float = 0.02
    max_odds: float = 3.50
    min_quality: float = 0.60
    allow_draw: bool = True
    markets: tuple[str, ...] = ('HAD', 'HHAD')


@dataclass(frozen=True)
class SelectionCandidate:
    market: str
    option: str
    label: str
    probability: float | None
    odds: float | None
    is_open: bool
    data_quality: float | None
    goal_line: float | None = None
    risk_flags: tuple[str, ...] = ()

    @property
    def key(self):
        return f'{self.market}:{self.option}'


@dataclass(frozen=True)
class Selection:
    key: str
    market: str
    option: str
    label: str
    probability: float
    odds: float
    ev: float
    roi: float
    data_quality: float
    goal_line: float | None
    stake: None = None
    multiplier: None = None
    potential_payout: None = None


def _rejection_reasons(candidate, policy):
    reasons = []
    if not candidate.is_open:
        reasons.append('market_closed')
    if candidate.market not in policy.markets:
        reasons.append('market_not_allowed')
    if not policy.allow_draw and candidate.option in ('D', 'HHAD_D'):
        reasons.append('draw_not_allowed')
    p, o, q = candidate.probability, candidate.odds, candidate.data_quality
    if p is None or not math.isfinite(p) or not 0.0 < p < 1.0:
        reasons.append('probability_missing_or_invalid')
    if o is None or not math.isfinite(o) or o <= 1.0:
        reasons.append('odds_missing_or_invalid')
    if q is None or not math.isfinite(q) or not 0.0 <= q <= 1.0:
        reasons.append('quality_missing_or_invalid')
    if candidate.market == 'HHAD' and (candidate.goal_line is None or candidate.goal_line == 0):
        reasons.append('goal_line_missing_or_invalid')
    if candidate.risk_flags:
        reasons.append('risk_flags')
    if p is not None and o is not None and math.isfinite(p) and math.isfinite(o):
        if p < policy.min_probability:
            reasons.append('below_min_probability')
        if p * o - 1.0 < policy.min_ev:
            reasons.append('below_min_ev')
        if o > policy.max_odds:
            reasons.append('above_max_odds')
    if q is not None and math.isfinite(q) and q < policy.min_quality:
        reasons.append('below_min_quality')
    return tuple(reasons)


def rank_candidates(candidates, policy=SelectionPolicy()):
    accepted, rejected = [], []
    for candidate in candidates:
        reasons = _rejection_reasons(candidate, policy)
        if reasons:
            rejected.append((candidate, reasons))
            continue
        ev = candidate.probability * candidate.odds - 1.0
        accepted.append((ev, candidate.probability, -candidate.odds, candidate))
    accepted.sort(key=lambda x: (x[0], x[1], x[2], x[3].key), reverse=True)
    return tuple(item[3] for item in accepted), tuple(rejected)


def select_best(candidates, policy=SelectionPolicy()):
    ranked, rejected = rank_candidates(candidates, policy)
    if not ranked:
        return None, rejected
    candidate = ranked[0]
    return Selection(
        key=candidate.key, market=candidate.market, option=candidate.option,
        label=candidate.label, probability=candidate.probability, odds=candidate.odds,
        ev=candidate.probability * candidate.odds - 1.0,
        roi=candidate.probability * candidate.odds - 1.0,
        data_quality=candidate.data_quality, goal_line=candidate.goal_line,
    ), rejected


OPTION_INDEX = {'H': 0, 'D': 1, 'A': 2,
                'HHAD_H': 0, 'HHAD_D': 1, 'HHAD_A': 2}


def candidates_from_row(row, probability_key):
    market = row.get('market_name') or row['market']
    prefix = 'HHAD_' if market == 'HHAD' else ''
    labels = ('让胜', '让平', '让负') if market == 'HHAD' else ('主胜', '平局', '客胜')
    probs, odds = row[probability_key], row['odds']
    return tuple(SelectionCandidate(
        market=market, option=prefix + option, label=label,
        probability=probs[i], odds=odds[i], is_open=True,
        data_quality=row.get('data_quality'), goal_line=row.get('goal_line'),
    ) for i, (option, label) in enumerate(zip(('H', 'D', 'A'), labels)))


def settle(selection, target):
    if selection is None:
        return None
    return selection.odds - 1.0 if OPTION_INDEX[selection.option] == target else -1.0


def evaluate_rows(rows, probability_key, policy=SelectionPolicy()):
    outcomes = []
    for row in rows:
        decision, _rejected = select_best(candidates_from_row(row, probability_key), policy)
        roi = settle(decision, row['target'])
        outcomes.append({
            'match_id': row['match_id'], 'date': row['date'],
            'key': decision.key if decision else None, 'roi': roi,
            'odds': decision.odds if decision else None,
        })
    return tuple(outcomes)


def summarize_outcomes(outcomes):
    bets = [x for x in outcomes if x['roi'] is not None]
    n = len(bets)
    return {
        'matches': len(outcomes), 'bets': n,
        'hit_rate': round(sum(x['roi'] > 0 for x in bets) / n, 6) if n else None,
        'roi': round(sum(x['roi'] for x in bets) / n, 6) if n else None,
        'profit_units': round(sum(x['roi'] for x in bets), 6),
        'avg_odds': round(sum(x['odds'] for x in bets) / n, 4) if n else None,
    }
