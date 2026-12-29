#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全量湖仓消费端对账: DC 重训 SQLite vs Parquet 端到端一致性。

用两套数据源各跑一遍 model_upgrades.dc_mle_fit, 逐字段比对拟合出的
dc_model (att/def/avg_h/avg_a/xi/holdout_ll/球队数), 确认湖仓可作为
扫描型重训数据源。默认只读, 不改动参数文件; --write 才把湖仓拟合结果
写回 predictions/model_upgrades_params.json。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import model_upgrades as mu  # noqa: E402
from storage.lake.datasets import (  # noqa: E402
    compare_values as _compare, load_dc_games, load_league_goal_summary,
)
from storage.lake.full import FULL_REL  # noqa: E402
from storage.lake.full_query import FullLakeReader  # noqa: E402


def main(argv=None):
    p = argparse.ArgumentParser(description='DC 重训 SQLite vs Parquet 端到端对账')
    p.add_argument('--out', default=str(ROOT / FULL_REL), help='全量湖仓目录')
    p.add_argument('--db', default=str(ROOT / 'predictions' / 'historical_odds.db'))
    p.add_argument('--no-verify', action='store_true', help='跳过 sha256 新鲜度校验')
    p.add_argument('--write', action='store_true', help='把湖仓拟合结果写回 model_upgrades_params.json')
    p.add_argument('--json', action='store_true', help='输出完整比对报告 JSON')
    args = p.parse_args(argv)

    t0 = time.perf_counter()
    g_sq = mu._load_historical_games(args.db)
    t_sq = time.perf_counter() - t0

    t0 = time.perf_counter()
    with FullLakeReader(args.out, verify=not args.no_verify) as lake:
        g_lake = load_dc_games(lake)
        summary = load_league_goal_summary(lake)
        t_lake = time.perf_counter() - t0

    games_equal = g_sq == g_lake
    t0 = time.perf_counter()
    m_sq = mu.dc_mle_fit(games=g_sq)
    t_fit_sq = time.perf_counter() - t0
    t0 = time.perf_counter()
    m_lake = mu.dc_mle_fit(games=g_lake)
    t_fit_lake = time.perf_counter() - t0

    if not m_sq or not m_lake:
        print('[dc] 拟合失败: sqlite=%s lake=%s' % (bool(m_sq), bool(m_lake)), file=sys.stderr)
        return 2
    max_delta, diffs = _compare(m_sq, m_lake)
    ok = games_equal and not diffs
    report = {
        'ok': ok,
        'games': {'sqlite': len(g_sq), 'lake': len(g_lake), 'equal': games_equal},
        'load_s': {'sqlite': round(t_sq, 3), 'lake': round(t_lake, 3)},
        'fit_s': {'sqlite': round(t_fit_sq, 3), 'lake': round(t_fit_lake, 3)},
        'dc_model': {
            'n': m_lake['n'], 'teams': len(m_lake['teams']),
            'avg_h': m_lake['avg_h'], 'avg_a': m_lake['avg_a'],
            'xi': m_lake.get('xi'), 'holdout_ll': m_lake.get('holdout_ll'),
            'src': m_lake.get('src'),
        },
        'max_abs_delta': max_delta,
        'diffs': diffs,
        'league_summary_rows': len(summary),
    }
    if args.write and ok:
        params = mu._load_params()
        params['dc_model'] = m_lake
        params['dc_model_src'] = 'parquet_lake'
        # 仅局部回写 dc_model, 不冒充 train_all 全量重训: 单独记录局部拟合时间,
        # 保留 trained_at 表示最近一次全量训练 (避免时间戳语义错位)。
        params['dc_model_trained_at'] = datetime.now().strftime('%Y-%m-%d %H:%M')
        mu._save_params(params)
        report['written'] = True
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else
          '[dc] 对账: %s | 赛果 %d 条 equal=%s | 加载 sqlite %.2fs / lake %.2fs | '
          '拟合 sqlite %.2fs / lake %.2fs | 最大数值差 %.3g | 差异 %d 项 | 联赛汇总 %d 行'
          % ('PASS' if ok else 'FAIL', len(g_sq), games_equal, t_sq, t_lake,
             t_fit_sq, t_fit_lake, max_delta, len(diffs), len(summary)))
    for d in diffs[:20]:
        print('  [DIFF] %s' % d)
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
