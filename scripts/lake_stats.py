#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""阶段② 复盘统计消费端对账: verification.stats vs Parquet 湖仓。

verification.stats 中唯一读取 historical_odds.db 的函数是 mcnemar_vs_market
(配对 McNemar 检验 vs 市场); load_calibration_history 读的是 regression.db
的 verify_history (小事务 OLTP 库, 不在湖仓范围内, 保持 SQLite)。

本脚本用两套后端各跑一遍 mcnemar_vs_market, 并逐行比对底层体彩赔率历史,
验证湖仓可作为复盘统计数据源。默认只读, 不写任何库。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from storage.lake.datasets import (  # noqa: E402
    MARKET_HIST_SQL, compare_values as _compare, load_market_hist,
)
from storage.lake.query import LakeReader  # noqa: E402
from storage.lake.spec import SILVER_REL  # noqa: E402
from verification.db_utils import latest_verified_history_filter  # noqa: E402
from verification.stats import mcnemar_vs_market  # noqa: E402


def load_verified_matches(reg_db=None):
    """从 regression.db 只读加载最新已结算验证记录 (湖仓范围外的小事务库)。"""
    reg_db = reg_db or ROOT / 'predictions' / 'regression.db'
    if not Path(reg_db).exists():
        return []
    uri = Path(reg_db).resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        sql = 'SELECT * FROM verify_history WHERE ' + latest_verified_history_filter()
        return [dict(r) for r in conn.execute(sql)]


def _load_market_hist_sqlite(db_path):
    uri = Path(db_path).resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(MARKET_HIST_SQL)]


def main(argv=None):
    p = argparse.ArgumentParser(description='复盘统计 SQLite vs Parquet 端到端对账')
    p.add_argument('--out', default=str(ROOT / SILVER_REL), help='湖仓目录')
    p.add_argument('--db', default=str(ROOT / 'predictions' / 'historical_odds.db'))
    p.add_argument('--reg-db', default=str(ROOT / 'predictions' / 'regression.db'))
    p.add_argument('--no-verify', action='store_true', help='跳过 sha256 新鲜度校验')
    p.add_argument('--lake', action='store_true', help='只跑湖仓路径并输出统计结果')
    p.add_argument('--json', action='store_true', help='输出完整 JSON')
    args = p.parse_args(argv)

    verified = load_verified_matches(args.reg_db)
    if not verified:
        print('[stats] 无已结算 verify_history 记录', file=sys.stderr)
        return 2

    if args.lake:
        t0 = time.perf_counter()
        with LakeReader(args.out, db_path=args.db,
                        verify=not args.no_verify) as lake:
            out = mcnemar_vs_market(verified, args.db, lake=lake)
        elapsed = time.perf_counter() - t0
        payload = {'ok': bool(out.get('available')), 'elapsed_s': round(elapsed, 3),
                   'verified_matches': len(verified), 'result': out}
        print(json.dumps(payload, ensure_ascii=False, indent=2) if args.json else
              '[stats] lake: %d 场验证记录, 配对 %s 场, %.3fs, %s'
              % (len(verified), out.get('n_matched', '-'), elapsed,
                 out.get('conclusion') or out.get('note')))
        return 0 if out.get('available') else 1

    t0 = time.perf_counter()
    h_sq = _load_market_hist_sqlite(args.db)
    out_sq = mcnemar_vs_market(verified, args.db)
    t_sq = time.perf_counter() - t0

    t0 = time.perf_counter()
    with LakeReader(args.out, db_path=args.db, verify=not args.no_verify) as lake:
        h_lake = load_market_hist(lake)
        out_lake = mcnemar_vs_market(verified, args.db, lake=lake)
    t_lake = time.perf_counter() - t0

    hist_equal = h_sq == h_lake
    max_delta, diffs = _compare(out_sq, out_lake)
    ok = hist_equal and not diffs
    report = {
        'ok': ok,
        'verified_matches': len(verified),
        'market_hist': {'sqlite': len(h_sq), 'lake': len(h_lake), 'equal': hist_equal},
        'elapsed_s': {'sqlite': round(t_sq, 3), 'lake': round(t_lake, 3)},
        'mcnemar': out_lake,
        'max_abs_delta': max_delta,
        'diffs': diffs,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else
          '[stats] 对账: %s | 验证 %d 场 | 赔率历史 %d 条 equal=%s | '
          '耗时 sqlite %.2fs / lake %.2fs | 配对 %s 场 | 最大数值差 %.3g | 差异 %d 项'
          % ('PASS' if ok else 'FAIL', len(verified), len(h_sq), hist_equal,
             t_sq, t_lake, out_lake.get('n_matched', '-'), max_delta, len(diffs)))
    for d in diffs[:20]:
        print('  [DIFF] %s' % d)
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
