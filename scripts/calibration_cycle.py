#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""校准参数契约检查与周期性门控评估 (自动链路, 纯标准库)。

背景:
  生产预测叠加的 6 份校准 JSON 分属两类, 不能一律按「距时间戳 > 45 天」判过期:

  - static (一次性历史快照统计标定): advanced / odds_movement /
    odds_change_analysis / sporttery_pools。统计基准是固定的历史全量快照,
    其中 advanced 与 odds_change_analysis 已无在线生成器; 按日历刷新既无
    生成器, 也会在无留出门控的情况下改写生产概率表。对这类文件校验「存在 +
    JSON 可解析 + 关键结构完整」, generated_at 仅作溯源信息。
  - gated (门控/训练参数): model_calibration / model_upgrades_params。由
    recalibrate_model.py 的 400 样本时间留出 + 分块 bootstrap 门控保护,
    或由 model_upgrades.train_all() 重训晋升; 样本未达标时按设计冻结,
    并非断链。对这类文件同样校验契约, 而新鲜度由「周期评估链路是否按期运行」
    衡量 (见 check_cycle_health)。

因此真正的告警只针对: 文件缺失/损坏、周期评估链路断链 (>14 天) 或执行失败。

版本分层 (P2-8): 标定 JSON 里的 `version` 字段语义是"生成时的引擎版本"
(如 Ultra 10.3 / 13.7), 不代表配置 schema; 参数契约版本由本模块输出的
`config_schema` 独立表达 (static.v1 / gated.v2 / legacy.v1), 二者不得混用。
探针输出的 `SCHEMA='calibration.cycle.v2'` 是本周期报告自身的契约版本。

  - check_freshness(): 只读, 供 run.py doctor 输出参数契约与周期链路状态;
  - --run: 默认每 7 天评估一次 recalibrate_model.py。该脚本自带时间留出 +
    分块 bootstrap 门控, 只有验证通过才原子晋升生产参数; 样本不足时保留
    原参数。非到期日直接跳过, 不触碰任何校准文件;
  - 评估失败只写状态与日志, 不阻断每日取数与部署。

用法:
    python scripts/calibration_cycle.py                # 只读契约与周期报告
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
SCHEMA = 'calibration.cycle.v2'
DEFAULT_INTERVAL_DAYS = 7
CYCLE_STALE_DAYS = 14

# (文件名, 时间字段, 类别, 必需顶层键)
# static: 固定历史快照的一次性标定表; gated: 门控晋升/训练参数
CALIBRATION_FILES = (
    ('model_calibration.json', 'generated_at', 'gated',
     ('version', 'overall', 'probability_correction')),
    ('model_upgrades_params.json', 'trained_at', 'gated',
     ('dc_model',)),
    ('advanced_calibration.json', 'generated_at', 'static',
     ('total_matches', 'ht_ft_transition')),
    ('odds_movement_calibration.json', 'generated_at', 'static',
     ('total_matches_analyzed', 'overall', 'calibration')),
    ('odds_change_analysis_calibration.json', 'generated_at', 'static',
     ('total_had_sample', 'draw_change')),
    ('sporttery_pools_calibration.json', 'generated_at', 'static',
     ('ttg', 'hafu', 'crs')),
)

# 契约不仅校验顶层键存在, 还校验值结构 (防止空壳/标量占位通过检查)
CONTRACT_TYPES = {
    'model_calibration.json': {'version': str, 'overall': dict,
                               'probability_correction': dict},
    'model_upgrades_params.json': {'dc_model': dict},
    'advanced_calibration.json': {'total_matches': int, 'ht_ft_transition': dict},
    'odds_movement_calibration.json': {'total_matches_analyzed': int,
                                       'overall': dict, 'calibration': dict},
    'odds_change_analysis_calibration.json': {'total_had_sample': int,
                                              'draw_change': dict},
    'sporttery_pools_calibration.json': {'ttg': dict, 'hafu': dict, 'crs': dict},
}
# 允许共存的参数 schema 版本（与 engine.advanced_calibration.calib_schema_version 同口径）
# legacy.v1 = 历史静态标定表；gated.v2 = 时间留出+bootstrap 门控晋升表（当前受控冻结）
CALIBRATION_SCHEMAS = {
    'model_calibration.json': ('legacy.v1', 'gated.v2'),
}
STATIC_STALE_INFO_DAYS = 90
SUBPROCESS_TIMEOUT = 600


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


