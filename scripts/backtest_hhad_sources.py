#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""backtest_hhad_sources.py — HHAD 多源概率校准回测

读 predictions/hhad_backtest.db (多源概率快照) 与 sporttery_history.db (只读),
按 (match_date, home, away) join 赛果, 计算实际让球结果:
    主队进球 - 客队进球 + 让球数  >0 让胜 / =0 让平 / <0 让负
让球数优先用快照里的 handicap, 为空时回退 matches.goalLine。

按来源 (shin / power / poisson / post_draw / final) 输出:
  n、argmax 命中率、RPS (3 类有序)、平均 log-loss,
  以及按最大概率分档 (<0.35 / 0.35-0.40 / 0.40-0.45 / 0.45-0.50 / >=0.50) 的校准表。
RPS 与 log-loss 均为纯 Python 实现, 不引入新依赖。
"""
import json
import math
import os
import sqlite3
import sys
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from data.hhad_log import db_path  # noqa: E402
from verification.db_utils import latest_verified_history_filter  # noqa: E402

HIST_DB = os.path.join(ROOT, 'predictions', 'sporttery_history.db')
VERIFY_DB = os.path.join(ROOT, 'predictions', 'regression.db')
SOURCES = (
    ('shin', 'p_shin'),
    ('power', 'p_power'),
    ('poisson', 'p_poisson'),
    ('post_draw', 'p_post_draw'),
    ('final', 'p_final'),
)
BIN_EDGES = (0.0, 0.35, 0.40, 0.45, 0.50, 1.0001)
BIN_LABELS = ('<0.35', '0.35-0.40', '0.40-0.45', '0.45-0.50', '>=0.50')


def _fnum(x):
    try:
        value = float(x)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _parse_score(score):
    """'2:1' -> (2, 1); 无法解析返回 None"""
    try:
        h, a = str(score).split(':')[:2]
        return int(h), int(a)
    except (ValueError, AttributeError):
        return None


def _load_results():
    """(match_date, home, away) -> (主队进球, 客队进球, goalLine)

    赛果主源: sporttery_history.matches (覆盖较早日期);
    补充源: regression.verify_history (覆盖最近已结算场次, 让 pred 快照可结算)。
    """
    res = {}
    if not os.path.exists(HIST_DB):
        print(f"未找到赛果库: {HIST_DB}")
        return res
    conn = sqlite3.connect(Path(HIST_DB).resolve().as_uri() + '?mode=ro', uri=True)
    try:
        rows = conn.execute(
            "SELECT matchDate, home, away, score, goalLine FROM matches "
            "WHERE score IS NOT NULL AND score != ''").fetchall()
    finally:
        conn.close()
    for match_date, home, away, score, goal_line in rows:
        goals = _parse_score(score)
        if not goals or not match_date:
            continue
        res.setdefault((str(match_date), home, away), (goals[0], goals[1], goal_line))

    if os.path.exists(VERIFY_DB):
        conn = sqlite3.connect(Path(VERIFY_DB).resolve().as_uri() + '?mode=ro', uri=True)
        try:
            names = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            if not {'verify_history', 'verify_stats'}.issubset(names):
                return res
            vrows = conn.execute(
                "SELECT match_date, home, away, home_score, away_score, goal_line "
                "FROM verify_history WHERE home_score IS NOT NULL AND away_score IS NOT NULL AND "
                + latest_verified_history_filter()).fetchall()
        finally:
            conn.close()
        for match_date, home, away, hg, ag, goal_line in vrows:
            if not match_date or hg is None or ag is None:
                continue
            res.setdefault((str(match_date), home, away), (int(hg), int(ag), goal_line))
    return res


def _rps(probs, actual):
    """3 类有序 RPS = 1/(K-1) * Σ_{k=1..K-1} (累积预测 - 累积实际)^2"""
    cum_p = cum_o = total = 0.0
    for i in range(len(probs) - 1):
        cum_p += probs[i]
        cum_o += 1.0 if actual == i else 0.0
        total += (cum_p - cum_o) ** 2
    return total / (len(probs) - 1)


def _bin_idx(pmax):
    for i in range(len(BIN_LABELS)):
        if BIN_EDGES[i] <= pmax < BIN_EDGES[i + 1]:
            return i
    return len(BIN_LABELS) - 1


def main():
    print("=== HHAD 多源概率回测 ===")
    print(f"快照库: {db_path()}")
    results = _load_results()
    conn = sqlite3.connect(f'file:{db_path()}?mode=ro', uri=True)
    try:
        rows = conn.execute(
            "SELECT origin, match_date, home, away, handicap, "
            + ', '.join(col for _, col in SOURCES) +
            " FROM hhad_snapshots "
            "ORDER BY CASE origin WHEN 'pred' THEN 0 ELSE 1 END, match_date").fetchall()
    finally:
        conn.close()

    # 同场次同一来源以 pred 行为准, 避免与赔率回填行重复计数
    used = set()
    stats = {name: {'n': 0, 'hit': 0, 'rps': 0.0, 'll': 0.0,
                    'bins': [[0, 0.0, 0] for _ in BIN_LABELS]}
             for name, _ in SOURCES}
    n_snap = len(rows)
    n_unmatched = 0
    n_no_result = 0

    for row in rows:
        match_date, home, away, handicap = row[1:5]
        key = (str(match_date), home, away)
        hit = results.get(key)
        if not hit:
            n_unmatched += 1
            continue
        hg, ag, goal_line = hit
        hc = _fnum(handicap)
        if hc is None:
            hc = _fnum(goal_line)
        if hc is None:
            n_no_result += 1
            continue
        diff = (hg - ag) + hc
        actual = 0 if diff > 1e-9 else (1 if abs(diff) <= 1e-9 else 2)

        for idx, (name, _) in enumerate(SOURCES):
            raw = row[5 + idx]
            if not raw or (key, name) in used:
                continue
            try:
                probs = [float(x) for x in json.loads(raw)]
            except (TypeError, ValueError):
                continue
            if len(probs) != 3 or abs(sum(probs) - 1.0) > 0.05:
                continue
            used.add((key, name))
            st = stats[name]
            st['n'] += 1
            am = max(range(3), key=lambda i: probs[i])
            if am == actual:
                st['hit'] += 1
            st['rps'] += _rps(probs, actual)
            st['ll'] += -math.log(max(probs[actual], 1e-12))
            pmax = probs[am]
            b = st['bins'][_bin_idx(pmax)]
            b[0] += 1
            b[1] += pmax
            b[2] += 1 if am == actual else 0

    print(f"快照行数: {n_snap}, 赛果库可匹配场次: {len(results)}")
    print(f"未匹配赛果: {n_unmatched} 行, 缺少让球数: {n_no_result} 行")
    print()
    print(f"{'来源':<10}{'n':>7}{'argmax%':>10}{'RPS':>10}{'LogLoss':>11}")
    for name, _ in SOURCES:
        st = stats[name]
        n = st['n']
        if n:
            print(f"{name:<10}{n:>7}{st['hit'] / n * 100:>9.1f}%"
                  f"{st['rps'] / n:>10.4f}{st['ll'] / n:>11.4f}")
        else:
            print(f"{name:<10}{0:>7}{'-':>10}{'-':>10}{'-':>11}")

    for name, _ in SOURCES:
        st = stats[name]
        if not st['n']:
            continue
        print()
        print(f"--- 按最大概率分档校准 (来源: {name}, n={st['n']}) ---")
        print(f"{'区间':<12}{'n':>6}{'平均预测':>10}{'实际命中':>10}")
        for label, b in zip(BIN_LABELS, st['bins']):
            if b[0]:
                print(f"{label:<12}{b[0]:>6}{b[1] / b[0]:>10.3f}"
                      f"{b[2] / b[0] * 100:>9.1f}%")
            else:
                print(f"{label:<12}{0:>6}{'-':>10}{'-':>10}")

    print()
    print("样本量对照: " + ' / '.join(
        f"{name}={stats[name]['n']}" for name, _ in SOURCES))


if __name__ == '__main__':
    main()
