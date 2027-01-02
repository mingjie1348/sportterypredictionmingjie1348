#!/usr/bin/env python3
"""数据健康自检 — 只读

输出各数据表的覆盖终点、滞后天数、缺失行数, 并在滞后超阈值时告警。
用于每次会话开始时确认数据新鲜度, 不修改任何库。

用法: python scripts/data_health.py [--lag-warn 3]
"""
import argparse
import glob
import os
import re
import sys
from datetime import date, datetime
from storage.sqlite import connect_uri

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
PD = os.path.join(ROOT, 'predictions')


def ro(name):
    return connect_uri('file:%s?mode=ro' % os.path.join(PD, name).replace('\\', '/'))


def _d(s):
    s = str(s or '')[:10]
    try:
        return datetime.strptime(s, '%Y-%m-%d').date()
    except ValueError:
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--lag-warn', type=int, default=3, help='滞后超过该天数告警')
    args = ap.parse_args()
    today = date.today()
    rows = []

    H = ro('historical_odds.db')
    hm_n, hm_hi = H.execute('SELECT count(1), max(match_date) FROM historical_matches').fetchone()
    rows.append(('historical_matches', hm_n, hm_hi))
    for t in ('team_rolling_stats', 'team_elo_history'):
        n, hi = H.execute('SELECT count(1), max(match_date) FROM %s' % t).fetchone()
        rows.append((t, n, hi))
    xg_n, xg_hi, xg_src = H.execute(
        'SELECT count(1), max(match_date), group_concat(DISTINCT source) FROM team_xg').fetchone()
    rows.append(('team_xg', xg_n, xg_hi))
    H.close()

    # 已退役旧赛果库的冻结归档: 只读 Parquet 湖仓
    from storage.lake.full_query import FullLakeReader
    with FullLakeReader() as lake:
        m_n, m_hi = lake.query_one(
            'SELECT count(1), max(matchDate) FROM sporttery_history__matches')
        rows.append(('sporttery_matches', m_n, m_hi))
        recent = lake.query_one(
            'SELECT count(1) FROM sporttery_history__matches '
            'WHERE TRY_CAST(matchDate AS DATE) >= date(?) - INTERVAL 14 DAY',
            (str(today),))[0]
        no_score = lake.query_one(
            "SELECT count(1) FROM sporttery_history__matches "
            "WHERE TRY_CAST(matchDate AS DATE) >= date(?) - INTERVAL 14 DAY "
            "AND (score IS NULL OR score='')", (str(today),))[0]
        pool = dict(lake.query_tuples(
            'SELECT pool, count(1) FROM sporttery_history__odds GROUP BY pool'))

    R = ro('regression.db')
    v_n, v_lo, v_hi = R.execute('SELECT count(1), min(match_date), max(match_date) FROM verify_history').fetchone()
    rows.append(('verify_history', v_n, v_hi))
    R.close()

    B = ro('hhad_backtest.db')
    h_total, h_final, h_hi = B.execute(
        'SELECT count(1), sum(CASE WHEN p_final IS NOT NULL THEN 1 ELSE 0 END), max(match_date) '
        'FROM hhad_snapshots').fetchone()
    rows.append(('hhad_snapshots(final)', h_final or 0, h_hi))
    B.close()

    print('%s  数据健康自检  (滞后阈值 %d 天)' % (datetime.now().strftime('%Y-%m-%d %H:%M'), args.lag_warn))
    print('%-24s %8s  %-12s %6s' % ('表', '行数', '覆盖终点', '滞后'))
    warn = []
    # sporttery_matches 只是预测留档表(仅记录被预测过的场次), 赛果以 verify_history 为准,
    # team_xg 依赖 football-data.co.uk 的赛季 CSV(周更), 滞后随数据源节奏走,
    # 两者滞后都不代表数据故障, 只做展示不计入告警
    INFORMATIONAL = {'sporttery_matches', 'team_xg'}
    for name, n, hi in rows:
        d = _d(hi)
        lag = (today - d).days if d else None
        flag = ''
        if lag is None:
            flag = '  ! 无日期'
            warn.append(name)
        elif lag > args.lag_warn:
            flag = '  ⚠️ 滞后 %d 天' % lag
            if name not in INFORMATIONAL:
                warn.append(name)
        print('%-24s %8d  %-12s %6s%s' % (name, n, hi or '-', '-' if lag is None else lag, flag))

    print('\n近 14 天: sporttery_matches %d 场, 其中无比分 %d 场' % (recent, no_score))
    print('赔率池: ' + '  '.join('%s=%d' % (k, v) for k, v in sorted(pool.items())))
    gap = pool.get('HHAD', 0) - pool.get('HAD', 0)
    if gap > 0:
        print('  ⚠️ HAD 比 HHAD 少 %d 行 (赔率入池不均)' % gap)
    if no_score > 0:
        print('  ⚠️ 存在未结算场次, 可跑 v215_verify.py 或 scripts/settle_predictions.py 补结算')

    print('\nhhad_snapshots: 共 %d 行, 其中含最终概率 %d 行' % (h_total, h_final or 0))
    print('verify_history: %d 行 (%s ~ %s)' % (v_n, v_lo, v_hi))

    fs = glob.glob(os.path.join(PD, 'pred_*.json'))
    dates = sorted({m.group(1) for f in fs if (m := re.search(r'pred_(\d{8})', os.path.basename(f)))})
    print('pred_*.json: %d 个文件, 批次 %s ~ %s' % (len(fs), dates[0] if dates else '-', dates[-1] if dates else '-'))

    if warn:
        print('\n⚠️ 需关注: %s' % ', '.join(warn))
    else:
        print('\n✅ 全部数据表滞后在阈值内')
    return 0


if __name__ == '__main__':
    sys.exit(main())
