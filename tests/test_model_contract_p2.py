"""P2 命名与编码收敛回归：版本分层 / evidence / 退役标签 / 方向编码。"""
from __future__ import annotations

from pathlib import Path

from domain import directions
from engine import rule_gates
from prediction_v2 import dataset as v2_dataset
from scripts.calibration_cycle import CALIBRATION_SCHEMAS, check_freshness
from verification.directions import DIR_ALIASES, cmp_dir, norm_dir

ROOT = Path(__file__).resolve().parent.parent


def test_p28_engine_version_separated_from_config_schema():
    fresh = check_freshness()
    assert len(fresh['checks']) == 6
    for entry in fresh['checks']:
        assert entry['config_schema'] is not None
        assert not str(entry['config_schema']).startswith('Ultra')
    mc = next(x for x in fresh['checks'] if x['file'] == 'model_calibration.json')
    assert mc['config_schema'] in CALIBRATION_SCHEMAS['model_calibration.json']


def test_p29_evidence_key_replaces_ev():
    source = (ROOT / 'engine' / 'result_builder.py').read_text(encoding='utf-8')
    assert "'evidence':" in source
    assert "'ev':" not in source
    assert '"ev"' not in (ROOT / 'tests' / 'test_predict_contract.py').read_text(encoding='utf-8')


def test_p210_retired_labels_cleaned():
    assert '离线消融' in (rule_gates.is_enabled.__doc__ or '')
    assert '生产退役' in rule_gates.RULES['hhad_draw_coverage']
    upgrades_doc = (ROOT / 'model_upgrades.py').read_text(encoding='utf-8').split('"""')[1]
    assert '7  learned_fusion' not in upgrades_doc
    assert 'learned_fusion' in upgrades_doc  # 退役说明保留可追溯


def test_p211_direction_encoding_single_entry():
    assert DIR_ALIASES is directions.DIR_ALIASES
    assert directions.HAD_DIRS == ('胜', '平', '负')
    assert directions.HHAD_DIRS == ('让胜', '让平', '让负')
    assert directions.WIN_FLAGS == ('H', 'D', 'A')

    assert directions.score_to_had_index(2, 1) == 0
    assert directions.score_to_had_index(1, 1) == 1
    assert directions.score_to_had_index(0, 3) == 2
    assert directions.score_to_had_index(None, 0) is None
    assert v2_dataset.had_target(2, 1) == directions.score_to_had_index(2, 1)
    assert v2_dataset.hhad_target(2, 1, -1.0) == directions.score_to_hhad_index(2, 1, -1.0)

    assert directions.win_flag_to_index('H') == 0
    assert directions.index_to_win_flag(1) == 'D'
    assert directions.index_to_dir(0, hhad=True) == '让胜'
    assert directions.dir_to_index('受让负') == 2
    assert directions.dir_to_index('未知') is None
    assert norm_dir('让胜') == '胜'
    assert cmp_dir('让胜', '胜') is True
