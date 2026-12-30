# -*- coding: utf-8 -*-
"""离线标定: 赛程密度(休息天数/14天场次)对进球的影响 — 含联赛内子样本

口径 (与 qiumiwu_fetch.compute_schedule_density 的展示字段对应):
  1. 样本: historical_odds.db 全部完场, 但要求 该联赛已有 >=100 场、两队各已有 >=5 场
     (预热期剔除), 每队每场计一条记录 (队次口径)。
  2. 期望进球: 用滚动近 10 场的队均进/失球, 按当季联赛均值做基准的简易攻防相乘模型
         e_h = base_h * (team_gf_h / lg_gf) * (team_ga_a / lg_ga)
         e_a = base_a * (team_gf_a / lg_gf) * (team_ga_h / lg_ga)
     只使用本场之前的比赛, 无未来信息。
  3. 残差: residual = (实际进球 - e_gf), 再减去该队在所有可评估场次上的残差均值
     (队内固定效应去均值), 消除球队自身水平差异。
  4. rest = 本场日期 - 该队上一场日期(仅库内赛事); n14 = 近 14 天内该队场次。
     注意: 杯赛/未被库覆盖的赛事不计入, 会让部分球队的 rest 被高估。
  5. 分桶: rest <=3/4/5/6/>=7 天; n14 = 0/1/2/>=3 场。样本 <120 不报。
  6. 输出: 聚合比 (sum 实际 / sum 期望) 与 去均值残差 ± SE (单位=球/队/场)。
"""
import os, sqlite3
from collections import defaultdict, deque
from datetime import date
from storage.sqlite import connect as _db_connect
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(ROOT, 'predictions', 'historical_odds.db')
c = _db_connect(DB, read_only=True)
rows = c.execute("""SELECT match_date, league, home_team, away_team, home_score, away_score
                    FROM historical_matches
                    WHERE is_result=1 AND home_score IS NOT NULL
                    ORDER BY match_date, id""").fetchall()

def d(s): return date.fromisoformat(s)

team_gf = defaultdict(lambda: deque(maxlen=10))
team_ga = defaultdict(lambda: deque(maxlen=10))
team_dates = defaultdict(list)
lgavg = defaultdict(lambda: [0.0, 0.0, 0])
recs = []   # rest, n14, gf, e_gf, ga, e_a, team, league
for md, lg, ht, at, hs, as_ in rows:
    b = lgavg[lg]
    if b[2] >= 100 and len(team_gf[ht]) >= 5 and len(team_gf[at]) >= 5:
        base_h, base_a = b[0] / b[2], b[1] / b[2]
        lg_gf = lg_ga = (base_h + base_a) / 2
        e_h = base_h * (sum(team_gf[ht]) / len(team_gf[ht]) / lg_gf) \
                    * (sum(team_ga[at]) / len(team_ga[at]) / lg_ga)
        e_a = base_a * (sum(team_gf[at]) / len(team_gf[at]) / lg_gf) \
                    * (sum(team_ga[ht]) / len(team_ga[ht]) / lg_ga)
        for team, e_gf, gf, ga in ((ht, e_h, hs, as_), (at, e_a, as_, hs)):
            ds = team_dates[team]
            if not ds:
                continue
            cur = d(md)
            rest = (cur - ds[-1]).days
            n14 = sum(1 for x in ds if 0 < (cur - x).days <= 14)
            if e_gf > 0.2:
                recs.append((rest, n14, gf, e_gf, ga, e_a, team, lg))
    b[0] += hs; b[1] += as_; b[2] += 1
    for team, gf, ga in ((ht, hs, as_), (at, as_, hs)):
        team_gf[team].append(gf); team_ga[team].append(ga)
        team_dates[team].append(d(md))
        team_dates[team] = team_dates[team][-20:]

print('可评估队次', len(recs))
_tm = defaultdict(list)
for r in recs:
    _tm[r[6]].append(r[2] - r[3])
_tmean = {t: sum(v) / len(v) for t, v in _tm.items()}

def report(title, data, buckets):
    print(f'\n{title}')
    for label, cond in buckets:
        seg = [r for r in data if cond(r)]
        if len(seg) < 120:
            print(f'  {label}: n={len(seg)} 样本不足'); continue
        for gi, ei, tag in ((2, 3, '进球'), (4, 5, '失球')):
            sg, se = sum(r[gi] for r in seg), sum(r[ei] for r in seg)
            dem = sum((r[gi] - r[ei]) - _tmean[r[6]] for r in seg) / len(seg)
            sd = (sum(((r[gi] - r[ei]) - _tmean[r[6]] - dem) ** 2 for r in seg) / len(seg)) ** 0.5
            print(f'  {label} {tag}: n={len(seg)} 聚合比 {sg/se:.4f} 去均值 {dem:+.4f}±{sd/len(seg)**0.5:.4f}')

rest_b = [('≤3天', lambda r: r[0] <= 3), ('4天', lambda r: r[0] == 4),
          ('5天', lambda r: r[0] == 5), ('6天', lambda r: r[0] == 6),
          ('≥7天', lambda r: r[0] >= 7)]
cong_b = [('14天0场', lambda r: r[1] == 0), ('14天1场', lambda r: r[1] == 1),
          ('14天2场', lambda r: r[1] == 2), ('14天≥3场', lambda r: r[1] >= 3)]
report('全样本 休息天数', recs, rest_b)
report('全样本 14天密度', recs, cong_b)

DENSE = ('英超', '英冠', '西甲', '意甲', '德甲', '法甲')
sub = [r for r in recs if r[7] in DENSE]
print(f'\n六大联赛队次 {len(sub)}')
report('六大联赛 休息天数', sub, rest_b)
report('六大联赛 14天密度', sub, cong_b)
