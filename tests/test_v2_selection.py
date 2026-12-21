from dataclasses import replace

from prediction_v2.selection import (
    SelectionCandidate, SelectionPolicy, candidates_from_row, evaluate_rows,
    rank_candidates, select_best, settle, summarize_outcomes,
)


def _candidate(**changes):
    base = SelectionCandidate(
        market='HAD', option='H', label='主胜', probability=0.55, odds=2.1,
        is_open=True, data_quality=0.8,
    )
    return replace(base, **changes)


def test_closed_or_missing_data_never_selected():
    candidates = [
        _candidate(is_open=False),
        _candidate(probability=None), _candidate(odds=None),
        _candidate(data_quality=None), _candidate(risk_flags=('stale',)),
    ]
    decision, rejected = select_best(candidates)
    assert decision is None
    assert len(rejected) == len(candidates)
    reasons = {reason for _, item in rejected for reason in item}
    assert 'market_closed' in reasons
    assert 'probability_missing_or_invalid' in reasons
    assert 'quality_missing_or_invalid' in reasons
    assert 'risk_flags' in reasons


def test_thresholds_and_ev_are_numeric():
    policy = SelectionPolicy(min_probability=0.6, min_ev=0.20, max_odds=2.0)
    decision, rejected = select_best([_candidate()], policy)
    assert decision is None
    assert {'below_min_probability', 'below_min_ev', 'above_max_odds'} <= set(rejected[0][1])
    ok = _candidate(probability=0.65, odds=1.9, data_quality=0.9)
    decision, rejected = select_best([ok], policy)
    assert rejected == ()
    assert decision.ev == decision.roi
    assert abs(decision.ev - (0.65 * 1.9 - 1.0)) < 1e-12
    assert decision.stake is decision.multiplier is decision.potential_payout is None


def test_rank_prefers_positive_ev_and_hhad_requires_line():
    candidates = [
        _candidate(market='HAD', option='H', probability=0.60, odds=1.8),
        _candidate(market='HHAD', option='HHAD_H', probability=0.58, odds=2.0,
                   goal_line=-1.0),
        _candidate(market='HHAD', option='HHAD_D', probability=0.70, odds=2.0,
                   goal_line=None),
    ]
    ranked, rejected = rank_candidates(candidates)
    assert [c.key for c in ranked] == ['HHAD:HHAD_H', 'HAD:H']
    assert 'goal_line_missing_or_invalid' in rejected[0][1]


def test_draw_policy_is_explicit():
    draw = _candidate(option='D', label='平局', probability=0.4, odds=3.2)
    policy = SelectionPolicy(min_probability=0.3, min_ev=0.0, allow_draw=False)
    decision, rejected = select_best([draw], policy)
    assert decision is None
    assert rejected[0][1] == ('draw_not_allowed',)


def test_row_candidates_and_settlement_use_market_direction():
    row = {'market': 'HHAD', 'goal_line': -1.0, 'data_quality': 0.9,
           'odds': [2.0, 3.0, 4.0], 'probs': [0.2, 0.3, 0.5], 'target': 2}
    candidates = candidates_from_row(row, 'probs')
    assert [c.option for c in candidates] == ['HHAD_H', 'HHAD_D', 'HHAD_A']
    decision, _ = select_best(candidates, SelectionPolicy(min_ev=-1.0, max_odds=5.0))
    assert decision.option == 'HHAD_A'
    assert settle(decision, 2) == 3.0
    assert settle(decision, 0) == -1.0
    assert settle(None, 2) is None
    colliding = dict(row, market_name='HHAD', market=[0.2, 0.3, 0.5])
    assert candidates_from_row(colliding, 'market')[2].option == 'HHAD_A'


def test_evaluate_rows_selects_at_most_one_and_preserves_no_bet():
    rows = [
        {'match_id': 1, 'date': '2025-01-01', 'market': 'HAD', 'goal_line': None,
         'data_quality': 0.9, 'odds': [2.0, 3.0, 4.0],
         'probs': [0.2, 0.3, 0.5], 'target': 2},
        {'match_id': 2, 'date': '2025-01-02', 'market': 'HAD', 'goal_line': None,
         'data_quality': 0.9, 'odds': [2.0, 3.0, 4.0],
         'probs': [0.34, 0.33, 0.33], 'target': 0},
    ]
    policy = SelectionPolicy(min_probability=0.45, min_ev=0.0, max_odds=5.0)
    outcomes = evaluate_rows(rows, 'probs', policy)
    assert len(outcomes) == 2
    assert outcomes[0]['key'] == 'HAD:A' and outcomes[0]['roi'] == 3.0
    assert outcomes[1]['key'] is None and outcomes[1]['roi'] is None
    summary = summarize_outcomes(outcomes)
    assert summary['bets'] == 1 and summary['roi'] == 3.0
    assert summary['hit_rate'] == 1.0
