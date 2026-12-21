"""测试公共夹具: 构造完全离线、无 IO 的 predict_match 运行环境。"""
from __future__ import annotations

import copy
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pytest

import model_upgrades as mu

XG_TEMPLATE = {
    "avg_xg_for": 1.60,
    "avg_xg_against": 1.00,
    "avg_ppda": 9.5,
    "pressure_index": 0.55,
    "ppda_diff_vs_opp": 0.5,
    "ppda_stability": 0.60,
    "overperformance": 0.10,
    "cv_quality": 0.80,
    "n_games": 40,
    "xg_kind": "real",
    "has_xg": True,
    "is_proxy": False,
}


def _no_db():
    return None


def _no_value(*args, **kwargs):
    return None


def _zero(*args, **kwargs):
    return 0.0


def make_runtime(*, xg_fn=None):
    """固定常量 + 无 IO 回调, 保证测试结果只受代码逻辑影响。"""
    return {
        "_get_adv_db": _no_db,
        "team_name_variants": lambda name: [name],
        "fetch_xg_rolling_stats": xg_fn or _no_value,
        "_build_initial_summary": lambda *a, **k: {},
        "get_cup_leg_penalty": _no_value,
        "get_league_param": lambda league, param, default=None: default,
        "_is_cup_league": lambda league: False,
        "_get_drift_multipliers": lambda: {},
        "query_draw_bias": _zero,
        "query_goal_bias": _zero,
        "query_historical_feedback": lambda *a, **k: {},
        "_MU": mu,
        "UPGRADES": {},
        "_UPG_PARAMS": {},
        "_CALIBRATION": {},
        "_ODDS_MOVEMENT_CALIB": {},
        "_ADV_CALIB": {},
        "_ODDS_CHANGE_ANALYSIS_CALIB": {},
        "_MODEL_CALIB": {},
        "_POOLS_CALIB": {},
        "_LEAGUE_PATTERNS_CALIB": {},
        "LEAGUE_AVG_GF_MAP": {"英超": 1.45},
        "LEAGUE_HOME_ADV": {"英超": 1.15},
        "LEAGUE_AVG_GOALS_MAP": {"英超": 2.8},
        "DC_LAMBDA_BLEND": 0.35,
        "RECOMMEND_MODE": "hybrid",
    }


def make_sp(*, with_market=True, with_goal_line=True):
    """一场结构完整的合成比赛; 可关闭市场/盘口数据以覆盖降级分支。"""
    sp = {
        "HAD": {"h": 1.80, "d": 3.50, "a": 4.20},
        "HHAD": {"goalLine": -1 if with_goal_line else None,
                 "h": 2.80, "d": 3.50, "a": 2.30},
        "home": "主队",
        "away": "客队",
        "league": "英超",
        "match_date": "2026-11-21",
        "match_time": "20:00",
        "weekday": "周六",
    }
    if with_market:
        sp.update({
            "shuju": {
                "avg_odds": {"w": 1.85, "d": 3.45, "l": 4.10},
                "form_home": "WWDLW",
                "form_away": "LWDWL",
                "h2h": "3胜1平1负",
                "h2h_stats": {"home_wins": 3, "away_wins": 1, "draws": 1,
                              "total": 5, "avg_goals": 2.6},
                "stats_主队": {"avg_gf": 1.70, "avg_ga": 1.00, "games": 12,
                               "form_wr": 0.60, "form_string": "WWDLW"},
                "stats_客队": {"avg_gf": 1.30, "avg_ga": 1.20, "games": 12,
                               "form_wr": 0.45, "form_string": "LWDWL"},
            },
            "ouzhi": {"is_return_rate": False,
                      "latest_w": 1.85, "latest_d": 3.45, "latest_l": 4.10,
                      "init_w": 1.90, "init_d": 3.40, "init_l": 4.00,
                      "change_w": -0.05},
            "daxiao": {"goal_line": 2.5, "initial_goal_line": 2.5,
                       "source": "test", "all_goal_lines": [2.5],
                       "num_bookmakers": 10},
            "init_ouzhi": {"avg_initial": [1.85, 3.50, 4.10],
                           "avg_instant": [1.80, 3.50, 4.20]},
            "init_yazhi": None,
            "init_daxiao": None,
        })
    else:
        sp.update({"shuju": {}, "ouzhi": {}, "daxiao": None,
                   "init_ouzhi": None, "init_yazhi": None, "init_daxiao": None})
    return copy.deepcopy(sp)


@pytest.fixture
def runtime():
    return make_runtime()


@pytest.fixture
def sp_normal():
    return make_sp()
