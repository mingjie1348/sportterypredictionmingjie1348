# -*- coding: utf-8 -*-
"""密度因子样本外 A/B: 2025 拟合 → 2026 验证 (NLL / 期望失球校准)

基线: 滚动近 10 场攻防 × 当季联赛基准的简易泊松模型 (与 calibrate_schedule_density 一致)。
因子: 分桶 失球聚合比 = sum(实际失球)/sum(期望失球), 作用到对手 λ。
对比: 基线 / 全量6桶 / 收缩50% / 仅短休。
结论 (n=2,636 队次): 全量6桶 失球NLL +0.0007 (变差); 收缩50% -0.0001;
仅短休(<=3→0.955, 4-5→0.920) 失球NLL -0.0007、总进球NLL -0.0010,
期望失球 1.443 → 1.413 (实际 1.412)。
"""
import os, sqlite3, math
from collections import defaultdict, deque
from datetime import date
from storage.sqlite import connect as _db_connect

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(ROOT, "predictions", "historical_odds.db")
SIX = ("英超", "英冠", "西甲", "意甲", "德甲", "法甲")
c = _db_connect(DB, read_only=True)
rows = c.execute("""SELECT match_date, league, home_team, away_team, home_score, away_score
                    FROM historical_matches WHERE is_result=1 AND home_score IS NOT NULL
                    ORDER BY match_date, id""").fetchall()
def d(s): return date.fromisoformat(s[:10])
tg_f = defaultdict(lambda: deque(maxlen=10)); tg_a = defaultdict(lambda: deque(maxlen=10))
tdates = defaultdict(list); lgavg = defaultdict(lambda: [0.0, 0.0, 0])
rec = []
for md, lg, ht, at, hs, as_ in rows:
    b = lgavg[lg]
    if lg in SIX and b[2] >= 100 and len(tg_f[ht]) >= 5 and len(tg_f[at]) >= 5:
        bh, ba = b[0] / b[2], b[1] / b[2]
        lgf = lga = (bh + ba) / 2
        e_h = bh * (sum(tg_f[ht]) / len(tg_f[ht]) / lgf) * (sum(tg_a[at]) / len(tg_a[at]) / lga)
        e_a = ba * (sum(tg_f[at]) / len(tg_f[at]) / lgf) * (sum(tg_a[ht]) / len(tg_a[ht]) / lga)
        cur = d(md)
        for team, gf, ga, e_ga, opp_e in ((ht, hs, as_, e_a, e_h), (at, as_, hs, e_h, e_a)):
            ds = tdates[team]
            if not ds:
                continue
            rest = (cur - ds[-1]).days
            n14 = sum(1 for x in ds if 0 < (cur - x).days <= 14)
            rec.append({"y": cur.year, "team": team, "ga": ga, "e_ga": e_ga,
                        "gf": gf, "e_gf": opp_e, "rest": rest, "n14": n14})
    b[0] += hs; b[1] += as_; b[2] += 1
    for team, gf, ga in ((ht, hs, as_), (at, as_, hs)):
        tg_f[team].append(gf); tg_a[team].append(ga)
        tdates[team].append(d(md)); tdates[team] = tdates[team][-20:]

def rb(r):
    if r <= 3: return "<=3"
    if r <= 5: return "4-5"
    if r <= 7: return "6-7"
    if r <= 10: return "8-10"
    if r <= 14: return "11-14"
    return "15-30"

print("按年 失球聚合比 (稳定性):")
for y in (2025, 2026):
    a2 = defaultdict(lambda: [0.0, 0.0])
    for x in rec:
        if x["y"] == y and x["rest"] <= 30:
            v = a2[rb(x["rest"])]; v[0] += x["ga"]; v[1] += x["e_ga"]
    print(f"  {y}: " + "  ".join(f"{k}={v[0]/v[1]:.3f}" for k, v in sorted(a2.items()) if v[1] > 0))

fit = [x for x in rec if x["y"] == 2025 and x["rest"] <= 30]
agg = defaultdict(lambda: [0.0, 0.0])
for x in fit:
    v = agg[rb(x["rest"])]; v[0] += x["ga"]; v[1] += x["e_ga"]
full = {k: v[0] / v[1] for k, v in agg.items()}
shrink = {k: 1.0 + (v - 1.0) * 0.5 for k, v in full.items()}
short = {"<=3": 0.955, "4-5": 0.920}
print("\n2025 拟合因子:", {k: round(v, 3) for k, v in full.items()})

def pois(k, lam): return math.exp(-lam) * lam ** k / math.factorial(k)

def run(name, facmap):
    nll_c = nll_t = 0.0; n = 0; se = sa = 0.0
    for x in rec:
        if x["y"] != 2026:
            continue
        f = facmap.get(rb(x["rest"]), 1.0) if x["rest"] <= 30 else 1.0
        lam_c = x["e_ga"] * f
        nll_c -= math.log(max(pois(x["ga"], lam_c), 1e-12))
        nll_t -= math.log(max(pois(x["ga"] + x["gf"], lam_c + x["e_gf"]), 1e-12))
        se += lam_c; sa += x["ga"]; n += 1
    print(f"{name:8s} n={n} 失球NLL={nll_c/n:.4f} 总进球NLL={nll_t/n:.4f} "
          f"期望失球={se/n:.3f} 实际={sa/n:.3f}")
    return nll_c / n, nll_t / n

b0 = run("基线", {})
b1 = run("全量6桶", full)
b2 = run("收缩50%", shrink)
b3 = run("仅短休", short)
print(f"\n相对基线: 全量6桶 {b1[0]-b0[0]:+.4f}/{b1[1]-b0[1]:+.4f}  "
      f"收缩50% {b2[0]-b0[0]:+.4f}/{b2[1]-b0[1]:+.4f}  仅短休 {b3[0]-b0[0]:+.4f}/{b3[1]-b0[1]:+.4f}")
