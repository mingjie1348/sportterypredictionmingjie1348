"""storage.lake.layers — 湖仓 bronze / silver / gold 分层只读视图。

在 storage.lake.full 导出的全库 Parquet 视图 (bronze, 与 SQLite 逐字段一致)
之上按需注册标准化视图 (silver) 与业务聚合视图 (gold), 不改动 bronze 契约,
不落盘新 Parquet, 不影响既有 <namespace>__<table> 消费者。

  bronze : 全量 33 张表, 原样镜像 SQLite (唯一事实源)
  silver : 规范化分析视图 (字段选择/统一口径, 保留 *_caliber 标注)
  gold   : 业务聚合 (联赛进球画像 / 赛果日汇总 / 总进球分布 / 赔率变动汇总)

用法:
    from storage.lake.layers import LayeredLakeReader
    with LayeredLakeReader() as lake:
        rows = lake.query('SELECT * FROM gold_league_goal_profile ORDER BY league')
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from storage.lake.full_query import FullLakeReader
from storage.lake.query import _check_ident, _jsonable, _strip_literals, validate_readonly_sql

_TOKEN = __import__('re').compile(r'[A-Za-z_][A-Za-z0-9_]*')

SILVER_VIEWS: Dict[str, str] = {
    'silver_matches': (
        'SELECT * FROM historical_odds__historical_matches WHERE match_date IS NOT NULL'
    ),
    'silver_odds_changes': (
        'SELECT id, sporttery_match_id, match_num, match_date, league, home_team, away_team, '
        'odds_type, update_time, seq, h, d, a, goal_line FROM '
        'historical_odds__odds_change_history'
    ),
    'silver_verify_history': 'SELECT * FROM regression__verify_history',
    'silver_snapshot_runs': 'SELECT * FROM pred_snapshots__snapshot_runs',
    'silver_portal_batches': 'SELECT * FROM portal__batches',
}

GOLD_VIEWS: Dict[str, str] = {
    'gold_league_goal_profile': (
        'SELECT league, COUNT(*) AS n, ROUND(AVG(home_score), 4) AS avg_home_goals, '
        'ROUND(AVG(away_score), 4) AS avg_away_goals, '
        'ROUND(AVG(home_score + away_score), 4) AS avg_total_goals, '
        'ROUND(AVG(CASE WHEN home_score = away_score THEN 1.0 ELSE 0.0 END), 4) AS draw_rate '
        'FROM silver_matches WHERE home_score IS NOT NULL AND away_score IS NOT NULL '
        'GROUP BY league'
    ),
    'gold_match_results_daily': (
        'SELECT match_date, league, COUNT(*) AS n, '
        'SUM(CASE WHEN home_score > away_score THEN 1 ELSE 0 END) AS home_wins, '
        'SUM(CASE WHEN home_score = away_score THEN 1 ELSE 0 END) AS draws, '
        'SUM(CASE WHEN home_score < away_score THEN 1 ELSE 0 END) AS away_wins, '
        'ROUND(AVG(home_score + away_score), 4) AS avg_goals '
        'FROM silver_matches WHERE home_score IS NOT NULL AND away_score IS NOT NULL '
        'GROUP BY match_date, league'
    ),
    'gold_ttg_distribution': (
        'SELECT league, '
        'SUM(CASE WHEN home_score + away_score = 0 THEN 1 ELSE 0 END) AS g0, '
        'SUM(CASE WHEN home_score + away_score = 1 THEN 1 ELSE 0 END) AS g1, '
        'SUM(CASE WHEN home_score + away_score = 2 THEN 1 ELSE 0 END) AS g2, '
        'SUM(CASE WHEN home_score + away_score = 3 THEN 1 ELSE 0 END) AS g3, '
        'SUM(CASE WHEN home_score + away_score = 4 THEN 1 ELSE 0 END) AS g4, '
        'SUM(CASE WHEN home_score + away_score = 5 THEN 1 ELSE 0 END) AS g5, '
        'SUM(CASE WHEN home_score + away_score = 6 THEN 1 ELSE 0 END) AS g6, '
        'SUM(CASE WHEN home_score + away_score >= 7 THEN 1 ELSE 0 END) AS g7plus '
        'FROM silver_matches WHERE home_score IS NOT NULL AND away_score IS NOT NULL '
        'GROUP BY league'
    ),
    'gold_odds_movement_summary': (
        'SELECT odds_type, match_date, COUNT(*) AS snapshots, '
        'ROUND(AVG(h), 4) AS avg_h, ROUND(AVG(d), 4) AS avg_d, ROUND(AVG(a), 4) AS avg_a '
        'FROM silver_odds_changes WHERE match_date IS NOT NULL '
        'GROUP BY odds_type, match_date'
    ),
}


class LayeredLakeReader:
    """bronze/silver/gold 分层只读湖仓访问器; 按需注册分层视图。"""

    def __init__(self, out_dir=None, *, root=None, **kwargs):
        self._lake = FullLakeReader(out_dir, root=root, **kwargs)
        self._layer_registered: set = set()
        self._layer_sql: Dict[str, str] = {}
        self.root = self._lake.root
        self.out_dir = self._lake.out_dir

    @property
    def manifest(self) -> Dict:
        return self._lake.manifest

    def connect(self):
        return self._lake.connect()

    def close(self):
        self._lake.close()
        self._layer_registered.clear()
        self._layer_sql.clear()

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def layers(self) -> Dict[str, List[str]]:
        return {
            'bronze': sorted(self._lake.views()),
            'silver': sorted(SILVER_VIEWS),
            'gold': sorted(GOLD_VIEWS),
        }

    def _ensure_layer_views(self, sql: str) -> None:
        con = self.connect()
        tokens = set(_TOKEN.findall(_strip_literals(sql)))
        # 依赖顺序: gold → silver → bronze
        for name in sorted(tokens & set(GOLD_VIEWS), reverse=True):
            self._ensure_one(con, name, GOLD_VIEWS)
        for name in sorted(tokens & set(SILVER_VIEWS), reverse=True):
            self._ensure_one(con, name, SILVER_VIEWS)
        self._lake._ensure_views(sql)
        for name in sorted(tokens & (set(SILVER_VIEWS) | set(GOLD_VIEWS))):
            self._lake._ensure_views(self._layer_sql.get(name, ''))

    def _ensure_one(self, con, name: str, catalog: Dict[str, str]) -> None:
        if name in self._layer_registered:
            return
        definition = catalog[name]
        # 先注册该视图定义引用的下层视图
        tokens = set(_TOKEN.findall(_strip_literals(definition)))
        for dep in sorted(tokens & set(GOLD_VIEWS), reverse=True):
            self._ensure_one(con, dep, GOLD_VIEWS)
        for dep in sorted(tokens & set(SILVER_VIEWS), reverse=True):
            self._ensure_one(con, dep, SILVER_VIEWS)
        self._lake._ensure_views(definition)
        con.execute('CREATE VIEW %s AS %s' % (_check_ident(name), definition))
        self._layer_registered.add(name)
        self._layer_sql[name] = definition

    def query(self, sql: str, params: Optional[Sequence] = None) -> List[Dict[str, Any]]:
        validate_readonly_sql(sql)
        self._ensure_layer_views(sql)
        rows = self.connect().sql(sql, params=list(params or [])).to_arrow_table().to_pylist()
        return [{k: _jsonable(v) for k, v in row.items()} for row in rows]

    def query_tuples(self, sql: str, params: Optional[Sequence] = None) -> List[tuple]:
        validate_readonly_sql(sql)
        self._ensure_layer_views(sql)
        tbl = self.connect().sql(sql, params=list(params or [])).to_arrow_table()
        return [tuple(row[c] for c in tbl.column_names) for row in tbl.to_pylist()]

    def query_one(self, sql: str, params: Optional[Sequence] = None) -> Optional[tuple]:
        rows = self.query_tuples(sql, params)
        return rows[0] if rows else None

    def registered_layers(self) -> List[str]:
        return sorted(self._layer_registered)

    def freshness(self, views: Optional[Sequence[str]] = None) -> Dict:
        return self._lake.freshness(views)


def open_layered_lake(out_dir=None, **kwargs) -> LayeredLakeReader:
    return LayeredLakeReader(out_dir, **kwargs)
