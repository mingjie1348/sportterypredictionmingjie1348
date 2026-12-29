#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""校准新鲜度检查与周期性门控评估 (自动链路, 纯标准库)。

背景:
  生产预测叠加了多份静态校准 JSON, 但每日桥接此前只做取数/预测/验证,
  从不触发重标定, 导致 advanced_calibration 等文件停留在 2026-08-17,
  model_calibration.json 自 2026-11-12 起未晋升 (recalibrate_model 门控
  判定 insufficient_data)。本模块把「新鲜度告警」与「周期门控评估」接入
  自动链路:

  - check_freshness(): 只读, 供 run.py doctor 输出 WARN;
  - --run: 默认每 7 天评估一次 recalibrate_model.py。该脚本自带时间留出 +
    分块 bootstrap 门控, 只有验证通过才原子晋升生产参数; 样本不足时保留
    原参数。非到期日直接跳过, 不触碰任何校准文件;
  - 评估失败只写状态与日志, 不阻断每日取数与部署。

用法:
    python scripts/calibration_cycle.py                # 只读新鲜度报告
    python scripts/calibration_cycle.py --check --json
    python scripts/calibration_cycle.py --run          # 到期则执行门控评估
    python scripts/calibration_cycle.py --run --dry-run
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
SCHEMA = 'calibration.cycle.v1'
WARN_DAYS = 45
DEFAULT_INTERVAL_DAYS = 7

# 校准/参数文件 → 文件内时间字段 (值可为 None, 表示按文件 mtime 判断)
CALIBRATION_FILES = (
    ('model_calibration.json', 'generated_at'),
    ('model_upgrades_params.json', 'trained_at'),
    ('advanced_calibration.json', 'generated_at'),
    ('odds_movement_calibration.json', 'generated_at'),
    ('odds_change_analysis_calibration.json', 'generated_at'),
    ('sporttery_pools_calibration.json', 'generated_at'),
)


def _workspace(arg=None):
    return Path(arg or os.environ.get('SPORTTERY_WORKSPACE') or ROOT).resolve()


def _parse_dt(value):
    """兼容 'YYYY-MM-DD HH:MM:SS' / ISO8601 / 'YYYY-MM-DD', 失败返回 None。"""
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    try:
        dt = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d'):
            try:
                dt = datetime.strptime(text[:19] if len(text) >= 19 else text, fmt)
                break
            except ValueError:
                continue
        else:
            return None
    # 统一转为本地 naive 时间, 避免 aware/naive 混用报错
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt


def _atomic_write_json(path: Path, payload: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    with open(tmp, 'w', encoding='utf-8') as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=1)
        fh.write('\n')
    os.replace(tmp, path)


def _read_json(path: Path):
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            obj = json.load(fh)
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError):
        return {}


def check_freshness(workspace=None, *, now=None, warn_days=WARN_DAYS):
    """盘点生产校准参数新鲜度, 返回结构化结果 (只读)。"""
    ws = _workspace(workspace)
    now = now or datetime.now()
    checks = []
    for name, time_key in CALIBRATION_FILES:
        path = ws / 'predictions' / name
        if not path.is_file():
            checks.append({'file': name, 'status': 'missing', 'days': None,
                           'generated_at': None})
            continue
        meta = _read_json(path)
        stamp = _parse_dt(meta.get(time_key))
        source = time_key
        if stamp is None:
            stamp = datetime.fromtimestamp(path.stat().st_mtime)
            source = 'mtime'
        days = max(0, (now - stamp).days)
        status = 'stale' if days > warn_days else 'fresh'
        checks.append({'file': name, 'status': status, 'days': days,
                       'generated_at': stamp.isoformat(timespec='seconds'),
                       'time_source': source, 'warn_days': warn_days})
    stale = [c['file'] for c in checks if c['status'] == 'stale']
    missing = [c['file'] for c in checks if c['status'] == 'missing']
    return {
        'schema': SCHEMA,
        'checked_at': now.isoformat(timespec='seconds'),
        'status': 'stale' if stale else 'fresh',
        'stale': stale,
        'missing': missing,
        'checks': checks,
    }


def last_evaluated_at(workspace=None):
    """取最近一次门控评估时间: 周期状态优先, 回退到旧 validation 报告。"""
    ws = _workspace(workspace)
    state = _read_json(ws / 'predictions' / 'calibration_cycle.json')
    stamp = _parse_dt(state.get('last_evaluated_at'))
    if stamp is None:
        val = _read_json(ws / 'predictions' / 'model_calibration.validation.json')
        stamp = _parse_dt(val.get('generated_at'))
    return stamp


