"""P1-3: learned_fusion 停用与静态权重死代码清理回归测试。"""
import json
import sys

ROOT = __import__('pathlib').Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def test_learned_fusion_flag_retired():
    import v215_e2e
    assert v215_e2e.UPGRADES['learned_fusion'] is False


def test_static_weight_training_removed():
    import calibrate.trainer as trainer
    import domain.rules as rules
    import model_upgrades as mu

    assert not hasattr(mu, 'learn_fusion_weights')
    assert not hasattr(trainer, 'learn_fusion_weights')
    assert 'learn_fusion_weights' not in trainer.__all__
    assert 'fusion_weights' not in mu.MIN_SAMPLES
    assert mu.MIN_SAMPLES == rules.MIN_SAMPLES


def test_fusion_pipeline_always_uses_dynamic_weights():
    """即使误注入静态权重参数，融合仍使用动态 compute_fuse_weights。"""
    from engine.fusion import compute_fuse_weights
    from engine.fusion_pipeline import run_fusion_pipeline
    from engine.math import power_method
    from engine.quality import assess_data_quality

    sp = {'league': '英超', 'HAD': {'h': 1.80, 'd': 3.50, 'a': 4.20}}
    had = {'h': 1.80, 'd': 3.50, 'a': 4.20}
    ctx = {
        'sp': sp, 'had': had, 'hhad': None,
        'ow': 1.85, 'od': 3.45, 'ol': 4.10,
        'scores': {'poisson_wdl': [45, 28, 27]},
        'lam_h': 1.4, 'lam_a': 1.0,
        'p1_w': 0.48, 'p1_d': 0.27, 'p1_l': 0.25,
        'home_form_cache': [0.6], 'away_form_cache': [0.45],
        'home_stats': {}, 'away_stats': {},
        '_hist_elo_h': None, '_hist_elo_a': None,
        'handicap': -1, 'market_goal_line': 2.5, 'match_num': '周六001',
        '_xg_home': None, '_xg_away': None, '_ppda_stab_factor': 0.0,
        'home_name': '主队', 'away_name': '客队', 'had_min_idx': 0,
    }
    expected = compute_fuse_weights(
        assess_data_quality(sp)['score'],
        market_probs=[0.48, 0.27, 0.25],
        power_probs=power_method([1.85, 3.45, 4.10]),
        hist_elo=False, xg_proxy=False, ppda_stab=0.0, drift_mult=None, xg_missing=True)
    assert expected != [0.3, 0.7, 0.0, 0.0]
    out = run_fusion_pipeline(
        ctx,
        mu=None,
        upgrades={'learned_fusion': True},
        upg_params={'fusion_weights': {'weights': [0.3, 0.7, 0.0, 0.0]}},
        query_draw_bias_fn=lambda: 0.0,
        is_cup_league_fn=lambda _league: False,
    )
    assert out['fuse_weights'] == expected


def test_doctor_no_longer_warns_for_missing_fusion_weights(tmp_path, monkeypatch, capsys):
    import importlib.util
    import requests
    import run

    code_dir = tmp_path / 'code'
    workspace = tmp_path / 'workspace'
    code_dir.mkdir()
    pred_dir = workspace / 'predictions'
    pred_dir.mkdir(parents=True)
    for name in ('regression.db', 'sporttery_history.db'):
        conn = __import__('sqlite3').connect(pred_dir / name)
        conn.execute('CREATE TABLE probe(id INTEGER)')
        conn.execute('INSERT INTO probe VALUES(1)')
        conn.commit()
        conn.close()
    (pred_dir / 'model_upgrades_params.json').write_text('{}', encoding='utf-8')

    monkeypatch.setattr(run, 'SCRIPT_DIR', str(code_dir))
    monkeypatch.setattr(run, 'WORKSPACE', str(workspace))
    monkeypatch.setattr(run, '_find_node', lambda: None)
    monkeypatch.setattr(importlib.util, 'find_spec', lambda _name: object())
    monkeypatch.setattr(requests, 'get', lambda *_a, **_k: (_ for _ in ()).throw(AssertionError('no network')))
    monkeypatch.setattr(sys, 'argv', ['run.py', 'doctor', '--json', '--offline'])

    assert run.main() == 0
    report = json.loads(capsys.readouterr().out)
    assert not any(item.get('name') == 'fusion_weights' for item in report['checks'])
