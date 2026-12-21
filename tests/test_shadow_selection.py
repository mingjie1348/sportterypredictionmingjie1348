"""选场影子脚本的纯函数回归 (不读库)。"""
from scripts.shadow_selection import (
    _alt_pick, _daily_rank_comparison, _dir_of, _f, _flat_return_summary, _hit,
    _paired_return_summary, _payoff, _rank_roi_verdict, _rank_verdict, collect,
    _stored_primary_summary, _summary, _verdict,
)


def test_dir_of_strips_market_and_shou_rang():
    assert _dir_of('HAD', 'HAD胜') == '胜'
    assert _dir_of('HHAD', 'HHAD让胜') == '让胜'
    assert _dir_of('HHAD', 'HHAD受让胜') == '让胜'


def test_hit_uses_matching_actual():
    row = {'actual_had': '平', 'actual_hhad': '让负'}
    assert _hit('HAD', 'HAD平', row) is True
    assert _hit('HHAD', 'HHAD让负', row) is True
    assert _hit('HHAD', 'HHAD受让胜', row) is False
    assert _hit('HAD', 'HAD胜', {'actual_had': None}) is None


def test_hit_rejects_invalid_actual_and_normalizes_handicap_aliases():
    assert _hit('HAD', 'HAD胜', {'actual_had': '数据未获取'}) is None
    assert _hit('HAD', 'HAD胜', {'actual_had': '未知'}) is None
    assert _hit('HHAD', 'HHAD让胜', {'actual_hhad': '受让胜'}) is True
    assert _hit('HHAD', 'HHAD受让胜', {'actual_hhad': '让胜'}) is True


def test_f_rejects_non_finite_odds():
    for value in (float('nan'), float('inf'), float('-inf')):
        assert _f(value) is None


def _r(had_stars, hhad_stars, had_chr=50.0, hhad_chr=40.0):
    return {
        'HAD': {'had_open': True, 'dir': '胜', 'odds': 1.8, 'conf': had_stars,
                'conf_hit_rate': had_chr, 'p': '50%/27%/23%'},
        'HHAD': {'dir': '让胜', 'odds': 2.0, 'conf': hhad_stars,
                 'conf_hit_rate': hhad_chr, 'p': '45%/28%/27%'},
    }


def test_alt_pick_uses_conf_hit_rate_and_skips_low_star():
    r = _r('★★★', '★★★★', had_chr=52.0, hhad_chr=48.0)
    assert _alt_pick(r, 'conf_hit_rate')[0] == 'HAD'
    r['HHAD']['conf'] = '★'
    assert _alt_pick(r, 'conf_hit_rate')[0] == 'HAD'
    r['HAD']['conf'] = '★'
    assert _alt_pick(r, 'conf_hit_rate') is None


def test_alt_pick_skips_unopened_had():
    r = _r('★★★★★', '★★', had_chr=90.0, hhad_chr=40.0)
    r['HAD']['had_open'] = False
    assert _alt_pick(r, 'conf_hit_rate')[0] == 'HHAD'


def test_alt_pick_skips_malformed_stars_instead_of_treating_as_zero():
    r = _r('★★★★junk', None)
    assert _alt_pick(r, 'conf_hit_rate') is None


def test_collect_builds_separate_alt_candidate_pools():
    r = _r('★★★', '★★')
    meta = {'match_date': '2026-01-01'}
    row = {'match_date': '2026-01-01', 'match_key': '周六001',
           'actual_had': '胜', 'actual_hhad': '让胜'}
    idx = {('2026-01-01', '周六001'): ('2026-01-01T00:00:00', r, meta)}
    ranked, alt_ranked = [], {'B': [], 'C': []}
    got = collect([row], idx, ranked, alt_ranked=alt_ranked)
    assert got['A']['2026-01-01 周六001'] is True
    assert len(ranked) == 1
    assert alt_ranked['B'][0]['candidate']['conf_hit_rate'] == 50.0
    assert alt_ranked['C'][0]['candidate']['prob'] == 50.0
    assert alt_ranked['B'][0]['candidate']['option'] == 'HAD胜'
    assert alt_ranked['B'][0]['hit'] is True


def test_daily_rank_comparison_uses_independent_alt_pool():
    star = [{'date': '2026-01-01', 'hit': False,
             'candidate': {'star_score': 3.0, 'odds': 2.0, 'option': 'HAD胜'}}]
    alt = [{'date': '2026-01-01', 'hit': True,
            'candidate': {'prob': 60.0, 'odds': 3.0, 'option': 'HAD胜'}}]
    stat = _daily_rank_comparison(star, 1, 'prob', alt)
    assert stat['n_days'] == 1 and stat['n_roi_days'] == 1
    assert stat['star_hits'] == 0 and stat['alt_hits'] == 1
    assert stat['star_roi'] == -1.0 and stat['alt_roi'] == 2.0
    assert stat['roi_delta'] == 3.0
    assert _daily_rank_comparison(star, 1, 'prob')['n_days'] == 0


def test_summary_and_verdict_gating():
    stat = _summary([('a', True, True), ('b', True, False)])
    assert stat['n'] == 2 and stat['a_only'] == 1 and stat['b_only'] == 0
    assert '样本不足' in _verdict(stat, min_n=50, label='历史命中率')
    assert '维持现行星级' in _verdict(stat, min_n=2, label='历史命中率')


def _rank_day(date, star_hits=(False, False, False, True), alt_scores=(1, 2, 3, 4)):
    return [
        {'date': date,
         'candidate': {'star_score': 3 - i, 'prob': score, 'odds': 2.0}, 'hit': hit}
        for i, (hit, score) in enumerate(zip(star_hits, alt_scores))
    ]


