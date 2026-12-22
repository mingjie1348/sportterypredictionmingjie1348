#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""定期复查一键入口: 刷新陷阱实测 + 三个影子评估 (只读生产口径)

步骤:
  1. scripts/rolling_trap_stats.py --write   刷新 predictions/trap_stats.json
  2. scripts/shadow_ab.py                     HHAD 可靠性降权 vs NOPULL/ARGMAX
  3. scripts/shadow_selection.py              星级 vs 历史命中率 vs 概率
  4. scripts/shadow_calibration.py            raw vs Platt vs isotonic (OOS)
所有影子步骤只读回归库, 不修改生产概率/选场/资金字段。

报告写入 predictions/recheck_report.json (含各步原始 JSON), 便于前后对比。
任何一步样本不足都算正常完成, 只有子脚本崩溃才返回非 0。

用法:
  python scripts/recheck.py
  python scripts/recheck.py --min-n 50 --json
"""
import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from storage.json_store import atomic_write_json  # noqa: E402

WORKSPACE = os.environ.get('SPORTTERY_WORKSPACE') or ROOT
REPORT = os.path.join(WORKSPACE, 'predictions', 'recheck_report.json')


def _python():
    return sys.executable


STEPS = (
    ('trap_stats', '陷阱实测刷新',
     ['scripts/rolling_trap_stats.py', '--write', '--json']),
    ('shadow_ab', 'HHAD降权 A/B',
     ['scripts/shadow_ab.py', '--min-n', '{min_n}', '--json']),
    ('selection', '选场口径 A/B',
     ['scripts/shadow_selection.py', '--min-n', '{min_n}', '--json']),
    ('calibration', '概率校准 OOS',
     ['scripts/shadow_calibration.py', '--min-n', '{min_n}', '--json']),
)


def run_step(script_args, min_n):
    cmd = [_python()] + [a.replace('{min_n}', str(min_n)) for a in script_args]
    started = time.time()
    env = os.environ.copy()
    env['PYTHONIOENCODING'] = 'utf-8'
    try:
        proc = subprocess.run(
            cmd, cwd=ROOT, capture_output=True, text=True,
            encoding='utf-8', errors='replace', env=env, timeout=900)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {'ok': False, 'error': str(exc), 'data': None,
                'elapsed_s': round(time.time() - started, 1)}
    out = (proc.stdout or '').strip()
    data = None
    if proc.returncode == 0:
        try:
            data = json.loads(out)
        except ValueError:
            data = None
    return {
        'ok': proc.returncode == 0 and data is not None,
        'exit_code': proc.returncode,
        'data': data,
        'stderr_tail': (proc.stderr or '')[-2000:] if proc.returncode else '',
        'stdout_tail': '' if data is not None else out[-2000:],
        'elapsed_s': round(time.time() - started, 1),
    }


def _fmt_rate(stat):
    if not stat or not stat.get('n'):
        return 'n=0'
    return (f"n={stat['n']} A {stat.get('a_hits')} / B {stat.get('b_hits')}"
            f" p={stat.get('mcnemar_p')}")


def _fmt_pct(value):
    return 'NA' if value is None else f'{value * 100:+.1f}%'


def summarize(steps):
    """把各步原始数据压成若干行 (纯函数, 供 CLI/测试复用)"""
    lines = []

    trap = steps.get('trap_stats') or {}
    td = trap.get('data')
    if not trap.get('ok') or not td:
        lines.append('[陷阱实测] 失败: ' + (trap.get('stderr_tail') or '无输出'))
    elif isinstance(td, dict):
        lines.append('[陷阱实测] 跳过: ' + (td.get('reason') or '无历史样本'))
    else:
        all_row = next((r for r in td if r.get('label') == 'all'), td[0])
        lines.append(f"[陷阱实测] n={all_row.get('n')} "
                     f"{all_row.get('range', ['?', '?'])[0]} → "
                     f"{all_row.get('range', ['?', '?'])[1]}")
        for v in all_row.get('verdict') or []:
            lines.append('  ' + v)

    ab = steps.get('shadow_ab') or {}
    ad = ab.get('data') or {}
    if not ab.get('ok'):
        lines.append('[HHAD降权] 失败: ' + (ab.get('stderr_tail') or '无输出'))
    else:
        lines.append('[HHAD降权] ' + _fmt_rate(ad.get('hhad_vs_nopull')))
        lines.append('  ' + (ad.get('hhad_nopull_verdict') or '无结论'))
        lines.append('[HHAD让平覆盖] ' + _fmt_rate(ad.get('hhad_vs_argmax')))

    sel = steps.get('selection') or {}
    sd = sel.get('data') or {}
    if not sel.get('ok'):
        lines.append('[选场口径] 失败: ' + (sel.get('stderr_tail') or '无输出'))
    else:
        stored = sd.get('stored_primary') or {}
        if stored.get('n'):
            lines.append(f"[已保存主推回报] n={stored['n']} "
                         f"命中率={_fmt_pct(stored.get('hit_rate'))} "
                         f"ROI={_fmt_pct(stored.get('roi'))} "
                         f"CI={stored.get('roi_ci')} "
                         f"pb_hit差异={stored.get('saved_pb_hit_mismatches')}")
        for slot in ('B', 'C'):
            s = sd.get(slot) or {}
            lines.append(f"[选场口径·{s.get('name', slot)}] "
                         + _fmt_rate(s) + ' | ' + (s.get('verdict') or ''))
            roi = s.get('roi') or {}
            if roi.get('n'):
                lines.append(f"  ROI A={_fmt_pct(roi.get('a_roi'))} "
                             f"B={_fmt_pct(roi.get('b_roi'))} "
                             f"Δ={_fmt_pct(roi.get('delta_roi'))} "
                             f"CI={roi.get('roi_ci')} | {s.get('roi_verdict') or ''}")
        for name, item in (sd.get('rankings') or {}).items():
            if item.get('roi_verdict'):
                lines.append(f'[日度ROI·{name}] {item["roi_verdict"]}')

    cal = steps.get('calibration') or {}
    cd = cal.get('data')
    if not cal.get('ok') or not cd:
        lines.append('[校准] 失败: ' + (cal.get('stderr_tail') or '无输出'))
    else:
        for res in cd:
            lines.append(f"[校准·{res.get('market', '?').upper()}] "
                         + (res.get('verdict') or ''))
    return lines


def main(argv=None):
    ap = argparse.ArgumentParser(description='定期复查: 陷阱实测 + 三个影子评估')
    ap.add_argument('--min-n', type=int, default=50, help='影子结论最少样本 (默认 50)')
    ap.add_argument('--out', default=REPORT, help='报告输出路径')
    ap.add_argument('--json', action='store_true', help='只输出聚合 JSON')
    args = ap.parse_args(argv)

    steps = {}
    for key, label, script_args in STEPS:
        if not args.json:
            print(f'... {label}', flush=True)
        steps[key] = run_step(script_args, args.min_n)
        if not args.json and not steps[key]['ok']:
            print(f"  [失败] exit={steps[key].get('exit_code')}", flush=True)

    report = {
        'generated_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'min_n': args.min_n,
        'steps': steps,
    }
    path = os.path.abspath(args.out)
    atomic_write_json(path, report, ensure_ascii=False, indent=1)

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1))
    else:
        print('\n== 定期复查 ==')
        for line in summarize(steps):
            print(line)
        print(f'报告: {path}')

    return 0 if all(s['ok'] for s in steps.values()) else 1


if __name__ == '__main__':
    raise SystemExit(main())
