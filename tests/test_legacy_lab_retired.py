#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P3-7: 旧实验层清理与生产队名映射保留契约。"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_legacy_lab_modules_removed():
    for rel in ('lab', 'run_pipeline.py', 'src/data_collectors.py',
                'calibrate/trainer.py'):
        assert not (ROOT / rel).exists(), rel


def test_src_config_keeps_only_production_team_mapping():
    from src import config

    assert config.TEAM_NAME_MAP
    assert config.TEAM_NAME_MAP['阿森纳'] == 'Arsenal'
    assert config.TEAM_NAME_MAP['皇马'] == 'Real Madrid'
    for retired in ('config', 'model_weights', 'DB_PATH', 'OUTPUT_DIR',
                    'LEAGUE_MAP', 'FBREF_LEAGUE_MAP', 'cn_to_en_team',
                    'is_big5_league'):
        assert not hasattr(config, retired), retired


def test_production_consumers_of_team_mapping_still_work():
    import team_names
    import v215_e2e

    assert v215_e2e._XG_TEAM_MAP.get('阿森纳') == 'Arsenal'
    assert callable(getattr(team_names, 'load_aliases', None)) or hasattr(team_names, 'add_alias')


def test_calibration_package_keeps_live_bayesian_only():
    import calibrate
    from calibrate.bayesian import BayesianOptimizer, SearchDimension

    assert calibrate.BayesianOptimizer is BayesianOptimizer
    assert calibrate.SearchDimension is SearchDimension
    assert not hasattr(calibrate, 'train_all')


def test_quality_gate_no_longer_excludes_retired_dirs():
    text = (ROOT / 'pyproject.toml').read_text(encoding='utf-8')
    block = text.split('extend-exclude = [', 1)[1].split(']', 1)[0]
    assert '"src"' not in block
    assert '"lab"' not in block
