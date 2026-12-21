"""predict_match 输出契约与降级分支回归测试。"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from conftest import XG_TEMPLATE, make_runtime, make_sp
from engine import markets
from engine.predict import predict_match

GOLDEN_PATH = Path(__file__).parent / "fixtures" / "golden_predict.json"


@pytest.fixture(autouse=True)
def _isolate_league_half_time_ratios(monkeypatch):
    monkeypatch.setattr(markets, 'LEAGUE_HT_RATIO', {})


def _run(sp, runtime=None):
    return predict_match("周六001", sp, runtime=runtime or make_runtime())


def _pct_sum(raw):
    vals = [int(x.rstrip("%")) for x in raw.split("/")]
    assert len(vals) == 3
    return sum(vals)


def _snapshot(result):
    """黄金快照只保留确定性、与展示无关的语义字段。"""
    return {
        "HAD": {k: result["HAD"][k] for k in ("dir", "odds", "conf", "p")},
        "HHAD": {k: result["HHAD"][k] for k in ("dir", "handicap", "odds", "conf", "p")},
        "lam": result["lam"],
        "score_wdl": result["score"]["wdl"],
        "score_main_dir": result["score"]["main_dir"],
        "total_goals_main": result["total_goals"]["main"],
        "half_full_main": result["half_full"]["main"] if result["half_full"] else None,
        "data_quality_score": result["data_quality"]["score"],
        "market_gl_source": result["market_gl_source"],
        "flag_keys": sorted(result["v611_flags"]),
    }


def test_predict_contract_normal(sp_normal, runtime):
    result = _run(sp_normal, runtime)

    for key in ("HAD", "HHAD", "score", "total_goals", "half_full",
                "lam", "data_quality", "cross_market", "prob_state"):
        assert key in result
    assert result["HAD"]["dir"] in ("胜", "平", "负")
    assert result["HHAD"]["dir"] in ("让胜", "让平", "让负")
    assert _pct_sum(result["HAD"]["p"]) == 100
    assert _pct_sum(result["HHAD"]["p"]) == 100
    assert re.fullmatch(r"\d+\.\d+/\d+\.\d+", result["lam"])


def test_high_odds_distribution_contract(sp_normal, runtime):
    """CRS/TTG/HAFU 分布契约: 概率非负、档位合法、完整分布和≈100。"""
    plays = _run(sp_normal, runtime)["prob_state"]["plays"]

    tg = plays["total_goals"]
    assert set(tg["probs"]) == {f"{i}球" for i in range(7)} | {"7+球"}
    assert tg["probs_sum_pct"] == pytest.approx(100.0, abs=0.5)
    assert sum(tg["probs"].values()) == pytest.approx(1.0, abs=0.01)

    crs = plays["score"]["probs"]
    assert 1 <= len(crs) <= 20
    assert all(re.fullmatch(r"\d+-\d+", k) for k in crs)
    assert all(0.0 < v < 1.0 for v in crs.values())
    assert sum(crs.values()) <= 1.0 + 1e-6

    hf = plays.get("half_full") or {}
    if hf.get("probs"):
        assert set(hf["probs"]) == {a + b for a in "胜平负" for b in "胜平负"}
        assert hf["probs_sum_pct"] == pytest.approx(100.0, abs=0.5)


def test_predict_missing_market_data():
    result = _run(make_sp(with_market=False))
    assert result["HAD"]["dir"] in ("胜", "平", "负")
    assert result["market_gl_source"] == "缺失"
    assert result["data_quality"]["score"] < 80
    assert result["v611_flags"].get("xg_missing") is True


def test_predict_missing_xg_is_explicit(sp_normal):
    result = _run(sp_normal)
    assert result["xg_data"] is None
    assert result["v611_flags"].get("xg_missing") is True


def test_predict_with_xg(sp_normal):
    runtime = make_runtime(
        xg_fn=lambda team, date, league: dict(XG_TEMPLATE, avg_xg_for=1.7 if team == "主队" else 1.3))
    result = _run(sp_normal, runtime)
    assert result["xg_data"] is not None
    assert result["xg_data"]["cv_quality_avg"] == pytest.approx(0.8)
    assert result["v611_flags"].get("xg_opponent_adjusted") is True
    assert result["goals"]["xg_source"] == "real"
    assert result["goals"]["using_xg"] is True
    assert any("[xG] λ使用真实xG" in item for item in result["ev"])


def test_predict_proxy_xg_is_labeled_as_proxy(sp_normal):
    runtime = make_runtime(
        xg_fn=lambda team, date, league: dict(
            XG_TEMPLATE,
            avg_xg_for=3.0 if team == "主队" else 0.4,
            avg_xg_against=0.8,
            overperformance=0.0,
            cv_quality=0.30,
            xg_kind="shots_proxy",
            has_xg=False,
            is_proxy=True,
        ))
    result = _run(sp_normal, runtime)
    assert result["goals"]["xg_source"] == "shots_proxy"
    assert result["goals"]["using_xg"] is False
    assert any("λ使用proxy占位符(射门代理，非真实Understat)" in item
               for item in result["ev"])
    assert not any("使用xG替代进球" in item for item in result["ev"])
    assert "proxy占位符(射门代理，非真实Understat)" in result["goals"]["key_insight"]


def test_predict_missing_handicap_skips_hhad():
    result = _run(make_sp(with_goal_line=False))
    assert result["HHAD"]["handicap"] is None
    assert result["HHAD"]["conf"] is None
    assert result["kelly"]["HHAD"] == {'stake_pct': None, 'ev': None, 'value': None}


def test_predict_unopened_had_keeps_missing_conf_and_kelly_as_none():
    sp = make_sp()
    sp["HAD"] = {"h": None, "d": None, "a": None}
    result = _run(sp)
    assert result["HAD"]["had_open"] is False
    assert result["HAD"]["conf"] is None
    assert result["kelly"]["HAD"] == {'stake_pct': None, 'ev': None, 'value': None}


def test_golden_snapshot(sp_normal, runtime):
    actual = _snapshot(_run(sp_normal, runtime))
    if not GOLDEN_PATH.exists():
        GOLDEN_PATH.parent.mkdir(parents=True, exist_ok=True)
        GOLDEN_PATH.write_text(
            json.dumps(actual, ensure_ascii=False, indent=2), encoding="utf-8")
        pytest.skip("golden snapshot created; re-run to verify")
    expected = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
    assert actual == expected


def test_prob_state_ab_shadow_snapshots(sp_normal, runtime):
    """A/B 影子埋点: 平局校准前后与 λ 三态只写快照必须存在。"""
    ps = _run(sp_normal, runtime)["prob_state"]
    had = ps["had"]
    assert had["draw_calib_in"] is not None
    assert had["draw_calib_out"] is not None
    stages = ps["plays"]["lambda_stages"]
    assert stages is not None
    for key in ("pre_ttg", "post_ttg", "after_bias"):
        assert stages[key] is not None and len(stages[key]) == 2
    assert stages["market_goal_line"] is not None
