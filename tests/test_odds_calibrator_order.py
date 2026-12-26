"""odds_calibrator 保序回归测试 (纯内存 + 读仓库参数文件)。

背景: 三类独立 isotonic 曲线在样本稀疏区是阶梯平台, 会互相交叉。实测训练集
1074 条里 341 条 (31.8%) 出现 "输入 h>a 但输出 out_h<out_a" 的排序颠倒
(如 周一004 输入 [0.359,0.313,0.328] → 旧实现输出 [0.277,0.322,0.401]),
下游 lambda_direction_conflict 据此把 λ 主客方向整个翻转。
修复后: apply_odds_calibrator 必须保序 (输出排序与输入一致)。
"""
from __future__ import annotations

import json
import random
from pathlib import Path

import pytest

import model_upgrades as mu
from engine.fusion_pipeline import _triple_ok

ROOT = Path(__file__).resolve().parents[1]


def _real_calib():
    params = json.loads((ROOT / 'predictions' / 'model_upgrades_params.json')
                        .read_text(encoding='utf-8'))
    return params['odds_calibrator']


def _crossing_calib():
    """构造 h/a 曲线交叉: x=0.36 时 h 曲线给 0.32, x=0.33 时 a 曲线给 0.40。"""
    def _iso(pts):
        return {'xs': [p[0] for p in pts], 'ys': [p[1] for p in pts]}
    return {
        'n': 100,
        'h': _iso([(0.10, 0.08), (0.30, 0.30), (0.36, 0.32), (0.60, 0.62)]),
        'd': _iso([(0.10, 0.12), (0.25, 0.26), (0.35, 0.30), (0.50, 0.34)]),
        'a': _iso([(0.10, 0.06), (0.20, 0.20), (0.33, 0.40), (0.60, 0.60)]),
    }


def _assert_order_preserved(probs, out):
    assert sum(out) == pytest.approx(1.0, abs=1e-9)
    assert all(p >= 0 for p in out)
    for i in range(3):
        for j in range(i + 1, 3):
            if probs[i] > probs[j] + 1e-9:
                assert out[i] >= out[j], (probs, out)
                assert out[i] > out[j], (probs, out)  # 严格保序, 避免下游 > 判等误判
            elif probs[j] > probs[i] + 1e-9:
                assert out[j] > out[i], (probs, out)


def test_weekend004_inversion_regression():
    """周一004 实参回归: 旧实现输出 [0.277,0.322,0.401] (h<a), 修复后必须 h>a>d。"""
    calib = _real_calib()
    probs = [0.359, 0.313, 0.328]
    out = mu.apply_odds_calibrator(probs, calib)
    assert out[0] > out[2] > out[1]
    assert sum(out) == pytest.approx(1.0)


def test_random_simplex_never_inverts_order():
    calib = _real_calib()
    rng = random.Random(20261226)
    for _ in range(3000):
        a, b, c = rng.random(), rng.random(), rng.random()
        s = a + b + c
        probs = [a / s, b / s, c / s]
        out = mu.apply_odds_calibrator(probs, calib)
        _assert_order_preserved(probs, out)


def test_crossing_curves_keep_input_order():
    calib = _crossing_calib()
    # 旧实现: h=0.32, d=0.30, a=0.40 → 输出 a>h 颠倒输入 h>a>d
    probs = [0.36, 0.31, 0.33]
    out = mu.apply_odds_calibrator(probs, calib)
    _assert_order_preserved(probs, out)


def test_no_calib_returns_input_unchanged():
    probs = [0.36, 0.31, 0.33]
    assert mu.apply_odds_calibrator(probs, None) == probs
    assert mu.apply_odds_calibrator(probs, {}) == probs


def test_triple_ok_rejects_unopened_had():
    """HAD 未开盘/缺项时门禁必须为 False (fusion_pipeline 据此跳过 odds_calibrator)。"""
    assert _triple_ok({'had_open': False, 'h': None, 'd': None, 'a': None}) is False
    assert _triple_ok({'h': 0, 'd': 0, 'a': 0}) is False
    assert _triple_ok(None) is False
    assert _triple_ok({'h': 1.82, 'd': 3.4, 'a': 4.1}) is True
