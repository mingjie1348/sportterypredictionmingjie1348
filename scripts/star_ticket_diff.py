#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""星级/票单快照归档与 diff 工具 (只读生产数据, 只新增归档)

用法:
  python scripts/star_ticket_diff.py archive <预测文件...> [--label 变体名] [--caliber post_swot]
  python scripts/star_ticket_diff.py archive --all [--include-versions]
  python scripts/star_ticket_diff.py runs [--limit 20]
  python scripts/star_ticket_diff.py diff <RUN_A> <RUN_B> [--caliber pre_swot|post_swot] [--json]
  python scripts/star_ticket_diff.py coverage

对比口径:
  星级 —— 键 (match_date, match_key, market), 数值比较(0.5星步进): 升/降/不变;
          --caliber 与库内 stars_caliber 同名:
            pre_swot (别名 pred) 取 pred_row_archive 冻结的生产星级 (SWOT 前);
            post_swot (别名 file) 取归档文件的 HAD.conf (SWOT 后);
            HHAD 始终为 pre_swot, 在 post 口径下记 caliber_na。
          一次 diff 只用一种口径, 不混用; 行级口径不符(含 unknown) 记 caliber_na,
          不参与升/降/不变; 无星级市场记 none。
          另附"口径自查", 只统计 file=post_swot 且 pred=pre_swot 的键,
          说明两种口径差多少、是否会翻转升降方向。
          任一值缺失/NULL → 不可比(None), 不填 0、不用均值估算。
  票单 —— 槽位配对(单关按成员身份 / 主串 / 容错 / 高赔按玩法), 成员进出、
          串型、注数、注额、赔率连乘逐项比较; 缺失字段保持 None。
          票单来源口径(ticket_caliber): 选场读 HAD.conf/HHAD.conf —— 生产内存
          归档为 pre_swot; 常规文件归档 HAD 已融合、HHAD 未融合 → mixed。
          两侧口径不一致/unknown 时 tickets.comparable=False, 只列槽位不判变化;
          高赔概率票不读星级, ticket_caliber=NULL, 不受星级票口径门槛影响。
