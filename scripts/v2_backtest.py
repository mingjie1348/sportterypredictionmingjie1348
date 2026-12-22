#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""V2 市场锚定模型的 expanding-window 时间外回测 (只读历史库)。

每个 90 天测试折只使用更早日期训练; 混合权重和温度只使用此前 OOS 折。
默认输出 predictions/v2_backtest.json, 不写生产数据库、不切换模型。

用法:
  python scripts/v2_backtest.py
  python scripts/v2_backtest.py --valid-from 2025-07-01 --json
"""
import argparse
import json
import os
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from prediction_v2.dataset import build_dataset  # noqa: E402
from prediction_v2.report import render_report  # noqa: E402
from storage.json_store import atomic_write_json, atomic_write_text  # noqa: E402

WORKSPACE = os.environ.get('SPORTTERY_WORKSPACE') or ROOT
DB_PATH = os.path.join(WORKSPACE, 'predictions', 'historical_odds.db')
OUT_PATH = os.path.join(WORKSPACE, 'predictions', 'v2_backtest.json')
HTML_PATH = os.path.join(WORKSPACE, 'outputs', 'v2', 'backtest_report.html')


def main():
    ap = argparse.ArgumentParser(description='V2 时间外回测 (影子, 不改生产)')
    ap.add_argument('--valid-from', default='2025-01-01', help='首个 OOS 测试日期')
    ap.add_argument('--fold-days', type=int, default=90)
    ap.add_argument('--min-train', type=int, default=1000)
    ap.add_argument('--min-oos', type=int, default=200)
    ap.add_argument('--out', default=OUT_PATH)
    ap.add_argument('--html-out', default=HTML_PATH)
    ap.add_argument('--write', action='store_true', help='写入 JSON 与 HTML 报告')
    ap.add_argument('--json', action='store_true')
    args = ap.parse_args()
    if args.fold_days <= 0 or args.min_train <= 0:
        ap.error('--fold-days 和 --min-train 必须为正数')
    if not os.path.isfile(DB_PATH):
        print(f'[v2_backtest] 历史赔率库不存在, 保留现有回测快照并跳过: {DB_PATH}')
        return 0
    import sqlite3
    try:
        with sqlite3.connect(f'file:{DB_PATH.replace(chr(92), "/")}?mode=ro', uri=True) as con:
            n_hist = con.execute('SELECT COUNT(*) FROM historical_matches').fetchone()[0]
    except sqlite3.Error:
        n_hist = 0
    if n_hist < 1000:
        print(f'[v2_backtest] 历史样本不足 (n={n_hist}), 保留现有回测快照并跳过')
        return 0

    # numpy/scipy 仅在实际回测时需要; 无历史库时不要求安装
    from prediction_v2.model import (  # noqa: E402
        SELECTION_POLICIES, ModelConfig, summarize, walk_forward,
    )

    dataset = build_dataset(DB_PATH)
    config = ModelConfig()
    results = [summarize(walk_forward(
        dataset.samples, market, valid_from=args.valid_from,
        fold_days=args.fold_days, min_train=args.min_train, config=config,
    ), min_oos=args.min_oos, selection_policies=SELECTION_POLICIES)
        for market in ('HAD', 'HHAD')]
    report = {
        'generated_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'source': os.path.relpath(DB_PATH, WORKSPACE),
        'snapshot_mode': dataset.metadata['snapshot_mode'],
        'dataset': dataset.metadata,
        'config': config.__dict__,
        'selection_policies': [
            {'name': name, **policy.__dict__} for name, policy in SELECTION_POLICIES
        ],
        'valid_from': args.valid_from,
        'fold_days': args.fold_days,
        'min_train': args.min_train,
        'min_oos': args.min_oos,
        'results': results,
        'production_changed': False,
    }
    if args.write:
        atomic_write_json(args.out, report, ensure_ascii=False, indent=1)
        atomic_write_text(args.html_out, render_report(report))
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1))
    else:
        print(f"V2 时间外回测: valid_from={args.valid_from}, fold_days={args.fold_days}")
        for result in results:
            scores = result.get('scores', {})
            market = scores.get('market', {})
            candidate = scores.get('calibrated', {})
            print(f"\n{result['market']}: n={result['n']}")
            if market:
                print(f"  市场基线 LogLoss={market['logloss']:.4f} RPS={market['rps']:.4f} "
                      f"Brier={market['brier']:.4f}")
                print(f"  影子候选 LogLoss={candidate['logloss']:.4f} RPS={candidate['rps']:.4f} "
                      f"Brier={candidate['brier']:.4f}")
            print(f"  {result['verdict']}")
        if args.write:
            print(f"\n已写入 {args.out}")
            print(f"已写入 {args.html_out}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
