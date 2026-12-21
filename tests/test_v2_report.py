from prediction_v2.report import render_report


def test_report_renders_shadow_gate_and_escapes_content():
    report = {
        'generated_at': '2026-11-25 00:00:00', 'source': 'historical_odds.db',
        'snapshot_mode': 'closing', 'valid_from': '2025-01-01',
        'fold_days': 90, 'min_train': 1000,
        'dataset': {'n_matches': 100, 'n_samples': 200,
                    'date_range': ['2023-01-01', '2026-11-17']},
        'results': [{
            'market': 'HAD', 'n': 50, 'verdict': '维持市场基线',
            'scores': {'market': {'logloss': 1.0, 'rps': 0.2, 'brier': 0.6,
                                   'hit': 0.5, 'ece': 0.03},
                       'calibrated': {'logloss': 0.99, 'rps': 0.19, 'brier': 0.59,
                                      'hit': 0.5, 'ece': 0.02}},
            'calibrated_vs_market': {'dlogloss': -0.01,
                                     'dlogloss_ci': [-0.02, 0.0]},
            'folds': [{'start': '2025-01-01', 'end': '2025-03-31', 'n': 50,
                       'train_n': 100, 'weight': 0.0, 'temperature': 1.1,
                       'market_logloss': 1.0, 'calibrated_logloss': 0.99,
                       'market_rps': 0.2, 'calibrated_rps': 0.19}],
            'period_consistency': {
                'folds': {'segments': [
                    {'label': '2025-01-01..2025-03-31', 'n': 50,
                     'dlogloss': -0.01, 'drps': -0.01,
                     'eligible': True, 'positive': True},
                ]},
                'years': {'segments': [
                    {'label': '2025', 'n': 50, 'dlogloss': -0.01,
                     'drps': -0.01, 'eligible': True, 'positive': True},
                ]},
            },
            'odds_calibration': [{'odds_band': '<=1.50', 'n': 50,
                                  'mean_selected_odds': 1.3, 'market_hit': 0.7,
                                  'calibrated_hit': 0.7, 'market_mean_conf': 0.72,
                                  'calibrated_mean_conf': 0.68}],
            'by_league': [{'league': '<script>alert(1)</script>', 'n': 50,
                           'market_logloss': 1.0, 'calibrated_logloss': 0.99,
                           'market_rps': 0.2, 'calibrated_rps': 0.19}],
            'calibration_bins': [{'bin': 5, 'n': 50, 'mean_conf': 0.55,
                                  'hit_rate': 0.56}],
        }],
    }
    html = render_report(report)
    assert '<!doctype html>' in html
    assert '影子评估' in html and '未改生产模型' in html
    assert '维持市场基线' in html
    assert '&lt;script&gt;alert(1)&lt;/script&gt;' in html
    assert '<script>alert(1)</script>' not in html
    assert '赔率分箱校准' in html and '滚动折表现' in html
    assert '分折与分年一致性' in html
    assert '2025-01-01..2025-03-31' in html and '两项均改善' in html
    assert '比赛日聚类 bootstrap' in html
