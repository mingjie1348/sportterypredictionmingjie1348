#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""V2 影子模型离线贝叶斯超参数寻优 (只读历史库, 不切生产)。

开发期 walk-forward 目标只使用 confirm_from 之前的数据；最佳候选确定后,
先在确认集做同链路 A/B, 只有确认门控通过才评估一次独立最终测试。xG proxy
默认逐日冻结, 差异按比赛日聚类 bootstrap, 并要求分折/分年方向一致。历史
closing odds 无可靠开球时间, 报告始终标记 production_action=none_shadow_only,
不写模型工件或生产参数。

用法:
  python scripts/tune_v2_bayes.py --markets HAD --trials 24
  python scripts/tune_v2_bayes.py --markets HAD,HHAD --write --json
"""
import argparse
import json
import os
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKSPACE = os.environ.get('SPORTTERY_WORKSPACE') or ROOT
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from prediction_v2.dataset import build_dataset  # noqa: E402
from prediction_v2.tuning import tune_market  # noqa: E402
from storage.json_store import atomic_write_json  # noqa: E402

DB_PATH = os.path.join(WORKSPACE, 'predictions', 'historical_odds.db')
OUT_PATH = os.path.join(WORKSPACE, 'outputs', 'v2', 'bayes_tuning.json')


def _markets(raw):
    markets = tuple(part.strip().upper() for part in raw.split(',') if part.strip())
    if not markets or len(set(markets)) != len(markets) or any(m not in {'HAD', 'HHAD'} for m in markets):
        raise argparse.ArgumentTypeError('markets 必须是 HAD、HHAD 或 HAD,HHAD')
    return markets


def _output_path(raw):
    path = raw if os.path.isabs(raw) else os.path.join(WORKSPACE, raw)
    outputs = os.path.realpath(os.path.join(WORKSPACE, 'outputs'))
    candidate = os.path.realpath(path)
    try:
        inside = os.path.commonpath((outputs, candidate)) == outputs
    except ValueError:
        inside = False
    if not inside:
        raise ValueError('--out 必须位于当前工作区的 outputs/ 目录内')
    return candidate


def _print_period(label, period):
    if not period.get('evaluated', True):
        print(f'  {label}: 未评估 | {period["reason"]}')
        return
    delta = period['candidate_vs_v2_baseline']
    print(f"  {label} n={delta['n']} | ΔLogLoss={delta['dlogloss']:+.6f} "
          f"CI={delta['dlogloss_ci']} | ΔRPS={delta['drps']:+.6f} "
          f"CI={delta['drps_ci']}")
    print(f"  {label}: {period['reason']}")


def main(argv=None):
    parser = argparse.ArgumentParser(description='V2 影子模型贝叶斯超参数寻优 (只读, 不切生产)')
    parser.add_argument('--db', default=DB_PATH)
    parser.add_argument('--markets', type=_markets, default=('HAD',))
    parser.add_argument('--tune-from', default='2024-01-01', help='开发期首个时间外评估日')
    parser.add_argument('--confirm-from', default='2025-01-01', help='留出确认起点 (不参与调参)')
    parser.add_argument('--final-test-from', default='2026-01-01', help='独立最终测试起点 (仅确认通过后评估)')
    parser.add_argument('--trials', type=int, default=24)
    parser.add_argument('--initial', type=int, default=6)
    parser.add_argument('--candidates', type=int, default=1024)
    parser.add_argument('--seed', type=int, default=42)
    parser.add_argument('--fold-days', type=int, default=90)
    parser.add_argument('--min-train', type=int, default=1000)
    parser.add_argument('--min-oos', type=int, default=200)
    parser.add_argument('--bootstrap', type=int, default=1000)
    xg_mode = parser.add_mutually_exclusive_group()
    xg_mode.add_argument('--strict-xg-asof', dest='strict_xg_asof', action='store_true',
                         default=True, help='逐比赛日冻结 proxy xG 回归 (默认)')
    xg_mode.add_argument('--stored-xg', dest='strict_xg_asof', action='store_false',
                         help='读取存储 proxy xG; 仅用于对比, 不作为严格证据')
    parser.add_argument('--xg-min-fit', type=int, default=200)
    parser.add_argument('--xg-min-scale', type=int, default=30)
    parser.add_argument('--out', default=OUT_PATH)
    parser.add_argument('--write', action='store_true', help='写入离线 JSON 报告 (默认只输出)')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    if args.trials < 1 or args.initial < 1 or args.initial > args.trials:
        parser.error('--trials/--initial 必须为正且 --initial <= --trials')
    if not args.tune_from < args.confirm_from < args.final_test_from:
        parser.error('必须满足 --tune-from < --confirm-from < --final-test-from')

    try:
        dataset = build_dataset(
            args.db, strict_xg_asof=args.strict_xg_asof,
            min_xg_fit_matches=args.xg_min_fit,
            min_xg_scale_matches=args.xg_min_scale,
        )
        results = [
            tune_market(
                dataset.samples, market, tune_from=args.tune_from,
                confirm_from=args.confirm_from, final_test_from=args.final_test_from,
                n_trials=args.trials,
                n_initial=args.initial, seed=args.seed, n_candidates=args.candidates,
                fold_days=args.fold_days, min_train=args.min_train,
                min_oos=args.min_oos, bootstrap_reps=args.bootstrap,
            )
            for market in args.markets
        ]
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        print(f'[错误] {exc}', file=sys.stderr)
        return 1

    report = {
        'schema': 'prediction_v2.bayes_tuning.v2',
        'generated_at': datetime.now().astimezone().isoformat(timespec='seconds'),
        'source_database': os.path.abspath(args.db),
        'dataset': dataset.metadata,
        'mode': 'offline_shadow',
        'evidence_status': 'three_stage_shadow_only',
        'evidence': {
            'pre_kickoff_verified': dataset.metadata.get('snapshot_pre_kickoff_verified', False),
            'pre_kickoff_status': dataset.metadata.get(
                'snapshot_pre_kickoff_status', 'unverifiable_full_history'),
            'pre_kickoff_schema_evidence': dataset.metadata.get('snapshot_schema_evidence'),
            'partial_corroboration_used_for_verification': False,
            'xg_feature_mode': dataset.metadata.get('xg_feature_mode'),
            'bootstrap_unit': 'match_date_cluster',
            'selection_scope': 'development_only',
            'independent_final_test_included': True,
            'final_test_evaluated_once': any(r['final_test']['evaluated'] for r in results),
        },
        'limitations': [
            '历史库无可靠开球时间, closing odds 未证明 pre-kickoff',
            '预测 JSON meta.match_time 与 FD CSV 当地时间仅可部分关联; '
            '覆盖、映射和时区不足以证明全量历史 pre-kickoff',
            '最终测试只评估一次, 仍需独立前向验证',
            '本报告仅用于影子研究, 不可作为生产切换依据',
        ],
        'production_action': 'none_shadow_only',
        'production_changed': False,
        'production_evidence_complete': False,
        'promotion_allowed': False,
        'results': results,
    }
    if args.write:
        try:
            output_path = _output_path(args.out)
        except ValueError as exc:
            parser.error(str(exc))
        atomic_write_json(output_path, report, ensure_ascii=False, indent=1)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1))
        return 0

    print('=== V2 贝叶斯超参数寻优 (离线影子, 不切生产) ===')
    print(f"开发 {args.tune_from} | 确认 {args.confirm_from} | 最终测试 {args.final_test_from}")
    print(f"xG={dataset.metadata.get('xg_feature_mode')} | bootstrap=match_date_cluster")
    print('注意: pre_kickoff=unverifiable_full_history; '
          '历史 closing odds 未证明 pre-kickoff; 本报告不是生产切换证据')
    for result in results:
        print(f"\n[{result['market']}] trials={len(result['trials'])} "
              f"best={result['best_trial']} 开发 NLL={result['best_development_nll']:.6f}")
        _print_period('确认', result['confirmation'])
        _print_period('最终测试', result['final_test'])
        print(f"  evidence_status={result['evidence_status']} | "
              'production_action=none_shadow_only')
    if args.write:
        print(f'\n已写入 {output_path}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