def test_daily_rank_comparison_aggregates_days_and_skips_missing_field():
    records = [r for i in range(3) for r in _rank_day(f'2026-01-0{i + 1}')]
    records += [{'date': '2026-01-04', 'candidate': {'star_score': 5}, 'hit': True}]
    stat = _daily_rank_comparison(records, 1, 'prob')
    assert stat['n_days'] == 3 and stat['n_picks'] == 3
    assert stat['star_hits'] == 0 and stat['alt_hits'] == 3
    assert stat['alt_minus_star'] == 1.0
    assert (stat['ci_low'], stat['ci_high']) == (None, None)
    assert stat['mcnemar_p'] == 0.25
    assert stat['n_roi_days'] == 3
    assert stat['star_roi'] == -1.0 and stat['alt_roi'] == 1.0
    assert stat['roi_delta'] == 2.0
    assert (stat['roi_ci_low'], stat['roi_ci_high']) == (None, None)
    stat3 = _daily_rank_comparison(records, 3, 'prob')
    assert stat3['n_days'] == 3 and stat3['n_picks'] == 9
    assert stat3['star_hits'] == 0 and stat3['alt_hits'] == 3
    assert stat3['mcnemar_p'] is None
    assert stat3['star_roi'] == -1.0
    assert stat3['alt_roi'] == -0.3333
    assert stat3['roi_delta'] == 0.6667


def test_rank_verdict_requires_consistent_effect_and_sample_size():
    stats = [{'n_days': 5, 'ci_low': 0.01, 'ci_high': 0.2, 'alt_minus_star': 0.1}
             for _ in range(3)]
    assert '样本不足' in _rank_verdict(stats, 6, '概率')
    assert '均稳定改善' in _rank_verdict(stats, 5, '概率')
    worse = [dict(stat, ci_low=-0.2, ci_high=-0.01, alt_minus_star=-0.1)
             for stat in stats]
    assert '显著劣于' in _rank_verdict(worse, 5, '概率')
    mixed = [dict(stats[0], alt_minus_star=0.01), *stats[1:]]
    assert '未形成' in _rank_verdict(mixed, 5, '概率')


def test_payoff_and_flat_return_keep_missing_values_as_none():
    assert _payoff(2.0, True) == 1.0
    assert _payoff(2.0, False) == -1.0
    assert _payoff(None, True) is None
    assert _payoff(2.0, None) is None
    assert _payoff(1.0, True) is None
    empty = _flat_return_summary([])
    assert empty['n'] == 0 and empty['roi'] is None and empty['net'] is None
    stat = _flat_return_summary([
        {'date': '2026-01-01', 'odds': 2.0, 'hit': 1},
        {'date': '2026-01-01', 'odds': 3.0, 'hit': 0},
        {'date': '2026-01-02', 'odds': 2.0, 'hit': None},
    ])
    assert stat['n'] == 2 and stat['hits'] == 1
    assert stat['net'] == 0.0 and stat['roi'] == 0.0


def test_paired_return_summary_uses_common_valid_pairs_and_day_clusters():
    pairs = [
        ({'date': '2026-01-01', 'odds': 2.0, 'hit': False},
         {'date': '2026-01-01', 'odds': 3.0, 'hit': True}),
        ({'date': '2026-01-01', 'odds': 2.0, 'hit': True},
         {'date': '2026-01-01', 'odds': 2.0, 'hit': False}),
        ({'date': '2026-01-02', 'odds': 2.0, 'hit': True},
         {'date': '2026-01-02', 'odds': None, 'hit': True}),
    ]
    stat = _paired_return_summary(pairs)
    assert stat['n'] == 2 and stat['n_days'] == 1
    assert stat['a_roi'] == 0.0 and stat['b_roi'] == 0.5
    assert stat['delta_roi'] == 0.5 and stat['roi_ci'] is None


def test_stored_primary_summary_exposes_saved_pb_hit_mismatch():
    rows = [{
        'date': '2026-01-01', 'primary_market': 'HHAD', 'pb_option': 'HHAD受让平',
        'actual_hhad': '让平', 'pb_odds': 1.6, 'primary_hit': None, 'pb_hit': 0,
    }]
    stat = _stored_primary_summary(rows)
    assert stat['n'] == 1 and stat['hits'] == 1
    assert stat['roi'] == 0.6 and stat['saved_pb_roi'] == -1.0
    assert stat['saved_pb_n'] == 1 and stat['saved_pb_hit_mismatches'] == 1


def test_daily_roi_skips_days_with_missing_odds():
    records = _rank_day('2026-01-01')
    records[0]['candidate']['odds'] = None
    stat = _daily_rank_comparison(records, 1, 'prob')
    assert stat['n_days'] == 1 and stat['n_roi_days'] == 0
    assert stat['roi_delta'] is None and stat['star_roi'] is None


def test_rank_roi_verdict_requires_sample_effect_and_positive_ci():
    stats = [{'n_roi_days': 5, 'roi_ci_low': 0.01, 'roi_ci_high': 0.2,
              'roi_delta': 0.1} for _ in range(3)]
    assert '样本不足' in _rank_roi_verdict(stats, 6, '概率')
    assert '均稳定改善' in _rank_roi_verdict(stats, 5, '概率')
    worse = [dict(stat, roi_ci_low=-0.2, roi_ci_high=-0.01, roi_delta=-0.1)
             for stat in stats]
    assert '显著劣于' in _rank_roi_verdict(worse, 5, '概率')
    mixed = [dict(stats[0], roi_delta=0.01), *stats[1:]]
    assert '未形成' in _rank_roi_verdict(mixed, 5, '概率')
