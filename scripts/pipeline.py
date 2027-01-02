#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全自动流水线编排器 — 串行执行发现→预测→验证→回测→构建→发布。

按阶段(stage)组织, 每个阶段是若干步骤的有序组合, 步骤之间传递轻量上下文
(如发现批次后把新批次号传给 predict)。所有步骤均为子进程调用现有 CLI 脚本,
不绕过业务脚本本身, 也不改动铁律。

阶段 (纯数据库设计: guide 产出 HTML 已由 portal 建库取代):
  forecast  赛前: discover → drift → predict → portal → analytics → build → publish
  review    赛后: verify → drift → recheck → v2_backtest → portal → analytics → build → publish
  full      全量: forecast + review 的完整步骤 (耗时较长, 手动触发用)
  cloud     云端: discover → predict → verify → drift → recheck → v2_backtest → portal →
            analytics → build (GitHub Actions 每天北京时间 17:00 定时流水线,
            同时覆盖预测与回测, 不含 publish; --soft 容错中国境内数据源与可选分析层)

每步记录: 命令、起止时间、退出码、日志尾部。整体状态写入
  outputs/scheduler/runs/<run_id>.json   (结构化结果)
  outputs/scheduler/runs/<run_id>.log    (合并日志)

用法:
    python scripts/pipeline.py --stage forecast
    python scripts/pipeline.py --stage review
    python scripts/pipeline.py --stage full --dry-run
    python scripts/pipeline.py --stage forecast --date 261121
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))  # 脚本独立运行时也能 import scripts.commands
RUNS_DIR = ROOT / 'outputs' / 'scheduler' / 'runs'
DISCOVER_FILE = ROOT / 'predictions' / 'discovered_batches.json'

# 阶段 → 步骤列表 (step: action id, 可选条件/参数)
STAGES = {
    'forecast': ['discover', 'drift', 'predict', 'portal', 'analytics',
                 'build', 'publish', 'lake'],
    'review': ['verify', 'drift', 'recheck', 'v2_backtest', 'portal',
               'analytics', 'build', 'publish', 'lake'],
    'full': ['discover', 'predict', 'verify', 'drift', 'recheck',
             'v2_backtest', 'portal', 'analytics', 'build', 'publish', 'lake'],
    # 云端定时流水线(每天北京 17:00): 预测 + 回测验证一起跑, 结果汇入 portal.db。
    # 部署由工作流内 upload/deploy 完成, 不需要 publish 步骤去 push;
    # 数据回写由工作流用 GITHUB_TOKEN 单独完成。
    'cloud': ['discover', 'predict', 'verify', 'drift', 'recheck',
              'v2_backtest', 'portal', 'analytics', 'build', 'lake'],
}

STEP_LABELS = {
    'discover': '发现在售批次',
    'drift': '刷新 CUSUM 漂移状态',
    'predict': '预测新批次',
    'portal': '重建统一门户库',
    'analytics': 'DuckDB 多维聚合',
    'verify': '验证赛果',
    'recheck': '定期复查',
    'v2_backtest': 'V2 时间外回测',
    'build': '构建静态门户',
    'publish': '发布到 Pages',
    'lake': '同步全库 Parquet 湖仓',
}

# 单步超时 (秒); 回测/重训类给足时间
STEP_TIMEOUT = {
    'discover': 90, 'drift': 60, 'predict': 1800, 'portal': 180, 'analytics': 180,
    'verify': 1800, 'recheck': 900, 'v2_backtest': 3600, 'build': 180,
    'publish': 300, 'lake': 180,
}

# 云端(--soft)专用较短超时: 境外 runner 访问中国境内数据源多半不可达,
# 让取数类步骤快速失败, 不拖垮定时任务; build 为纯标准库, 保持充足。
CLOUD_TIMEOUT = {
    'discover': 90, 'predict': 600, 'verify': 240, 'drift': 60, 'recheck': 120,
    'v2_backtest': 240, 'portal': 120, 'analytics': 120, 'build': 180,
    'lake': 180,
}

# --soft 容错模式下必须成功的关键步骤 (缺了就没有可部署的站点产物)。
# 其余步骤(依赖中国境内数据源)失败仅记 warning, 不阻断部署。
CRITICAL_STEPS = {'build'}

