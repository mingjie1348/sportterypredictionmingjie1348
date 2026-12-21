#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""训练并保存 V2 最终历史模型工件 (仅实时影子, 不切生产)。"""
import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from prediction_v2.artifacts import train_artifacts  # noqa: E402
from prediction_v2.dataset import FEATURE_NAMES, build_dataset  # noqa: E402

WORKSPACE = os.environ.get('SPORTTERY_WORKSPACE') or ROOT
DB_PATH = os.path.join(WORKSPACE, 'predictions', 'historical_odds.db')
BACKTEST_PATH = os.path.join(WORKSPACE, 'predictions', 'v2_backtest.json')
OUT_DIR = os.path.join(WORKSPACE, 'predictions', 'v2')


def main():
    parser = argparse.ArgumentParser(description='训练 V2 最终影子模型工件')
    parser.add_argument('--db', default=DB_PATH)
    parser.add_argument('--backtest', default=BACKTEST_PATH)
    parser.add_argument('--out-dir', default=OUT_DIR)
    parser.add_argument('--training-before', help='只训练该日期之前的样本; 默认排除库内最后一天')
    args = parser.parse_args()

    dataset = build_dataset(args.db)
    with open(args.backtest, encoding='utf-8') as handle:
        report = json.load(handle)
    if report.get('dataset', {}).get('feature_names') != list(FEATURE_NAMES):
        parser.error('回测报告与当前特征契约不一致, 请先重跑回测')
    report_source = report.get('source')
    if not report_source or os.path.realpath(os.path.join(WORKSPACE, report_source)) != os.path.realpath(args.db):
        parser.error('回测报告与当前历史库不是同一来源, 请先重跑回测')
    training_before = args.training_before or dataset.metadata['date_range'][-1]
    manifest = train_artifacts(
        dataset, report, args.out_dir, training_before=training_before,
        backtest_source=os.path.relpath(args.backtest, WORKSPACE),
    )
    print(f"V2 影子工件训练截止(不含): {manifest['training_before']}")
    for market, item in manifest['markets'].items():
        state = 'active' if item['active'] else 'market_baseline'
        print(f"  {market}: n={item['train_samples']}, {state}, "
              f"weight={item['weight']}, temperature={item['temperature']:.6f}")
    print(f"已写入 {os.path.join(args.out_dir, 'runtime.json')}; production_changed=False")
    return 0


if __name__ == '__main__':
    sys.exit(main())
