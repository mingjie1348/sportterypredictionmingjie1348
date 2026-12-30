"""P0 契约收敛回归：标定清单单一真相源 + 生产/参考契约边界。"""
from __future__ import annotations

from pathlib import Path

import config
from domain import models as domain_models
from domain.enums import ConfidenceLevel
from engine import prob_state, runtime_config
from engine.formatting import STAR_SCORE
from scripts import calibration_cycle

ROOT = Path(__file__).resolve().parent.parent


def test_calibration_contract_has_single_source():
    """scripts.calibration_cycle 是唯一标定契约清单，config 不再重复定义。"""
    assert not (ROOT / 'config' / 'calibration_loader.py').exists()
    for name in ('CALIBRATION_FILES', 'load_calibration', 'load_all_calibrations'):
        assert not hasattr(config, name)

    files = calibration_cycle.CALIBRATION_FILES
    names = [row[0] for row in files]
    assert len(names) == 6
    assert len(set(names)) == 6
    assert all(len(row) == 4 for row in files)
    assert {row[2] for row in files} == {'static', 'gated'}
    assert set(calibration_cycle.CONTRACT_TYPES) == set(names)


def test_doctor_does_not_duplicate_calibration_filename_list():
    """doctor 关键文件段不重复声明标定清单，契约段由注册表派生。"""
    source = (ROOT / 'run.py').read_text(encoding='utf-8')
    key_files = source.split('# ---- 2. 关键文件 ----')[1].split('# ---- 3. 数据库 ----')[0]
    for fname, *_ in calibration_cycle.CALIBRATION_FILES:
        assert f"'{fname}'" not in key_files
    assert 'from scripts.calibration_cycle import check_freshness' in source


def test_production_contract_boundary_is_explicit():
    """domain.models 为历史参考契约，RuntimeConfig/ProbState 为生产实际契约。"""
    assert '非生产主链入口' in (domain_models.__doc__ or '')
    assert '全系统唯一数据契约' not in (domain_models.__doc__ or '')
    assert '全系统唯一数据契约' not in (ROOT / 'domain' / '__init__.py').read_text(encoding='utf-8')
    assert '全系统唯一数据契约' not in (ROOT / 'ARCHITECTURE_V2.md').read_text(encoding='utf-8')
    assert '生产预测主链实际契约' in (runtime_config.__doc__ or '')
    assert '生产预测主链实际契约' in (prob_state.__doc__ or '')
    assert prob_state.ProbState.VERSION == 'p1'


def test_star_vocabulary_stays_aligned():
    """星级词表与枚举无漂移（契约边界护栏）。"""
    assert {e.value for e in ConfidenceLevel} == set(STAR_SCORE)
