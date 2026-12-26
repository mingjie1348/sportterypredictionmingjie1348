"""storage.lake.datasets — 湖仓扫描型分析数据集 (阶段② 消费端)。

提供与 SQLite 读路径**输出结构逐项一致**的数据集加载器, 供 DC 重训等
扫描/聚合型负载直接消费 Parquet; 不修改既有 SQLite 读路径。

用法:
    from storage.lake.datasets import load_dc_games
    games = load_dc_games()  # [(home, away, hs, as_, date), ...]
"""
from __future__ import annotations

from datetime import datetime
from typing import List, Optional, Tuple

from storage.lake.query import DEFAULT_DB_PATH, DEFAULT_LAKE_DIR, LakeReader

# 与 model_upgrades._load_historical_games 同口径, 仅过滤+全字段确定性排序
DC_GAMES_SQL = """SELECT home_team, away_team, home_score, away_score, match_date
FROM historical_matches
WHERE home_score IS NOT NULL AND away_score IS NOT NULL
  AND match_date IS NOT NULL AND match_date != ''"""

# 与 verification.stats.mcnemar_vs_market 同口径的体彩 HAD 赔率历史。
# 显式 ORDER BY 保证 SQLite / Parquet 双后端在模糊匹配同分时的择优顺序一致。
MARKET_HIST_SQL = """SELECT match_date, home_team, away_team, result,
                            sp_had_h h, sp_had_d d, sp_had_a a
                     FROM historical_matches
                     WHERE sp_had_h>1 AND sp_had_d>1 AND sp_had_a>1
                     ORDER BY match_date, id"""


def compare_values(a, b, path='', tol=1e-12):
    """递归比较两个嵌套结果 (dict/list/tuple/数值), 返回 (最大数值差, 差异路径列表)。"""
    diffs = []
    max_delta = 0.0
    a_num = isinstance(a, (int, float)) and not isinstance(a, bool)
    b_num = isinstance(b, (int, float)) and not isinstance(b, bool)
    if a_num and b_num:
        d = abs(float(a) - float(b))
        max_delta = max(max_delta, d)
        if d > tol:
            diffs.append(f'{path}: {a} != {b} (Δ={d:.3g})')
        return max_delta, diffs
    if type(a) != type(b):
        return float('inf'), [f'{path}: 类型 {type(a).__name__} != {type(b).__name__}']
    if isinstance(a, dict):
        if set(a) != set(b):
            diffs.append(f'{path}: keys {sorted(set(a) ^ set(b))}')
        for k in sorted(set(a) & set(b)):
            d, ds = compare_values(a[k], b[k], f'{path}.{k}' if path else str(k), tol)
            max_delta = max(max_delta, d)
            diffs.extend(ds)
    elif isinstance(a, (list, tuple)):
        if len(a) != len(b):
            diffs.append(f'{path}: 长度 {len(a)} != {len(b)}')
        for i, (x, y) in enumerate(zip(a, b)):
            d, ds = compare_values(x, y, f'{path}[{i}]', tol)
            max_delta = max(max_delta, d)
            diffs.extend(ds)
    elif a != b:
        diffs.append(f'{path}: {a!r} != {b!r}')
    return max_delta, diffs


def load_dc_games(lake: Optional[LakeReader] = None, *, out_dir=None,
                  db_path=None, verify: bool = True):
    """从 Parquet 湖仓加载 DC 拟合所需赛果, 返回 [(home, away, hs, as_, date)]。

    排序与 model_upgrades._load_historical_games 完全一致 (按日期 + 全字段),
    保证 SQLite / Parquet 双后端拟合结果逐项可复现。
    """
    own = lake is None
    reader = lake or LakeReader(out_dir or DEFAULT_LAKE_DIR,
                                db_path=db_path or DEFAULT_DB_PATH, verify=verify)
    try:
        rows = reader.query(DC_GAMES_SQL)
    finally:
        if own:
            reader.close()
    games: List[Tuple[str, str, int, int, object]] = []
    for row in rows:
        try:
            d = datetime.strptime(str(row['match_date'])[:10], '%Y-%m-%d').date()
            games.append((str(row['home_team']), str(row['away_team']),
                          int(row['home_score']), int(row['away_score']), d))
        except (ValueError, TypeError):
            continue
    games.sort(key=lambda g: (g[4], g[0], g[1], g[2], g[3]))
    return games


def load_market_hist(lake: Optional[LakeReader] = None, *, out_dir=None,
                     db_path=None, verify: bool = True):
    """从 Parquet 湖仓加载体彩 HAD 赔率历史, 返回与 SQLite 同结构的 dict 列表。"""
    own = lake is None
    reader = lake or LakeReader(out_dir or DEFAULT_LAKE_DIR,
                                db_path=db_path or DEFAULT_DB_PATH, verify=verify)
    try:
        return reader.query(MARKET_HIST_SQL)
    finally:
        if own:
            reader.close()


def load_league_goal_summary(lake: Optional[LakeReader] = None, *,
                             min_date: Optional[str] = None,
                             out_dir=None, db_path=None, verify: bool = True):
    """按联赛汇总赛果/场均进球 (扫描型复盘示例), 返回 [{...}]。"""
    own = lake is None
    reader = lake or LakeReader(out_dir or DEFAULT_LAKE_DIR,
                                db_path=db_path or DEFAULT_DB_PATH, verify=verify)
    sql = ("SELECT league, count(*) AS n, "
           "round(avg(home_score), 4) AS avg_home, "
           "round(avg(away_score), 4) AS avg_away, "
           "round(avg(home_score + away_score), 4) AS avg_total "
           "FROM historical_matches "
           "WHERE home_score IS NOT NULL AND away_score IS NOT NULL")
    params = []
    if min_date:
        sql += " AND match_date >= ?"
        params.append(str(min_date))
    sql += " GROUP BY league ORDER BY n DESC, league"
    try:
        return reader.query(sql, params)
    finally:
        if own:
            reader.close()
