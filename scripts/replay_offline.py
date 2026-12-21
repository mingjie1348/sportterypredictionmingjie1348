#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P1-5 同输入离线重放 CLI (只读落盘数据, 不联网, 不写生产行)

用法:
  python scripts/replay_offline.py selfcheck --file <预测文件> [--rule on|off]
  python scripts/replay_offline.py ab --file <批次文件> [--a on] [--b off]

selfcheck: 用当前生产代码 (apply_draw_coverage + compute_confidence) 在同一批
  落盘输入上重放, 与 pred_snapshots 生产已存行逐字段比较 (概率 / pick / 星级)。
ab: 同一份输入跑规则开/关两个变体, 输出两套星级与票单及差异。

变体赔率只从"同分布同盘口"的另一份落盘快照读取; 取不到保持 None 并标注。

星级/概率口径声明:
  本工具重放的星级 = 当前生产 compute_confidence 在落盘输入上的复算值,
  概率 = 由落盘模型输入重算的分布, 两者都对应 pred_snapshots 的 SWOT 前口径
  STARS_CALIBER_PRE_SWOT。
  比对时星级只接受 DB 行 stars_caliber == pre_swot, 概率只接受
  probs_caliber == pre_swot; 库行为 post_swot/unknown/NULL 一律记"口径缺失",
  不参与一致/不一致判定, 绝不混读 (同一行 stars/probs 口径可能不同)。
