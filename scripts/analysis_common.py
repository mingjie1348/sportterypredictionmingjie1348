"""scripts.analysis_common — 分析脚本共享纯工具 (日志/只读连接/Shin 迭代求解)。

从 6 个 analyze_*.py 与 backtest_calibration.py 中提取逐字等价实现, 消除重复;
两种 Shin 迭代口径分别保留为 shin_method_iterative / shin_method_z_iter,
不改变任何脚本的数值结果。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime

from storage.sqlite import connect


def log(msg):
    print(f"  [{datetime.now().strftime('%H:%M:%S')}] {msg}")


def open_readonly(db_path):
    """分析脚本只读连接 (Row factory), 统一走 storage.sqlite。"""
    conn = connect(db_path, read_only=True)
    conn.row_factory = sqlite3.Row
    return conn


def shin_method_iterative(odds):
    """Shin's method: 迭代 eta 求解隐含概率 (修正 favorite-longshot bias)。"""
    inv_odds = [1.0 / o for o in odds]
    s = sum(inv_odds)
    eta = 0.0
    for _ in range(100):
        denom = 1 + eta
        probs = [(1.0 / o) / denom for o in odds]
        c = sum(p * (1 - p) for p in probs)
        new_eta = (s - 1) / (1 - c / denom) if c > 0 else 0
        if abs(new_eta - eta) < 1e-8:
            break
        eta = new_eta
    denom = 1 + eta
    probs = [(1.0 / o) / denom for o in odds]
    s2 = sum(probs)
    return [p / s2 for p in probs]


def shin_method_z_iter(odds_list):
    """Shin's method: z 参数迭代求解 (backtest_calibration 既有口径)。"""
    n = len(odds_list)
    inv_odds = [1.0 / o for o in odds_list]
    sum_inv = sum(inv_odds)
    z = 0.92
    for _ in range(10):
        probs = [inv_odds[i] / (z + (1 - z) * sum_inv) for i in range(n)]
        num = sum((1 - p) ** 2 * p for p in probs)
        den = sum(p * (1 - p) for p in probs)
        if den > 0:
            z = num / den
        z = max(0.01, min(0.99, z))
    s = sum(probs)
    return [p / s for p in probs]
