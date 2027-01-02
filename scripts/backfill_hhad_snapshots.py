#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""backfill_hhad_snapshots.py — HHAD 多源概率快照回填

两个数据来源, 只写 predictions/hhad_backtest.db, 历史库一律只读:
  (a) predictions/pred_*.json 与 predictions/archive/versions/pred_*.json
      -> origin='pred' (归档文件可能是 {'snapshot': {...}} 包裹)
  (b) Parquet 湖仓 sporttery_history__* 冻结归档的 HHAD 赔率 (close_json 优先, 否则 init_json)
      -> 用 engine.math.shin_method / power_method 生成 origin='odds' 行

幂等: 主键 (origin, match_date, home, away) + INSERT OR REPLACE。
"""
import glob
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from data.hhad_log import _pjson, connect, db_path, log_pred_snapshots  # noqa: E402
from engine.math import power_method, shin_method  # noqa: E402
from storage.lake.full_query import FullLakeReader  # noqa: E402
from storage.sqlite import connect_uri
COLS = ('origin, match_date, match_key, league, home, away, handicap, '
        'odds_h, odds_d, odds_a, p_shin, p_power, p_poisson, p_post_draw, '
        'p_final, engine_version, created_at')


def _num(x):
    """赔率字符串 -> float (>1.0 才有效), 否则 None"""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v > 1.0 else None


def _parse_odds(raw):
    """解析 HHAD 赔率 JSON -> (h, d, a); 支持 dict 与长度>=3 的数组"""
    if not raw:
        return None
    try:
        obj = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return None
    if isinstance(obj, dict):
        vals = [_num(obj.get(k)) for k in ('h', 'd', 'a')]
    elif isinstance(obj, (list, tuple)) and len(obj) >= 3:
        vals = [_num(x) for x in obj[:3]]
    else:
        return None
    if any(v is None for v in vals):
        return None
    return tuple(vals)


def backfill_from_preds():
    """扫描预测 JSON (含归档) 落库, 返回 (文件数, 写入行数)"""
    files = sorted(glob.glob(os.path.join(ROOT, 'predictions', 'pred_*.json')))
    files += sorted(glob.glob(os.path.join(
        ROOT, 'predictions', 'archive', 'versions', 'pred_*.json')))
    n_files = 0
    n_rows = 0
    for fp in files:
        try:
            with open(fp, encoding='utf-8') as f:
                data = json.load(f)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        target = data
        if not isinstance(data.get('results'), dict):
            # 归档格式: {'snapshot': {'meta':..., 'results':...}}
            target = data.get('snapshot') or {}
        if not isinstance(target.get('results'), dict) or not target['results']:
            continue
        n_files += 1
        n_rows += log_pred_snapshots(target)
    return n_files, n_rows


def backfill_from_odds():
    """历史 HHAD 赔率 -> shin/power 概率, 返回 (候选场次, 写入行数)"""
    try:
        with FullLakeReader() as lake:
            rows = lake.query(
                "SELECT m.matchDate, m.home, m.away, m.goalLine, o.init_json, o.close_json "
                "FROM sporttery_history__matches m "
                "JOIN sporttery_history__odds o ON o.matchId = m.matchId "
                "WHERE o.pool = 'HHAD'")
    except Exception as exc:
        print(f"  [赔率回填] 湖仓冻结归档不可用, 跳过: {exc}")
        return 0, 0

    conn = connect()
    n_cand = 0
    n_rows = 0
    try:
        for r in rows:
            match_date, home, away = r['matchDate'], r['home'], r['away']
            goal_line, init_json, close_json = r['goalLine'], r['init_json'], r['close_json']
            n_cand += 1
            if not (match_date and home and away):
                continue
            odds = _parse_odds(close_json) or _parse_odds(init_json)
            if not odds:
                continue
            try:
                handicap = float(goal_line)
            except (TypeError, ValueError):
                handicap = None
            conn.execute(
                f"INSERT OR REPLACE INTO hhad_snapshots({COLS}) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ('odds', str(match_date), None, None, home, away, handicap,
                 odds[0], odds[1], odds[2],
                 _pjson(shin_method(list(odds))),
                 _pjson(power_method(list(odds))),
                 None, None, None, None, None))
            n_rows += 1
        conn.commit()
    finally:
        conn.close()
    return n_cand, n_rows


def print_stats():
    """输出来源/日期范围/总量统计"""
    conn = connect_uri(f'file:{db_path()}?mode=ro')
    try:
        total = conn.execute("SELECT COUNT(*) FROM hhad_snapshots").fetchone()[0]
        by_origin = dict(conn.execute(
            "SELECT origin, COUNT(*) FROM hhad_snapshots GROUP BY origin"))
        dmin, dmax = conn.execute(
            "SELECT MIN(match_date), MAX(match_date) FROM hhad_snapshots").fetchone()
        ndates = conn.execute(
            "SELECT COUNT(DISTINCT match_date) FROM hhad_snapshots").fetchone()[0]
    finally:
        conn.close()
    print(f"  日期范围: {dmin} ~ {dmax} (共 {ndates} 天)")
    print(f"  去重后总行数: {total}  "
          f"(pred={by_origin.get('pred', 0)} / odds={by_origin.get('odds', 0)})")


def main():
    print("=== HHAD 快照回填 ===")
    print(f"目标库: {db_path()}")
    n_files, n_pred = backfill_from_preds()
    print(f"  预测 JSON: 有效 {n_files} 个文件, 写入 {n_pred} 行 (origin=pred)")
    n_cand, n_odds = backfill_from_odds()
    print(f"  历史赔率: 候选 {n_cand} 场, 写入 {n_odds} 行 (origin=odds)")
    print_stats()


if __name__ == '__main__':
    main()