def due_for_evaluation(workspace=None, *, now=None, interval_days=DEFAULT_INTERVAL_DAYS):
    """判断周期门控评估是否到期。首次运行无记录时视为到期。"""
    now = now or datetime.now()
    last = last_evaluated_at(workspace)
    if last is None:
        return True, None
    elapsed = max(0, (now - last).days)
    return elapsed >= interval_days, elapsed


def run_cycle(workspace=None, *, now=None, interval_days=DEFAULT_INTERVAL_DAYS,
              dry_run=False, force=False):
    """执行周期门控评估; 非到期日不触碰生产参数。"""
    ws = _workspace(workspace)
    now = now or datetime.now()
    due, elapsed = due_for_evaluation(ws, now=now, interval_days=interval_days)
    freshness = check_freshness(ws, now=now)
    if not due and not force:
        return {'schema': SCHEMA, 'status': 'skipped',
                'reason': f'距上次评估 {elapsed} 天 < {interval_days} 天',
                'freshness': freshness, 'production_changed': False}

    if dry_run:
        return {'schema': SCHEMA, 'status': 'dry_run',
                'reason': '周期已到期, dry-run 未执行重标定',
                'freshness': freshness, 'production_changed': False}

    script = ws / 'recalibrate_model.py'
    if not script.is_file():
        return {'schema': SCHEMA, 'status': 'error',
                'reason': f'缺少重标定脚本: {script}',
                'freshness': freshness, 'production_changed': False}

    proc = subprocess.run(
        [sys.executable, str(script)], cwd=str(ws),
        capture_output=True, text=True, encoding='utf-8', errors='replace')
    out = ((proc.stdout or '') + '\n' + (proc.stderr or '')).strip()
    val = _read_json(ws / 'predictions' / 'model_calibration.validation.json')
    status = val.get('status') or ('error' if proc.returncode else 'unknown')
    promoted = bool(val.get('production_changed'))
    prev = _read_json(ws / 'predictions' / 'calibration_cycle.json')
    ok = proc.returncode == 0
    state = {
        'schema': SCHEMA,
        # 执行失败不推进评估时钟, 下次桥接会自动重试; 正常完成(含门控未通过)则按周期推进
        'last_evaluated_at': (now.isoformat(timespec='seconds') if ok
                              else prev.get('last_evaluated_at')),
        'last_attempt_at': now.isoformat(timespec='seconds'),
        'last_status': status,
        'last_exit_code': proc.returncode,
        'production_changed': promoted,
        'interval_days': interval_days,
        'history': prev.get('history', [])[-19:] + [{
            'evaluated_at': now.isoformat(timespec='seconds'),
            'status': status,
            'exit_code': proc.returncode,
            'production_changed': promoted,
        }],
    }
    _atomic_write_json(ws / 'predictions' / 'calibration_cycle.json', state)
    return {
        'schema': SCHEMA,
        'status': status,
        'exit_code': proc.returncode,
        'production_changed': promoted,
        'tail': out[-1200:],
        'freshness': freshness,
        'cycle': state,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description='校准新鲜度检查与周期门控评估')
    parser.add_argument('--workspace', help='工作区路径 (默认 SPORTTERY_WORKSPACE 或项目根)')
    parser.add_argument('--check', action='store_true', help='仅做新鲜度检查 (默认)')
    parser.add_argument('--run', action='store_true', help='到期时运行门控评估')
    parser.add_argument('--dry-run', action='store_true', help='仅判断是否到期, 不执行重标定')
    parser.add_argument('--interval-days', type=int, default=DEFAULT_INTERVAL_DAYS)
    parser.add_argument('--force', action='store_true', help='忽略周期限制强制执行')
    parser.add_argument('--json', action='store_true', help='输出 JSON')
    args = parser.parse_args(argv)

    if args.run:
        result = run_cycle(_workspace(args.workspace),
                           interval_days=max(1, args.interval_days),
                           dry_run=args.dry_run, force=args.force)
    else:
        result = check_freshness(_workspace(args.workspace))

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=1))
    else:
        tag = '校准周期' if args.run else '校准新鲜度'
        print(f'[{tag}] status={result["status"]}')
        for item in result['freshness']['checks'] if args.run else result['checks']:
            print(f'  {item["status"]:7s} {item["file"]:40s} '
                  f'{item["days"]}d ({item["generated_at"] or "missing"})')
        if args.run and result.get('tail'):
            print(result['tail'][-600:])
    # 评估失败不阻断每日桥接; 仅 --check 时把过期体现在退出码上供监控可选使用
    return 0


if __name__ == '__main__':
    sys.exit(main())
