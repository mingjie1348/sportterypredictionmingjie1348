"""V2 实时影子输入、特征装配与推理 (纯函数, 不访问数据库或网络)。"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime

from engine.math import shin_method
from prediction_v2.dataset import FEATURE_NAMES, HHAD_DIRS


@dataclass(frozen=True)
class TeamFeatures:
    feature_asof: str | None
    elo_pre_k30: float | None
    roll6_gf: float | None
    roll6_ga: float | None
    roll10_gf: float | None
    roll10_ga: float | None
    form_wr_post: float | None
    rest_days: float | None
    xg6_for: float | None
    xg6_against: float | None
    games_total_post: float | None

    @classmethod
    def from_mapping(cls, raw):
        if not isinstance(raw, dict):
            raise ValueError('球队特征必须是对象')
        asof = raw.get('feature_asof')
        if asof is not None:
            _parse_date(asof)
        values = {name: _optional_float(raw.get(name), name) for name in (
            'elo_pre_k30', 'roll6_gf', 'roll6_ga', 'roll10_gf', 'roll10_ga',
            'form_wr_post', 'rest_days', 'xg6_for', 'xg6_against', 'games_total_post',
        )}
        for name in ('roll6_gf', 'roll6_ga', 'roll10_gf', 'roll10_ga',
                     'rest_days', 'xg6_for', 'xg6_against', 'games_total_post'):
            if values[name] is not None and values[name] < 0:
                raise ValueError(f'{name} 不能为负数')
        form = values['form_wr_post']
        if form is not None and not 0 <= form <= 1:
            raise ValueError('form_wr_post 必须在 [0,1]')
        if asof is None and any(v is not None for v in values.values()):
            raise ValueError('球队特征有值时必须提供 feature_asof')
        return cls(feature_asof=asof, **values)

    def values(self):
        return (
            self.elo_pre_k30,
            self.roll6_gf, self.roll6_ga, self.roll10_gf, self.roll10_ga,
            self.form_wr_post, self.rest_days, self.xg6_for, self.xg6_against,
            self.games_total_post,
        )


@dataclass(frozen=True)
class MarketSnapshot:
    odds: tuple[float, float, float] | None
    goal_line: float | None
    is_open: bool
    snapshot_seq: int | None
    snapshot_at: str | None

    @classmethod
    def from_mapping(cls, raw, market):
        if not isinstance(raw, dict):
            raise ValueError(f'{market} 盘口必须是对象')
        is_open = raw.get('is_open')
        if not isinstance(is_open, bool):
            raise ValueError(f'{market}.is_open 必须是布尔值')
        seq = raw.get('snapshot_seq')
        snapshot_at = raw.get('snapshot_at')
        goal_line = _optional_float(raw.get('goal_line'), f'{market}.goal_line')
        if not is_open:
            return cls(None, goal_line, False, seq, snapshot_at)
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
            raise ValueError(f'{market}.snapshot_seq 必须是非负整数')
        _parse_datetime(snapshot_at)
        odds_raw = raw.get('odds')
        if not isinstance(odds_raw, (list, tuple)) or len(odds_raw) != 3:
            raise ValueError(f'{market} 开盘时必须提供三向赔率')
        odds = tuple(_finite_float(v, f'{market}.odds') for v in odds_raw)
        if any(v <= 1.0 for v in odds):
            raise ValueError(f'{market} 赔率必须大于 1')
        if market == 'HHAD' and (goal_line is None or goal_line == 0):
            raise ValueError('V2 HHAD 需要非零盘口; 历史训练未覆盖平手盘')
        return cls(odds, goal_line, True, seq, snapshot_at)


@dataclass(frozen=True)
class RealtimeInput:
    match_key: str
    date: str
    kickoff_at: str
    league: str
    home: str
    away: str
    home_features: TeamFeatures
    away_features: TeamFeatures
    had: MarketSnapshot
    hhad: MarketSnapshot

    @classmethod
    def from_mapping(cls, raw):
        if not isinstance(raw, dict):
            raise ValueError('实时输入必须是对象')
        if raw.get('schema') != 'prediction_v2.realtime.v1':
            raise ValueError('实时输入 schema 必须为 prediction_v2.realtime.v1')
        match_key = _required_text(raw.get('match_key'), 'match_key')
        date = _parse_date(raw.get('date'))
        kickoff_at = raw.get('kickoff_at')
        _parse_datetime(kickoff_at)
        league = _required_text(raw.get('league'), 'league')
        home = _required_text(raw.get('home'), 'home')
        away = _required_text(raw.get('away'), 'away')
        teams = raw.get('teams')
        if not isinstance(teams, dict):
            raise ValueError('teams 必须是对象')
        had = MarketSnapshot.from_mapping(raw.get('HAD'), 'HAD')
        hhad = MarketSnapshot.from_mapping(raw.get('HHAD'), 'HHAD')
        for market, snapshot in (('HAD', had), ('HHAD', hhad)):
            if snapshot.is_open and _parse_datetime(snapshot.snapshot_at) >= _parse_datetime(kickoff_at):
                raise ValueError(f'{market} 快照时间必须早于开球时间')
        return cls(
            match_key=match_key, date=date, kickoff_at=kickoff_at,
            league=league, home=home, away=away,
            home_features=TeamFeatures.from_mapping(teams.get('home')),
            away_features=TeamFeatures.from_mapping(teams.get('away')),
            had=had, hhad=hhad,
        )


@dataclass(frozen=True)
class RealtimeSample:
    match_key: str
    date: str
    league: str
    home: str
    away: str
    market: str
    odds: tuple[float, float, float]
    market_probs: tuple[float, float, float]
    goal_line: float | None
    features: tuple[float | None, ...]
    feature_asof: str | None
    snapshot_seq: int
    snapshot_at: str


@dataclass(frozen=True)
class MarketRuntime:
    active: bool
    weight: float
    temperature: float


def build_samples(match: RealtimeInput):
    for side, features in (('主队', match.home_features), ('客队', match.away_features)):
        asof = features.feature_asof
        if asof is not None and asof >= match.date:
            raise ValueError(f'{side} feature_asof 必须严格早于比赛日期')
    home, away = match.home_features, match.away_features
    team_features = (
        home.elo_pre_k30, away.elo_pre_k30,
        (home.elo_pre_k30 - away.elo_pre_k30)
        if home.elo_pre_k30 is not None and away.elo_pre_k30 is not None else None,
        home.roll6_gf, home.roll6_ga, away.roll6_gf, away.roll6_ga,
        home.roll10_gf, home.roll10_ga, away.roll10_gf, away.roll10_ga,
        home.form_wr_post, away.form_wr_post, home.rest_days, away.rest_days,
        (home.xg6_for - away.xg6_for)
        if home.xg6_for is not None and away.xg6_for is not None else None,
        (home.xg6_against - away.xg6_against)
        if home.xg6_against is not None and away.xg6_against is not None else None,
        home.games_total_post, away.games_total_post,
    )
    asofs = [x.feature_asof for x in (home, away) if x.feature_asof]
    samples = []
    for market, snapshot in (('HAD', match.had), ('HHAD', match.hhad)):
        if not snapshot.is_open:
            continue
        odds = snapshot.odds
        norm = [1.0 / value for value in odds]
        overround = sum(norm)
        norm = tuple(value / overround for value in norm)
        shin = tuple(shin_method(odds))
        features = shin + norm + (overround - 1.0,) + team_features
        if len(features) != len(FEATURE_NAMES):
            raise RuntimeError('V2 实时特征契约不一致')
        samples.append(RealtimeSample(
            match_key=match.match_key, date=match.date, league=match.league,
            home=match.home, away=match.away, market=market, odds=odds,
            market_probs=shin, goal_line=snapshot.goal_line, features=features,
            feature_asof=max(asofs) if asofs else None,
            snapshot_seq=snapshot.snapshot_seq, snapshot_at=snapshot.snapshot_at,
        ))
    return tuple(samples)


def infer_realtime(match, models, runtimes, *, predict_fn):
    from prediction_v2.model import apply_temperature, blend

    samples = build_samples(match)
    results = []
    for sample in samples:
        runtime = runtimes.get(sample.market)
        if runtime is None:
            raise ValueError(f'缺少 {sample.market} 运行配置')
        if runtime.active and not (0 < runtime.weight <= 1):
            raise ValueError('active 市场的模型权重必须在 (0,1]')
        if not math.isfinite(runtime.temperature) or runtime.temperature <= 0:
            raise ValueError('温度必须为正数')
        model_probs = None
        if sample.market in models:
            model_probs = tuple(float(v) for v in predict_fn(models[sample.market], (sample,))[0])
        if runtime.active and model_probs is None:
            raise ValueError(f'{sample.market} active 配置缺少模型')
        market = tuple(float(v) for v in sample.market_probs)
        if runtime.active:
            mixed = blend([market], [model_probs], runtime.weight)
            candidate = apply_temperature(mixed, runtime.temperature)
            mixed = tuple(float(v) for v in mixed[0])
            candidate = tuple(float(v) for v in candidate[0])
        else:
            mixed, candidate = market, market
        labels = HHAD_DIRS if sample.market == 'HHAD' else ('主胜', '平局', '客胜')
        argmax = max(range(3), key=lambda i: candidate[i])
        missing = [name for name, value in zip(FEATURE_NAMES, sample.features) if value is None]
        quality = sum(v is not None for v in sample.features[7:]) / len(sample.features[7:])
        results.append({
            'market': sample.market,
            'goal_line': sample.goal_line,
            'odds': list(sample.odds),
            'labels': list(labels),
            'market_probs': list(market),
            'model_probs': list(model_probs) if model_probs is not None else None,
            'blend_probs': list(mixed),
            'candidate_probs': list(candidate),
            'candidate_argmax': argmax,
            'candidate_dir': labels[argmax],
            'candidate_confidence': candidate[argmax],
            'runtime': {
                'active': runtime.active, 'weight': runtime.weight,
                'temperature': runtime.temperature,
            },
            'data_quality': quality,
            'missing_features': missing,
            'feature_asof': sample.feature_asof,
            'snapshot_seq': sample.snapshot_seq,
            'snapshot_at': sample.snapshot_at,
        })
    return {
        'match_key': match.match_key, 'date': match.date, 'league': match.league,
        'home': match.home, 'away': match.away, 'kickoff_at': match.kickoff_at,
        'closed_markets': [market for market, snapshot in (('HAD', match.had), ('HHAD', match.hhad))
                           if not snapshot.is_open],
        'markets': results,
    }


def v1_probability_reference(result):
    state = (result or {}).get('prob_state') or {}
    had = state.get('had') or {}
    hhad = state.get('hhad') or {}
    return {
        'HAD': had.get('final'),
        'HHAD': hhad.get('final_probs'),
        'source': 'prob_state numeric fields; display strings are not parsed',
    }


def _required_text(value, name):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{name} 必须是非空字符串')
    return value.strip()


def _parse_date(value):
    if not isinstance(value, str):
        raise ValueError('日期必须是 YYYY-MM-DD 字符串')
    try:
        return datetime.strptime(value, '%Y-%m-%d').strftime('%Y-%m-%d')
    except ValueError as exc:
        raise ValueError('日期必须是 YYYY-MM-DD') from exc


def _parse_datetime(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('时间必须带时区的 ISO 8601 字符串')
    text = value.strip().replace('Z', '+00:00')
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError('时间必须是 ISO 8601 字符串') from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError('时间必须显式包含时区')
    return parsed


def _finite_float(value, name):
    if isinstance(value, bool):
        raise ValueError(f'{name} 必须是数字')
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f'{name} 必须是数字') from exc
    if not math.isfinite(number):
        raise ValueError(f'{name} 必须是有限数字')
    return number


def _optional_float(value, name):
    return None if value is None else _finite_float(value, name)