# 下游步骤的上游依赖 (仅用于降级标注与产物状态, 不改变 CRITICAL_STEPS 语义)
STEP_DEPENDENCIES = {
    'portal': ('discover', 'predict', 'verify', 'recheck', 'v2_backtest'),
    'analytics': ('portal',),
    'build': ('portal',),
    'lake': ('portal', 'analytics'),
}


def _python(script):
    return [sys.executable, str(ROOT / script)]


def _log_line(text, log_fh=None):
    line = f'[{datetime.now().strftime("%H:%M:%S")}] {text}'
    print(line, flush=True)
    if log_fh:
        log_fh.write(line + '\n')
        log_fh.flush()


def _pending_batches():
    """读取发现结果, 返回待预测批次列表 (按日期升序, 先到期的先预测)。"""
    if not DISCOVER_FILE.is_file():
        return []
    try:
        data = json.loads(DISCOVER_FILE.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return []
    return sorted(str(x) for x in (data.get('pending') or []) if x)


def _newest_pending_batch():
    """兼容旧助手: 返回最早到期的待预测批次号; 无则返回 None。"""
    pending = _pending_batches()
    return pending[0] if pending else None


def _latest_pred_batch():
    """无待预测批次时的兜底: 取最新预测文件的 6 位编号日期。"""
    import re
    preds = sorted((ROOT / 'predictions').glob('pred_*.json'),
                   key=lambda p: p.stat().st_mtime, reverse=True)
    for pred in preds:
        m = re.match(r'pred_(\d{6})_', pred.name)
        if m:
            return m.group(1)
    return datetime.now().strftime('%y%m%d')


def _predict_commands(ctx, dry_run):
    """生成预测命令列表: 待预测批次可能不止一个 (周末周六+周日同时在售),
    逐个批次各跑一次预测, 否则只会出最新一个批次。"""
    from scripts import commands as actions  # 延迟导入, 保证 scripts 目录可独立运行

    params = dict(ctx.get('params') or {})
    if params.get('input'):
        batches = [str(params['input'])]
    elif ctx.get('batches'):
        batches = list(ctx['batches'])
    else:
        batches = [_latest_pred_batch()]
    cmds = []
    for batch in batches:
        p = dict(params)
        p['input'] = batch
        p['mode'] = p.get('mode', 'predict')
        cmd, _ = actions.build_command('predict', p)
        cmds.append((batch, cmd))
    return cmds


def _commands_for(step, ctx, dry_run):
    """返回该步骤要执行的 [(tag, cmd)]。单步多批次时返回多条。"""
    if step == 'predict':
        return _predict_commands(ctx, dry_run)
    return [(None, _command_for(step, ctx, dry_run))]


def _command_for(step, ctx, dry_run):
    """根据步骤与上下文生成命令列表 (复用 actions 白名单)。"""
    from scripts import commands as actions  # 延迟导入, 保证 scripts 目录可独立运行

    if step == 'build':
        return _python('scripts/build_site.py')
    if step == 'portal':
        return _python('scripts/portal_db.py') + ['--build']
    if step == 'analytics':
        # 可选分析层: duckdb 未安装 / 主库缺失时脚本自身优雅降级返回 0,
        # 不会打断 --soft 云端流水线。
        return _python('scripts/analytics.py') + ['--export']
    if step == 'verify':
        params = dict(ctx.get('params') or {})
        if not params.get('input'):
            # 每天 17:00 运行时, 当天开盘日的比赛多在次日凌晨才开赛, 尚无赛果;
            # 回测应指向昨天开盘日(对应今日凌晨完赛的场次), 否则回测永远无新结果。
            default_date = ctx.get('date') or (
                datetime.now() - timedelta(days=1)).strftime('%y%m%d')
            params['input'] = default_date
        cmd, _ = actions.build_command('verify', params)
        return cmd
    if step in ('discover', 'drift'):
        cmd, _ = actions.build_command(step, {})
        return cmd
    if step == 'publish':
        cmd, _ = actions.build_command('publish', {'dry_run': dry_run})
        return cmd
    if step == 'lake':
        return _python('scripts/lake_all.py') + ['--export']
    # recheck / v2_backtest
    cmd, _ = actions.build_command(step, {})
    return cmd


def run_stage(stage, dry_run=False, date=None, only=None, run_id=None, soft=False):
    """执行一个阶段, 返回结构化结果 dict。

    soft=True (云端容错): 取数类步骤使用较短超时, 失败仅记 warning;
    只有 CRITICAL_STEPS (build) 失败才判定整条流水线失败。这样即使境外
    runner 访问不到中国境内数据源, 也总能产出门户并部署。
    """
    steps = STAGES.get(stage)
    if not steps:
        raise ValueError(f'未知阶段: {stage}')
    if date is not None and not re.fullmatch(r'\d{6}', str(date)):
        raise ValueError(f'验证日期须为 YYMMDD: {date}')
    if only:
        known = set(STAGES[stage])
        wanted = set(only)
        unknown = sorted(wanted - known)
        if unknown:
            raise ValueError(f'未知步骤: {", ".join(unknown)} (阶段 {stage} 允许: {", ".join(STAGES[stage])})')
        steps = [s for s in steps if s in wanted]
        if not steps:
            raise ValueError(f'--only 与阶段 {stage} 无交集')

    timeouts = CLOUD_TIMEOUT if soft else STEP_TIMEOUT
    run_id = run_id or (datetime.now().strftime('%Y%m%d_%H%M%S') + '_' + uuid.uuid4().hex[:6])
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    log_path = RUNS_DIR / f'{run_id}.log'
    json_path = RUNS_DIR / f'{run_id}.json'

    result = {
        'run_id': run_id, 'stage': stage, 'dry_run': bool(dry_run),
        'status': 'running', 'started_at': datetime.now().isoformat(timespec='seconds'),
        'finished_at': None, 'steps': [],
    }
    ctx = {'batch': None, 'batches': [], 'date': date, 'params': {},
           'failed_steps': [], 'degraded_steps': []}

    with open(log_path, 'w', encoding='utf-8') as log_fh:
        _log_line(f'=== 流水线启动 stage={stage} run_id={run_id} dry_run={dry_run} ===', log_fh)
        for step in steps:
            try:
                cmds = _commands_for(step, ctx, dry_run)
            except Exception as exc:  # noqa: BLE001
                now = datetime.now().isoformat(timespec='seconds')
                result['steps'].append({
                    'step': step, 'label': STEP_LABELS.get(step, step),
                    'status': 'failed', 'exit_code': None,
                    'started_at': now, 'finished_at': now,
                    'log_tail': f'命令构建失败: {exc}',
                })
                _log_line(f'[{step}] 命令构建失败: {exc}', log_fh)
                continue

            for tag, cmd in cmds:
                label = STEP_LABELS.get(step, step)
                step_tag = step
                if tag:
                    label = f'{label} {tag}'
                    step_tag = f'{step}:{tag}'
                entry = {
                    'step': step, 'label': label,
                    'status': 'running', 'exit_code': None,
                    'started_at': datetime.now().isoformat(timespec='seconds'),
                    'finished_at': None, 'log_tail': '',
                }
                degraded_by = [d for d in STEP_DEPENDENCIES.get(step, ())
                               if d in ctx['failed_steps']]
                if degraded_by:
                    entry['degraded_by'] = degraded_by
                    if step not in ctx['degraded_steps']:
                        ctx['degraded_steps'].append(step)
                result['steps'].append(entry)

                _log_line(f'[{step_tag}] $ {" ".join(cmd)}', log_fh)
                env = os.environ.copy()
                env.setdefault('PYTHONIOENCODING', 'utf-8')
                env['PYTHONUNBUFFERED'] = '1'
                if step == 'build':
                    # 把上游失败/降级状态注入站点数据产物, 供门户与运维识别陈旧数据
                    env['SPORTTERY_PIPELINE_STATUS'] = json.dumps({
                        'stage': stage, 'run_id': run_id, 'soft': bool(soft),
                        'status': 'degraded' if ctx['failed_steps'] else 'ok',
                        'failed_steps': list(ctx['failed_steps']),
                        'degraded_steps': list(ctx['degraded_steps']),
                        'generated_at': datetime.now().isoformat(timespec='seconds'),
                    }, ensure_ascii=False)
                timeout = timeouts.get(step, 600 if soft else 1800)
                t0 = time.monotonic()
                rc, output = -1, ''
                # 子进程启动重试: Windows 上并发创建进程偶发 exit=5/资源争用,
                # 短退避后重试一次, 避免整条流水线因瞬时故障中断。
                for attempt in range(3):
                    try:
                        proc = subprocess.run(
                            cmd, cwd=str(ROOT), capture_output=True, text=True,
                            encoding='utf-8', errors='replace', timeout=timeout, env=env)
                        rc = proc.returncode
                        output = (proc.stdout or '') + ('\n' + proc.stderr if proc.stderr else '')
                        # exit=5 且无输出 = 进程未能真正启动 (非业务失败)
                        if rc == 5 and not output.strip() and attempt < 2:
                            time.sleep(1.5 * (attempt + 1))
                            continue
                        break
                    except subprocess.TimeoutExpired as exc:
                        rc = -9
                        raw = exc.stdout or b''
                        output = raw.decode('utf-8', 'replace') if isinstance(raw, bytes) else raw
                        output += f'\n[超时] 超过 {timeout}s'
                        break
                    except OSError as exc:
                        rc = -1
                        output = f'启动失败: {exc}'
                        if attempt < 2:
                            time.sleep(1.5 * (attempt + 1))
                            continue
                        break

                tail = output[-6000:]
                entry['exit_code'] = rc
                entry['finished_at'] = datetime.now().isoformat(timespec='seconds')
                entry['elapsed_s'] = round(time.monotonic() - t0, 1)
                entry['log_tail'] = tail
                entry['status'] = 'done' if rc == 0 else 'failed'
                if rc != 0 and step not in ctx['failed_steps']:
                    ctx['failed_steps'].append(step)
                _log_line(f'[{step_tag}] {"完成" if rc == 0 else "失败"} '
                          f'(exit={rc}, {entry["elapsed_s"]}s)', log_fh)
                if rc != 0 and tail.strip():
                    # 云端 --soft 失败步骤仅告警, 把错误尾部直接打到控制台便于诊断
                    print(f'[{step_tag}] 失败输出: {tail.strip()[-800:]}', flush=True)
                if tail.strip():
                    log_fh.write(tail + '\n')
                    log_fh.flush()

                # 上下文传递: discover 后读取全部待预测批次, 供 predict 逐批使用
                if step == 'discover' and rc == 0:
                    ctx['batches'] = _pending_batches()
                    ctx['batch'] = ctx['batches'][0] if ctx['batches'] else None
                    _log_line(f'[discover] 待预测批次: {", ".join(ctx["batches"]) or "无"}',
                              log_fh)

        if soft:
            critical_failed = [s['step'] for s in result['steps']
                               if s['step'] in CRITICAL_STEPS and s['status'] != 'done']
            result['status'] = 'failed' if critical_failed else 'done'
            result['warnings'] = [s['step'] for s in result['steps']
                                  if s['status'] != 'done']
            if result['warnings']:
                _log_line(f'=== 容错跳过/失败步骤: {", ".join(result["warnings"])} ===', log_fh)
        else:
            result['status'] = ('done' if all(s['status'] == 'done' for s in result['steps'])
                                else 'failed')
        result['degraded_steps'] = list(ctx['degraded_steps'])
        result['finished_at'] = datetime.now().isoformat(timespec='seconds')
        _log_line(f'=== 流水线结束 status={result["status"]} soft={soft} ===', log_fh)

    json_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description='全自动流水线编排器')
    parser.add_argument('--stage', choices=list(STAGES), default='forecast')
    parser.add_argument('--dry-run', action='store_true', help='发布步骤仅检查不推送')
    parser.add_argument('--date', help='验证日期 (YYMMDD), 默认今天')
    parser.add_argument('--only', help='仅执行指定步骤 (逗号分隔)')
    parser.add_argument('--run-id', help='指定运行 ID (调度器传入, 便于日志对应)')
    parser.add_argument('--soft', action='store_true',
                        help='云端容错: 短超时 + 仅关键步骤失败才判定失败 (cloud 阶段自动启用)')
    parser.add_argument('--json', action='store_true', help='以 JSON 输出结果')
    args = parser.parse_args(argv)

    soft = args.soft or args.stage == 'cloud'
    only = [x.strip() for x in args.only.split(',') if x.strip()] if args.only else None
    result = run_stage(args.stage, dry_run=args.dry_run, date=args.date, only=only,
                       run_id=args.run_id, soft=soft)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f'[pipeline] stage={result["stage"]} status={result["status"]} '
              f'run_id={result["run_id"]} soft={soft}')
        for s in result['steps']:
            print(f'  {s["label"]}: {s["status"]} (exit={s["exit_code"]})')
        if result.get('warnings'):
            print(f'  容错步骤: {", ".join(result["warnings"])}')
    return 0 if result['status'] == 'done' else 1


if __name__ == '__main__':
    sys.exit(main())
