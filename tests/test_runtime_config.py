"""类型化 RuntimeConfig 契约与主链路兼容测试。"""
from __future__ import annotations

import dataclasses

import pytest

from conftest import make_runtime, make_sp
from engine.predict import predict_match
from engine.runtime_config import RuntimeConfig


def test_from_dict_parity_and_dict_compat():
    raw = make_runtime()
    cfg = RuntimeConfig.from_dict(raw)
    assert isinstance(cfg, RuntimeConfig)
    for k, v in raw.items():
        assert cfg[k] is v
        assert cfg.get(k) is v
    assert set(cfg) == set(raw)
    assert len(cfg) == len(raw)
    assert cfg.as_dict()['RECOMMEND_MODE'] == 'hybrid'


def test_unknown_keys_are_preserved_not_rejected():
    raw = dict(make_runtime(), experimental_flag=123)
    cfg = RuntimeConfig.from_dict(raw)
    assert cfg['experimental_flag'] == 123
    assert 'experimental_flag' in cfg


def test_missing_and_bad_types_fail_fast():
    raw = make_runtime()
    raw.pop('_MU')
    with pytest.raises(KeyError, match='_MU'):
        RuntimeConfig.from_dict(raw)

    raw = dict(make_runtime(), DC_LAMBDA_BLEND=1.5)
    with pytest.raises(TypeError, match='DC_LAMBDA_BLEND'):
        RuntimeConfig.from_dict(raw)

    raw = dict(make_runtime(), _get_adv_db=None)
    with pytest.raises(TypeError, match='_get_adv_db'):
        RuntimeConfig.from_dict(raw)

    with pytest.raises(TypeError):
        RuntimeConfig.from_dict([('a', 1)])


def test_frozen_contract():
    cfg = RuntimeConfig.from_dict(make_runtime())
    with pytest.raises(dataclasses.FrozenInstanceError):
        cfg.RECOMMEND_MODE = 'other'


def test_predict_match_accepts_typed_runtime():
    sp = make_sp()
    plain = predict_match('周六001', sp, runtime=make_runtime())
    typed = predict_match('周六001', sp,
                          runtime=RuntimeConfig.from_dict(make_runtime()))
    for key in ('HAD', 'HHAD', 'lam', 'score', 'total_goals', 'prob_state'):
        assert plain[key] == typed[key]
