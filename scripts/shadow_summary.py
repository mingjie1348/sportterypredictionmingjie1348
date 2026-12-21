#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""影子 A/B 汇总 → 数据驱动开关建议 (只读, 不自动接线)

把各只读影子脚本的 --json 输出归一成一张总表:
  开关 / 来源 / n / 关键指标 / 结论 / 动作
自动动作: 继续积累 | 维持现状 | 可提交复核 | 建议停用(需批准);
人工已批准的开关以 DECISIONS 覆盖动作, 但保留原始结论。
本脚本不写库、不改生产; --out 才落盘汇总 JSON。

用法:
  python scripts/shadow_summary.py
  python scripts/shadow_summary.py --with-bayes
  python scripts/shadow_summary.py --json --out outputs/shadow_summary.json
"""
import argparse
import json
import os
import subprocess
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = sys.executable

# 人工批准的开关决定: 覆盖自动动作, 保留原始 A/B 结论供审计
DECISIONS = {
    '贝叶斯层级HAD': '已停用 (2026-11-22批准)',
}


def _run(script, extra=(), timeout=600):
    path = os.path.join(ROOT, 'scripts', script)
    if not os.path.isfile(path):
        return None, f'脚本不存在: {script}'
    env = dict(os.environ, PYTHONIOENCODING='utf-8')
    try:
        p = subprocess.run([PY, path, '--json', *extra], cwd=ROOT, env=env,
                           capture_output=True, text=True, encoding='utf-8',
                           timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, f'{script}: {e}'
    if p.returncode != 0:
        return None, f'{script} 退出 {p.returncode}: {(p.stderr or "").strip()[:200]}'
    try:
        return json.loads(p.stdout), None
    except ValueError as e:
        return None, f'{script} JSON 解析失败: {e}'


def _item(switch, source, n, detail, verdict, action, blocking=None):
    return {'switch': switch, 'source': source, 'n': n, 'detail': detail,
            'verdict': verdict, 'action': action, 'blocking': blocking}


def _act_from_text(text, min_n=1000):
    t = text or ''
    if '无可用样本' in t or '样本不足' in t or 'n=0' in t:
        return '继续积累'
    if '无显著' in t or '不显著' in t or '维持' in t:
        return '维持现状'
    if '倾向' in t or '显著' in t or '可复核' in t:
        return '可提交复核'
    return '观察'


def from_e2e(rep):
    o = rep.get('overall') or {}
    g = rep.get('gate') or {}
    if not o.get('n'):
        return [_item('生产HAD校准', 'eval_had_e2e', 0, '', g.get('reason'),
                      '继续积累', '无已结算生产输出')]
    detail = (f"Brier {o['brier']:.4f} RPS {o['rps']:.4f} "
              f"ECE {o['ece'] * 100:.1f}%")
    draw = (o.get('reliability') or [{}, {}])[1].get('gap')
    if draw is not None:
        detail += f" 平局偏差 {draw * 100:+.1f}pp"
    action = '可提交复核' if g.get('ready') else '继续积累'
    return [_item('生产HAD校准', 'eval_had_e2e', o['n'], detail,
                  g.get('reason'), action,
                  None if g.get('ready') else '门控未满足')]


def from_draw_ttg(rep):
    out = []
    had = rep.get('had_draw_calib') or {}
    out.append(_item('HAD平局校准', 'shadow_draw_ttg_ab', had.get('n', 0),
                     f"ΔNLL {had.get('dnll')}", had.get('verdict'),
                     _act_from_text(had.get('verdict'))))
    anc = rep.get('had_market_anchor') or {}
    out.append(_item('HAD市场锚', 'shadow_draw_ttg_ab', anc.get('n', 0),
                     f"ΔNLL {anc.get('dnll')}", anc.get('verdict'),
                     _act_from_text(anc.get('verdict'))))
    for key, label in (('ttg_with_line', 'TTG偏置(有O/U)'),
                       ('ttg_without_line', 'TTG偏置(无O/U)')):
        b = rep.get(key) or {}
        out.append(_item(label, 'shadow_draw_ttg_ab', b.get('n', 0),
                         f"ΔNLL {b.get('dnll')}", b.get('verdict'),
                         _act_from_text(b.get('verdict'))))
    return out


def from_rules(rep):
    out = []
    rules = rep.get('rules') or {}
    for name, g in (rep.get('gates') or {}).items():
        e = rules.get(name) or g
        reason = g.get('reason') or ''
        if g.get('enabled'):
            action = '可提交复核'
        elif '增益' in reason and '<=' in reason:
            action = '建议停用(需批准)'
        elif '样本' in reason:
            action = '继续积累'
        elif '跨0' in reason:
            action = '维持现状'
        else:
            action = '观察'
        out.append(_item('[门控] ' + (g.get('label') or name), 'rule_ablation',
                         e.get('n'),
                         f"gain {e.get('gain')} ({e.get('metric') or 'n/a'})",
                         reason or '门控通过', action))
    return out


def from_shadow_ab(rep):
    out = []
    for key, label in (('guide_verdict', '指南四档主推'),
                       ('hhad_nopull_verdict', 'HHAD可靠性降权')):
        v = rep.get(key)
        if not v:
            continue
        stat = (rep.get('guide_vs_primary') if key == 'guide_verdict'
                else rep.get('hhad_vs_nopull')) or {}
        out.append(_item(label, 'shadow_ab', stat.get('n', 0),
                         f"p={stat.get('mcnemar_p')}", v,
                         _act_from_text(v)))
    st = rep.get('hhad_vs_argmax') or {}
    if st:
        p = st.get('mcnemar_p')
        v = (f"p={p}: 可提交复核" if p is not None and p < 0.05
             else f"p={p}: 维持现状")
        out.append(_item('HHAD让平覆盖', 'shadow_ab', st.get('n', 0),
                         f"argmax A={st.get('a_rate')} B={st.get('b_rate')}", v,
                         '可提交复核' if p is not None and p < 0.05 else '维持现状'))
    return out


def from_shrink(rep):
    return [_item('HHAD对称收缩', 'shadow_hhad_shrink', rep.get('n', 0),
                  f"现状Brier {rep.get('prod_brier')}", rep.get('verdict'),
                  _act_from_text(rep.get('verdict')))]


def from_selection(rep):
    out = []
    for slot, label in (('B', '选场(历史命中率)'), ('C', '选场(概率)')):
        s = rep.get(slot) or {}
        if s:
            out.append(_item(label, 'shadow_selection', s.get('n', 0),
                             f"p={s.get('mcnemar_p')}", s.get('verdict'),
                             _act_from_text(s.get('verdict'))))
    return out


def from_bayes(rep):
    d = (rep.get('diffs') or {}).get('post_vs_market') or {}
    v = rep.get('verdict') or {}
    sweep = rep.get('kappa_sweep') or {}
    best = min(sweep.items(), key=lambda kv: kv[1]['brier']) if sweep else None
    detail = (f"ΔBrier {d.get('dbrier')} CI{d.get('dbrier_ci')}"
              + (f" | 最优κ={best[0]}" if best else ''))
    status = v.get('status')
    action = {'market_better': '建议停用(需批准)',
              'post_better': '可提交复核',
              'mixed': '可提交复核',
              'insufficient': '继续积累'}.get(status, '观察')
    return [_item('贝叶斯层级HAD', 'shadow_bayes_had', rep.get('n', 0),
                  detail, v.get('text'), action)]


def apply_decisions(rows):
    """人工决定优先于自动建议; 只改动作, 不改结论与样本。"""
    for r in rows:
        if r['switch'] in DECISIONS:
            r['action'] = DECISIONS[r['switch']]
    return rows


def collect(with_bayes=False, timeout=600):
    out, errors = [], []
    jobs = [
        ('eval_had_e2e.py', (), from_e2e),
        ('shadow_draw_ttg_ab.py', (), from_draw_ttg),
        ('rule_ablation.py', (), from_rules),
        ('shadow_ab.py', (), from_shadow_ab),
        ('shadow_hhad_shrink.py', (), from_shrink),
        ('shadow_selection.py', (), from_selection),
    ]
    if with_bayes:
        jobs.append(('shadow_bayes_had.py', (), from_bayes))
    for script, extra, fn in jobs:
        rep, err = _run(script, extra, timeout)
        if err:
            errors.append(err)
            continue
        try:
            out.extend(fn(rep))
        except (KeyError, TypeError, AttributeError) as e:
            errors.append(f'{script} 归一化失败: {e}')
    out = apply_decisions(out)
    seen = {r['switch'] for r in out}
    for switch, action in DECISIONS.items():
        if switch not in seen:
            out.append(_item(switch, 'manual_decision', None,
                             '默认不跑; --with-bayes 复核原始 A/B',
                             '人工决定, 未接入生产', action))
    return out, errors


def _fmt(x, width):
    return str(x)[:width]


def main():
    ap = argparse.ArgumentParser(description='影子 A/B 汇总 (只读)')
    ap.add_argument('--with-bayes', action='store_true',
                    help='包含耗时 2-3 分钟的贝叶斯 walk-forward')
    ap.add_argument('--timeout', type=int, default=600)
    ap.add_argument('--json', action='store_true')
    ap.add_argument('--out', default=None, help='汇总 JSON 落盘路径 (默认不写)')
    args = ap.parse_args()

    rows, errors = collect(args.with_bayes, args.timeout)
    report = {'generated_at': datetime.now().isoformat(timespec='seconds'),
              'switches': rows, 'errors': errors}
    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, 'w', encoding='utf-8') as f:
            json.dump(report, f, ensure_ascii=False, indent=1)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1))
        return 0

    print('=== 影子 A/B 汇总 (只读, 不自动接线) ===')
    print(f"  {'开关':<16}{'n':>7}  {'动作':<22} 结论")
    for r in rows:
        n = '—' if r['n'] is None else r['n']
        print(f"  {_fmt(r['switch'], 16):<16}{str(n):>7}  "
              f"{_fmt(r['action'], 22):<22} {_fmt(r['verdict'], 60)}")
    if errors:
        print('\n[采集异常]')
        for e in errors:
            print('  ' + e)
    print('\n  动作口径: 继续积累 / 维持现状 / 可提交复核 / 建议停用(需批准) / 已停用')
    print('  接线与停用均需人工批准, 本脚本不修改生产。')
    return 0


if __name__ == '__main__':
    sys.exit(main())
