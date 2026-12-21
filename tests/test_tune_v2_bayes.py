import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'tune_v2_bayes.py'


def _load():
    spec = importlib.util.spec_from_file_location('tune_v2_bayes', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _market_report():
    period = {
        'evaluated': True,
        'candidate_vs_v2_baseline': {
            'n': 200, 'dlogloss': -0.01, 'dlogloss_ci': [-0.02, -0.001],
            'drps': -0.005, 'drps_ci': [-0.01, -0.001],
        },
        'reason': '门控通过; 仅保留影子候选',
        'promotion_allowed': False,
    }
    return {
        'market': 'HAD',
        'best_trial': 1,
        'best_development_nll': 0.9,
        'trials': [{'trial': 0}, {'trial': 1}],
        'evidence_status': 'final_test_passed_shadow_only',
        'production_action': 'none_shadow_only',
        'production_changed': False,
        'promotion_allowed': False,
        'confirmation': period,
        'final_test': period,
    }


def test_cli_defaults_to_stdout_and_can_write_shadow_report(monkeypatch, tmp_path, capsys):
    module = _load()
    calls = []
    tune_calls = []

    def fake_build(path, **kwargs):
        calls.append((path, kwargs))
        return SimpleNamespace(samples=(), metadata={
            'n_samples': 0,
            'snapshot_pre_kickoff_verified': False,
            'snapshot_pre_kickoff_status': 'unverifiable_full_history',
            'snapshot_schema_evidence': {
                'historical_matches_kickoff_columns': [],
                'odds_change_history_kickoff_columns': [],
                'update_time_semantics': 'odds_update_time_not_kickoff',
            },
            'xg_feature_mode': 'strict_asof_proxy',
        })

    def fake_tune(*args, **kwargs):
        tune_calls.append(kwargs)
        return _market_report()

    monkeypatch.setattr(module, 'build_dataset', fake_build)
    monkeypatch.setattr(module, 'tune_market', fake_tune)
    monkeypatch.setattr(module, 'WORKSPACE', str(tmp_path))
    output = tmp_path / 'outputs' / 'v2' / 'tuning.json'
    args = ['--db', 'unused.db', '--markets', 'HAD', '--trials', '2', '--initial', '1', '--json']
    assert module.main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report['production_action'] == 'none_shadow_only'
    assert report['production_changed'] is False
    assert report['production_evidence_complete'] is False
    assert report['promotion_allowed'] is False
    assert report['evidence_status'] == 'three_stage_shadow_only'
    assert report['evidence']['pre_kickoff_verified'] is False
    assert report['evidence']['pre_kickoff_status'] == 'unverifiable_full_history'
    assert report['evidence']['pre_kickoff_schema_evidence'][
        'historical_matches_kickoff_columns'] == []
    assert report['evidence']['partial_corroboration_used_for_verification'] is False
    assert any('部分关联' in item for item in report['limitations'])
    assert report['evidence']['bootstrap_unit'] == 'match_date_cluster'
    assert report['evidence']['selection_scope'] == 'development_only'
    assert report['evidence']['independent_final_test_included'] is True
    assert report['evidence']['final_test_evaluated_once'] is True
    assert tune_calls[0]['confirm_from'] == '2025-01-01'
    assert tune_calls[0]['final_test_from'] == '2026-01-01'
    assert calls[0][1]['strict_xg_asof'] is True
    assert not output.exists()

    assert module.main(args + ['--write', '--out', str(output)]) == 0
    saved = json.loads(output.read_text(encoding='utf-8'))
    assert saved['schema'] == 'prediction_v2.bayes_tuning.v2'
    assert saved['results'][0]['confirmation']['promotion_allowed'] is False
    assert saved['results'][0]['final_test']['promotion_allowed'] is False


def test_cli_human_output_marks_untouched_final_test(monkeypatch, tmp_path, capsys):
    module = _load()
    monkeypatch.setattr(module, 'WORKSPACE', str(tmp_path))
    monkeypatch.setattr(module, 'build_dataset', lambda path, **kwargs: SimpleNamespace(
        samples=(), metadata={'snapshot_pre_kickoff_verified': False,
                              'xg_feature_mode': 'strict_asof_proxy'}))
    report = _market_report()
    report['final_test'] = {
        'evaluated': False,
        'historical_gate_passed': False,
        'promotion_allowed': False,
        'reason': '确认门控未通过, 最终测试保持未触碰',
    }
    monkeypatch.setattr(module, 'tune_market', lambda *args, **kwargs: report)
    assert module.main(['--db', 'unused.db', '--trials', '2', '--initial', '1']) == 0
    output = capsys.readouterr().out
    assert '确认 n=200' in output
    assert '最终测试: 未评估' in output
    assert '最终测试保持未触碰' in output


def test_output_path_cannot_target_production_files(monkeypatch, tmp_path):
    module = _load()
    monkeypatch.setattr(module, 'WORKSPACE', str(tmp_path))
    assert module._output_path('outputs/v2/report.json') == str(
        tmp_path / 'outputs' / 'v2' / 'report.json')
    with pytest.raises(ValueError):
        module._output_path('predictions/model_upgrades_params.json')
    with pytest.raises(ValueError):
        module._output_path(str(tmp_path.parent / 'outside.json'))


def test_cli_rejects_bad_markets_and_date_order(capsys):
    module = _load()
    with pytest.raises(SystemExit) as error:
        module.main(['--markets', 'TTG'])
    assert error.value.code == 2
    assert 'markets' in capsys.readouterr().err
    with pytest.raises(SystemExit) as error:
        module.main(['--confirm-from', '2023-01-01', '--tune-from', '2024-01-01'])
    assert error.value.code == 2
    assert 'confirm-from' in capsys.readouterr().err
