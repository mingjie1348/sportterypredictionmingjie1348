"""engine.odds — 赔率区间纯函数（无 IO）

从 v215_e2e.py 迁入，行为完全一致。
"""
from __future__ import annotations

# 赔率分箱区间（单一真源）
ODDS_BINS = [
    (1.0, 1.5, '1.0-1.5'),
    (1.5, 2.0, '1.5-2.0'),
    (2.0, 2.5, '2.0-2.5'),
    (2.5, 3.5, '2.5-3.5'),
    (3.5, 99, '3.5+'),
]


def odds_bin(odds):
    """获取赔率区间标签"""
    for lo, hi, label in ODDS_BINS:
        if lo <= odds < hi:
            return label
    return None
