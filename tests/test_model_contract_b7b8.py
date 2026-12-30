"""B7/B8 领域契约对齐回归：现行产物字段投影 + 五玩法/让球反推。"""
from __future__ import annotations

import json
from pathlib import Path

from domain import directions
from domain.enums import ConfidenceLevel, DataSourceName, Direction, Market
from domain.models import Match, MatchResult, Odds, Prediction
import engine.formatting
from engine.formatting import STAR_SCORE, parse_pct_triple

ROOT = Path(__file__).resolve().parent.parent


def test_parse_pct_triple_single_source():
    assert directions.parse_pct_triple is parse_pct_triple
    assert directions.normalize_pct_triple is engine.formatting.normalize_pct_triple
    assert parse_pct_triple('55%/20%/25%') == [0.55, 0.2, 0.25]
    normalized = parse_pct_triple('42%/27%/32%')  # 101% → 归一化到和 1
    assert sum(normalized) == 1.0 and abs(normalized[0] - 0.42) < 0.005
    assert parse_pct_triple('a/b/c') is None


def test_b7_prediction_projects_current_prediction_file():
    path = ROOT / 'predictions' / 'pred_20261230_周三.json'
    data = json.loads(path.read_text(encoding='utf-8'))
    required = ('prob_state', 'swot', 'shadow', 'data_quality', 'diagnostics',
                'stars_caliber', 'evidence', 'initial', 'bookmaker_intent',
                'market_gl_source', 'had_p_str', 'hhad_p_str')
    assert all(f in Prediction.__dataclass_fields__ for f in required)
    assert len(data['results']) > 0
    for key, raw in data['results'].items():
        pred = Prediction.from_dict(key, raw, engine_version=data['engine_version'])
        assert pred.match_key == key
        assert pred.engine_version == data['engine_version']
        assert pred.had in (Direction.WIN, Direction.DRAW, Direction.LOSS)
        assert pred.hhad in (Direction.HANDICAP_WIN, Direction.HANDICAP_DRAW,
                            Direction.HANDICAP_LOSS)
        assert pred.confidence in STAR_SCORE
        assert pred.confidence in {c.value for c in ConfidenceLevel}
        assert pred.prob_state is not None and pred.prob_state['version'] == 'p1'
        assert pred.swot is not None and pred.data_quality is not None
        assert pred.initial is not None and pred.bookmaker_intent is not None
        assert pred.market_gl_source is not None
        assert sum(pred.had_probs.values()) == 1.0
        assert sum(pred.hhad_probs.values()) == 1.0
        assert pred.had_probs[pred.had] == max(pred.had_probs.values())
        assert pred.hhad_probs[pred.hhad] == max(pred.hhad_probs.values())
        assert len(pred.score_top3) == 3
        assert isinstance(pred.evidence, tuple)
        # 总进球主推应是 8 档玩法 (如 "3球(22.3%)"), 不是大小球方向或期望值
        assert pred.total_goals_main == raw['total_goals']['main']
        assert '球' in pred.total_goals_main


def test_b7_prediction_handles_missing_or_invalid_fields():
    pred = Prediction.from_dict('周一001', {
        'HAD': {'dir': '胜', 'p': '非法概率'},
        'HHAD': {'dir': '让负'},
    })
    assert pred.had == Direction.WIN and pred.had_probs == {}
    assert pred.hhad == Direction.HANDICAP_LOSS and pred.hhad_probs == {}
    assert pred.prob_state is None and pred.swot is None
    assert pred.stars_caliber is None and pred.evidence == ()


def test_b8_odds_and_match_cover_five_markets():
    crs = {'1-0': 7.5, '2-1': 6.2}
    ttg = {0: 12.0, 1: 5.5}
    hafu = {'胜胜': 3.1}
    odds = Odds(h=1.8, d=3.4, a=4.2, goal_line=-1.0,
                markets={Market.CRS: crs, Market.TTG: ttg})
    match = Match(key='周日001', home='A', away='B', league='英超',
                  match_date='2026-12-30', odds=odds,
                  markets={Market.HAFU: hafu})
    assert odds.market_odds(Market.HAD) == {'h': 1.8, 'd': 3.4, 'a': 4.2}
    assert match.market_odds(Market.CRS) == crs
    assert match.market_odds(Market.TTG) == ttg
    assert match.market_odds(Market.HAFU) == hafu
    assert match.market_odds(Market.HHAD) is None


def test_b8_match_result_infers_had_and_hhad_from_score_and_goal_line():
    res = MatchResult(match_key='周日001', home_score=2, away_score=1,
                      had=None, hhad=None, source=DataSourceName.SPORTTERY,
                      data_available=True, goal_line=-1.0)
    assert res.had == Direction.WIN
    assert res.hhad == Direction.HANDICAP_DRAW  # 2-1-1=0 → 让平
    assert res.data_available is True


def test_b8_match_result_never_guesses_without_score_or_goal_line():
    missing = MatchResult(match_key='周日001', home_score=None, away_score=None,
                          had=Direction.WIN, hhad=Direction.HANDICAP_WIN,
                          source=DataSourceName.SPORTTERY,
                          data_available=True, goal_line=-1.0)
    assert missing.data_available is False
    assert missing.had is None and missing.hhad is None
    no_line = MatchResult(match_key='周日001', home_score=2, away_score=1,
                          had=None, hhad=None, source=DataSourceName.SPORTTERY,
                          data_available=True)
    assert no_line.had == Direction.WIN and no_line.hhad is None
