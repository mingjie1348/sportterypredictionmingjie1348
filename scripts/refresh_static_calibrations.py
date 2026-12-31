#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""静态校准表月度重算 (低于 TTL 上限的自动刷新链路)。

背景: advanced / odds_movement / sporttery_pools / league_patterns /
odds_change_analysis 为一次性历史快照标定。2026-12-31 校准审查要求:
  - 高风险静态表改为月度自动重算 (默认 30 天到期);
  - 有生成器的表调用对应分析脚本重算;
  - 暂无生成器的表 (advanced_calibration / odds_change_analysis_calibration)
    只记录告警, 运行时由 engine.calibration_ttl 在超龄后降级诊断模式。

用法:
    python scripts/refresh_static_calibrations.py --check     # 只读: 输出到期计划
    python scripts/refresh_static_calibrations.py --dry-run   # 同上 (兼容别名)
    python scripts/refresh_static_calibrations.py             # 到期则重算
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine.calibration_ttl import calibration_age_days  # noqa: E402

SCHEMA = 'calibration.static_refresh.v1'
DEFAULT_INTERVAL_DAYS = 30
SUBPROCESS_TIMEOUT = 600

# 可自动重算: (输出文件, 生成脚本)
REFRESHABLE = (
    ('league_patterns_analysis.json', 'scripts/analyze_league_patterns.py'),
    ('odds_movement_calibration.json', 'scripts/analyze_odds_movement.py'),
    ('sporttery_pools_calibration.json', 'scripts/analyze_sporttery_pools.py'),
)
# 无在线生成器: 只告警, 超龄由运行时 TTL 门禁降级
NO_GENERATOR = (
    'advanced_calibration.json',
    'odds_change_analysis_calibration.json',
)


def _workspace(arg=None):
    return Path(arg or os.environ.get('SPORTTERY_WORKSPACE') or ROOT).resolve()


def _read_json(path):
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            obj = json.load(fh)
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError):
        return {}


def plan_refresh(workspace=None, *, now=None, interval_days=DEFAULT_INTERVAL_DAYS):
    """返回每张静态校准表的年龄与是否到期。纯只读。"""
    ws = _workspace(workspace)
    now = now or datetime.now()
    items = []
    for name, script in REFRESHABLE:
        path = ws / 'predictions' / name
        age = calibration_age_days(_read_json(path), path, now=now) if path.is_file() else None
        due = age is None or age >= interval_days
        items.append({'file': name, 'generator': script, 'age_days': age,
                      'due': due, 'refreshable': True,
                      'missing': not path.is_file()})
    for name in NO_GENERATOR:
        path = ws / 'predictions' / name
        age = calibration_age_days(_read_json(path), path, now=now) if path.is_file() else None
        items.append({'file': name, 'generator': None, 'age_days': age,
                      'due': False, 'refreshable': False,
                      'missing': not path.is_file()})
    return {
        'schema': SCHEMA,
        'checked_at': now.isoformat(timespec='seconds'),
        'interval_days': interval_days,
        'items': items,
        'due_count': sum(1 for x in items if x['due']),
    }


def run_refresh(workspace=None, *, now=None, interval_days=DEFAULT_INTERVAL_DAYS,
                dry_run=False, runner=None):
    """按到期计划重算可重算表; 失败不抛出, 结果写入 reports。"""
    ws = _workspace(workspace)
    plan = plan_refresh(ws, now=now, interval_days=interval_days)
    results = []
    for item in plan['items']:
        if not item['refreshable'] or not item['due'] or dry_run:
            continue
        mod = item['generator'].replace('\\', '/')
        if mod.endswith('.py'):
            mod = mod[:-3]
        mod = mod.replace('/', '.')
        cmd = [sys.executable, '-m', mod]
        env = dict(os.environ)
        env['PYTHONPATH'] = str(ws) + os.pathsep + env.get('PYTHONPATH', '')
        try:
            if runner is not None:
                rc = runner(item['generator'], ws)
            else:
                proc = subprocess.run(cmd, cwd=str(ws), capture_output=True, text=True,
                                      encoding='utf-8', errors='replace', env=env,
                                      timeout=SUBPROCESS_TIMEOUT)
                rc = proc.returncode
                tail = ((proc.stdout or '') + '\n' + (proc.stderr or '')).strip()
                if tail:
                    print(tail[-800:])
        except Exception as exc:  # noqa: BLE001 - 单个失败不阻断其余
            rc = f'error: {type(exc).__name__}: {exc}'
        results.append({'file': item['file'], 'generator': item['generator'], 'rc': rc})
    report = {**plan, 'dry_run': bool(dry_run), 'results': results}
    if not dry_run:
        out = ws / 'predictions' / 'static_calibration_refresh.json'
        tmp = out.with_name(out.name + '.tmp')
        try:
            with open(tmp, 'w', encoding='utf-8') as fh:
                json.dump(report, fh, ensure_ascii=False, indent=1)
            os.replace(tmp, out)
        except OSError:
            pass
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description='静态校准表月度重算')
    parser.add_argument('--check', action='store_true', help='只读输出到期计划')
    parser.add_argument('--dry-run', action='store_true', help='只读输出到期计划')
    parser.add_argument('--interval-days', type=int, default=DEFAULT_INTERVAL_DAYS)
    parser.add_argument('--json', action='store_true', help='输出 JSON')
    args = parser.parse_args(argv)
    report = run_refresh(interval_days=args.interval_days,
                         dry_run=args.check or args.dry_run)
    if args.json or args.check or args.dry_run:
        print(json.dumps(report, ensure_ascii=False, indent=1))
    else:
        print(f"[static-refresh] due={report['due_count']} "
              f"results={report['results']}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
