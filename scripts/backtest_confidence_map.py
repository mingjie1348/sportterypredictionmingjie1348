"""置信度标定映射的样本外复核

背景
----
engine/confidence.py 的 `calibrate_hit_rate` 原实现对 HAD 概率 p>=0.60 乘 0.66,
使 star 分档非单调 (p=0.58→4.5★, p=0.60→3.5★, p=0.75→3.5★), 高概率腿在选场时
反而被降级。本脚本用 historical_odds.db 的收盘赔率离线复核该问题, 并给出
"现状映射 vs 单调恒等映射" 在日度选场 (按星级取 top-k) 上的样本外差异。

口径
----
- 概率来源: 优先 predictions/pred_snapshots.db 里落盘的生产模型概率 (HAD/HHAD 最终
  融合概率, 由预测链 prob_state 写入); 该库无对应场次时回退到 historical_odds.db
  的收盘赔率 shin 去水概率。两者按 (比赛日, 场次编号) 对齐, 输出两类的样本数,
  并在第 6 节给出同一批场次上"模型 argmax vs 市场 argmax"的命中对照。
- 结果口径: HAD 按 主胜/平/客胜; HHAD 按 (主分-客分+让球数) >0/=0/<0。
- 选场模拟: 每个比赛日把当日全部可推荐场次按星级排序取 top-k, 只统计 >=2★ 的场次。
- 恒等映射: 与保序 (PAVA) 拟合表在三个年份上表现并列, 取恒等以避免过拟合。
- 星级口径: 本脚本不读 pred_snapshots.stars, 而是用"概率 + 命中率映射"复算星级,
  等价于 SWOT 融合前口径 (pre_swot)。若同一场改用 SWOT 后星级, 需另行标注,
  不得与本脚本结果拼接比较。
- 概率口径: load_model_probs 同时返回 probs_caliber (与 stars_caliber 独立标注);
  历史生产行为 pre_swot, BACKFILL 行为 unknown。本脚本保持既有取数范围不过滤,
  需要口径纯净样本时调用方应先按 probs_caliber='pre_swot' 过滤。

用法
----
    python scripts/backtest_confidence_map.py
    python scripts/backtest_confidence_map.py --db predictions/historical_odds.db --topk 1,2,3
    python scripts/backtest_confidence_map.py --snap-db predictions/pred_snapshots.db

只读: 不写入任何数据库或文件。
"""
import argparse
import os
import random
import sys
from collections import defaultdict

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from engine.math import shin_method  # noqa: E402
from engine.confidence import hit_rate_to_score, calibrate_hhad_hit_rate  # noqa: E402
from storage.sqlite import connect_uri


def calibrate_hit_rate_old(p):
    """改造前的映射 (仅用于对照, 保留原实现)"""
    if p >= 0.60:
        return p * 0.66
    if p >= 0.50:
        return p * 1.00
    if p >= 0.40:
        return p * 1.15
    return p * 1.30


def calibrate_hit_rate_new(p):
    """改造后: 单调恒等"""
    return max(0.0, min(1.0, p))