"""
import argparse
import glob
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from data import offline_replay as rep  # noqa: E402
from data import snapshot_archive as sa  # noqa: E402
from data.pred_log import _hhad_key, STARS_CALIBER_PRE_SWOT  # noqa: E402
from engine.formatting import format_odds_display  # noqa: E402

# 重放星级口径: 与生产落库同源 (SWOT 融合前), 不是归档文件 conf
REPLAY_STARS_CALIBER = STARS_CALIBER_PRE_SWOT

HAD_DIRS = ('胜', '平', '负')
HHAD_DIRS = ('让胜', '让平', '让负')
_TOL = 1e-9


def _fmt_stars(v):
    return 'NULL' if v is None else f'{v:g}★'


def _odds_key(value):
    return None if value is None else round(float(value), 4)


def _load_db_rows(conn, match_date, match_key):
    cur = conn.execute(
        "SELECT market, probs, pick, pick_p, pick_odds, stars, created_at, engine_version, "
        "stars_caliber, probs_caliber FROM pred_snapshots "
        "WHERE match_date=? AND match_key=?",
        (match_date, match_key))
    out = {}
    for (market, probs, pick, pick_p, pick_odds, stars, created_at, ev,
         caliber, probs_caliber) in cur.fetchall():
        try:
            d = json.loads(probs) if probs else None
        except ValueError:
            d = None
        out[market] = {'probs': d, 'pick': pick, 'pick_p': pick_p, 'pick_odds': pick_odds,
                       'stars': stars, 'stars_caliber': caliber,
                       'probs_caliber': probs_caliber,
                       'created_at': created_at, 'engine_version': ev}
    return out


def _cmp_probs(db_probs, replay_probs, dirs):
    """返回 (ok, 说明)。db 缺失/键缺失/数值不符都明确标注"""
    if not db_probs:
        return None, 'DB无概率'
    vals = [db_probs.get(x) for x in dirs]
    if any(v is None for v in vals):
        return None, 'DB概率缺项'
    diffs = [(dirs[i], vals[i], replay_probs[i]) for i in range(3)
             if abs(float(vals[i]) - float(replay_probs[i])) > _TOL]
    if diffs:
        txt = ', '.join(f'{d}: DB={a:.6f}/重放={b:.6f}' for d, a, b in diffs)
        return False, txt
    return True, ''


def _cmp_pick(db_pick, replay_pick, market):
    if market == 'HHAD':
        a, b = _hhad_key(db_pick), _hhad_key(replay_pick)
    else:
        a, b = db_pick, replay_pick
    if b is None or a is None:
        return None, f'DB={db_pick}/重放={replay_pick}'
    return (a == b), ('' if a == b else f'DB={db_pick}/重放={replay_pick}')


def _cmp_stars(db_stars, replayed):
    if db_stars is None and replayed is None:
        return True, ''  # 双方均无星级 (如 HAD 未开盘), 口径一致
    if db_stars is None or replayed is None:
        return None, f'DB={_fmt_stars(db_stars)}/重放={_fmt_stars(replayed)}'
    return (abs(float(db_stars) - float(replayed)) < 1e-9,
            '' if abs(float(db_stars) - float(replayed)) < 1e-9
            else f'DB={_fmt_stars(db_stars)}/重放={_fmt_stars(replayed)}')


def _locked_to_rows(locked, match_date, match_key):
    """从冻结行取 HAD/HHAD, 统一成 _load_db_rows 的形状 (附绑定状态)"""
    out = {}
    for market in ('HAD', 'HHAD'):
        row = locked.get((match_date or '', match_key, market))
        if not row:
            continue
        out[market] = {
            'probs': row['probs'], 'pick': row['pick'], 'stars': row['stars'],
            'stars_caliber': row.get('stars_caliber'),
            'probs_caliber': row.get('probs_caliber'),
            'pick_p': row['pick_p'], 'pick_odds': row['pick_odds'],
            'created_at': row['row_created_at'], 'bind_status': row['bind_status'],
            'bind_note': row['bind_note'], 'input_sha1': row['input_sha1'],
        }
    return out


def _compare_rows(rows, r, res):
    bad, parts, prob_diff, caliber_na = [], [], [], []
    for market, rp, rs in (('HAD', r['had_probs'], r['had_stars']),
                           ('HHAD', r['hhad_probs'], r['hhad_stars'])):
        db = rows.get(market)
        if not db:
            continue
        # 概率: 只有 DB 口径与重放口径一致才比; 否则显式记口径缺失
        db_pcal = db.get('probs_caliber')
        probs_gap = db.get('probs') is not None and db_pcal != REPLAY_STARS_CALIBER
        if probs_gap:
            p_ok, p_txt = None, None
            caliber_na.append(f"{market}.probs(DB口径={db_pcal or 'NULL'})")
        else:
            p_ok, p_txt = _cmp_probs(db['probs'], rp,
                                     HAD_DIRS if market == 'HAD' else HHAD_DIRS)
        if p_ok is False:
            prob_diff.append(f'{market}.probs {p_txt}')
        k_ok, k_txt = _cmp_pick(db['pick'], r['pick'] if market == 'HHAD'
                                else (res.get('HAD') or {}).get('dir'), market)
        # 星级: 只有 DB 口径与重放口径一致才比; 否则显式记口径缺失, 不当一致/不一致
        db_cal = db.get('stars_caliber')
        caliber_gap = db['stars'] is not None and db_cal != REPLAY_STARS_CALIBER
        if caliber_gap:
            s_ok, s_txt = None, None
            caliber_na.append(f"{market}.stars(DB口径={db_cal or 'NULL'})")
        else:
            s_ok, s_txt = _cmp_stars(db['stars'], rs)
        for name, ok, txt in (('pick', k_ok, k_txt), ('stars', s_ok, s_txt)):
            if ok is False:
                bad.append(f'{market}.{name} {txt}')
        s_mark = ('口径缺失' if caliber_gap
                  else ('—' if (s_ok and db['stars'] is None)
                        else ('✓' if s_ok else ('✗' if s_ok is False else '?'))))
        parts.append(f"{market} probs{'✓' if p_ok else ('✗' if p_ok is False else '?')} "
                     f"pick={'✓' if k_ok else ('✗' if k_ok is False else '?')} "
                     f"stars={s_mark}")
    return bad, parts, prob_diff, caliber_na


def _selfcheck_from_archive(conn, run_id, args):
    """归档输入重放: 不读预测文件, 用 star_inputs 还原输入, 与冻结生产行比对"""
    locked = sa.load_locked_rows(conn, run_id)
    si_map = sa.load_star_inputs(conn, run_id)
    if not si_map:
        print(f"  该批次无 star_inputs 可用; 无法脱离预测文件重放")
        return 1
    print(f"输入来源: 归档 star_inputs (不读预测文件) | 冻结行 "
          f"{sum(1 for v in locked.values() if v['bind_status'] == 'bound')}/{len(locked)}"
          f" | 口径: 重放={REPLAY_STARS_CALIBER} vs 冻结行 "
          f"stars_caliber/probs_caliber")
    pairs = sorted({(md, key) for md, key, _ in si_map} |
                   {(md, key) for md, key, _ in locked})
    n_ok = n_bad = n_unbound = n_cal = 0
    for md, key in pairs:
        si = si_map.get((md, key, 'HAD')) or si_map.get((md, key, 'HHAD'))
        rows = _locked_to_rows(locked, md, key)
        bound = {m: v for m, v in rows.items() if v.get('bind_status') == 'bound'}
        label = f"{md} {key}"
        if not si or not bound:
            n_unbound += 1
            print(f"  UNBOUND {label} | 无归档输入或无冻结生产行")
            continue
        rule = rep.infer_rule_from_inputs(si)
        r = rep.replay_from_star_inputs(si, rule=rule)
        if not r.get('ok'):
            n_unbound += 1
            print(f"  UNBOUND {label} | {r.get('missing')}")
            continue
        bad, parts, prob_diff, caliber_na = _compare_rows(
            bound, r, {'HAD': {'dir': si.get('had_dir')}})
        note = ''
        if 'HHAD变体赔率' in r.get('missing', []):
            note = ' | 变体方向赔率未归档=None'
        if caliber_na:
            note += f" | 口径缺失 {','.join(caliber_na)}"
        if prob_diff or bad:
            n_bad += 1
            print(f"  FAIL {label} | rule={rule} | {' | '.join(parts)}"
                  f" | {'; '.join(prob_diff + bad)}{note}")
        elif caliber_na:
            n_cal += 1
            print(f"  CAL  {label} | rule={rule} | {' | '.join(parts)}{note}")
        else:
            n_ok += 1
            print(f"  ARCH {label} | rule={rule} | {' | '.join(parts)}{note}")
    print(f"汇总: 一致 {n_ok} / 不一致 {n_bad} / 口径缺失不可比 {n_cal}"
          f" / 冻结行缺失 {n_unbound}")
    return 0 if n_bad == 0 else 2


def cmd_selfcheck(args):
    data = rep.load_pred(args.file)
    run_id = sa.run_identity(data, args.file)
    print(f"=== 自检: {os.path.basename(args.file)} | rule={args.rule} "
          f"| saved_at={data.get('saved_at')} | run={run_id} ===")
    conn = sa.connect()
    try:
        if getattr(args, 'from_archive', False):
            return _selfcheck_from_archive(conn, run_id, args)
        locked = sa.load_locked_rows(conn, run_id)
        locked_mode = bool(args.run or args.locked or args.from_archive)
        if locked_mode and not locked:
            print(f"  该批次在 pred_row_archive 无冻结行; 先执行: "
                  f"python scripts/star_ticket_diff.py bind {run_id}")
            return 1
        if locked:
            n_bound = sum(1 for v in locked.values() if v['bind_status'] == 'bound')
            print(f"冻结行: {n_bound}/{len(locked)} 个市场行 bound (来源 pred_row_archive)")
        mode_note = '冻结行' if locked_mode else '当前DB(自动回退冻结行)'
        print(f"比对基准: {mode_note}")
        print(f"口径: 重放={REPLAY_STARS_CALIBER} vs 生产 stars_caliber/probs_caliber; "
              f"口径不符/unknown/NULL 的行记口径缺失, 不参与一致判定")
        n_ok = n_bad = n_norow = n_skip = n_diff_input = n_rule_diff = n_unbound = n_cal = 0
        for key, res in (data.get('results') or {}).items():
            meta = (data.get('meta') or {}).get(key) or {}
            md = meta.get('match_date')
            r = rep.replay_match(res, meta, rule=args.rule)
            label = f"{md} {key} {meta.get('home', '')}-{meta.get('away', '')}"
            if not r['ok']:
                n_skip += 1
                print(f"  跳过 {label}: 输入不足 {r['missing']}")
                continue
            lk = _locked_to_rows(locked, md, key)
            if locked_mode:
                rows = {m: v for m, v in lk.items() if v.get('bind_status') == 'bound'}
            else:
                rows = _load_db_rows(conn, md, key) if md else {}
            src = 'LOCK' if locked_mode else 'DB  '
            if not rows:
                if locked_mode:
                    n_unbound += 1
                    why = '; '.join(sorted({v.get('bind_note') or v.get('bind_status') or '?'
                                            for v in lk.values()})) or '归档时生产行已丢失'
                    print(f"  UNBOUND {label} | 无可用冻结行: {why}")
                else:
                    n_norow += 1
                    print(f"  无DB行 {label}: 重放 HHAD={r['pick']}/{_fmt_stars(r['hhad_stars'])}"
                          f" HAD={_fmt_stars(r['had_stars'])}")
                continue
            fp = sa.input_fingerprint(res)
            fp_bad = [m for m, row in lk.items()
                      if row.get('bind_status') == 'bound' and row.get('input_sha1') != fp]
            if fp_bad:
                n_unbound += 1
                print(f"  INPUT {label} | 冻结行输入指纹不一致 {fp_bad}, 拒绝比对")
                continue
            bad, parts, prob_diff, caliber_na = _compare_rows(rows, r, res)
            db_at = sorted({rows[m]['created_at'] for m in ('HAD', 'HHAD')
                            if m in rows and rows[m]['created_at']})
            if prob_diff:
                if lk:
                    n_unbound += 1
                    st = ','.join(sorted({rows[m].get('bind_status') or '?' for m in rows}))
                    print(f"  DIFF {label} | 输入不同且冻结行不可用 (status={st}), 不可比"
                          f" | DB写入={','.join(db_at) or 'NULL'}")
                else:
                    n_diff_input += 1
                    print(f"  DIFF {label} | 输入不同(DB行已被后续批次覆盖), 且该批次无冻结行"
                          f" | DB写入={','.join(db_at) or 'NULL'}")
                continue
            if bad and not locked_mode and any(t != data.get('saved_at') for t in db_at):
                # 当前DB行来自另一时点/另一规则: 优先用本批次冻结行复核
                if lk and all(v.get('bind_status') == 'bound' for v in lk.values()):
                    lbad, lparts, _lpd, lcal = _compare_rows(lk, r, res)
                    if not lbad and not lcal:
                        n_ok += 1
                        print(f"  LOCK {label} | 当前DB为异时点行, 已用冻结行复核通过"
                              f" | {' | '.join(lparts)}")
                    elif not lbad:
                        n_cal += 1
                        print(f"  LOCK {label} | 冻结行复核: 概率/pick 一致, "
                              f"口径缺失 {','.join(lcal)} | {' | '.join(lparts)}")
                    else:
                        n_bad += 1
                        print(f"  LOCK {label} | 冻结行复核不一致 | {'; '.join(lbad)}")
                    continue
                n_rule_diff += 1
                print(f"  RULE {label} | 生产行来自另一批次({','.join(db_at)} != "
                      f"文件 {data.get('saved_at')}), 且本批次无冻结行, 不可比"
                      f" | {'; '.join(bad)}")
                continue
            if caliber_na and not bad:
                n_cal += 1
                print(f"  CAL  {label} | {' | '.join(parts)}"
                      f" | 写入={','.join(db_at) or 'NULL'}"
                      f" | 口径缺失 {','.join(caliber_na)}")
                continue
            if not bad:
                n_ok += 1
            else:
                n_bad += 1
            print(f"  {src if not bad else 'FAIL'} {label} | {' | '.join(parts)}"
                  f" | 写入={','.join(db_at) or 'NULL'}"
                  + ('' if not bad else ' | ' + '; '.join(bad)))
        print(f"汇总: 一致 {n_ok} / 不一致 {n_bad} / 输入不同不可比 {n_diff_input}"
              f" / 规则不同不可比 {n_rule_diff} / 冻结行缺失 {n_unbound}"
              f" / 口径缺失不可比 {n_cal}"
              f" / 无DB行 {n_norow} / 输入不足跳过 {n_skip}")
        return 0 if n_bad == 0 else 2
    finally:
        conn.close()


def _fmt_pick(r):
    return f"{r['pick']}({r['hhad_idx']})"


def _fmt_ticket(t):
    mem = ' + '.join(f"{m.get('key')}{m.get('option')}{format_odds_display(m.get('odds'))}"
                     for m in t.get('matches') or [])
    return (f"{t.get('bet_type')} {t.get('n_bets')}注 {t.get('stake')}元 "
            f"总赔率{t.get('total_odds')} [{mem}]")


# 变体赔率缺口原因 → 中文说明 (缺失一律 None, 不估算)
_ALT_REASON_DESC = {
    'not_needed': '该规则下无需变体方向 (选中方向即落盘方向)',
    'matched': '已命中同分布同盘口快照',
    'no_same_distribution_snapshot': '无同分布快照 (该批次之后概率已被重算/无同批快照)',
    'same_distribution_but_had_odds_changed': '分布相同但 HAD 主推赔率已刷新',
    'same_distribution_but_handicap_changed': '分布相同但 HHAD 盘口已变化',
    'same_distribution_but_input_rejected': '分布相同但其它输入不一致',
    'same_input_but_direction_odds_not_recorded': '同分布同盘口快照存在, 但该方向赔率未落盘',
}


def _fmt_alt_line(ra, label):
    """输出单场变体赔率归因 (命中给出择优细节; 缺失给出显式原因)"""
    reason = ra.get('alt_reason')
    if reason in (None, 'not_needed'):
        return None
    desc = _ALT_REASON_DESC.get(reason, reason)
    if reason == 'matched':
        src = os.path.basename(ra.get('odds_source') or '')
        delta = ra.get('alt_delta_sec')
        delta_txt = f", Δt={delta:.0f}s" if delta is not None else ', Δt=NULL'
        return (f"  [变体赔率 {label}] 命中 {src} @{ra.get('alt_saved_at')} "
                f"(质量={ra.get('alt_quality')}, 候选={ra.get('alt_candidates')}{delta_txt})")
    return f"  [变体赔率 {label}] 缺口: {reason} → None ({desc})"


def cmd_ab(args):
    data = rep.load_pred(args.file)
    paths = sorted(glob.glob(os.path.join(ROOT, 'predictions', 'pred_*.json')))
    alt_index, alt_diag = rep.build_alt_odds_index(paths, data, with_report=True)
    print(f"=== 同输入 A/B: {os.path.basename(args.file)} | A={args.a} / B={args.b} ===")
    print(f"变体赔率来源: 扫描 {len(paths)} 个落盘预测文件, 同分布同盘口命中 "
          f"{sum(len(v) for v in alt_index.values())} 个方向槽 "
          f"(多候选择优=分布精确优先/距基准saved_at最近; 缺失=None, 不估算)")
    a = rep.replay_batch(data, rule=args.a, alt_index=alt_index, alt_diag=alt_diag)
    b = rep.replay_batch(data, rule=args.b, alt_index=alt_index, alt_diag=alt_diag)

    print(f"\n=== 星级/pick 两套结果 ({len(a['matches'])} 场) ===")
    print(f"{'场次':<18}{'HHAD(A)':<28}{'HHAD(B)':<28}{'HAD星级 A→B'}")
    reason_count = {args.a: {}, args.b: {}}
    for key in a['matches']:
        ra, rb = a['matches'][key], b['matches'].get(key) or {}
        if not ra.get('ok'):
            print(f"{key:<18}跳过: {ra.get('missing')}")
            continue
        pa = (f"{_fmt_pick(ra)} p={ra['pick_p']:.4f} @{ra['pick_odds']} "
              f"{_fmt_stars(ra['hhad_stars'])} [{ra['odds_source'] or 'NA'}]")
        pb = (f"{_fmt_pick(rb)} p={rb['pick_p']:.4f} @{rb['pick_odds']} "
              f"{_fmt_stars(rb['hhad_stars'])} [{rb['odds_source'] or 'NA'}]")
        if ra['had_stars'] == rb['had_stars']:
            hads = _fmt_stars(ra['had_stars'])
        else:
            hads = f"{_fmt_stars(ra['had_stars'])} → {_fmt_stars(rb['had_stars'])}"
        print(f"{key:<18}{pa:<28}{pb:<28}{hads}")
        # 变体赔率: 逐变体输出归因 (命中/缺口均显式标注, 不估算)
        for label, rr in ((args.a, ra), (args.b, rb)):
            reason = rr.get('alt_reason')
            if reason:
                reason_count[label][reason] = reason_count[label].get(reason, 0) + 1
            line = _fmt_alt_line(rr, label)
            if line:
                print(f"{'':<18}{line.strip()}")

    # 缺口归因汇总 (只统计"需要变体赔率"的场次)
    print("\n=== 变体赔率缺口归因 (需要变体的场次) ===")
    for label in (args.a, args.b):
        counts = reason_count[label]
        need = {k: v for k, v in counts.items() if k != 'not_needed'}
        if not need:
            print(f"  [{label}] 无需要变体赔率的场次")
            continue
        seg = ', '.join(f"{k}={v}" for k, v in sorted(need.items()))
        miss = sum(v for k, v in need.items() if k != 'matched')
        print(f"  [{label}] {seg} | 命中 {need.get('matched', 0)} / 缺口 {miss}")

    print(f"\n=== 票单 A ({args.a}) === {len(a['tickets'])} 张")
    for t in a['tickets']:
        print('  ' + _fmt_ticket(t))
    print(f"\n=== 票单 B ({args.b}) === {len(b['tickets'])} 张")
    for t in b['tickets']:
        print('  ' + _fmt_ticket(t))

    print("\n=== 票单差异 (B 相对 A) ===")
    diffs = rep.ticket_diff(a['tickets'], b['tickets'])
    if not diffs:
        print('  两套票单结构完全一致')
    for d in diffs:
        if d['status'] in ('only_a', 'only_b'):
            side = 'A独有' if d['status'] == 'only_a' else 'B独有'
            print(f"  [{d['slot']}] {side}: {d['bet_type'][0] or d['bet_type'][1]}")
            continue
        parts = []
        if d['removed']:
            parts.append('成员出 ' + ', '.join(d['removed']))
        if d['added']:
            parts.append('成员进 ' + ', '.join(d['added']))
        if d.get('member_odds_changed'):
            parts.append('成员赔率 ' + ', '.join(d['member_odds_changed']))
        if d['bet_type'][0] != d['bet_type'][1]:
            parts.append(f"串型 {d['bet_type'][0]}→{d['bet_type'][1]}")
        if d['n_bets'][0] != d['n_bets'][1]:
            parts.append(f"注数 {d['n_bets'][0]}→{d['n_bets'][1]}")
        if d['stake'][0] != d['stake'][1]:
            parts.append(f"注额 {d['stake'][0]}→{d['stake'][1]}")
        if _odds_key(d['total_odds'][0]) != _odds_key(d['total_odds'][1]):
            parts.append(f"总赔率 {d['total_odds'][0]}→{d['total_odds'][1]}")
        print(f"  [{d['slot']}] " + ('; '.join(parts) or '无结构差异'))

    chg = [(k, a['matches'][k], b['matches'][k]) for k in a['matches']
           if a['matches'][k].get('ok') and b['matches'][k].get('ok')
           and (a['matches'][k]['hhad_idx'] != b['matches'][k]['hhad_idx']
                or a['matches'][k]['hhad_stars'] != b['matches'][k]['hhad_stars']
                or a['matches'][k]['had_stars'] != b['matches'][k]['had_stars'])]
    print(f"\n星级/pick 变化场次: {len(chg)} / {sum(1 for x in a['matches'].values() if x.get('ok'))}")
    return 0


def main():
    ap = argparse.ArgumentParser(description='P1-5 同输入离线重放 (只读)')
    sub = ap.add_subparsers(dest='cmd', required=True)

    p_sc = sub.add_parser('selfcheck', help='与生产已存行逐字段比对 (当前DB/批次冻结行)')
    p_sc.add_argument('--file', required=True)
    p_sc.add_argument('--rule', choices=('on', 'off'), default='on')
    p_sc.add_argument('--locked', action='store_true',
                      help='强制使用本批次冻结行 (pred_row_archive), 不读当前DB')
    p_sc.add_argument('--run', help='同 --locked, 显式指定 run_id')
    p_sc.add_argument('--from-archive', action='store_true',
                      help='完全用归档 star_inputs 重放, 不读预测文件输入')
    p_sc.set_defaults(func=cmd_selfcheck)

    p_ab = sub.add_parser('ab', help='同一输入上跑规则开/关两变体')
    p_ab.add_argument('--file', required=True)
    p_ab.add_argument('--a', choices=('on', 'off'), default='on')
    p_ab.add_argument('--b', choices=('on', 'off'), default='off')
    p_ab.set_defaults(func=cmd_ab)

    args = ap.parse_args()
    sys.exit(args.func(args))


if __name__ == '__main__':
    main()