def _load_calibration_object(path: Path):
    """返回 (obj, error); error 为 None 表示 JSON 合法且顶层为对象。"""
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            obj = json.load(fh)
    except (OSError, ValueError) as exc:
        return None, str(exc)[:80]
    if not isinstance(obj, dict):
        return None, '顶层不是 JSON 对象'
    return obj, None


def last_evaluated_at(workspace=None):
    """取最近一次门控评估时间: 周期状态优先, 回退到旧 validation 报告。"""
    ws = _workspace(workspace)
    state = _read_json(ws / 'predictions' / 'calibration_cycle.json')
    stamp = _parse_dt(state.get('last_evaluated_at'))
    if stamp is None:
        val = _read_json(ws / 'predictions' / 'model_calibration.validation.json')
        stamp = _parse_dt(val.get('generated_at'))
    return stamp


def check_cycle_health(workspace=None, *, now=None, stale_days=CYCLE_STALE_DAYS):
    """检查周期门控评估链路: 按期运行且无失败为 ok, 否则 warn。"""
    ws = _workspace(workspace)
    now = now or datetime.now()
    state = _read_json(ws / 'predictions' / 'calibration_cycle.json')
    stamp = last_evaluated_at(ws)
    last_status = state.get('last_status') or 'unknown'
    exit_code = state.get('last_exit_code')
    base = {
        'schema': SCHEMA,
        'last_status': last_status,
        'last_evaluated_at': stamp.isoformat(timespec='seconds') if stamp else None,
        'days': None,
        'stale_days': stale_days,
    }
    if stamp is None:
        return {**base, 'status': 'warn',
                'detail': '缺少周期评估记录 (calibration_cycle.json / validation.json)'}
    days = max(0, (now - stamp).days)
    base['days'] = days
    if last_status == 'error' or exit_code not in (None, 0):
        return {**base, 'status': 'warn',
                'detail': f'最近一次周期评估失败 (status={last_status}, exit={exit_code})'}
    if days > stale_days:
        return {**base, 'status': 'warn',
                'detail': f'距上次评估 {days} 天 > {stale_days} 天, 周期链路可能断链'}
    return {**base, 'status': 'ok',
            'detail': (f'距上次评估 {days} 天, 状态={last_status}'
                       ' (门控未晋升属受控冻结, 非断链)')}


def _calibration_schema(name, obj, category=None):
    """识别参数契约版本 (与引擎版本 `version` 字段严格分离)。

    model_calibration.json: legacy.v1 / gated.v2
    其它标定: 按类别 static.v1 / gated.v2
    """
    if not isinstance(obj, dict):
        return None
    if name == 'model_calibration.json':
        gates = obj.get('gates') or {}
        return ('gated.v2' if isinstance(gates, dict)
                and gates.get('total_samples') is not None else 'legacy.v1')
    if category == 'static':
        return 'static.v1'
    if category == 'gated':
        return 'gated.v2'
    return None