def load_records(db_path):
    conn = connect_uri('file:%s?mode=ro' % db_path.replace('\\', '/'))
    last = {}
    for otype, mid, _seq, h, d, a, gl in conn.execute(
        "SELECT odds_type, match_db_id, seq, h, d, a, goal_line FROM odds_change_history "
        "WHERE odds_type IN ('had','hhad') ORDER BY match_db_id, odds_type, seq"
    ):
        last[(mid, otype)] = (h, d, a, gl)
    recs = []
    for mid, d, lg, hs, as_, gl0, mk in conn.execute(
        "SELECT id, match_date, league, home_score, away_score, sp_goal_line, sp_match_num "
        "FROM historical_matches WHERE home_score IS NOT NULL ORDER BY match_date"
    ):
        th = last.get((mid, 'had'))
        thh = last.get((mid, 'hhad'))
        if not th or not thh or not th[0] or not thh[0]:
            continue
        try:
            ph = shin_method([float(th[0]), float(th[1]), float(th[2])])
            pa = shin_method([float(thh[0]), float(thh[1]), float(thh[2])])
        except Exception:
            continue
        if not ph or not pa:
            continue
        gl = thh[3] if thh[3] is not None else gl0
        try:
            gl = float(gl)
        except (TypeError, ValueError):
            continue
        ai_had = 0 if hs > as_ else (1 if hs == as_ else 2)
        diff = (hs - as_) + gl
        ai_hhad = 0 if diff > 1e-9 else (1 if abs(diff) <= 1e-9 else 2)
        i_had = ph.index(max(ph))
        i_hhad = pa.index(max(pa))
        recs.append({
            'd': d, 'lg': lg, 'mk': mk, 'src': 'market',
            'ai_had': ai_had, 'ai_hhad': ai_hhad,
            'p_had': ph, 'p_hhad': pa,
            'hit_had': int(i_had == ai_had),
            'hit_hhad': int(i_hhad == ai_hhad),
            'pmax_had': max(ph), 'pmax_hhad': max(pa),
        })
    conn.close()
    return recs


def overlay_model_probs(recs, snap_db):
    """用 pred_snapshots.db 落盘的生产模型概率替换对应场次的概率

    对齐键 (match_date, 场次编号): 与历史库 sp_match_num 同口径。
    只在模型 HAD/HHAD 概率齐备时替换; 命中按模型 argmax 重算 (与市场口径一致)。
    返回替换的场次数; 同时把市场原概率留作第 6 节对照。
    """
    if not snap_db or not os.path.exists(snap_db):
        return 0
    sys.path.insert(0, ROOT)
    from data.pred_log import load_model_probs  # noqa: E402

    idx = {(r['d'], r['mk']): r for r in recs if r.get('mk')}
    n = 0
    for s in load_model_probs(path=snap_db):
        r = idx.get((s.get('match_date'), s.get('match_key')))
        if not r or s.get('home_score') is None or s.get('away_score') is None:
            continue
        mh = s['probs'].get('HAD') or {}
        mhh = s['probs'].get('HHAD') or {}
        ph = [mh.get(k) for k in ('胜', '平', '负')]
        phh = [mhh.get(k) for k in ('让胜', '让平', '让负')]
        if any(v is None for v in ph + phh):
            continue
        if sum(ph) <= 0 or sum(phh) <= 0:
            continue
        r['mkt_p_had'], r['mkt_p_hhad'] = r['p_had'], r['p_hhad']
        r['mkt_pmax_had'], r['mkt_pmax_hhad'] = r['pmax_had'], r['pmax_hhad']
        r['mkt_hit_had'], r['mkt_hit_hhad'] = r['hit_had'], r['hit_hhad']
        r['p_had'], r['p_hhad'] = ph, phh
        r['pmax_had'], r['pmax_hhad'] = max(ph), max(phh)
        r['hit_had'] = int(ph.index(max(ph)) == r['ai_had'])
        r['hit_hhad'] = int(phh.index(max(phh)) == r['ai_hhad'])
        r['src'] = 'model'
        n += 1
    return n


def band_table(recs, pk, hk, edges):
    out = []
    for b0, b1 in zip(edges[:-1], edges[1:]):
        sub = [r for r in recs if b0 <= r[pk] < b1]
        if sub:
            out.append((b0, b1, len(sub), sum(r[hk] for r in sub) / len(sub)))
    return out


def stars_for(r, had_cal):
    """primary_bet 口径: 取 HAD/HHAD 中概率更高的那条腿, 用各自曲线算星级"""
    if r['pmax_hhad'] >= r['pmax_had']:
        return hit_rate_to_score(calibrate_hhad_hit_rate(r['pmax_hhad'])), r['hit_hhad']
    return hit_rate_to_score(had_cal(r['pmax_had'])), r['hit_had']


