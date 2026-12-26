"""DC 攻防强度 IPF 拟合回归测试 (纯内存, 无 IO)。

背景: 排查发现 _dc_ipf_fit 把客队视角的进球/失球写反
(旧: team_games[away].append((0, home, hs, as_, w)) -> 客队"进"了主队的球),
导致 att/def 双向失真: 强队 att 被压到 0.5 以下、预测总进球均值远低于实际。
本文件锁定修复, 防止回归。
"""
from __future__ import annotations

import random

import pytest

import model_upgrades as mu


def _poisson(rng, lam):
    limit, k, prod = pow(2.718281828459045, -lam), 0, 1.0
    while True:
        k += 1
        prod *= rng.random()
        if prod <= limit:
            return k - 1


def _synthetic_league(seed=7, n_games=160):
    """强度已知的合成联赛: 强队攻高守稳, 弱队攻低守漏。"""
    atk = {"强队": 1.6, "中上": 1.2, "中下": 0.9, "弱队": 0.6}
    dfn = {"强队": 0.7, "中上": 0.9, "中下": 1.1, "弱队": 1.5}
    avg_h, avg_a = 1.5, 1.1
    rng = random.Random(seed)
    teams = list(atk)
    games = []
    for _ in range(n_games):
        h, a = rng.sample(teams, 2)
        hs = _poisson(rng, atk[h] * dfn[a] * avg_h)
        as_ = _poisson(rng, atk[a] * dfn[h] * avg_a)
        games.append((h, a, hs, as_, 1.0))
    return games


def test_away_side_uses_away_goals():
    """S 主客场都 3-0 赢, 其余队互交 1-1: 修复后 S 吃满 18 球 att 高; 修复前客胜被记成 0-3 逆转。"""
    others = ["A", "B", "C"]
    games = []
    for x in others:
        games += [("S", x, 3, 0, 1.0), (x, "S", 0, 3, 1.0)]
    for i in range(len(others)):
        for j in range(i + 1, len(others)):
            x, y = others[i], others[j]
            games += [(x, y, 1, 1, 1.0), (y, x, 1, 1, 1.0)]
    m = mu._dc_ipf_fit(games, iters=30)
    t = m["teams"]
    assert t["S"]["att"] > 1.5
    assert t["S"]["att"] > max(t[x]["att"] for x in others) + 0.5
    assert t["S"]["def"] < 0.7


def test_strong_team_att_and_weak_team_def():
    games = _synthetic_league()
    m = mu._dc_ipf_fit(games, iters=30)
    t = m["teams"]
    assert t["强队"]["att"] > t["弱队"]["att"] + 0.25
    assert t["弱队"]["def"] > t["强队"]["def"] + 0.25
    assert t["强队"]["att"] > 1.15 and t["强队"]["def"] < 0.95


def test_fitted_total_scale_matches_actual():
    games = _synthetic_league()
    m = mu._dc_ipf_fit(games, iters=30)
    pred = []
    for h, a, *_ in games:
        lam = mu.dc_lambda(m, h, a)
        if lam:
            pred.append(lam[0] + lam[1])
    actual = [hs + as_ for _, _, hs, as_, _ in games]
    assert sum(pred) / len(pred) == pytest.approx(sum(actual) / len(actual), abs=0.2)