"""
import argparse
import glob
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from data import snapshot_archive as sa  # noqa: E402


def _fmt_stars(v):
    return 'NULL' if v is None else f'{v:g}★'


def _odds_key(value):
    return None if value is None else round(float(value), 4)


def _print_diff(res):
    a, b = res['run_a'], res['run_b']
    caliber = res.get('caliber', 'pre_swot')
    cal_desc = ('post_swot (归档预测文件 HAD.conf, SWOT 融合后; HHAD 为 pre_swot)'
                if caliber == 'post_swot'
                else 'pre_swot (pred_snapshots 冻结行, 预测时点/SWOT 前)')
    print(f'=== 星级 diff (口径={caliber}: {cal_desc}) ===')
    print('  (单一 diff 只用一种口径; 行级口径不符含 unknown 记为口径缺失, 不参与升降)')
    if res.get('caliber_input') != caliber:
        print(f"  (输入别名 --caliber {res.get('caliber_input')} → 库内口径 {caliber})")
    inv = res.get('caliber_inventory') or {}
    for side, run_id in (('a', a), ('b', b)):
        d = (inv.get(side) or {})
        print(f"  {side.upper()} 归档口径: run={d.get('run')} | "
              f"ticket={d.get('ticket')} | "
              f"star_snapshots={d.get('star_snapshots')} | "
              f"pred_row_archive={d.get('pred_row_archive')} | "
              f"ticket_snapshots={d.get('ticket_snapshots')}")
    print(f'A: {a}')
    print(f'B: {b}')
    st = res['stars']
    for market in sorted(st['by_market']):
        c = st['by_market'][market]
        rows = [r for r in st['rows'] if r['market'] == market]
        has_star = [r for r in rows if r['stars_a'] is not None or r['stars_b'] is not None]
        print(f"\n[{market}] 升 {c['up']} / 降 {c['down']} / 不变 {c['same']} / "
              f"不可比(None) {c['none']} / 口径缺失 {c['caliber_na']} / "
              f"仅A {c['only_a']} / 仅B {c['only_b']}")
        if not has_star:
            print(f"  两运行均无星级(None)，{len(rows)} 场不可比；生产口径无星级，不补造")
            continue
        for r in rows:
            starred = r['stars_a'] is not None or r['stars_b'] is not None
            if r['status'] in ('up', 'down'):
                head = f"  {r['match_date']} {r['match_key']} {r['pick_b'] or r['pick_a'] or ''}"
                print(f"{head}: {_fmt_stars(r['stars_a'])} → {_fmt_stars(r['stars_b'])} "
                      f"({'升' if r['status'] == 'up' else '降'})")
            elif r['status'] == 'caliber_na':
                print(f"  {r['match_date']} {r['match_key']}: 口径缺失 "
                      f"{_fmt_stars(r['stars_a'])}[{r.get('caliber_a') or '-'}] → "
                      f"{_fmt_stars(r['stars_b'])}[{r.get('caliber_b') or '-'}] "
                      f"(与所选口径 {caliber} 不符, 不计入升降)")
            elif r['status'] == 'none' and (r['text_a'] or '') != (r['text_b'] or ''):
                print(f"  {r['match_date']} {r['match_key']}: 不可比 "
                      f"{r['text_a'] or 'NULL'} → {r['text_b'] or 'NULL'}")
            elif r['status'] in ('only_a', 'only_b') and starred:
                side = '仅A' if r['status'] == 'only_a' else '仅B'
                val = r['stars_a'] if r['status'] == 'only_a' else r['stars_b']
                pick = r['pick_a'] if r['status'] == 'only_a' else r['pick_b']
                print(f"  {r['match_date']} {r['match_key']} {pick or ''}: {side} {_fmt_stars(val)}")
        d = st['dist'].get(market)
        if d:
            fmt = lambda dd: ', '.join(f'{k}★×{v}' for k, v in sorted(dd.items(), key=lambda kv: float(kv[0])))
            print(f"  分布 A: {fmt(d['a']) or '无'}")
            print(f"       B: {fmt(d['b']) or '无'}")

    cc = st.get('caliber_check') or {}
    m = cc.get('file_pred_mismatch') or {}
    sk = cc.get('skipped') or {}
    print(f"\n=== 口径自查 (同一运行 file=post_swot vs pred=pre_swot) === "
          f"A 不一致 {m.get('a', 0)} 场 / B 不一致 {m.get('b', 0)} 场 "
          f"(口径不符跳过 A {sk.get('a', 0)} / B {sk.get('b', 0)}; "
          f"只比较两侧口径都已标注的键)")
    for s in cc.get('samples') or []:
        print(f"  [{'A' if s['side'] == 'a' else 'B'}] {s['match_date']} {s['match_key']} "
              f"{s['market']}: file {_fmt_stars(s['file'])} vs pred {_fmt_stars(s['pred'])}")

    tinfo = res['tickets']
    tc = tinfo['counts']
    print(f"\n=== 票单 diff === 口径 A={tinfo.get('caliber_a')} / "
          f"B={tinfo.get('caliber_b')}")
    if not tinfo.get('comparable', True):
        print(f"  星级票不直接比较: {tinfo.get('reason')}")
    print(f"  变化 {tc['changed']} / 一致 {tc['same']} / "
          f"仅A {tc['only_a']} / 仅B {tc['only_b']} / "
          f"口径缺失 {tc['caliber_na']}")
    for p in res['tickets']['pairs']:
        if p['status'] == 'same':
            continue
        slot = p['slot']
        if p['status'] in ('only_a', 'only_b'):
            t = p['only_a'] if p['status'] == 'only_a' else p['only_b']
            label = '整票移除' if p['status'] == 'only_a' else '新增票'
            members = ', '.join(f"{m.get('match_date')} {m.get('key')} {sa._leg_label(m)}"
                                for m in t.get('members') or [])
            print(f"  [{slot}] {label}: {t.get('bet_type')} {t.get('n_bets')}注 "
                  f"{t.get('stake')}元 总赔率{t.get('total_odds')} 成员[{members}]")
            continue
        if p['status'] == 'caliber_na':
            print(f"  [{slot}] 口径缺失, 不判变化 "
                  f"(A={p.get('ticket_caliber_a') or 'null'} / "
                  f"B={p.get('ticket_caliber_b') or 'null'})")
            continue
        parts = []
        if p['removed']:
            parts.append('成员出 ' + ', '.join(p['removed']))
        if p['added']:
            parts.append('成员进 ' + ', '.join(p['added']))
        if p.get('member_odds_changed'):
            parts.append('成员赔率 ' + ', '.join(p['member_odds_changed']))
        if p['bet_type'][0] != p['bet_type'][1]:
            parts.append(f"串型 {p['bet_type'][0]}→{p['bet_type'][1]}")
        if p['n_bets'][0] != p['n_bets'][1]:
            parts.append(f"注数 {p['n_bets'][0]}→{p['n_bets'][1]}")
        if p['stake'][0] != p['stake'][1]:
            parts.append(f"注额 {p['stake'][0]}→{p['stake'][1]}")
        if _odds_key(p['total_odds'][0]) != _odds_key(p['total_odds'][1]):
            parts.append(f"总赔率 {p['total_odds'][0]}→{p['total_odds'][1]}")
        print(f"  [{slot}] " + '; '.join(parts))
    if not any(p['status'] != 'same' for p in res['tickets']['pairs']):
        print('  两票单结构完全一致')


def cmd_archive(args):
    conn = sa.connect()
    try:
        paths = list(args.files)
        if args.all:
            paths += sorted(glob.glob(os.path.join(ROOT, 'predictions', 'pred_*.json')))
        if args.include_versions:
            paths += sorted(glob.glob(os.path.join(ROOT, 'predictions', 'archive', 'versions',
                                                   'pred_*.json')))
        paths = list(dict.fromkeys(paths))
        if not paths:
            print('未指定预测文件 (可加 --all)')
            return 1
        for p in paths:
            try:
                r = sa.archive_pred_file(p, label=args.label,
                                         stars_caliber=args.caliber)
            except Exception as e:
                print(f"  ⚠️ {os.path.basename(p)} 归档失败: {e}")
                continue
            if r.get('skipped'):
                print(f"  跳过(无results, 不可回溯) {os.path.basename(p)}")
                continue
            tag = '已存在(复用)' if r['reused'] else '新增'
            b = r.get('binding')
            extra = ''
            if b and 'error' not in b:
                extra = (f" | 冻结生产行 {b['bound']}/{b['markets']}"
                         f" (已覆盖 {b['db_overwritten']} / 异时点 {b['other_batch']}"
                         f" / 无行 {b['no_db_row']})")
            print(f"  {tag} {os.path.basename(p)} -> {r['run_id']} "
                  f"星级 {r['star_rows']} 行 / 票单 {r['ticket_rows']} 张"
                  f" | ticket_caliber={r.get('ticket_caliber')}"
                  + extra + (f" | {r['note']}" if r['note'] else ''))
        return 0
    finally:
        conn.close()


def cmd_runs(args):
    rows = sa.list_runs(limit=args.limit)
    if not rows:
        print('尚无已归档运行')
        return 0
    for r in rows:
        print(f"{r['run_id']} | {r['created_at']} | {os.path.basename(r['source_path'] or '-')}"
              f" | {r['match_count']}场 | caliber={r.get('stars_caliber') or 'unknown'}"
              f" | ticket={r.get('ticket_caliber') or 'unknown'}"
              f" | label={r['label']} | {r['engine_version']}"
              + (f" | {r['note']}" if r['note'] else ''))
    return 0


def cmd_bind(args):
    conn = sa.connect()
    try:
        tokens = set(args.runs) if args.runs else None
        out = sa.bind_existing_runs(conn, tokens)
        if not out:
            print('无可绑定运行')
            return 0
        for run_id, name, s in out:
            if 'error' in s:
                print(f"  {run_id} {name or '-'}: 未绑定 ({s['error']})")
                continue
            print(f"  {run_id} {name}: 冻结 {s['bound']}/{s['markets']} 市场行 "
                  f"(已被覆盖 {s['db_overwritten']} / 异时点 {s['other_batch']} "
                  f"/ 无行 {s['no_db_row']})")
        return 0
    finally:
        conn.close()


def cmd_diff(args):
    conn = sa.connect()
    try:
        a, err = sa.resolve_run(conn, args.run_a)
        if not a:
            print(f"A: {err}")
            return 1
        b, err = sa.resolve_run(conn, args.run_b)
        if not b:
            print(f"B: {err}")
            return 1
        res = sa.diff_runs(conn, a, b, caliber=args.caliber)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=1))
        else:
            _print_diff(res)
        return 0
    finally:
        conn.close()


def cmd_coverage(args):
    conn = sa.connect()
    try:
        rep = sa.coverage(conn)
    finally:
        conn.close()
    pf, vf = rep['pred_files'], rep['version_files']
    print('=== 归档覆盖（回溯能力）===')
    print(f"主预测文件: 共 {pf['total']}，已归档 {len(pf['archived'])}，"
          f"无results/不可回溯 {len(pf['no_results'])}，未归档 {len(pf['unarchived'])}")
    for p in pf['no_results']:
        print(f"  不可回溯(无results): {os.path.basename(p)}")
    for p in pf['unarchived']:
        print(f"  未归档(可补): {os.path.basename(p)}")
    print(f"归档版本文件: 共 {vf['total']}，"
          f"仅元数据/不可回溯 {len(vf['no_results'])}，已归档 {len(vf['archived'])}，"
          f"未归档 {len(vf['unarchived'])}")
    print(f"已结算快照行: {rep['settled_rows']}，未被任何归档运行覆盖: {rep['uncovered_rows']}"
          f"（其中回填行 {rep['uncovered_backfill']}，无预测文件来源，不可从文件回溯）")
    if rep['uncovered_by_date']:
        print('  按比赛日:', rep['uncovered_by_date'])
        for d, k, m in rep['uncovered_samples']:
            print(f"    缺: {d} {k} {m}")
    print('星级缺失分布（NULL 行 / 总行，HAD/HHAD 之外的 NULL 是生产口径本身无星级）:')
    for market, s in sorted(rep['star_null_stats'].items()):
        print(f"  {market}: {s['null']}/{s['total']}")
    return 0


def main():
    ap = argparse.ArgumentParser(description='星级/票单快照归档与 diff')
    sub = ap.add_subparsers(dest='cmd', required=True)

    p_arc = sub.add_parser('archive', help='归档预测运行的星级与票单结构')
    p_arc.add_argument('files', nargs='*')
    p_arc.add_argument('--all', action='store_true', help='归档 predictions/pred_*.json 全部')
    p_arc.add_argument('--include-versions', action='store_true', help='同时归档 archive/versions')
    p_arc.add_argument('--label', help='变体标签 (如 baseline / draw-cover)')
    p_arc.add_argument('--caliber', choices=('pre_swot', 'post_swot'), default='post_swot',
                       help='归档星级口径: 正常预测文件已过 SWOT 融合 → post_swot (默认); '
                            '融合前文件 → pre_swot')
    p_arc.set_defaults(func=cmd_archive)

    p_runs = sub.add_parser('runs', help='列出已归档运行')
    p_runs.add_argument('--limit', type=int, default=30)
    p_runs.set_defaults(func=cmd_runs)

    p_diff = sub.add_parser('diff', help='两次运行/两个变体的星级与票单 diff')
    p_diff.add_argument('run_a')
    p_diff.add_argument('run_b')
    p_diff.add_argument('--caliber',
                        choices=('pre_swot', 'post_swot', 'pred', 'file'),
                        default='pre_swot',
                        help='星级口径 (与库内 stars_caliber 同名): '
                             'pre_swot=预测时点冻结行(SWOT前, 默认, 别名 pred); '
                             'post_swot=归档文件conf(SWOT后, 别名 file)')
    p_diff.add_argument('--json', action='store_true')
    p_diff.set_defaults(func=cmd_diff)

    p_cov = sub.add_parser('coverage', help='哪些批次无法回溯 (无星级快照)')
    p_cov.set_defaults(func=cmd_coverage)

    p_bind = sub.add_parser('bind', help='把各批次当时的 pred_snapshots 生产行冻结到归档')
    p_bind.add_argument('runs', nargs='*', help='run_id 前缀, 省略=全部')
    p_bind.set_defaults(func=cmd_bind)

    args = ap.parse_args()
    sys.exit(args.func(args))


if __name__ == '__main__':
    main()
