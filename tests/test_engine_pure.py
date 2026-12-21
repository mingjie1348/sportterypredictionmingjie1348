"""关键纯函数与分层约束的回归测试。"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

from engine.bet_decision import (_leg_ev_pct, add_risk_profile,
                                 build_candidates, build_single_bet,
                                 build_special_parlays, decide_max_legs)
from engine.advanced_calibration import apply_advanced_calibration, apply_model_calibration
from engine.formatting import format_stars, stars_to_score
from engine.fusion_pipeline import (lambda_direction_conflict,
                                    reallocate_lambdas)
from engine.hhad_pipeline import HHAD_DRAW_COVER_MIN_P, apply_draw_coverage
from engine.history_features import compute_h2h
from gen_bet_guide_html import _risk_label
from presentation.formatters import format_leg_confidence

ROOT = Path(__file__).resolve().parents[1]


def test_advanced_calibration_passes_match_date_to_history_features():
    calls = []

    def rest(home, away, date):
        calls.append(('rest', home, away, date))
        return 5, 2

    def form(team, date, n):
        calls.append(('form', team, date, n))
        return 2.0 if team == '主队' else 1.0

    def h2h(home, away, date):
        calls.append(('h2h', home, away, date))
        return {'home_wins': 2, 'draws': 1, 'away_wins': 1, 'total': 4}

    adv = {
        'rest_days': {'rest_diff': {'Test': {
            'equal': {'sample': 20, 'h_rate': 0.45},
            'home_less': {'sample': 20, 'h_rate': 0.40},
            'home_more': {'sample': 20, 'h_rate': 0.60},
        }}},
        'form_effect': {'form_diff': {'Test': {
            'similar': {'sample': 20, 'h_rate': 0.45},
            'home_better': {'sample': 20, 'h_rate': 0.60},
            'home_worse': {'sample': 20, 'h_rate': 0.30},
        }}},
    }
    sp = {'home': '主队', 'away': '客队', 'league': 'Test',
          'match_date': '2026-11-28'}

    apply_advanced_calibration(
        [0.50, 0.30, 0.20], sp, None, None,
        adv_calib=adv, rest_days_fn=rest, form_score_fn=form, h2h_fn=h2h)

    assert ('rest', '主队', '客队', '2026-11-28') in calls
    assert ('form', '主队', '2026-11-28', 5) in calls
    assert ('form', '客队', '2026-11-28', 5) in calls
    assert ('h2h', '主队', '客队', '2026-11-28') in calls


def test_model_calibration_uses_selected_direction_not_argmax():
    model_calib = {
        'gates': {'total_samples': 1000},
        'probability_correction': {
            '0-25%': {'n': 30, 'bias_pp': 10.0,
                      'ci95_low_pp': 2.0, 'ci95_high_pp': 18.0,
                      'applied': True},
        },
    }

    probs, notes = apply_model_calibration([0.60, 0.30, 0.10], 2, model_calib)

    assert probs[2] > 0.10
    assert probs[0] < 0.60
    assert sum(probs) == pytest.approx(1.0)
    assert any('模型校准:' in note for note in notes)


def test_compute_h2h_excludes_matches_on_or_after_target_date():
    import sqlite3

    conn = sqlite3.connect(':memory:')
    conn.execute('''CREATE TABLE historical_matches (
        home_team TEXT, away_team TEXT, match_date TEXT,
        home_score INTEGER, away_score INTEGER, result TEXT)''')
    conn.executemany('INSERT INTO historical_matches VALUES (?,?,?,?,?,?)', [
        ('主队', '客队', '2026-11-20', 2, 0, 'H'),
        ('客队', '主队', '2026-11-21', 1, 1, 'D'),
        ('主队', '客队', '2026-11-28', 3, 0, 'H'),
        ('主队', '客队', '2026-12-01', 0, 2, 'A'),
    ])

    result = compute_h2h('主队', '客队', '2026-11-28', conn_fn=lambda: conn)
    assert result == {'home_wins': 1, 'away_wins': 0, 'draws': 1,
                      'total': 2, 'avg_goals': 2.0}
    assert compute_h2h('主队', '客队', conn_fn=lambda: conn) is None
    conn.close()


def test_hhad_draw_coverage_triggers_at_threshold():
    probs = [0.40, HHAD_DRAW_COVER_MIN_P, 0.30]
    idx, covered = apply_draw_coverage(probs, 0, enabled=True)
    assert (idx, covered) == (1, True)


def test_hhad_draw_coverage_below_threshold():
    probs = [0.50, HHAD_DRAW_COVER_MIN_P - 0.01, 0.21]
    idx, covered = apply_draw_coverage(probs, 0, enabled=True)
    assert (idx, covered) == (0, False)


def test_hhad_draw_coverage_disabled():
    probs = [0.40, 0.35, 0.25]
    idx, covered = apply_draw_coverage(probs, 0, enabled=False)
    assert (idx, covered) == (0, False)


def test_lambda_conflict_detection():
    assert lambda_direction_conflict(2.0, 1.0, 0.30, 0.50) is True
    assert lambda_direction_conflict(2.0, 1.0, 0.55, 0.20) is False
    # λ 相等视为"无主队强侧"; 融合概率主胜占优 → 仍判定为方向冲突
    assert lambda_direction_conflict(1.0, 1.0, 0.55, 0.20) is True


def test_reallocate_lambdas_preserves_total_and_flips_direction():
    lam_h, lam_a = reallocate_lambdas(2.0, 1.0, 0.30, 0.25, 0.45)
    assert lam_h < lam_a
    assert lam_h + lam_a == pytest.approx(3.0)


def test_reallocate_lambdas_clamps_and_rejects_degenerate_shares():
    lam_h, lam_a = reallocate_lambdas(3.0, 3.0, 0.95, 0.04, 0.01)
    assert lam_h <= 4.0 and lam_a >= 0.3
    assert reallocate_lambdas(2.0, 1.0, 0.99, 0.01, 0.00) is None


def test_engine_has_no_reverse_dependency_on_data_or_presentation():
    violations = []
    for path in (ROOT / "engine").glob("*.py"):
        text = path.read_text(encoding="utf-8")
        for mod in ("data", "presentation"):
            if re.search(rf"^from {mod}[.\s]|^import {mod}[.\s]", text, re.M):
                violations.append(f"{path.name} -> {mod}")
    assert violations == []


def test_leg_ev_pct_is_dimensionless_and_rejects_bad_input():
    assert _leg_ev_pct(50, 2.2) == pytest.approx(10.0)
    assert _leg_ev_pct(63, 1.46) == pytest.approx(-8.0)
    assert _leg_ev_pct(None, 2.0) is None
    assert _leg_ev_pct(150, 2.0) is None
    assert _leg_ev_pct(50, 1.0) is None


def test_risk_label_semantics():
    assert _risk_label('单关') == '中奖概率'
    assert _risk_label('2串1') == '全部命中概率'
    assert _risk_label('4串5') == '至少中一注概率'


@pytest.mark.parametrize(('text', 'score'), [
    ('½', 0.5), ('★½', 1.5), ('★★', 2.0), ('★★★½', 3.5),
    ('★★★★½', 4.5), ('★★★★★', 5.0),
])
def test_stars_to_score_accepts_only_standard_half_star_text(text, score):
    assert stars_to_score(text) == score


@pytest.mark.parametrize('value', [None, '', '—', 'N/A', '★★★junk', '★★★ ', 3.5])
def test_stars_to_score_rejects_missing_placeholder_and_non_text(value):
    assert stars_to_score(value) is None


@pytest.mark.parametrize(('value', 'text'), [
    (None, None), ('bad', None), (float('nan'), None), (float('inf'), None),
    (-1.0, '½'), (0.5, '½'), (2.24, '★★'), (2.26, '★★½'),
    (3.5, '★★★½'), (5.8, '★★★★★'),
])
def test_format_stars_rounds_clamps_and_preserves_missing(value, text):
    assert format_stars(value) == text


def test_format_stars_rejects_overflowing_integer():
    assert format_stars(10 ** 10000) is None


def test_leg_confidence_separates_star_markets_from_probability_markets():
    assert format_leg_confidence('HAD', '★★★½', 80.0) == '★★★½'
    assert format_leg_confidence('HHAD', None, 80.0) == '星级缺失'
    assert format_leg_confidence('HAD', '★★★junk', 80.0) == '星级缺失'
    assert format_leg_confidence('HHAD', 3.5, 80.0) == '星级缺失'
    assert format_leg_confidence('TTG', '★★★★★', 12.34) == '无星级 · P=12.3%'
    assert format_leg_confidence('CRS', '★★★★★', None) == '无星级 · P=—'
    assert format_leg_confidence('HAFU', None, float('nan')) == '无星级 · P=—'
    assert format_leg_confidence('TTG', None, 10 ** 10000) == '无星级 · P=—'


def test_shadow_star_parsers_use_strict_common_contract():
    from scripts import eval_had_e2e, shadow_calibration

    for module in (eval_had_e2e, shadow_calibration):
        assert module._stars('½') == 0.5
        assert module._stars('★★★★½') == 4.5
        assert module._stars('★★★★junk') is None
        assert module._stars(None) is None


def test_verification_keeps_missing_primary_odds_as_none():
    from verification.core import verify_prediction

    verified = verify_prediction({
        'file': 'pred_test.json', 'meta': {},
        'prediction': {
            'HAD': {}, 'HHAD': {},
            'cross_market': {'primary_bet': {'market': 'HAD', 'option': 'HAD胜'}},
        },
    }, {
        'home': 'Home', 'away': 'Away', 'league': 'Test', 'goal_line': None,
        'home_score': 1, 'away_score': 0, 'had_odds': None,
        'had_result': '胜', 'hhad_result': '', 'total_goals': 1,
    })
    assert verified['pb_odds'] is None
    assert verified['pb_hit'] is True
    for market in ('had', 'hhad'):
        assert verified[f'pred_{market}_odds'] is None
        assert verified[f'pred_{market}_conf'] is None
        assert verified[f'pred_{market}_p'] is None


def test_verification_missing_market_predictions_stay_undetermined():
    from verification.core import verify_prediction

    verified = verify_prediction({
        'file': 'pred_test.json', 'meta': {},
        'prediction': {'HAD': {}, 'HHAD': {}},
    }, {
        'home': 'Home', 'away': 'Away', 'league': 'Test', 'goal_line': None,
        'home_score': 1, 'away_score': 0, 'had_odds': None,
        'had_result': '胜', 'hhad_result': '让胜', 'total_goals': 1,
    })
    for field in ('score_hit', 'hf_hit', 'tg_hit', 'tg_top3_hit',
                  'difficulty', 'model_agreement'):
        assert verified[field] is None


def test_verification_keeps_undetermined_primary_hit_as_none():
    from verification.core import verify_prediction

    base_result = {
        'home': 'Home', 'away': 'Away', 'league': 'Test', 'goal_line': None,
        'home_score': None, 'away_score': None, 'had_odds': None,
        'had_result': '', 'hhad_result': '', 'total_goals': None,
    }
    for market, option in (
        ('HAD', 'HAD胜'), ('HHAD', 'HHAD受让胜'),
        ('HAD双选', 'HAD胜平双选'), ('HHAD双选', 'HHAD让胜让平双选'),
    ):
        verified = verify_prediction({
            'file': 'pred_test.json', 'meta': {},
            'prediction': {
                'HAD': {}, 'HHAD': {},
                'cross_market': {'primary_bet': {'market': market, 'option': option}},
            },
        }, base_result)
        assert verified['pb_hit'] is None


def test_legacy_four_tier_market_is_not_pdf_primary_market():
    from verification.core import verify_bet_guide

    guide = verify_bet_guide({
        'meta': {'league': 'Test'},
        'prediction': {
            'HAD': {'had_open': True, 'p': '45%/35%/20%', 'dir': '胜'},
            'HHAD': {'handicap': 1, 'dir': '受让胜'},
            'cross_market': {'primary_bet': {'market': 'HAD', 'option': 'HAD胜'}},
        },
    }, {'had_result': '平', 'hhad_result': '让胜'})

    assert guide['level'] == 'cover'
    assert guide['guide_market'] == 'HHAD'
    assert guide['primary_market'] == 'HAD'
    assert guide['guide_source'] == 'legacy_four_tier'
    assert guide['hit'] is True
    assert guide['primary_hit'] is False


@pytest.mark.parametrize(('value', 'expected'), [
    (None, None), (0, None), (-1.0, None), ('bad', None),
    (float('inf'), None), (True, None), ('2.50', 2.5), (3, 3.0),
])
def test_odds_normalization_rejects_missing_and_invalid_values(value, expected):
    from engine.formatting import format_odds_display, normalize_odds

    assert normalize_odds(value) == expected
    assert format_odds_display(value) == (f'@{value}' if expected is not None else '赔率缺失')


def test_verification_roi_requires_odds_and_determined_result():
    from verification.core import calculate_roi

    assert calculate_roi({'pred_had_odds': None, 'had_hit': True}) == {
        'bet': None, 'return': None, 'roi': None, 'profitable': None}
    assert calculate_roi({'pred_had_odds': 2.0, 'had_hit': None}) == {
        'bet': None, 'return': None, 'roi': None, 'profitable': None}
    assert calculate_roi({'pred_had_odds': 2.0, 'had_hit': True})['roi'] == 100.0
    assert calculate_roi({'pred_had_odds': 2.0, 'had_hit': False})['roi'] == -100.0


def test_simulator_market_extraction_preserves_missing_conf_and_ev():
    from msn_simulator import _extract_market_bet

    bet = _extract_market_bet({
        'HAD': {'dir': '胜', 'odds': 2.0, 'p': '50%/30%/20%'},
        'kelly': {'HAD': {'stake_pct': None, 'ev': None, 'value': None}},
    }, 'A', {'home': 'Home', 'away': 'Away'}, 'HAD')
    assert bet['conf'] is None
    assert bet['ev_pct'] is None


def test_kelly_verification_skips_unavailable_stake():
    from verification.stats import verify_kelly_bets

    rows = [{
        'pred_had_odds': 2.0, 'had_hit': True,
        'prediction': {'kelly': {'HAD': {'stake_pct': None, 'ev': None, 'value': None}}},
    }]
    assert verify_kelly_bets(rows) is None


def test_report_scoring_preserves_missing_stars_as_none():
    import gen_report_v2 as report

    assert report.parse_conf_stars('★★★½') == 3.5
    assert report.parse_conf_stars('★★★junk') is None
    option = report.score_option(
        'HAD 胜', '胜平负', '胜', 2.0, None, 50.0, '一致', 10.0)
    assert option['conf'] is option['conf_num'] is option['conf_score'] is None
    assert option['score'] == 260.0

    ranked = report.rank_match('A', {'home': 'Home', 'away': 'Away'}, {
        'HAD': {'dir': '胜', 'odds': 2.0, 'conf': None,
                'p': '50.0% 30.0% 20.0%', 'had_open': True},
        'HHAD': {'dir': '让负', 'odds': 2.0, 'conf': '★★junk',
                 'p': '20.0% 30.0% 50.0%'},
    })
    assert ranked['first']['direction'] == '胜'
    assert ranked['first']['conf'] is None


def test_report_double_recommendation_keeps_score_without_invented_stars():
    import gen_report_v2 as report

    ranked = report.rank_match('A', {'home': 'Home', 'away': 'Away'}, {
        'HAD': {'dir': '胜', 'odds': 2.0, 'conf': '★★★',
                'p': '50.0% 30.0% 20.0%', 'had_open': True},
        'HHAD': {'dir': '让负', 'odds': 2.3, 'conf': '★★',
                 'p': '20.0% 30.0% 50.0%'},
        'cross_market': {'double_recommend': {
            'option': 'HAD胜平双选', 'direction': '胜平', 'odds': 1.8, 'prob': 60.0,
        }},
    })
    double = next(o for o in ranked['all_options'] if o['coverage_type'] == '双选')
    assert double['conf'] is double['conf_num'] is double['conf_score'] is None
    assert double['ev_pct'] is None
    assert double['score'] == 320.0


def test_report_preserves_missing_odds_and_labels_them(monkeypatch):
    import gen_report_pdf as pdf
    import gen_report_v2 as report

    option = report.score_option(
        'HAD 胜', '胜平负', '胜', None, '★★★', 50.0, '一致', None)
    assert option['odds'] is option['implied_prob'] is option['edge'] is None
    assert option['ev_pct'] is option['ev_score'] is None

    ranked = report.rank_match('A', {'home': 'Home', 'away': 'Away'}, {
        'HAD': {'dir': '胜', 'odds': None, 'conf': '★★★',
                'p': '50.0% 30.0% 20.0%', 'had_open': True},
        'HHAD': {'dir': '让负', 'odds': 0, 'conf': '★★',
                 'p': '20.0% 30.0% 50.0%'},
    })
    assert ranked['first']['odds'] is None
    assert all(o['odds'] is None for o in ranked['all_options'])

    captured = []
    paragraph = pdf.Paragraph

    def capture(text, style):
        captured.append(text)
        return paragraph(text, style)

    monkeypatch.setattr(pdf, 'Paragraph', capture)
    pdf.build_match_card(ranked, pdf.get_styles('Helvetica'))
    assert any('赔率缺失' in text for text in captured)
    assert any('EV: —' in text for text in captured)
    assert not any('@None' in text or '@0' in text or 'EV: 0.0%' in text for text in captured)


@pytest.mark.parametrize(('conf_old', 'expected'), [
    (None, '★★★½'), ('not-stars', '★★★½'), ('★★★', '★★★½'), ('★★', '★★★'),
])
def test_report_swot_adjustment_requires_valid_changed_conf_old(conf_old, expected):
    import gen_report_v2 as report

    ranked = report.rank_match('A', {'home': 'Home', 'away': 'Away'}, {
        'HAD': {'dir': '胜', 'odds': 2.0, 'conf': '★★★', 'conf_old': conf_old,
                'p': '60.0% 25.0% 15.0%', 'had_open': True},
        'HHAD': {'dir': '让负', 'odds': 2.0, 'conf': '★★',
                 'p': '20.0% 30.0% 50.0%'},
        'swot': {'conf_adjust': '+0.5★'},
    })
    assert ranked['first']['market'] == '胜平负'
    assert ranked['first']['conf'] == expected
    hhad = next(option for option in ranked['all_options']
                if option['market'] == '让球胜平负')
    assert hhad['conf'] == '★★'


def test_report_cli_displays_missing_star_label(tmp_path, monkeypatch, capsys):
    import subprocess
    import gen_report_v2 as report

    pred = tmp_path / 'pred_test.json'
    pred.write_text(json.dumps({
        'meta': {'A': {'home': 'Home', 'away': 'Away', 'league': 'Test'}},
        'results': {'A': {
            'HAD': {'dir': '胜', 'odds': 2.0, 'conf': None,
                    'p': '50.0% 30.0% 20.0%', 'had_open': True},
            'HHAD': {'dir': '让负', 'odds': 3.0, 'conf': '★★junk',
                     'p': '20.0% 30.0% 50.0%'},
        }},
    }, ensure_ascii=False), encoding='utf-8')
    monkeypatch.setattr(report, 'PRED_FILE', str(pred))
    monkeypatch.setattr(report, 'OUTPUT_PDF', str(tmp_path / 'report.pdf'))
    monkeypatch.setattr(subprocess, 'run', lambda *a, **k: type('Result', (), {'returncode': 0})())

    report.main()

    output = capsys.readouterr().out
    assert '星级缺失' in output
    assert ' None ' not in output


def test_report_pdf_displays_missing_star_label(monkeypatch):
    import gen_report_pdf as pdf
    import gen_report_v2 as report

    ranked = report.rank_match('A', {'home': 'Home', 'away': 'Away'}, {
        'HAD': {'dir': '胜', 'odds': 2.0, 'conf': None,
                'p': '50.0% 30.0% 20.0%', 'had_open': True},
        'HHAD': {'dir': '让负', 'odds': 3.0, 'conf': None,
                 'p': '20.0% 30.0% 50.0%'},
    })
    captured = []
    paragraph = pdf.Paragraph

    def capture(text, style):
        captured.append(text)
        return paragraph(text, style)

    monkeypatch.setattr(pdf, 'Paragraph', capture)
    pdf.build_match_card(ranked, pdf.get_styles('Helvetica'))

    assert any('@2.0 星级缺失' in text for text in captured)
    assert not any('@2.0 None' in text for text in captured)


def test_prediction_pdf_marks_missing_and_malformed_stars():
    import gen_pred_pdf as pdf

    match = pdf.extract_match({
        'meta': {'A': {'home': 'Home', 'away': 'Away'}},
        'results': {'A': {
            'HAD': {'conf': None},
            'HHAD': {'conf': '★★junk'},
        }},
    }, 'A')
    assert match['had_conf'] == '星级缺失'
    assert match['hhad_conf'] == '星级缺失'
    assert match['had_odds'] == match['hhad_odds'] == '赔率缺失'


def test_bet_guide_marks_missing_stars_without_printing_none(tmp_path, monkeypatch):
    import gen_bet_guide_html as guide

    pred = tmp_path / 'pred_test.json'
    pred.write_text(json.dumps({
        'meta': {'A': {'home': 'Home', 'away': 'Away', 'league': 'Test',
                       'match_time': '20:00'}},
        'results': {'A': {
            'HAD': {'dir': '胜', 'odds': 2.0, 'conf': None,
                    'p': '50.0% 30.0% 20.0%', 'had_open': True},
            'HHAD': {'dir': '让负', 'odds': 3.0, 'conf': None,
                     'p': '20.0% 30.0% 50.0%'},
        }},
    }, ensure_ascii=False), encoding='utf-8')
    monkeypatch.setattr(guide, '__file__', str(tmp_path / 'gen_bet_guide_html.py'))

    output = Path(guide.generate(str(pred))).read_text(encoding='utf-8')
    assert '置信度 星级缺失' in output
    assert '置信度 None' not in output


def test_bet_guide_leg_labels_missing_odds():
    import gen_bet_guide_html as guide

    output = guide._render_leg_row({
        'key': 'A', 'home': 'Home', 'away': 'Away', 'market': 'HAD',
        'option': '胜', 'odds': None, 'conf': None, 'prob': 50.0,
        'primary_alt': {'option': 'HAD平', 'prob': 30.0, 'odds': None},
    })
    assert '赔率缺失' in output
    assert '@None' not in output and '@0' not in output


def test_bet_guide_displays_missing_alternate_probability_as_dash():
    import gen_bet_guide_html as guide

    for value in (None, '', 'bad', float('nan'), float('inf')):
        assert guide._format_probability(value) == '—'
    output = guide._render_leg_row({
        'key': 'A', 'home': 'Home', 'away': 'Away', 'market': 'HAD',
        'option': '胜', 'odds': 2.0, 'conf': None, 'prob': 50.0,
        'primary_alt': {'option': 'HAD平', 'prob': None, 'odds': 2.0},
    })
    assert 'HAD平 P=— @2.0' in output
    assert 'HAD平 P=0.0%' not in output


def test_prediction_pdf_summary_preserves_missing_special_pool_values():
    from reportlab.platypus import Table
    import gen_pred_pdf as pdf

    for value in (None, '', 'bad', float('nan'), float('inf')):
        assert pdf._format_percent(value) == '—'
        assert pdf._format_signed_percent(value) == '—'
    matches = [
        {'id': 'A', 'home': 'Home', 'away': 'Away', 'sporttery_pools': {
            'ttg': [
                {'option': '0', 'prob': None, 'odds': None, 'ev_pct': None},
                {'option': '1', 'prob': 20.0, 'odds': 2.0, 'ev_pct': 5.0},
            ],
        }},
        {'id': 'B', 'home': 'Other', 'away': 'Guest', 'sporttery_pools': {
            'ttg': [{'option': 'X', 'prob': float('nan'), 'odds': float('inf'),
                     'ev_pct': float('-inf')}],
            'crs': [{'option': '0-0', 'prob': None, 'odds': None, 'ev_pct': None}],
        }},
    ]
    tables = [flowable for flowable in pdf.build_summary_pages(matches)
              if isinstance(flowable, Table)]
    ttg_rows, crs_rows = tables[0]._cellvalues, tables[1]._cellvalues
    assert [cell.text for cell in ttg_rows[1]][2:] == ['1', '@2.0', '20.0%', '+5.0%']
    assert [cell.text for cell in ttg_rows[2]][2:] == ['X', '赔率缺失', '—', '—']
    assert [cell.text for cell in crs_rows[1]][2:] == ['-', '赔率缺失', '—', '—']
    assert [cell.text for cell in crs_rows[2]][2:] == ['0-0', '赔率缺失', '—', '—']


def test_prediction_pdf_overview_preserves_missing_divergence_values():
    import gen_pred_pdf as pdf

    cell = pdf._wdl_cell({
        'market_divergence': {
            'flagged': True, 'market_dir': '胜', 'market_prob': None,
            'max_diff_pp': float('nan'),
        },
        'bookmaker_intent': {
            'tier': 'caution', 'tier_label': '警惕',
            'model_move_rel_pct': None,
        },
    })
    assert '市场胜—' in cell
    assert '分歧—' in cell
    assert '(—)' in cell
    assert '0%' not in cell and '0.0%' not in cell


def test_msn_simulator_displays_missing_star_label(tmp_path, monkeypatch, capsys):
    import msn_simulator as simulator

    pred = tmp_path / 'pred_test.json'
    pred.write_text(json.dumps({
        'meta': {'A': {'home': 'Home', 'away': 'Away', 'league': 'Test'}},
        'results': {'A': {
            'HAD': {'dir': '胜', 'odds': 2.0, 'conf': None,
                    'p': '50.0% 30.0% 20.0%', 'had_open': True},
        }},
    }, ensure_ascii=False), encoding='utf-8')
    monkeypatch.setattr(sys, 'argv', ['msn_simulator.py', str(pred)])

    simulator.main()

    output = capsys.readouterr().out
    assert '星级缺失' in output
    assert ' None' not in output


def test_high_confidence_feedback_rejects_malformed_star_text():
    from data.feedback import _match_high_conf

    assert _match_high_conf('★★★★') is True
    assert _match_high_conf('★★★★½') is True
    assert _match_high_conf('★★★★★') is True
    assert _match_high_conf('★★★½') is False
    assert _match_high_conf('★★★★junk') is False
    assert _match_high_conf(None) is False


def test_cup_penalty_note_uses_standard_half_star_format(tmp_path, monkeypatch):
    import cup_leg_penalty as cup

    source = tmp_path / 'first_leg_scores.json'
    source.write_text(json.dumps({
        '周四001': {'first_leg_home': 0, 'first_leg_away': 1},
    }), encoding='utf-8')
    monkeypatch.setattr(cup, 'FIRST_LEG_FILE', str(source))
    cup.clear_cache()
    result = cup.compute_cup_leg_penalty('周四001', '欧罗巴', 'Home', 'Away')
    assert result['conf_cap'] == 4.5
    assert '置信度封顶★★★★½' in result['note']


def test_swot_cup_cap_advice_matches_actual_half_star_cap(tmp_path, monkeypatch):
    import swot_fusion_v3 as swot
    from data.snapshot_archive import detect_ticket_caliber

    pred = tmp_path / 'pred_test.json'
    pred.write_text(json.dumps({
        'meta': {'A': {'home': 'Home', 'away': 'Away'}},
        'results': {'A': {
            'HAD': {'dir': '胜', 'odds': 2.0, 'conf': '★★★★★', 'p': None},
            'HHAD': {'dir': '让负', 'conf': '★★★'},
            'cup_leg_penalty': {'applied': True, 'conf_cap': 3.5},
        }},
    }, ensure_ascii=False), encoding='utf-8')
    swot_file = tmp_path / 'swot.json'
    swot_file.write_text(json.dumps({'matches': {'A': {
        'home_name': 'Home', 'away_name': 'Away', 'source': 'leisu',
        'home_strengths': ['状态火热', '状态火热', '状态火热'],
        'away_weaknesses': ['状态低迷'], 'h2h': {},
    }}}, ensure_ascii=False), encoding='utf-8')
    monkeypatch.setattr(swot, 'SWOT_DATA_FILE', str(swot_file))

    swot.fuse_swot_into_predictions(str(pred))

    result = json.loads(pred.read_text(encoding='utf-8'))['results']['A']
    assert result['HAD']['conf'] == '★★★½'
    assert result['HAD']['conf_old'] == '★★★★★'
    assert '杯赛惩罚封顶★★★½' in result['swot']['fusion_advice']
    assert detect_ticket_caliber({'results': {'A': result}}) == 'mixed'


def test_swot_syncs_had_probability_metadata_and_kelly():
    import swot_fusion_v3 as swot
    from engine.math import kelly_criterion

    result = {
        'HAD': {
            'dir': '负', 'odds': 2.2, 'had_open': True,
            'conf_hit_rate': 60.0, 'prob_argmax_dir': '胜',
            'prob_argmax_prob': 45.0, 'dir_matches_prob_argmax': False,
            'dir_reason': '旧口径', 'market_first': {'policies': ['市场锚λ=0.5']},
        },
        'kelly': {'HAD': {'stake_pct': 1.0, 'ev': 2.0, 'value': True,
                          'pool_margin': 0.08}},
        'cross_market': {'primary_bet': {
            'market': 'HAD', 'option': 'HAD胜', 'prob': 45.0,
            'odds': 2.2, 'ev_pct': -1.0, 'kelly_pct': 1.0, 'value': True,
        }},
    }
    swot._sync_had_after_swot(result, [0.20, 0.30, 0.50], '负')

    had = result['HAD']
    assert had['conf_hit_rate'] == 50.0
    assert had['prob_argmax_dir'] == '负'
    assert had['prob_argmax_prob'] == 50.0
    assert had['dir_matches_prob_argmax'] is True
    assert had['dir_reason'] is None
    expected = dict(kelly_criterion(0.50, 2.2, 0.08), pool_margin=0.08)
    assert result['kelly']['HAD'] == expected
    primary = result['cross_market']['primary_bet']
    assert primary['option'] == 'HAD负'
    assert primary['prob'] == 50.0
    assert primary['ev_pct'] == 10.0
    assert primary['swot_pre']['option'] == 'HAD胜'

    had['odds'] = None
    swot._sync_had_after_swot(result, [0.20, 0.30, 0.50], '负')
    assert result['kelly']['HAD']['stake_pct'] is None
    assert result['kelly']['HAD']['ev'] is None
    assert result['kelly']['HAD']['value'] is None
    assert '不沿用旧Kelly' in result['kelly']['HAD']['note']
    assert primary['odds'] is None
    assert primary['ev_pct'] is None
    assert primary['value'] is None
    assert '不沿用旧赔率' in primary['odds_note']


def test_swot_without_data_still_syncs_had_metadata(tmp_path, monkeypatch):
    import swot_fusion_v3 as swot

    pred = tmp_path / 'pred_test.json'
    pred.write_text(json.dumps({
        'meta': {'A': {'home': 'Home', 'away': 'Away'}},
        'results': {'A': {
            'HAD': {'dir': '负', 'odds': 2.2, 'had_open': True,
                    'p': '50%/30%/20%', 'conf_hit_rate': 45.0},
            'kelly': {'HAD': {'stake_pct': 1.0, 'ev': 2.0, 'value': True,
                              'pool_margin': 0.08}},
            'cross_market': {'primary_bet': {
                'market': 'HAD', 'option': 'HAD胜', 'prob': 50.0, 'odds': 2.2,
            }},
        }},
    }, ensure_ascii=False), encoding='utf-8')
    monkeypatch.setattr(swot, 'SWOT_DATA_FILE', str(tmp_path / 'missing_swot.json'))

    swot.fuse_swot_into_predictions(str(pred))

    result = json.loads(pred.read_text(encoding='utf-8'))['results']['A']
    assert result['HAD']['conf_hit_rate'] == 20.0
    assert result['HAD']['prob_argmax_dir'] == '胜'
    assert result['cross_market']['primary_bet']['option'] == 'HAD负'
    assert result['cross_market']['primary_bet']['prob'] == 20.0


def _swot_cross_market_result(had_probs, hhad_probs, hhad_primary_idx=0,
                              primary_market=None, had_primary_idx=None):
    from engine.cross_market import compute_cross_market_value

    had_odds = {'h': 2.0, 'd': 3.5, 'a': 2.8}
    hhad_odds = {'h': 2.1, 'd': 4.0, 'a': 3.6}
    cross = compute_cross_market_value(
        had_probs, had_odds, hhad_probs, hhad_odds, -1, 1.6, 1.1,
        hhad_primary_idx=hhad_primary_idx, had_open=True,
        primary_market=primary_market, had_primary_idx=had_primary_idx,
    )
    margins = cross['market_inputs']['margins']
    return {
        'HAD': {
            'dir': ('胜', '平', '负')[max(range(3), key=lambda i: had_probs[i])],
            'odds': had_odds[('h', 'd', 'a')[max(range(3), key=lambda i: had_probs[i])]],
            'draw_odds': had_odds['d'], 'had_open': True,
            'p': '/'.join(f'{p * 100:.0f}%' for p in had_probs),
        },
        'HHAD': {
            'dir': ('让胜', '让平', '让负')[hhad_primary_idx], 'handicap': -1,
            'odds': hhad_odds[('h', 'd', 'a')[hhad_primary_idx]],
            'p': '/'.join(f'{p * 100:.0f}%' for p in hhad_probs),
            'argmax_idx': max(range(3), key=lambda i: hhad_probs[i]),
            'argmax_dir': ('让胜', '让平', '让负')[max(range(3), key=lambda i: hhad_probs[i])],
            'draw_coverage': hhad_primary_idx != max(range(3), key=lambda i: hhad_probs[i]),
        },
        'kelly': {
            'HAD': {'pool_margin': margins['HAD']},
            'HHAD': {'pool_margin': margins['HHAD']},
        },
        'lam': '1.6/1.1',
        'cross_market': cross,
    }


def test_swot_probability_shift_refreshes_all_cross_market_summaries():
    import swot_fusion_v3 as swot

    result = _swot_cross_market_result([0.45, 0.30, 0.25], [0.40, 0.30, 0.30])
    old_risk = result['cross_market']['pass_risk']
    old_margin = result['cross_market']['margin_dist']
    final_probs, _, applied, _ = swot.apply_swot_prob_shift([0.45, 0.30, 0.25], 0, 10)
    assert applied
    final_dir = swot._wdl_dir(final_probs)
    assert final_probs == [0.20, 0.30, 0.50]
    assert final_dir == '负'
    result['HAD']['p'] = swot._fmt_wdl(final_probs)
    result['HAD']['dir'] = final_dir
    result['HAD']['odds'] = 2.8

    swot._sync_had_after_swot(result, final_probs, final_dir)

    cross = result['cross_market']
    primary = cross['primary_bet']
    assert primary['market'] == 'HAD'
    assert primary['option'] == 'HAD负'
    assert primary['prob'] == 50.0
    assert primary['ev_pct'] == 40.0
    assert primary['swot_pre']['option'] == 'HAD胜'
    assert cross['top3'][0] == {
        'opt': 'HAD平负双选', 'mkt': 'HAD双选', 'prob': 80.0, 'odds': 3.06, 'ev': 22.5,
    }
    assert cross['wdl_picks'] == [
        {'market': 'HAD', 'option': 'HAD负', 'prob': 50.0},
        {'market': 'HHAD', 'option': 'HHAD让胜', 'prob': 40.0},
    ]
    assert cross['pure_direction_bet']['option'] == 'HAD负'
    assert cross['double_recommend']['option'] == 'HAD平负双选'
    assert cross['double_recommend']['prob'] == 80.0
    assert cross['draw_attention']['prob'] == 30.0
    assert cross['draw_attention']['ev_pct'] == 5.0
    assert '主推HAD负@2.8(P=50.0%,EV=40.0%)' in cross['insight']
    assert 'HAD平负双选@3.06(P=80.0%,EV=22.5%' in cross['insight']
    assert cross['pass_risk'] == old_risk
    assert cross['margin_dist'] == old_margin


def test_fuse_swot_probability_adjust_refreshes_cross_market(tmp_path, monkeypatch):
    import swot_fusion_v3 as swot

    result = _swot_cross_market_result([0.45, 0.30, 0.25], [0.40, 0.30, 0.30])
    pred = tmp_path / 'pred_test.json'
    pred.write_text(json.dumps({
        'meta': {'A': {'home': 'Home', 'away': 'Away'}},
        'results': {'A': result},
    }, ensure_ascii=False), encoding='utf-8')
    swot_file = tmp_path / 'swot.json'
    swot_file.write_text(json.dumps({'matches': {'A': {
        'home_name': 'Home', 'away_name': 'Away', 'source': 'leisu',
        'home_strengths': [], 'home_weaknesses': [],
        'away_strengths': [], 'away_weaknesses': [], 'h2h': {},
    }}}, ensure_ascii=False), encoding='utf-8')
    monkeypatch.setattr(swot, 'SWOT_DATA_FILE', str(swot_file))
    monkeypatch.setattr(swot, 'determine_swot_lean_v3', lambda _data: ('客队占优', 0, 4))

    swot.fuse_swot_into_predictions(str(pred))

    fused = json.loads(pred.read_text(encoding='utf-8'))['results']['A']
    assert fused['swot']['prob_adjust'] is not None
    assert fused['HAD']['p'] == '44%/30%/26%'
    assert fused['cross_market']['primary_bet']['prob'] == 44.0
    assert fused['cross_market']['top3'][0]['opt'] == 'HAD胜平双选'
    assert fused['cross_market']['top3'][0]['prob'] == 74.0
    assert '主推HAD胜@2.0(P=44.0%' in fused['cross_market']['insight']


def test_swot_refresh_uses_hhad_draw_coverage_and_preserves_primary_market():
    import swot_fusion_v3 as swot

    result = _swot_cross_market_result([0.30, 0.25, 0.45], [0.50, 0.32, 0.18], hhad_primary_idx=0)
    assert result['cross_market']['primary_bet']['option'] == 'HHAD让胜'
    result['HHAD']['dir'] = '让平'
    result['HHAD']['odds'] = 4.0
    result['HHAD']['draw_coverage'] = True
    result['HHAD']['argmax_idx'] = 0  # 明确保留 pre-coverage argmax, 不能拿它当最终 idx

    swot._sync_had_after_swot(result, [0.55, 0.25, 0.20], '胜')

    cross = result['cross_market']
    assert cross['primary_bet']['market'] == 'HHAD'
    assert cross['primary_bet']['option'] == 'HHAD让平'
    assert cross['primary_bet']['prob'] == 32.0
    assert cross['hhad_primary_bet']['option'] == 'HHAD让平'
    assert cross['let_draw_rec'] is None
    assert cross['wdl_picks'] == [
        {'market': 'HAD', 'option': 'HAD胜', 'prob': 55.0},
        {'market': 'HHAD', 'option': 'HHAD让胜', 'prob': 50.0},
    ]
    assert '主推HHAD让平@4.0(P=32.0%,EV=28.0%)' in cross['insight']


def test_swot_refresh_preserves_market_anchor_had_primary():
    import swot_fusion_v3 as swot

    result = _swot_cross_market_result(
        [0.35, 0.25, 0.40], [0.36, 0.20, 0.44], hhad_primary_idx=2,
        primary_market='HAD', had_primary_idx=0,
    )
    result['HAD']['market_first'] = {'enabled': True, 'fav_dir': '胜', 'policies': ['市场锚λ=0.5']}
    result['HAD']['p'] = '30%/25%/45%'
    result['HAD']['dir'] = '胜'
    result['HAD']['odds'] = 2.0

    swot._sync_had_after_swot(result, [0.30, 0.25, 0.45], '胜')

    cross = result['cross_market']
    assert cross['primary_bet']['option'] == 'HAD胜'
    assert cross['primary_bet']['prob'] == 30.0
    assert cross['wdl_picks'][0] == {'market': 'HAD', 'option': 'HAD负', 'prob': 45.0}
    assert result['HAD']['dir_matches_prob_argmax'] is False
    assert '主推HAD胜@2.0(P=30.0%' in cross['insight']


def test_swot_refresh_keeps_missing_odds_and_ev_as_none():
    import swot_fusion_v3 as swot

    result = _swot_cross_market_result([0.45, 0.30, 0.25], [0.40, 0.30, 0.30])
    result['cross_market'].pop('market_inputs', None)  # 兼容旧 JSON 无输入快照
    result['HAD']['odds'] = None
    result['HAD']['draw_odds'] = None
    result['HAD']['p'] = '25%/30%/45%'
    result['HAD']['dir'] = '负'

    swot._sync_had_after_swot(result, [0.25, 0.30, 0.45], '负')

    cross = result['cross_market']
    assert cross['primary_bet']['odds'] is None
    assert cross['primary_bet']['ev_pct'] is None
    assert cross['primary_bet']['kelly_pct'] is None
    assert cross['double_recommend']['odds'] is None
    assert cross['double_recommend']['ev_pct'] is None
    assert cross['draw_attention']['odds'] is None
    assert cross['draw_attention']['ev_pct'] is None
    assert result['kelly']['HAD']['stake_pct'] is None
    assert '赔率缺失' in cross['insight']
    assert 'EV=—' in cross['insight']


def test_swot_without_data_does_not_refresh_cross_market_rankings(tmp_path, monkeypatch):
    import copy
    import swot_fusion_v3 as swot

    result = _swot_cross_market_result([0.45, 0.30, 0.25], [0.40, 0.30, 0.30])
    before = copy.deepcopy(result['cross_market'])
    pred = tmp_path / 'pred_test.json'
    pred.write_text(json.dumps({
        'meta': {'A': {'home': 'Home', 'away': 'Away'}},
        'results': {'A': result},
    }, ensure_ascii=False), encoding='utf-8')
    monkeypatch.setattr(swot, 'SWOT_DATA_FILE', str(tmp_path / 'missing_swot.json'))

    swot.fuse_swot_into_predictions(str(pred))

    fused = json.loads(pred.read_text(encoding='utf-8'))['results']['A']
    after = fused['cross_market']
    for key in ('top3', 'wdl_picks', 'hhad_primary_bet', 'let_draw_rec', 'draw_attention',
                'draw_window_hhad_priority', 'double_recommend', 'double_parallel_output',
                'pure_direction_bet', 'pass_risk', 'margin_dist', 'insight', 'market_inputs'):
        assert after[key] == before[key]
    for key in ('market', 'option', 'prob', 'odds', 'ev_pct'):
        assert after['primary_bet'][key] == before['primary_bet'][key]
    assert fused['HAD']['p'] == result['HAD']['p']
    assert fused['HAD']['dir'] == result['HAD']['dir']


def test_update_star_alerts_skip_missing_and_summary_labels_it():
    import v215_update as update

    changes = [
        {'field': 'HAD星级', 'old': None, 'new': '★★★★★', 'type': '星级变化'},
        {'field': 'HHAD星级', 'old': '★★junk', 'new': '★★★★', 'type': '星级变化'},
        {'field': 'HAD星级', 'old': '★★★', 'new': '★★★★', 'type': '星级变化'},
    ]
    alerts = update._confidence_change_alerts('A', changes)
    assert len(alerts) == 1
    assert '置信度大幅提升' in alerts[0]

    summary = update.format_prediction_summary('A', {
        'A': {'home': 'Home', 'away': 'Away'},
    }, {
        'HAD': {'dir': '胜', 'odds': 2.0, 'conf': None, 'p': '50%/30%/20%'},
        'HHAD': {'dir': '让负', 'odds': 3.0, 'conf': 'bad', 'handicap': -1},
    })
    assert summary.count('星级缺失') == 2
    assert 'None' not in summary


def _special_fixture():
    results, meta = {}, {}
    for index in range(1, 6):
        key = f'K{index}'
        meta[key] = {'home': f'Home{index}', 'away': f'Away{index}', 'league': 'Test'}
        results[key] = {'sporttery_pools': {
            'ttg': [{'option': '2球', 'prob': 14.0 + index, 'odds': 2.0 + index / 10},
                    {'option': '3球', 'prob': 5.0, 'odds': 8.0}],
            'hafu': [{'option': '胜胜', 'prob': 29.0 + index, 'odds': 3.0 + index / 10},
                     {'option': '平负', 'prob': 5.0, 'odds': 12.0}],
            'crs': [{'option': '1-0', 'prob': 5.0 + index, 'odds': 5.0 + index / 10},
                    {'option': '0-0', 'prob': 2.0, 'odds': 15.0}],
        }}
    return results, meta


def test_special_parlays_keep_probability_and_ev_but_never_invent_stars():
    results, meta = _special_fixture()
    bets = build_special_parlays(results, meta)
    assert len(bets) == 3
    for bet in bets:
        assert (bet['legs'], bet['bet_type'], bet['n_bets']) == (4, '4串5', 5)
        assert [leg['key'] for leg in bet['matches']] == ['K5', 'K4', 'K3', 'K2']
        assert bet['total_odds'] == round(
            bet['matches'][0]['odds'] * bet['matches'][1]['odds']
            * bet['matches'][2]['odds'] * bet['matches'][3]['odds'], 2)
        assert bet['stake'] is bet['multiplier'] is bet['potential_payout'] is None
        for leg in bet['matches']:
            assert leg['conf'] is None
            assert leg['prob'] is not None
            assert leg['ev_pct'] == round((leg['prob'] * leg['odds'] - 100.0), 1)


def test_candidates_accept_half_stars_and_reject_malformed_conf():
    result = {'HAD': {'dir': '胜', 'odds': 2.0, 'conf': '★★½',
                      'p': '50.0% 30.0% 20.0%', 'had_open': True}}
    meta = {'A': {'home': 'Home', 'away': 'Away', 'league': 'Test'}}
    candidate = build_candidates({'A': result}, meta)[0]
    assert candidate['star_score'] == 2.5
    result['HAD']['conf'] = '★★junk'
    assert build_candidates({'A': result}, meta) == []


def test_candidate_star_gate_does_not_turn_missing_reference_into_zero():
    meta = {'A': {'home': 'Home', 'away': 'Away', 'league': 'Test'}}
    result = {
        'HAD': {'dir': '胜', 'odds': 2.0, 'conf': '★★★',
                'p': '50.0% 30.0% 20.0%', 'had_open': True},
        'HHAD': {'dir': '让负', 'odds': 2.3, 'conf': None,
                 'p': '20.0% 30.0% 50.0%'},
        'cross_market': {'primary_bet': {'option': 'HAD胜', 'odds': 2.0, 'prob': 50.0}},
    }
    candidate = build_candidates({'A': result}, meta)[0]
    assert candidate['market'] == 'HAD'
    assert candidate['star_score'] == 3.0


def test_candidate_missing_primary_star_falls_back_without_zero_score():
    meta = {'A': {'home': 'Home', 'away': 'Away', 'league': 'Test'}}
    result = {
        'HAD': {'dir': '胜', 'odds': 2.0, 'conf': None,
                'p': '50.0% 30.0% 20.0%', 'had_open': True},
        'HHAD': {'dir': '让负', 'odds': 2.3, 'conf': '★★★',
                 'p': '20.0% 30.0% 50.0%'},
        'cross_market': {'primary_bet': {'option': 'HAD胜', 'odds': 2.0, 'prob': 50.0}},
    }
    candidate = build_candidates({'A': result}, meta)[0]
    assert candidate['market'] == 'HHAD'
    assert candidate['star_score'] == 3.0


def test_max_legs_missing_star_uses_conservative_default_not_zero():
    assert decide_max_legs([{'star_score': None}]) == 2
    assert decide_max_legs([{'star_score': 5.0}]) == 1


def _candidate_fixture():
    results = {
        '周六001': {
            'HAD': {'dir': '负', 'odds': 1.10, 'conf': '★★★',
                    'conf_hit_rate': 81.9, 'had_open': False},
            'HHAD': {'dir': '受让负', 'odds': 1.46, 'conf': '★★★★',
                     'conf_hit_rate': 50.4, 'p': '12.0% 25.0% 63.0%'},
            'cross_market': {
                'primary_bet': {'option': 'HAD负', 'odds': 1.10, 'prob': 81.9},
                'hhad_primary_bet': {'option': 'HHAD受让负', 'trap_risk': True,
                                     'trap_note': '历史同侧 EV 偏负'},
            },
            'v611_flags': {'market_anchor_degraded': True},
        },
    }
    return results, {'周六001': {'home': '帕尔马', 'away': '罗马', 'league': '意甲'}}


def test_build_candidates_propagates_trap_alt_and_data_quality():
    results, meta = _candidate_fixture()
    cands = build_candidates(results, meta)
    assert len(cands) == 1
    c = cands[0]
    assert c['market'] == 'HHAD' and c['option'] == 'HHAD受让负'
    assert c['trap_risk'] is True and c['trap_note'] == '历史同侧 EV 偏负'
    assert c['conf_hit_rate'] == pytest.approx(50.4)
    assert c['data_quality'] == ['HAD未开盘', '市场锚降级']
    assert c['primary_alt']['option'] == 'HAD负'
    assert c['primary_alt']['prob'] == pytest.approx(81.9)


def test_risk_profile_fills_ev_roi_but_never_money():
    results, meta = _candidate_fixture()
    bet = add_risk_profile(build_single_bet(build_candidates(results, meta)[0]))
    assert bet['ev'] is not None and bet['roi'] is not None
    assert bet['p_win'] == pytest.approx(63.0)
    assert bet['stake'] is None
    assert bet['multiplier'] is None
    assert bet['potential_payout'] is None
    leg = bet['matches'][0]
    assert leg['ev_pct'] == pytest.approx(-8.0)
    assert leg['trap_risk'] is True
    assert leg['primary_alt']['option'] == 'HAD负'


def test_simulation_default_amount_is_100_per_bet():
    import v215_simulate as sim

    single = {'bet_type': '单关', 'n_bets': 1, 'total_odds': 2.0,
              'matches': [{'odds': 2.0}]}
    coverage = {'bet_type': '3串3', 'n_bets': 3, 'total_odds': 24.0,
                'matches': [{'odds': 2.0}, {'odds': 3.0}, {'odds': 4.0}]}
    sim.apply_simulation_amount([single, coverage])
    assert (single['stake'], single['multiplier'], single['potential_payout']) == (100, 50, 200)
    assert (coverage['stake'], coverage['multiplier'], coverage['potential_payout']) == (300, 50, 2600)


def test_simulation_custom_amount_and_validation():
    import v215_simulate as sim

    bet = {'bet_type': '单关', 'n_bets': 1, 'matches': [{'odds': 3.0}]}
    sim.apply_simulation_amount([bet], 50)
    assert (bet['stake'], bet['multiplier'], bet['potential_payout']) == (50, 25, 150)
    for invalid in (0, 1, 3, float('nan'), float('inf')):
        with pytest.raises(ValueError, match='每注金额'):
            sim.apply_simulation_amount([], invalid)


def test_wilson_ci_small_sample_not_zero():
    from verification.stats import calculate_significance
    r = calculate_significance(3, 7)
    assert r['wilson_ci'] is not None
    lo, hi = r['wilson_ci']
    assert 0.0 < lo < hi < 1.0
    assert calculate_significance(0, 0)['wilson_ci'] is None


def test_confidence_calibration_skips_missing_stars_and_unknown_results():
    from verification.core import calibrate_confidence

    matches = [
        {'pred_had_conf': '½', 'had_hit': False, 'pred_had_p': '50%/30%/20%',
         'pred_had_dir': '胜'},
        {'pred_had_conf': None, 'had_hit': True},
        {'pred_had_conf': '★★★★★', 'had_hit': None},
        {'pred_had_conf': 'junk', 'had_hit': False},
    ]
    result = calibrate_confidence(matches)
    assert result['skipped_no_stars'] == 2
    assert result['skipped_no_result'] == 1
    assert [(row['level'], row['total'], row['hits']) for row in result['calibration']] == [
        ('★~★★', 1, 0)]
    assert '跳过无星级/缺失 2 场' in result['summary']
    assert '跳过赛果不可判定 1 场' in result['summary']

    missing_only = calibrate_confidence([{'pred_had_conf': None, 'had_hit': False}])
    assert missing_only['calibration'] == []
    assert missing_only['tier_ece'] is None


def test_probability_calibration_tiers_ignore_missing_stars(monkeypatch):
    from verification import stats

    samples = stats._calibration_samples([
        {'pred_had_conf': None, 'pred_had_p': '50%/30%/20%',
         'pred_had_dir': '胜', 'actual_had': '胜'},
        {'pred_had_conf': 'N/A', 'pred_had_p': '40%/30%/30%',
         'pred_had_dir': '胜', 'actual_had': '负'},
    ])
    assert [sample['conf_score'] for sample in samples] == [None, None]
    monkeypatch.setattr(stats, 'evaluate_conf_calibrator', lambda _samples: {'available': False})
    result = stats._calibration_core(samples)
    assert result['tiers'] == []
    assert result['tier_ece'] is None
    assert result['skipped_no_stars'] == 2
    assert 'N/A(无有效星级)' in result['interpretation']


def test_hhad_calibration_uses_final_direction_not_argmax(monkeypatch):
    from verification import stats

    samples = stats._calibration_samples([{
        'pred_had_p': '50%/30%/20%', 'pred_had_dir': '胜', 'actual_had': '胜',
        'pred_hhad_p': '60%/25%/15%', 'pred_hhad_dir': '让负',
        'actual_hhad': '受让负',
    }])
    monkeypatch.setattr(stats, 'evaluate_conf_calibrator', lambda _samples: {'available': False})
    result = stats._calibration_core(samples)
    assert result['hhad']['n'] == 1
    assert result['hhad']['bins'][0]['mean_pred'] == 0.15
    assert result['hhad']['bins'][0]['actual_rate'] == 1.0


def test_primary_roi_uses_saved_option_odds():
    from verification.stats import betting_roi_analysis, primary_direction_analysis

    rows = [{
        'pb_market': 'HHAD', 'pb_option': 'HHAD让平', 'pb_odds': 2.5,
        'primary_hit': True, 'actual_hhad': '让平',
        'pred_hhad_odds': 1.7, 'pred_had_odds': 3.0,
    }]
    roi = betting_roi_analysis(rows, n_bootstrap=20)
    assert roi['primary']['n'] == 1
    assert roi['primary']['avg_odds'] == 2.5
    assert roi['primary']['net'] == 1.5
    primary = primary_direction_analysis(rows)
    assert primary['calibration'][0]['avg_odds'] == 2.5
    assert primary['calibration'][0]['implied'] == 0.4


def test_primary_direction_analysis_uses_recomputed_option_hits():
    from verification.stats import primary_direction_analysis

    rows = [{
        'pb_market': 'HHAD', 'pb_option': 'HHAD让平', 'pb_odds': 2.5,
        'primary_hit': True, 'actual_hhad': '让平',
    } for _ in range(10)]
    rows[0]['actual_hhad'] = '让胜'
    rows[0]['primary_hit'] = False
    result = primary_direction_analysis(rows)
    assert result['primary'] == {
        'n': 10, 'hits': 9, 'rate': 0.9,
        'ci95': result['primary']['ci95'],
    }
    assert result['pb']['hits'] == 9
    assert result['by_market']['HHAD']['hits'] == 9
    assert result['calibration'][0]['hits'] == 9


def test_primary_roi_recomputes_stale_hits_and_recovers_missing_hits():
    from verification.stats import betting_roi_analysis

    rows = [
        {'primary_market': 'HAD', 'pb_option': 'HAD胜', 'pb_odds': 2.0,
         'primary_hit': True, 'actual_had': '负', 'match_date': '2026-01-01'},
        {'primary_market': 'HHAD', 'pb_option': 'HHAD受让平', 'pb_odds': 2.0,
         'primary_hit': None, 'actual_hhad': '让平', 'match_date': '2026-01-01'},
        {'primary_market': 'HAD', 'pb_option': 'HAD胜', 'pb_odds': 2.0,
         'primary_hit': True, 'actual_had': None, 'match_date': '2026-01-01'},
    ]
    roi = betting_roi_analysis(rows, n_bootstrap=20)
    assert roi['primary']['n'] == 2
    assert roi['primary']['hits'] == 1
    assert roi['primary']['net'] == 0.0
    assert roi['primary']['roi'] == 0.0
    assert roi['primary']['roi_ci95'] is None
    assert roi['primary']['n_days'] == 1


def test_primary_roi_requires_saved_option_odds():
    from verification.stats import betting_roi_analysis, primary_direction_analysis

    row = {'primary_market': 'HHAD', 'pb_option': 'HHAD让平',
           'primary_hit': True, 'actual_hhad': '让平', 'pb_odds': None,
           'pred_hhad_odds': 2.5}
    assert betting_roi_analysis([row], n_bootstrap=20)['primary'] == {'available': False}
    direction = primary_direction_analysis([row])
    assert direction['primary']['n'] == 1
    assert direction['calibration'] == []


def test_roi_rejects_non_finite_odds():
    from verification.stats import betting_roi_analysis

    for odds in (float('nan'), float('inf'), float('-inf')):
        row = {'primary_market': 'HAD', 'pb_option': 'HAD胜', 'pb_odds': odds,
               'actual_had': '胜', 'had_hit': True, 'pred_had_odds': odds}
        result = betting_roi_analysis([row], n_bootstrap=20)
        assert result['primary'] == {'available': False}
        assert result['had'] == {'available': False}


def test_primary_direction_keeps_unresolved_labels_out_of_denominator():
    from verification.stats import primary_direction_analysis, recompute_primary_hit

    rows = [
        {'primary_market': 'HHAD', 'pb_option': 'HHAD受让平',
         'primary_hit': None, 'actual_hhad': '让平'},
        {'primary_market': 'HHAD', 'pb_option': 'HHAD垃圾胜',
         'primary_hit': True, 'actual_hhad': '让胜'},
        {'primary_market': 'HAD', 'pb_option': 'HAD胜',
         'primary_hit': True, 'actual_had': '数据未获取'},
    ]
    assert recompute_primary_hit(rows[0]) is True
    assert recompute_primary_hit(rows[1]) is None
    assert recompute_primary_hit(rows[2]) is None
    result = primary_direction_analysis(rows)
    assert result['primary']['n'] == 1 and result['primary']['hits'] == 1
    assert result['primary_candidates'] == 3
    assert result['primary_unresolved'] == 2
    assert result['coverage'] == round(1 / 3, 4)


def test_primary_roi_uses_match_date_cluster_bootstrap():
    from verification.stats import betting_roi_analysis

    rows = []
    for day in range(10):
        hit = day < 9
        for index in range(10):
            rows.append({
                'primary_market': 'HAD', 'primary_bet': '胜',
                'pb_odds': 1.5 if hit else 2.0, 'primary_hit': hit,
                'actual_had': '胜' if hit else '负',
                'match_date': f'2026-01-{day + 1:02d}',
                'verify_date': f'2026-01-{day + 1:02d}',
                'key': f'{day}-{index}',
            })
    roi = betting_roi_analysis(rows, n_bootstrap=1000, seed=42)['primary']
    assert roi['n'] == 100 and roi['hits'] == 90
    assert roi['roi'] == 0.35
    assert roi['n_days'] == 10
    assert roi['roi_ci_method'] == 'match_date_cluster_bootstrap'
    lo, hi = roi['roi_ci95']
    assert lo <= 0.1 and hi >= 0.45
    assert hi - lo > 0.3


def test_result_parser_preserves_only_valid_match_date():
    from data.sporttery import parse_result

    base = {'sectionsNo999': '1:0', 'matchDate': '2026-11-28'}
    assert parse_result(base)['match_date'] == '2026-11-28'
    assert parse_result(base | {'matchDate': 'bad'})['match_date'] is None
    assert parse_result(base | {'matchDate': None})['match_date'] is None


def test_primary_roi_clusters_by_actual_match_date():
    from verification.stats import betting_roi_analysis

    rows = []
    for index, match_date in enumerate((
            '2026-01-01', '2026-01-01', '2026-01-02', '2026-01-02')):
        rows.append({
            'primary_market': 'HAD', 'primary_bet': '胜',
            'pb_odds': 2.0, 'primary_hit': True, 'actual_had': '胜',
            'match_date': match_date, 'verify_date': '2026-01-03',
            'key': str(index),
        })
    roi = betting_roi_analysis(rows, n_bootstrap=100, seed=42)['primary']
    assert roi['n_days'] == 2
    assert roi['roi_ci95'] is not None


def test_verify_kelly_bets_skips_undetermined_hits():
    from verification.stats import verify_kelly_bets

    row = {'key': 'A', 'pred_had_odds': 2.0, 'had_hit': None,
           'prediction': {'kelly': {'HAD': {'value': True, 'stake_pct': 5.0}}}}
    assert verify_kelly_bets([row]) is None


def test_verify_pdf_uses_three_state_result_styles():
    from reportlab.platypus import Table
    import gen_verify_pdf as pdf

    pdf.register_cjk_font()
    styles = pdf.get_styles()
    assert pdf._result_state('✓ 命中') == 'hit'
    assert pdf._result_state('✗ 未命中') == 'miss'
    assert pdf._result_state('HAD胜 ✗ 未命中') == 'miss'
    assert pdf._result_state('不可判定') == 'na'
    assert pdf._result_state('不参与') == 'na'
    assert pdf._result_state('') == 'na'

    matches = [
        {'key': 'A', 'teams': 'Home vs Away', 'score': '1-0',
         'had_verify': '✗ 未命中', 'hhad_verify': '✓ 命中',
         'main_rec': 'HAD胜 ✗ 未命中'},
        {'key': 'B', 'teams': 'Home vs Away', 'score': 'N/A',
         'had_verify': '不可判定', 'hhad_verify': '不参与',
         'main_rec': '—'},
        {'key': 'C', 'teams': 'Home vs Away', 'score': '1-0',
         'had_verify': '✓ 命中', 'hhad_verify': '✓ 命中',
         'main_rec': 'HAD胜 ✓ 命中'},
    ]
    table = pdf.build_summary_table(matches, styles)
    assert table._cellvalues[1][5].style.name == 'TdMiss'
    assert table._cellvalues[1][8].style.name == 'TdHit'
    assert table._cellvalues[1][9].style.name == 'TdMiss'
    assert all(table._cellvalues[2][i].style.name == 'TdNa' for i in (5, 8, 9))
    assert all(table._cellvalues[3][i].style.name == 'TdHit' for i in (5, 8, 9))

    card = pdf.build_match_card({
        'key': 'A', 'teams': 'Home vs Away', 'score': '1-0',
        'detail': {'rows': [
            {'item': 'HAD', 'pred': '胜', 'prob': '50%', 'odds': '@2.0',
             'actual': '胜', 'result': '✓ 命中'},
            {'item': 'HHAD', 'pred': '让胜', 'prob': '40%', 'odds': '@2.0',
             'actual': '让负', 'result': '✗ 未命中'},
            {'item': 'CRS', 'pred': '-', 'prob': '-', 'odds': '-',
             'actual': '-', 'result': '不可判定'},
        ]},
    }, styles)
    detail_table = next(item for item in card if isinstance(item, Table)
                        and item._cellvalues and item._cellvalues[0][0].text == '预测项')
    assert [row[-1].style.name for row in detail_table._cellvalues[1:]] == [
        'TdHit', 'TdMiss', 'TdNa']


def test_recalibration_uses_latest_runs_and_excludes_unresolved_hits(tmp_path, monkeypatch):
    import sqlite3
    import recalibrate_model as recalibrate

    db_path = tmp_path / 'regression.db'
    conn = sqlite3.connect(db_path)
    conn.execute('''CREATE TABLE verify_history (
        verify_date TEXT, match_key TEXT, run_id TEXT, match_date TEXT,
        pred_had_probs TEXT, pred_had_dir TEXT, actual_had TEXT,
        had_hit INTEGER, league TEXT)''')
    conn.execute('''CREATE TABLE verify_stats (
        id INTEGER PRIMARY KEY, verify_date TEXT, run_id TEXT, verified_at TEXT)''')
    conn.executemany('INSERT INTO verify_stats VALUES (?,?,?,?)', [
        (1, '2026-11-27', 'R1', '2026-11-27 10:00:00'),
        (2, '2026-11-27', 'R2', '2026-11-27 11:00:00'),
        (3, '2026-11-26', None, '2026-11-26 10:00:00'),
    ])
    conn.executemany('INSERT INTO verify_history VALUES (?,?,?,?,?,?,?,?,?)', [
        ('2026-11-27', 'OLD', 'R1', '2026-11-27', '50%/30%/20%', '胜', '胜', 0, 'Old'),
        ('2026-11-27', 'HIT', 'R2', '2026-11-27', '50%/30%/20%', '胜', '胜', 1, 'Test'),
        ('2026-11-27', 'MISS', 'R2', '2026-11-27', '50%/30%/20%', '平', '胜', 0, 'Test'),
        ('2026-11-27', 'NA', 'R2', '2026-11-27', '50%/30%/20%', '负', '胜', None, 'Test'),
        ('2026-11-26', 'LEGACY', None, '2026-11-26', '50%/30%/20%', '平', '平', 1, 'Legacy'),
    ])
    conn.commit()
    conn.close()
    before = db_path.read_bytes()
    output = tmp_path / 'model_calibration.json'
    candidate_out = tmp_path / 'model_calibration.candidate.json'
    validation_out = tmp_path / 'model_calibration.validation.json'
    incumbent = {'version': 'incumbent'}
    output.write_text(json.dumps(incumbent), encoding='utf-8')
    monkeypatch.setattr(recalibrate, 'DB', str(db_path))
    monkeypatch.setattr(recalibrate, 'OUT', str(output))
    monkeypatch.setattr(recalibrate, 'CANDIDATE_OUT', str(candidate_out))
    monkeypatch.setattr(recalibrate, 'VALIDATION_OUT', str(validation_out))
    monkeypatch.setattr(recalibrate, 'BACKUP_DIR', str(tmp_path / 'backups'))
    monkeypatch.setattr(recalibrate, 'DRIFT_POINT', '2026-01-01')

    recalibrate.main()

    result = json.loads(candidate_out.read_text(encoding='utf-8'))
    validation = json.loads(validation_out.read_text(encoding='utf-8'))
    assert result['gates']['total_samples'] == 3
    assert result['gates']['probability_samples'] == 3
    assert result['overall'] == {'model_hit_rate': 66.7, 'samples': 3}
    assert result['probability_correction']['45-55%']['n'] == 1
    assert result['probability_correction']['45-55%']['actual_pct'] == 100.0
    assert result['probability_correction']['25-35%']['n'] == 2
    assert result['probability_correction']['25-35%']['actual_pct'] == 50.0
    assert validation['status'] == 'insufficient_data'
    assert validation['production_changed'] is False
    assert json.loads(output.read_text(encoding='utf-8')) == incumbent
    assert db_path.read_bytes() == before


def test_confidence_calibrator_evaluation_uses_selected_direction_margin(tmp_path, monkeypatch):
    from verification import stats

    params_path = tmp_path / 'model_upgrades_params.json'
    params_path.write_text(json.dumps({
        'conf_calibrator': {'xs': [-0.5, 0.0, 0.5], 'ys': [0.2, 0.4, 0.8], 'n': 100},
    }), encoding='utf-8')
    monkeypatch.setattr(stats, 'PREDICTIONS_DIR', str(tmp_path))
    samples = [{'p': [0.60, 0.30, 0.10], 'idx': 2, 'hit': 0} for _ in range(10)]

    result = stats.evaluate_conf_calibrator(samples)

    assert result['available'] is True
    assert result['ece'] == pytest.approx(0.2)


def test_recalibration_split_never_mixes_same_match_date():
    import recalibrate_model as recalibrate

    rows = [
        {'match_date': f'2026-11-{i // 10 + 1:02d}',
         'verify_date': '2026-11-30', 'match_key': str(i)}
        for i in range(400)
    ]
    rows[199]['match_date'] = rows[200]['match_date']

    train, holdout = recalibrate.split_rows(rows)

    assert train and holdout
    assert not ({r['match_date'] for r in train} & {r['match_date'] for r in holdout})


def test_recalibration_promotes_only_after_validation_and_can_rollback(tmp_path, monkeypatch):
    import recalibrate_model as recalibrate

    candidate = {
        'version': 'test',
        'gates': {'total_samples': 1000},
        'probability_correction': {
            '45-55%': {'n': 100, 'bias_pp': 20.0,
                       'ci95_low_pp': 10.0, 'ci95_high_pp': 30.0,
                       'applied': True},
        },
    }
    rows = []
    for i in range(400):
        hit = i % 5 != 0
        rows.append({
            'match_date': f'2026-11-{i // 10 + 1:02d}',
            'verify_date': '2026-11-30',
            'match_key': str(i),
            'pred_had_probs': '50%/30%/20%',
            'pred_had_dir': '胜',
            'actual_had': '胜' if hit else '平',
            'had_hit': int(hit),
            'league': 'Test',
        })
    output = tmp_path / 'model_calibration.json'
    incumbent = {'version': 'incumbent'}
    output.write_text(json.dumps(incumbent), encoding='utf-8')
    monkeypatch.setattr(recalibrate, 'OUT', str(output))
    monkeypatch.setattr(recalibrate, 'CANDIDATE_OUT', str(tmp_path / 'candidate.json'))
    monkeypatch.setattr(recalibrate, 'VALIDATION_OUT', str(tmp_path / 'validation.json'))
    monkeypatch.setattr(recalibrate, 'BACKUP_DIR', str(tmp_path / 'backups'))
    monkeypatch.setattr(recalibrate, '_load_rows', lambda _: rows)
    monkeypatch.setattr(recalibrate, 'build_calibration', lambda *a, **k: candidate)

    assert recalibrate.main() == 0
    promoted = json.loads(output.read_text(encoding='utf-8'))
    validation = json.loads((tmp_path / 'validation.json').read_text(encoding='utf-8'))
    assert promoted['promotion']['status'] == 'promoted'
    assert validation['production_changed'] is True
    assert Path(validation['backup_path']).exists()

    assert recalibrate.rollback_latest() == 0
    assert json.loads(output.read_text(encoding='utf-8')) == incumbent


def test_report_uses_primary_three_state_and_labels_had_roi():
    from verification.report import generate_html_report, generate_lessons
    from verification.stats import betting_roi_analysis, primary_direction_analysis

    base = {
        'key': 'A', 'home': 'Home', 'away': 'Away', 'league': 'Test',
        'pred_file': 'pred_test.json', 'actual_score': '1-0',
        'actual_had': '胜', 'actual_hhad': '让胜', 'had_hit': True,
        'hhad_hit': None, 'score_hit': None, 'pred_had_dir': '胜',
        'pred_hhad_dir': '', 'pred_had_p': None, 'pred_hhad_p': None,
        'pred_had_odds': 2.0, 'pred_hhad_odds': None, 'pred_top3': '',
        'pred_market_gl': '', 'goal_line': None, 'total_goals': 1,
        'half_score': '', 'actual_tg': 1, 'pred_tg_main': '', 'tg_hit': None,
        'actual_hf': '', 'pred_hf_combo': '', 'hf_hit': None,
        'difficulty': None, 'pred_had_conf': None, 'primary_market': 'HAD',
        'primary_bet': '胜', 'pb_option': 'HAD胜', 'pb_odds': 2.0,
        'primary_hit': None, 'pb_hit': 0, 'match_date': '2026-01-01',
    }
    unresolved = dict(base, key='B', actual_had=None, had_hit=None,
                      primary_hit=True, pb_hit=1)
    rows = [base, unresolved]
    lessons = generate_lessons(rows, {})
    assert '主推命中率: 1/1' in lessons
    assert '另有 1 场不可判定' in lessons
    assert '主推命中率: 1/2' not in lessons

    report = generate_html_report(
        rows, {}, '2026-01-01', brier_result={'brier': None, 'interpretation': 'N/A'},
        calibration={'calibration': [], 'summary': 'N/A'},
        roi_out=betting_roi_analysis(rows, n_bootstrap=20),
        primary_out=primary_direction_analysis(rows))
    assert 'HAD胜 命中' in report
    assert 'HAD胜 不可判定' in report
    assert 'HAD胜 未中' not in report
    assert '本批 HAD ROI(固定1单位)' in report
    assert 'N/A（有效比赛日不足）' in report


def test_lessons_exclude_unresolved_groups_and_keep_hhad_only_primary():
    from verification.report import generate_lessons

    base = {
        'pred_had_dir': '胜', 'had_hit': False, 'pred_hhad_dir': '',
        'hhad_hit': None, 'score_hit': None, 'pred_had_odds': None,
        'total_goals': None, 'pred_had_conf': None,
        'primary_market': '', 'primary_bet': '', 'pb_option': '',
        'actual_had': None, 'actual_hhad': None,
    }
    rows = [
        dict(base, had_hit=True, pred_had_odds=1.5, pred_hhad_dir='让胜',
             hhad_hit=False, total_goals=2),
        dict(base, had_hit=None, pred_had_odds=1.5, pred_hhad_dir='让胜',
             hhad_hit=None, pred_had_conf='★★★★'),
        dict(base, pred_had_odds=3.0, total_goals=-1, pred_had_conf='★★★★★'),
        dict(base, had_hit=None, pred_had_odds=3.0),
        dict(base, pred_had_odds=-2.0),
        dict(base, pred_had_dir=None, pred_hhad_dir='让平', hhad_hit=True,
             primary_market='HHAD', primary_bet='让平', pb_option='HHAD受让平',
             actual_hhad='让平'),
        dict(base, pred_had_dir=None, pred_hhad_dir='让平', hhad_hit=None,
             primary_market='HHAD', primary_bet='让平', pb_option='HHAD受让平'),
    ]

    lessons = generate_lessons(rows, {})

    assert '低赔率(≤1.80)主胜/客胜: 1/1 = 100%' in lessons
    assert '高赔率(>2.50)方向: 0/1 = 0%' in lessons
    assert 'HHAD让胜方向: 0/1 = 0%' in lessons
    assert '高置信度(★★★★+)预测: 0/1 = 0%' in lessons
    assert '总进球分析: 场均2.0球, 大2.5球 0场, 小2.5球 1场' in lessons
    assert '主推命中率: 1/1 = 100%' in lessons
    assert '另有 1 场不可判定' in lessons


def test_report_empty_denominators_display_na():
    from verification.report import generate_html_report
    from verification.stats import betting_roi_analysis, primary_direction_analysis

    row = {
        'key': 'A', 'home': 'Home', 'away': 'Away', 'league': 'Test',
        'pred_file': 'pred_test.json', 'actual_score': '',
        'actual_had': '', 'actual_hhad': '', 'had_hit': None,
        'hhad_hit': None, 'score_hit': None, 'pred_had_dir': '无预测',
        'pred_hhad_dir': '', 'pred_had_p': None, 'pred_hhad_p': None,
        'pred_had_odds': None, 'pred_hhad_odds': None, 'pred_top3': '',
        'pred_market_gl': '', 'goal_line': None, 'total_goals': None,
        'half_score': '', 'actual_tg': None, 'pred_tg_main': '', 'tg_hit': None,
        'actual_hf': '', 'pred_hf_combo': '', 'hf_hit': None,
        'difficulty': None, 'pred_had_conf': None, 'primary_market': '',
        'primary_bet': '', 'pb_option': '', 'pb_odds': None,
        'primary_hit': None, 'pb_hit': None, 'match_date': '2026-01-01',
    }

    report = generate_html_report(
        [row], {}, '2026-01-01', brier_result={'brier': None, 'interpretation': 'N/A'},
        calibration={'calibration': [], 'summary': 'N/A'},
        roi_out=betting_roi_analysis([row], n_bootstrap=20),
        primary_out=primary_direction_analysis([row]))

    assert 'HAD命中率 0/0 = N/A' in report
    assert '半全场 0/0 = N/A' in report
    assert 'HAD胜 未中' not in report


def test_report_keeps_hhad_only_sample():
    from verification.report import generate_html_report
    from verification.stats import betting_roi_analysis, primary_direction_analysis

    row = {
        'key': 'A', 'home': 'Home', 'away': 'Away', 'league': 'Test',
        'pred_file': 'pred_test.json', 'actual_score': '1-1',
        'actual_had': '平', 'actual_hhad': '让胜', 'had_hit': None,
        'hhad_hit': True, 'score_hit': None, 'pred_had_dir': '',
        'pred_hhad_dir': '让胜', 'pred_had_p': None, 'pred_hhad_p': None,
        'pred_had_odds': None, 'pred_hhad_odds': None, 'pred_top3': '',
        'pred_market_gl': '', 'goal_line': None, 'total_goals': 2,
        'half_score': '', 'actual_tg': None, 'pred_tg_main': '', 'tg_hit': None,
        'actual_hf': '', 'pred_hf_combo': '', 'hf_hit': None,
        'difficulty': None, 'pred_had_conf': None, 'primary_market': '',
        'primary_bet': '', 'pb_option': '', 'pb_odds': None,
        'primary_hit': None, 'pb_hit': None, 'match_date': '2026-01-01',
    }
    report = generate_html_report(
        [row], {}, '2026-01-01', brier_result={'brier': None, 'interpretation': 'N/A'},
        calibration={'calibration': [], 'summary': 'N/A'},
        roi_out=betting_roi_analysis([row], n_bootstrap=20),
        primary_out=primary_direction_analysis([row]))

    assert 'HAD命中率 0/0 = N/A' in report
    assert re.search(
        r'<div class="value">1/1</div>\s*<div class="label">HHAD命中</div>',
        report)
    assert re.search(
        r'<div class="value">100%</div>\s*<div class="label">HHAD命中率</div>',
        report)


def test_analysis_html_isolates_latest_run_and_valid_denominators(tmp_path, monkeypatch):
    import sqlite3
    import gen_verify_analysis_html as analysis

    db_path = tmp_path / 'regression.db'
    conn = sqlite3.connect(db_path)
    conn.execute('''CREATE TABLE verify_stats (
        id INTEGER PRIMARY KEY, verify_date TEXT, run_id TEXT, total INTEGER,
        had_hits INTEGER, hhad_hits INTEGER, score_hits INTEGER,
        tg_hits INTEGER, hf_hits INTEGER, had_rate REAL, hhad_rate REAL,
        score_rate REAL, tg_rate REAL, hf_rate REAL, had_denom INTEGER,
        hhad_denom INTEGER, unopened INTEGER, avg_roi REAL,
        brier_score REAL, avg_rps REAL)''')
    conn.execute('''CREATE TABLE verify_history (
        verify_date TEXT, run_id TEXT, match_key TEXT, home TEXT, away TEXT,
        home_score INTEGER, away_score INTEGER, pred_degraded TEXT,
        pred_had_dir TEXT, pred_had_odds REAL, pred_had_p TEXT,
        actual_had TEXT, had_result TEXT, had_hit INTEGER,
        pred_hhad_dir TEXT, pred_hhad_odds REAL, pred_hhad_p TEXT,
        actual_hhad TEXT, hhad_result TEXT, hhad_hit INTEGER,
        score_hit INTEGER, tg_hit INTEGER, hf_hit INTEGER,
        roi_return REAL, brier_score REAL, rps_score REAL, log_loss REAL)''')
    history_defaults = {
        'verify_date': '2026-11-27', 'run_id': 'R2', 'match_key': 'X',
        'home': 'Home', 'away': 'Away', 'home_score': None, 'away_score': None,
        'pred_degraded': None, 'pred_had_dir': '胜', 'pred_had_odds': 2.0,
        'pred_had_p': None, 'actual_had': None, 'had_result': None,
        'had_hit': None, 'pred_hhad_dir': '', 'pred_hhad_odds': None,
        'pred_hhad_p': None, 'actual_hhad': None, 'hhad_result': None,
        'hhad_hit': None, 'score_hit': None, 'tg_hit': None, 'hf_hit': None,
        'roi_return': None, 'brier_score': None, 'rps_score': None, 'log_loss': None,
    }

    def add_history(**overrides):
        values = dict(history_defaults)
        values.update(overrides)
        columns = ','.join(values)
        placeholders = ','.join('?' for _ in values)
        conn.execute(f'INSERT INTO verify_history ({columns}) VALUES ({placeholders})',
                     tuple(values.values()))

    add_history(verify_date='2026-11-27', run_id='R1', match_key='OLD', home='OldHome',
                home_score=1, away_score=0, actual_had='胜', had_result='胜',
                had_hit=1, roi_return=100.0)
    add_history(match_key='DRAW-HIT', home='DrawHit', home_score=1, away_score=1,
                actual_had='平', had_result='平局', had_hit=0, roi_return=-100.0,
                pred_hhad_dir='让平', pred_hhad_odds=2.0,
                actual_hhad='让平', hhad_result='让平', hhad_hit=1)
    add_history(match_key='DRAW-NA', home='DrawNa', home_score=2, away_score=2,
                actual_had='平', had_result='平局', had_hit=None, roi_return=900.0)
    add_history(match_key='MISSING', home='Missing', pred_had_dir='负')
    add_history(verify_date='2026-11-26', run_id='EMPTY', match_key='EMPTY',
                home='Empty', pred_had_dir='胜')

    stats_rows = [
        ('2026-11-27', 'R1', 1, 1, 0, 0, 0, 0, 100.0, 0.0, 0.0, 0.0, 0.0, 1, 0, 0, 100.0, None, None),
        ('2026-11-27', 'R2', 3, 0, 1, 0, 0, 0, 0.0, 100.0, 0.0, 0.0, 0.0, 1, 1, 2, -100.0, None, None),
        ('2026-11-26', 'EMPTY', 1, 0, 0, 0, 0, 0, 0.0, 0.0, 0.0, 0.0, 0.0, 0, 0, 1, None, None, None),
    ]
    conn.executemany('INSERT INTO verify_stats VALUES (NULL,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                     stats_rows)
    conn.commit()
    conn.close()

    real_connect = sqlite3.connect
    connect_calls = []

    def capture_connect(*args, **kwargs):
        connect_calls.append((args, kwargs))
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(analysis, 'REGRESSION_DB', str(db_path))
    monkeypatch.setattr(analysis, 'REPORT_DIR', str(tmp_path))
    monkeypatch.setattr(analysis.sqlite3, 'connect', capture_connect)

    out_path = analysis.generate('2026-11-27')
    html = Path(out_path).read_text(encoding='utf-8')

    assert connect_calls and connect_calls[0][1].get('uri') is True
    assert '?mode=ro' in connect_calls[0][0][0]
    assert 'OldHome' not in html
    assert '有效结算 1/3 场' in html
    assert '平局场次让球命中 1/1 vs 胜平负 0/1' in html
    assert '比分Top3</span><b>N/A</b>' in html
    assert '总进球</span><b>N/A</b>' in html
    assert '半全场</span><b>N/A</b>' in html
    assert 'HAD ROI <b class="na">N/A</b>' in html
    assert '+0.0%' not in html
    assert 'None-None' not in html
    assert '比分缺失' in html
    assert '0/0 命中' in html

    empty_path = analysis.generate('2026-11-26')
    empty_html = Path(empty_path).read_text(encoding='utf-8')
    assert 'HAD ROI 不适用' in empty_html
    assert '有效结算 0/1 场' in empty_html
    assert '<b>N/A</b><span>胜平负 · 0/0</span>' in empty_html


def test_guide_vs_primary_recomputes_saved_options():
    import sqlite3
    from scripts.shadow_ab import guide_vs_primary

    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.execute('''CREATE TABLE verify_history (
        verify_date TEXT, match_key TEXT, guide_hit INTEGER, guide_level TEXT,
        primary_market TEXT, primary_bet TEXT, pb_option TEXT,
        actual_had TEXT, actual_hhad TEXT, run_id TEXT)''')
    conn.execute('''CREATE TABLE verify_stats (
        id INTEGER PRIMARY KEY, verify_date TEXT, run_id TEXT, verified_at TEXT)''')
    conn.executemany('INSERT INTO verify_history VALUES (?,?,?,?,?,?,?,?,?,?)', [
        ('2026-01-01', 'A', 1, 'single', 'HHAD', '让平', 'HHAD受让平', None, '让平', None),
        ('2026-01-01', 'B', 0, 'single', 'HAD', '胜', 'HAD胜', '负', None, None),
        ('2026-01-01', 'C', 1, 'single', 'HAD', '胜', 'HAD胜', None, None, None),
    ])
    stat = guide_vs_primary(conn, 2)
    conn.close()
    assert stat['n'] == 2
    assert stat['a_hits'] == 1 and stat['b_hits'] == 1


def test_recalibration_deployment_uses_cross_validated_logloss(monkeypatch):
    from verification import stats

    pairs = [(0.2 + i * 0.01, i % 2) for i in range(60)]
    monkeypatch.setattr(stats, '_fit_platt', lambda _pairs: (2.0, 0.0))
    monkeypatch.setattr(stats, '_cal_bin_stats', lambda rows, n_bins=10: ({}, 0.0))
    result = stats._recalibration_check(pairs)
    assert result['deploy'] is False
    assert result['cv_logloss_recal'] > result['cv_logloss_raw']
    assert result['cv_logloss_delta'] > 0


def test_bootstrap_metrics_use_production_direction_for_confusion_matrix():
    from verification.stats import bootstrap_metrics

    rows = [
        {'pred_had_p': '70%/20%/10%', 'pred_had_dir': direction,
         'actual_had': direction, 'had_hit': True}
        for direction in ('胜', '平', '负') for _ in range(4)
    ]
    result = bootstrap_metrics(rows, n_bootstrap=100)
    metrics = result['metrics']
    assert metrics['had_hit_rate']['mean'] == 1.0
    assert metrics['macro_f1']['mean'] == 1.0


def test_star_statistics_do_not_treat_missing_as_zero():
    from verification.stats import (confusion_matrix_stratified,
                                    logistic_factor_analysis,
                                    stratified_significance)

    missing = {'pred_had_conf': None, 'pred_had_dir': '胜', 'actual_had': '负',
               'had_hit': False, 'prediction': {}}
    matrix = confusion_matrix_stratified([missing])
    assert matrix['by_confidence']['high(>=3.0★)']['total'] == 0
    assert matrix['by_confidence']['low(<3.0★)']['total'] == 0

    valid = [dict(missing, pred_had_conf='★★★½', pred_had_odds=2.0,
                  prediction={'difficulty': 1.0, 'model_agreement': 1.0}) for _ in range(9)]
    undetermined = dict(valid[0], had_hit=None)
    regression = logistic_factor_analysis(valid + [missing, undetermined] * 20)
    assert '样本不足(9<10)' in regression['interpretation']

    half_stars = [dict(missing, pred_had_conf='★★★½', had_hit=True) for _ in range(10)]
    groups = stratified_significance(half_stars)
    confidence = next(group for group in groups if group['label'] == '置信度')
    assert [item['name'] for item in confidence['items']] == ['★★★']


def test_legacy_sim_bets_marked_not_deleted(tmp_path, monkeypatch):
    import v215_simulate as sim
    from storage import sqlite as sqlite_store
    from storage.migrations import migrate

    db = tmp_path / 'reg.db'
    monkeypatch.setattr(sim, 'DB_PATH', str(db))
    conn = sqlite_store.connect(db)
    sim._create_sim_schema(conn)
    migrate(conn, sim._SIM_MIGRATIONS[:2], domain='sim_bets')
    conn.execute("INSERT INTO sim_bets (bet_id, stake, status) VALUES ('OLD_1', 20.0, 'lost')")
    conn.execute("INSERT INTO sim_bets (bet_id, stake, status) VALUES ('NEW_1', NULL, 'pending')")
    conn.commit()
    conn.close()
    sim.init_sim_db()
    conn = sqlite_store.connect(db, read_only=True)
    rows = dict(conn.execute('SELECT bet_id, legacy FROM sim_bets').fetchall())
    assert rows == {'OLD_1': 1, 'NEW_1': 0}
    conn.close()


def test_shadow_pair_summary_and_mcnemar():
    from scripts.shadow_ab import _mcnemar_exact, _pair_summary
    pairs = [('a', 1, 1), ('b', 1, 0), ('c', 0, 1), ('d', 0, 0), ('e', 1, 1)]
    s = _pair_summary(pairs)
    assert (s['n'], s['a_hits'], s['b_hits']) == (5, 3, 3)
    assert (s['a_only'], s['b_only']) == (1, 1)
    assert _mcnemar_exact(0, 0) is None
    assert _mcnemar_exact(1, 1) == pytest.approx(1.0)
    assert _mcnemar_exact(0, 6) < 0.05


def test_simulation_selection_is_strict_and_accepts_explicit_json(tmp_path, monkeypatch):
    import v215_simulate as sim

    pred_dir = tmp_path / 'predictions'
    pred_dir.mkdir()
    selected = pred_dir / 'pred_20261125_周三.json'
    other = pred_dir / 'pred_20261124_周二.json'
    selected.write_text('{}', encoding='utf-8')
    other.write_text('{}', encoding='utf-8')
    monkeypatch.setattr(sim, 'PRED_DIR', str(pred_dir))

    assert sim.find_pred_files('2026-11-25') == [selected]
    assert sim.find_pred_files('2026-11-25', '周三') == [selected]
    assert sim.find_pred_files('2026-11-25', '周二') == []
    assert sim.find_pred_files('2026-11-23') == []
    assert sim.find_pred_files('2026-13-40') == []
    assert sim.find_pred_files(pred_file=selected.name) == [selected]

    explicit = tmp_path / 'custom_prediction.json'
    explicit.write_text('{}', encoding='utf-8')
    assert sim.find_pred_files(pred_file=str(explicit)) == [explicit]


def test_simulation_main_routes_json_path_without_writing(tmp_path, monkeypatch):
    import v215_simulate as sim

    captured = {}
    monkeypatch.setattr(sim, 'run_simulation', lambda **kwargs: captured.update(kwargs))
    target = str(tmp_path / 'pred_20261125_周三.json')
    assert sim.main([target, '--stake', '50']) == 0
    assert captured == {'pred_file': target, 'stake_per_bet': 50}


def test_verify_cli_keeps_all_positional_arguments(monkeypatch):
    import v215_verify as verify

    assert verify._cli_input(['261125', '001,002', '--manual-scores']) == '261125 001,002'
    monkeypatch.setattr(verify, 'find_match_keys_by_date', lambda *_args: [])
    keys, date_range = verify.parse_input('261125 001,002')
    assert keys == ['周三001', '周三002']
    assert date_range is not None


def test_update_never_crosses_prediction_date(tmp_path, monkeypatch):
    import v215_update as update

    pred_dir = tmp_path / 'predictions'
    pred_dir.mkdir()
    selected = pred_dir / 'pred_20261121_周六.json'
    other = pred_dir / 'pred_20261122_周日.json'
    selected.write_text(json.dumps({'results': {'周六001': {}, '周六002': {}}}), encoding='utf-8')
    other.write_text(json.dumps({'results': {'周日001': {}, '周日002': {}, '周日003': {}}}),
                     encoding='utf-8')
    monkeypatch.setattr(update, 'PREDICTIONS_DIR', str(pred_dir))

    data, path, found = update.find_prediction_file('2026-11-21', ['001'])
    assert path == str(selected) and found == ['周六001'] and data['results']
    assert update.find_prediction_file('2026-11-23', ['001']) == (None, None, [])
    assert update.find_prediction_file('2026-11-21', ['003']) == (None, None, [])
    _data, _path, found = update.find_prediction_file('2026-11-21', [])
    assert found == ['周六001', '周六002']


def test_update_cache_freshness_requires_recent_field_timestamp():
    from datetime import datetime, timezone

    import v215_update as update

    now = datetime(2026, 11, 25, 12, 0, tzinfo=update._BEIJING_TZ)
    assert update._cache_is_fresh({'cached_at': '2026-11-25 11:00:00'}, now)
    assert update._cache_is_fresh(
        {'cached_at': '2026-11-25 11:00:00'},
        datetime(2026, 11, 25, 4, 0, tzinfo=timezone.utc))
    assert not update._cache_is_fresh({'cached_at': '2026-11-24 12:00:00'}, now)
    assert not update._cache_is_fresh({'cached_at': '2026-11-25 12:00:01'}, now)
    assert not update._cache_is_fresh({'saved_at': '2026-11-25 11:59:00'}, now)
    assert not update._cache_is_fresh({'cached_at': 'bad'}, now)
    assert not update._cache_is_fresh(None, now)


def test_update_expired_shuju_refresh_failure_never_reuses_old_cache():
    import v215_update as update

    stale = {'shuju': {'old': True}, 'cached_at': '2020-01-01 00:00:00'}

    def fail(_fid):
        raise RuntimeError('offline')

    shuju, fresh, error = update._resolve_shuju(stale, 7, fail)
    assert shuju == {}
    assert fresh is False
    assert 'offline' in error

    fresh_entry = {'shuju': {'recent': True}, 'cached_at': update.bjnow_str()}
    shuju, fresh, error = update._resolve_shuju(fresh_entry, 7, lambda _fid: pytest.fail('不应刷新'))
    assert shuju == {'recent': True}
    assert fresh is True
    assert error == ''


def test_update_prekickoff_guard_rejects_past_and_started_matches():
    from datetime import datetime

    import v215_update as update

    now = datetime(2026, 11, 25, 12, 0, tzinfo=update._BEIJING_TZ)
    assert update._prekickoff_status({'match_date': '2026-11-24', 'match_time': '23:59'}, now)[0] is False
    assert update._prekickoff_status({'match_date': '2026-11-25', 'match_time': '12:00'}, now)[0] is False
    assert update._prekickoff_status({'match_date': '2026-11-25', 'match_time': '12:01'}, now)[0] is True
    assert update._prekickoff_status({'match_date': '2026-11-25'}, now)[0] is False
    assert update._prekickoff_status({'match_date': '2026-11-25', 'match_time': 'bad'}, now)[0] is False
    assert update._prekickoff_status({'match_date': '2026-11-26'}, now)[0] is True
    assert update._prekickoff_status({'match_date': 'bad'}, now)[0] is False

    meta = {
        '周六001': {'match_date': '2026-11-25', 'match_time': '11:00'},
        '周六002': {'match_date': '2026-11-25', 'match_time': '13:00'},
        '周六003': {'match_date': '2026-11-26'},
    }
    eligible, blocked = update._partition_prekickoff(meta, meta, now)
    assert eligible == ['周六002', '周六003']
    assert set(blocked) == {'周六001'}


def test_update_compare_tolerates_explicit_null_sections():
    import v215_update as update

    old = {'HAD': None, 'HHAD': None, 'initial': None, 'score': None,
           'half_full': None, 'total_goals': None, 'cross_market': None}
    new = {'HAD': None, 'HHAD': None, 'initial': None, 'score': None,
           'half_full': None, 'total_goals': None, 'cross_market': None}
    changes, trend = update.compare_predictions(old, new)
    assert changes == []
    assert trend['direction'] == '稳定'


def test_update_missing_odds_never_becomes_zero_or_full_drop():
    import v215_update as update

    old = {'HAD': {'dir': '胜', 'odds': 2.0, 'conf': None}}
    new = {'HAD': {'dir': '胜', 'conf': None}}
    changes, trend = update.compare_predictions(old, new)
    odds_change = next(c for c in changes if c['field'] == 'HAD赔率')
    assert odds_change['old'] == '2.0'
    assert odds_change['new'] == '赔率缺失'
    assert trend == {'direction': '稳定', 'details': []}
    assert not any(c['field'] == 'HAD星级' for c in changes)


def test_update_main_stops_before_requests_when_all_matches_started(tmp_path, monkeypatch, capsys):
    import v215_update as update

    key = '周六001'
    pred_file = str(tmp_path / 'pred_20000101_周六.json')
    pred_data = {
        'saved_at': '2000-01-01 10:00:00',
        'meta': {key: {'match_date': '2000-01-01', 'match_time': '12:00'}},
        'results': {key: {}}, 'cache': {}, 'history': [],
    }
    monkeypatch.setattr(update, 'INPUT', '2000-01-01 001')
    monkeypatch.setattr(update, 'find_prediction_file', lambda *_args: (pred_data, pred_file, [key]))
    monkeypatch.setattr(update, 'PDF_AUTO', False)

    def unexpected(*_args, **_kwargs):
        raise AssertionError('已开赛批次不应请求或写文件')

    monkeypatch.setattr(update, 'fetch_sporttery_matches', unexpected)
    monkeypatch.setattr(update, 'atomic_write_json', unexpected)
    update.main()
    assert '没有尚未开赛' in capsys.readouterr().out


def test_update_main_does_not_write_when_no_match_recomputed(tmp_path, monkeypatch, capsys):
    import v215_update as update

    key = '周六001'
    pred_file = str(tmp_path / 'pred_29990101_周六.json')
    pred_data = {
        'saved_at': '2999-01-01 10:00:00',
        'meta': {key: {'match_date': '2999-01-01', 'match_time': '12:00', 'fid': 7}},
        'results': {key: {}}, 'cache': {}, 'history': [],
    }
    match = {'home': '主队', 'away': '客队', 'match_date': '2999-01-01',
             'match_time': '12:00', 'fixture_id': 7, 'HAD': {}, 'HHAD': {}}
    monkeypatch.setattr(update, 'INPUT', '2999-01-01 001')
    monkeypatch.setattr(update, 'find_prediction_file', lambda *_args: (pred_data, pred_file, [key]))
    monkeypatch.setattr(update, 'fetch_sporttery_matches', lambda _nums: {key: match})
    monkeypatch.setattr(update, 'PDF_AUTO', False)

    def fail_fetch(*_args, **_kwargs):
        raise RuntimeError('offline')

    def unexpected(*_args, **_kwargs):
        raise AssertionError('无成功重算时不应预测或写文件')

    monkeypatch.setattr(update, 'fetch_current_odds_only', fail_fetch)
    monkeypatch.setattr(update, 'predict_match', unexpected)
    monkeypatch.setattr(update, 'atomic_write_json', unexpected)
    update.main()
    assert '没有成功重算的场次' in capsys.readouterr().out


def test_launcher_lists_artifacts_from_workspace_outputs(tmp_path, monkeypatch, capsys):
    import launcher

    pred_dir = tmp_path / 'predictions'
    out_dir = tmp_path / 'outputs'
    pred_dir.mkdir()
    files = [
        pred_dir / 'pred_20261125_周三.json',
        out_dir / 'pred_pdf' / 'pred_20261125_周三.pdf',
        out_dir / 'bet_guide' / 'bet_guide_20261125_周三.html',
        out_dir / 'verify' / 'verify_20261125.pdf',
    ]
    for path in files:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('ok', encoding='utf-8')
    monkeypatch.setattr(launcher, 'PRED_DIR', str(pred_dir))
    monkeypatch.setattr(launcher, 'OUT_DIR', str(out_dir))

    launcher._recent_artifacts()
    output = capsys.readouterr().out
    for path in files:
        assert path.name in output
    assert '[验证报告]' in output


def test_doctor_uses_workspace_data_and_script_code_paths(tmp_path, monkeypatch, capsys):
    import importlib.util
    import sqlite3
    import requests
    import run

    code_dir = tmp_path / 'code'
    workspace = tmp_path / 'workspace'
    pred_dir = workspace / 'predictions'
    code_dir.mkdir()
    pred_dir.mkdir(parents=True)
    for name in ('regression.db', 'sporttery_history.db'):
        conn = sqlite3.connect(pred_dir / name)
        conn.execute('CREATE TABLE probe (id INTEGER)')
        conn.execute('INSERT INTO probe VALUES (1)')
        conn.commit()
        conn.close()
    (pred_dir / 'model_upgrades_params.json').write_text('{}', encoding='utf-8')

    class Response:
        status_code = 200

        def json(self):
            return {'value': {}}

    monkeypatch.setattr(run, 'SCRIPT_DIR', str(code_dir))
    monkeypatch.setattr(run, 'WORKSPACE', str(workspace))
    monkeypatch.setattr(run, '_find_node', lambda: None)
    monkeypatch.setattr(importlib.util, 'find_spec', lambda _name: object())
    monkeypatch.setattr(requests, 'get', lambda *_args, **_kwargs: Response())
    monkeypatch.delenv('SPORTTERY_WORKSPACE', raising=False)

    assert run.doctor() == 0
    output = capsys.readouterr().out
    assert '数据库不存在' not in output
    assert '[OK] 回归验证库' in output
    assert str(workspace) in output
    assert not (code_dir / 'predictions').exists()


def test_doctor_json_offline_is_machine_readable(tmp_path, monkeypatch, capsys):
    import importlib.util
    import sqlite3
    import requests
    import run

    code_dir = tmp_path / 'code'
    workspace = tmp_path / 'workspace'
    pred_dir = workspace / 'predictions'
    code_dir.mkdir()
    pred_dir.mkdir(parents=True)
    for name in ('regression.db', 'sporttery_history.db'):
        conn = sqlite3.connect(pred_dir / name)
        conn.execute('CREATE TABLE probe(id INTEGER)')
        conn.execute('INSERT INTO probe VALUES(1)')
        conn.commit()
        conn.close()
    (pred_dir / 'model_upgrades_params.json').write_text('{}', encoding='utf-8')

    def unexpected_request(*_args, **_kwargs):
        raise AssertionError('offline doctor 不应发起网络请求')

    monkeypatch.setattr(run, 'SCRIPT_DIR', str(code_dir))
    monkeypatch.setattr(run, 'WORKSPACE', str(workspace))
    monkeypatch.setattr(run, '_find_node', lambda: None)
    monkeypatch.setattr(importlib.util, 'find_spec', lambda _name: object())
    monkeypatch.setattr(requests, 'get', unexpected_request)
    monkeypatch.setattr(sys, 'argv', ['run.py', 'doctor', '--json', '--offline'])

    assert run.main() == 0
    report = json.loads(capsys.readouterr().out)
    assert report['schema'] == 'environment.doctor.v1'
    assert report['offline'] is True
    assert report['status'] in ('ok', 'warn')
    assert report['exit_code'] == 0
    assert report['summary']['skipped'] == 1
    network = next(item for item in report['checks'] if item['name'] == '数据源连通')
    assert network['level'] == 'SKIP'


def test_doctor_json_uses_failure_exit_code(tmp_path, monkeypatch, capsys):
    import importlib.util
    import run

    code_dir = tmp_path / 'code'
    workspace = tmp_path / 'workspace'
    code_dir.mkdir()
    (workspace / 'predictions').mkdir(parents=True)
    monkeypatch.setattr(run, 'SCRIPT_DIR', str(code_dir))
    monkeypatch.setattr(run, 'WORKSPACE', str(workspace))
    monkeypatch.setattr(run, '_find_node', lambda: None)
    monkeypatch.setattr(importlib.util, 'find_spec', lambda _name: object())
    monkeypatch.setattr(sys, 'argv', ['run.py', 'doctor', '--offline', '--json'])

    assert run.main() == 1
    report = json.loads(capsys.readouterr().out)
    assert report['status'] == 'fail'
    assert report['exit_code'] == 1
    assert report['summary']['fail'] >= 2
    assert any(item['name'] == '回归验证库 regression.db' and item['level'] == 'FAIL'
               for item in report['checks'])


def test_doctor_rejects_unknown_options(monkeypatch, capsys):
    import run

    monkeypatch.setattr(sys, 'argv', ['run.py', 'doctor', '--unknown'])
    assert run.main() == 2
    assert '不支持参数' in capsys.readouterr().out