def check_freshness(workspace=None, *, now=None):
    """盘点 6 份校准参数契约与周期链路, 返回结构化结果 (只读)。"""
    ws = _workspace(workspace)
    now = now or datetime.now()
    checks = []
    for name, time_key, category, required in CALIBRATION_FILES:
        path = ws / 'predictions' / name
        base = {'file': name, 'category': category, 'days': None,
                'generated_at': None, 'config_schema': None}
        if not path.is_file():
            checks.append({**base, 'status': 'missing', 'detail': '文件缺失'})
            continue
        obj, err = _load_calibration_object(path)
        if err:
            checks.append({**base, 'status': 'corrupt', 'detail': err})
            continue
        base['config_schema'] = _calibration_schema(name, obj, category)
        missing_keys = [k for k in required if k not in obj]
        if missing_keys:
            checks.append({**base, 'status': 'corrupt',
                           'detail': '缺少关键键: ' + ', '.join(missing_keys)})
            continue
        bad_types = [f'{k}应为{t.__name__}' for k, t in
                     CONTRACT_TYPES.get(name, {}).items()
                     if not isinstance(obj[k], t) or isinstance(obj[k], bool)]
        if bad_types:
            checks.append({**base, 'status': 'corrupt',
                           'detail': '契约类型不符: ' + ', '.join(bad_types)})
            continue
        stamp = _parse_dt(obj.get(time_key))
        source = time_key
        if stamp is None:
            stamp = datetime.fromtimestamp(path.stat().st_mtime)
            source = 'mtime'
        days = max(0, (now - stamp).days)
        checks.append({**base, 'status': 'ok', 'days': days,
                       'generated_at': stamp.isoformat(timespec='seconds'),
                       'time_source': source})
    problems = [c['file'] for c in checks if c['status'] != 'ok']
    # static 表由固定历史快照标定, 超期不构成契约损坏; 但必须显式暴露陈旧度供审计
    stale_static = [{'file': c['file'], 'days': c['days']} for c in checks
                    if c['category'] == 'static' and c['status'] == 'ok'
                    and c['days'] is not None and c['days'] > STATIC_STALE_INFO_DAYS]
    cycle = check_cycle_health(ws, now=now)
    return {
        'schema': SCHEMA,
        'checked_at': now.isoformat(timespec='seconds'),
        'status': 'degraded' if problems or cycle['status'] != 'ok' else 'ok',
        'problems': problems,
        'checks': checks,
        'stale_static': stale_static,
        'stale_static_info_days': STATIC_STALE_INFO_DAYS,
        'cycle': cycle,
    }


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

    val_path = ws / 'predictions' / 'model_calibration.validation.json'
    prev_mtime = val_path.stat().st_mtime if val_path.is_file() else None
    try:
        proc = subprocess.run(
            [sys.executable, str(script)], cwd=str(ws),
            capture_output=True, text=True, encoding='utf-8', errors='replace',
            timeout=SUBPROCESS_TIMEOUT)
        out = ((proc.stdout or '') + '\n' + (proc.stderr or '')).strip()
        returncode = proc.returncode
    except subprocess.TimeoutExpired as exc:
        out = (f'校准评估超时 (> {SUBPROCESS_TIMEOUT}s): '
               + str(exc.stdout or '')[:400])
        returncode = -1
    out = out.strip()
    ok = returncode == 0
    val = _read_json(val_path)
    val_fresh = (val_path.is_file()
                 and (prev_mtime is None or val_path.stat().st_mtime > prev_mtime))
    # 执行失败或未刷新 validation.json 时一律视作 error, 不复用上一次状态
    if not ok:
        status = 'error'
    elif not val_fresh:
        status = 'error'
        out = (out + '\n本次评估未刷新 model_calibration.validation.json, '
               '拒绝复用旧状态').strip()
    else:
        status = val.get('status') or 'unknown'
    promoted = bool(val.get('production_changed')) if val_fresh else False
    prev = _read_json(ws / 'predictions' / 'calibration_cycle.json')
    state = {
        'schema': SCHEMA,
        # 执行失败不推进评估时钟, 下次桥接会自动重试; 正常完成(含门控未通过)则按周期推进
        'last_evaluated_at': (now.isoformat(timespec='seconds') if ok
                              else prev.get('last_evaluated_at')),
        'last_attempt_at': now.isoformat(timespec='seconds'),
        'last_status': status,
        'last_exit_code': returncode,
        'production_changed': promoted,
        'interval_days': interval_days,
        'stale_static': freshness.get('stale_static', []),
        'stale_static_info_days': STATIC_STALE_INFO_DAYS,
        'history': prev.get('history', [])[-19:] + [{
            'evaluated_at': now.isoformat(timespec='seconds'),
            'status': status,
            'exit_code': returncode,
            'production_changed': promoted,
        }],
    }
    _atomic_write_json(ws / 'predictions' / 'calibration_cycle.json', state)
    return {
        'schema': SCHEMA,
        'status': status,
        'exit_code': returncode,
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
        tag = '校准周期' if args.run else '校准参数契约'
        fresh = result['freshness'] if args.run else result
        print(f'[{tag}] status={result["status"]}')
        for item in fresh['checks']:
            detail = f' {item["detail"]}' if item.get('detail') else ''
            print(f'  {item["status"]:7s} {item["category"]:6s} {item["file"]:40s} '
                  f'{str(item["days"]) + "d" if item["days"] is not None else "-":>4s} '
                  f'({item["generated_at"] or "missing"}){detail}')
        print(f'  周期链路: {fresh["cycle"]["status"]:4s} {fresh["cycle"]["detail"]}')
        if args.run and result.get('tail'):
            print(result['tail'][-600:])
    # 评估失败不阻断每日桥接; 仅 --check 时把过期体现在退出码上供监控可选使用
    return 0


if __name__ == '__main__':
    sys.exit(main())
