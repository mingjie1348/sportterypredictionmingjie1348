"""V2 实时特征数据库适配器 (只读; 与纯计算核心分离)。"""
from __future__ import annotations

import os
import sqlite3

from prediction_v2.dataset import _before, _index_rows, _rest, _team_dates, _xg_index, _xg_mean
from prediction_v2.realtime import RealtimeInput


class LiveFeatureStore:
    def __init__(self, db_path):
        if not os.path.isfile(db_path):
            raise FileNotFoundError(db_path)
        uri = 'file:' + os.path.abspath(db_path).replace('\\', '/') + '?mode=ro&immutable=1'
        self._conn = sqlite3.connect(uri, uri=True)
        self._conn.row_factory = sqlite3.Row
        try:
            self._rolling = _index_rows(self._conn, 'SELECT * FROM team_rolling_stats')
            self._elo = _index_rows(self._conn, 'SELECT * FROM team_elo_history')
            self._xg = _xg_index(self._conn)
            self._dates = _team_dates(self._conn)
        except Exception:
            self._conn.close()
            raise

    def close(self):
        self._conn.close()

    def __enter__(self):
        return self

    def __exit__(self, _exc_type, _exc, _tb):
        self.close()

    def team_snapshot(self, team, date):
        rolling = _before(self._rolling, team, date)
        elo = _before(self._elo, team, date)
        xg_for, xg_against, xg_date = _xg_mean(self._xg, team, date)
        rest_days, rest_date = _rest(self._dates, team, date)

        def value(row, key):
            return row[key] if row is not None and key in row.keys() else None

        asofs = [x for x in (
            value(rolling, 'match_date'), value(elo, 'match_date'), xg_date, rest_date,
        ) if x]
        return {
            'feature_asof': max(asofs) if asofs else None,
            'elo_pre_k30': value(elo, 'elo_pre_k30'),
            'roll6_gf': value(rolling, 'avg_gf_overall_post'),
            'roll6_ga': value(rolling, 'avg_ga_overall_post'),
            'roll10_gf': value(rolling, 'avg_gf_overall_10_post'),
            'roll10_ga': value(rolling, 'avg_ga_overall_10_post'),
            'form_wr_post': value(rolling, 'form_wr_post'),
            'rest_days': rest_days,
            'xg6_for': xg_for,
            'xg6_against': xg_against,
            'games_total_post': value(rolling, 'games_total_post'),
        }

    def prepare_payload(self, payload):
        if not isinstance(payload, dict):
            raise ValueError('比赛输入必须是对象')
        match_key = payload.get('match_key') or payload.get('key') or payload.get('sp_match_num')
        if match_key is None:
            match_key = payload.get('sporttery_match_id')
        date = payload.get('date') or payload.get('match_date')
        home = payload.get('home') or payload.get('home_team')
        away = payload.get('away') or payload.get('away_team')
        if not all(isinstance(x, str) and x.strip() for x in (match_key, date, home, away)):
            raise ValueError('比赛输入缺少 match_key/date/home/away')
        return RealtimeInput.from_mapping({
            'schema': 'prediction_v2.realtime.v1',
            'match_key': match_key,
            'date': date,
            'kickoff_at': payload.get('kickoff_at'),
            'league': payload.get('league'),
            'home': home,
            'away': away,
            'teams': {
                'home': self.team_snapshot(home, date),
                'away': self.team_snapshot(away, date),
            },
            'HAD': _market_mapping(payload, 'HAD', 'had_open'),
            'HHAD': _market_mapping(payload, 'HHAD', 'hhad_open'),
        })


def _market_mapping(payload, market, open_key):
    raw = payload.get(market)
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError(f'{market} 必须是对象')
    odds = [raw.get('h'), raw.get('d'), raw.get('a')]
    inferred_open = all(isinstance(v, (int, float)) and not isinstance(v, bool) and v > 1 for v in odds)
    is_open = payload.get(open_key, inferred_open)
    return {
        'odds': odds,
        'goal_line': raw.get('goalLine') if market == 'HHAD' else None,
        'is_open': is_open,
        'snapshot_seq': raw.get('seq', payload.get(f'{market.lower()}_snapshot_seq')),
        'snapshot_at': raw.get('snapshot_at') or raw.get('update_time')
                       or payload.get(f'{market.lower()}_snapshot_at'),
    }