def daily_topk(recs, k, had_cal):
    by_day = defaultdict(list)
    for r in recs:
        by_day[r['d']].append(r)
    hits, n = 0, 0
    for _d, lst in by_day.items():
        ranked = sorted(lst, key=lambda r: (-stars_for(r, had_cal)[0], -max(r['pmax_had'], r['pmax_hhad'])))[:k]
        for r in ranked:
            s, hit = stars_for(r, had_cal)
            if s >= 2.0:
                n += 1
                hits += hit
    return hits, n


def boot_delta(a, b, B=1000, seed=42):
    """配对 bootstrap: 命中率差 a-b 的 95% 区间"""
    rnd = random.Random(seed)
    n = len(a)
    diffs = []
    for _ in range(B):
        sa = sb = 0
        for _ in range(n):
            i = rnd.randrange(n)
            sa += a[i]
            sb += b[i]
        diffs.append((sa - sb) / n)
    diffs.sort()
    return diffs[int(0.025 * B)], diffs[int(0.975 * B) - 1]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--db', default=os.path.join(ROOT, 'predictions', 'historical_odds.db'))
    ap.add_argument('--snap-db',
                    default=os.path.join(ROOT, 'predictions', 'pred_snapshots.db'))
    ap.add_argument('--train-end', default='2026-01-01')
    ap.add_argument('--topk', default='1,2,3')
    args = ap.parse_args()

    recs = load_records(args.db)
    n_model = overlay_model_probs(recs, args.snap_db)
    train = [r for r in recs if r['d'] < args.train_end]
    print('样本 %d 场 | 训练(<%s) %d 场' % (len(recs), args.train_end, len(train)))
    print('概率来源: 生产模型 %d 场 / 市场 shin %d 场' % (n_model, len(recs) - n_model))

    print('\n=== 1. 基准 (argmax, 混合来源) ===')
    print('  HAD  %d/%d = %.2f%%' % (sum(r['hit_had'] for r in recs), len(recs),
                                     sum(r['hit_had'] for r in recs) / len(recs) * 100))
    print('  HHAD %d/%d = %.2f%%' % (sum(r['hit_hhad'] for r in recs), len(recs),
                                     sum(r['hit_hhad'] for r in recs) / len(recs) * 100))

    edges = [0.30, 0.35, 0.40, 0.45, 0.50, 0.55, 0.60, 0.65, 0.70, 0.80, 1.01]
    print('\n=== 2. 概率分档 → 实际命中 (全库) ===')
    had_b = band_table(recs, 'pmax_had', 'hit_had', edges)
    hhad_b = band_table(recs, 'pmax_hhad', 'hit_hhad', edges)
    print('  %-14s %16s %16s' % ('p 区间', 'HAD', 'HHAD'))
    hd = {round(b[0], 2): b for b in had_b}
    hh = {round(b[0], 2): b for b in hhad_b}
    for k in sorted(set(hd) | set(hh)):
        a = hd.get(k)
        b = hh.get(k)
        fa = '%5.1f%% (n=%d)' % (a[3] * 100, a[2]) if a else '      —      '
        fb = '%5.1f%% (n=%d)' % (b[3] * 100, b[2]) if b else '      —      '
        print('  [%.2f,%.2f) %16s %16s' % (k, k + 0.05, fa, fb))

    print('\n=== 3. HAD 映射单调性 (现状 vs 恒等) ===')
    print('  %-7s %-16s %-16s' % ('p', '现状(×0.66)', '恒等'))
    for p in (0.40, 0.45, 0.50, 0.55, 0.58, 0.60, 0.62, 0.65, 0.70, 0.75, 0.80):
        o = calibrate_hit_rate_old(p)
        n = calibrate_hit_rate_new(p)
        print('  %.2f    %.3f → %.1f★     %.3f → %.1f★' % (
            p, o, hit_rate_to_score(o), n, hit_rate_to_score(n)))

    print('\n=== 4. 日度选场 top-k 命中 (按星级排序) ===')
    ks = [int(x) for x in args.topk.split(',')]
    splits = [('2024', '2024-01-01', '2025-01-01'),
              ('2025', '2025-01-01', '2026-01-01'),
              ('2026', '2026-01-01', '9999')]
    for name, lo, hi in splits:
        part = [r for r in recs if lo <= r['d'] < hi]
        if not part:
            continue
        print('  [%s] %d 场 / %d 天' % (name, len(part), len(set(r['d'] for r in part))))
        print('    %-4s %-12s %-12s %s' % ('k', '现状', '恒等', 'Δ'))
        for k in ks:
            ho, no = daily_topk(part, k, calibrate_hit_rate_old)
            hn, nn = daily_topk(part, k, calibrate_hit_rate_new)
            print('    %-4d %5.2f%%(n=%d) %5.2f%%(n=%d) %+6.2fpp' % (
                k, ho / max(1, no) * 100, no, hn / max(1, nn) * 100, nn,
                (hn / max(1, nn) - ho / max(1, no)) * 100))

    # 配对 bootstrap: 按"比赛日"为单位, 比较当日 top-k 命中率的差 (恒等 - 现状)
    part = [r for r in recs if r['d'] >= '2026-01-01']
    by_day = defaultdict(list)
    for r in part:
        by_day[r['d']].append(r)
    print('\n=== 5. 2026 日度配对 bootstrap (恒等 - 现状, B=1000) ===')
    for k in ks:
        da, db = [], []
        for _d, lst in by_day.items():
            rank_n = sorted(lst, key=lambda r: (-stars_for(r, calibrate_hit_rate_new)[0],
                                               -max(r['pmax_had'], r['pmax_hhad'])))[:k]
            rank_o = sorted(lst, key=lambda r: (-stars_for(r, calibrate_hit_rate_old)[0],
                                               -max(r['pmax_had'], r['pmax_hhad'])))[:k]
            hn = [stars_for(r, calibrate_hit_rate_new)[1] for r in rank_n if stars_for(r, calibrate_hit_rate_new)[0] >= 2.0]
            ho = [stars_for(r, calibrate_hit_rate_old)[1] for r in rank_o if stars_for(r, calibrate_hit_rate_old)[0] >= 2.0]
            if hn and ho:
                da.append(sum(hn) / len(hn))
                db.append(sum(ho) / len(ho))
        if not da:
            print('  top%d  无可用样本' % k)
            continue
        lo, hi = boot_delta(da, db)
        print('  top%d  Δ=%+.2fpp  95%%CI[%+.2f, %+.2f]  天数=%d' % (
            k, (sum(da) / len(da) - sum(db) / len(db)) * 100, lo * 100, hi * 100, len(da)))

    # 同一批场次: 生产模型 argmax vs 市场 argmax (只统计落盘模型概率齐备的场次)
    model_recs = [r for r in recs if r.get('src') == 'model']
    print('\n=== 6. 同场次 模型 vs 市场 argmax ===')
    if not model_recs:
        print('  无落盘模型概率样本 (先跑预测, 让 pred_snapshots.db 积累并结算)')
        return
    n = len(model_recs)
    print('  n=%d 场%s' % (n, ' (不足 30 场, 仅作方向性参考)' if n < 30 else ''))
    for label, hk, mhk in (('HAD', 'hit_had', 'mkt_hit_had'),
                           ('HHAD', 'hit_hhad', 'mkt_hit_hhad')):
        mh = sum(r[hk] for r in model_recs) / n * 100
        kh = sum(r[mhk] for r in model_recs) / n * 100
        print('  %-4s 模型 %5.1f%% / 市场 %5.1f%% / Δ%+.1fpp' % (label, mh, kh, mh - kh))


if __name__ == '__main__':
    main()
