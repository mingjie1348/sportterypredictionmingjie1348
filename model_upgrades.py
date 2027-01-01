#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
model_upgrades.py — 预测模型升级工具集 (历史 Ultra 12.0 基线)
================================================
按"命中率第一"原则对七步引擎的逐步升级, 纯标准库实现, 全部可开关可回退。
数据依赖: data/lake/databases/ (Parquet 湖仓, sporttery_history__* 冻结归档只读)
         predictions/regression.db      (验证回归库, 随验证流程积累)
学习类升级样本不足时自动回退到原逻辑, 并在控制台标注 [升级] 状态。

升级清单:
  1  robust_goal_line      盘口基准: 众数→加权中位数 + 初终盘 Kalman 混合
  2  OddsCalibrator        赔率→概率 isotonic 校准器 (PAV, 历史库训练)
  3  glicko2_form          近况评分: 指数衰减→Glicko-2 (含评分不确定性)
  4  h2h_beta_shrink       对赛战绩: 小样本贝塔-二项收缩
  5  dc_ratio_fit          λ 估计: 完整 Dixon-Coles 攻防强度 (比值法IPF+时间衰减)
  6  bp_matrix             比分矩阵: 独立泊松→二元泊松 (共同冲击λ3)
  8  hhad_from_matrix      HHAD 与比分同源: 从统一矩阵求和, 消除多口径漂移
  9  DrawWindowModel       平局窗口: 硬阈值30%→logistic 概率化
  10 ConfidenceCalibrator  置信度: Δ→星级排序代理→ECE isotonic 校准

退役项: 第 7 项 learned_fusion 已于 P1-3 停用 (静态权重 OOS 未通过,
恒用动态 compute_fuse_weights); 开关字段保留在 UPGRADES 中仅为 schema 兼容。
"""

import json
import math
import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

from domain.rules import MIN_SAMPLES
from storage.json_store import atomic_write_json
from verification.db_utils import latest_verified_history_filter
from storage.sqlite import connect as _db_connect

_WORKSPACE = os.environ.get('SPORTTERY_WORKSPACE') or os.path.dirname(os.path.abspath(__file__))
REGRESSION_DB = os.path.join(_WORKSPACE, 'predictions', 'regression.db')
PARAMS_PATH = os.path.join(_WORKSPACE, 'predictions', 'model_upgrades_params.json')
# P-A: DC 强度拟合全量赛果库 (8347场/61联赛, 只读)
HISTORICAL_ODDS_DB = os.path.join(_WORKSPACE, 'predictions', 'historical_odds.db')

# 学习类升级的最小样本量由 domain.rules.MIN_SAMPLES 单点定义 (不足则回退原逻辑)


def _log(msg):
    print(f"  [升级] {msg}")


def _load_params():
    try:
        with open(PARAMS_PATH, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {}


def _save_params(params):
    atomic_write_json(PARAMS_PATH, params, ensure_ascii=False, indent=1)


# ======================================================================
# 升级1: 盘口基准 — 加权中位数 + Kalman 初终盘混合
# ======================================================================
def robust_goal_line(lines, weights=None):
    """盘口列表 → 加权中位数 (替代众数, 对离群盘口稳健)

    lines: [2.25, 2.5, 2.25, ...] 各公司盘口; weights: 公司可信度(缺省等权)
    """
    # 修复: 原实现 `if l` 会误删合法盘口 0.0 (平手盘); 且 weights 短于 lines 时
    # weights[i] 会 IndexError。改为 `is not None` 过滤 + 越界保护。
    vals = sorted(
        (l, (weights[i] if weights and i < len(weights) else 1.0))
        for i, l in enumerate(lines)
        if l is not None
    )
    if not vals:
        return None
    total = sum(w for _, w in vals)
    acc = 0.0
    for v, w in vals:
        acc += w
        if acc >= total / 2:
            return v
    return vals[-1][0]


def kalman_blend_goal_line(gl_init, gl_now, hours_to_kickoff=12.0):
    """初盘(先验) + 即时盘(观测) 的 Kalman 式混合。
    临场盘口信息量更大: 距开赛越近, 观测权重 K 越大 (0.5→0.85)。"""
    if gl_init is None:
        return gl_now
    if gl_now is None:
        return gl_init
    K = min(0.85, max(0.5, 1.0 - hours_to_kickoff / 48.0))
    return round(gl_init + K * (gl_now - gl_init), 2)


# ======================================================================
# 升级2: 赔率→概率 isotonic 校准器 (PAV 算法)
# ======================================================================
class Isotonic:
    """一维保序回归 (Pool Adjacent Violators), 纯Python实现"""

    def __init__(self):
        self.xs, self.ys = [], []

    def fit(self, xs, ys):
        # 同 x 重复节点先按样本数加权合并, 避免 predict 在相同 x 处出现台阶跳变
        # (conf_calibrator 存在 xs=[0.01, 0.01], 旧实现 predict(0.01)=0.0、
        #  predict(0.010001)=0.333 的跳变)。
        agg_x, agg_y, agg_w = [], [], []
        for x, y in sorted(zip(xs, ys)):
            if agg_x and x == agg_x[-1]:
                agg_w[-1] += 1.0
                agg_y[-1] = ((agg_y[-1] * (agg_w[-1] - 1.0)) + y) / agg_w[-1]
            else:
                agg_x.append(x)
                agg_y.append(y)
                agg_w.append(1.0)
        xs_, ys_, ws_ = agg_x, agg_y, agg_w
        i = 0
        while i < len(ys_) - 1:
            if ys_[i] > ys_[i + 1] + 1e-12:
                w = ws_[i] + ws_[i + 1]
                ys_[i] = (ys_[i] * ws_[i] + ys_[i + 1] * ws_[i + 1]) / w
                ws_[i] = w
                del ys_[i + 1], ws_[i + 1], xs_[i + 1]
                i = max(0, i - 1)
            else:
                i += 1
        self.xs, self.ys = xs_, ys_
        return self

    def predict(self, x):
        if not self.xs:
            return x
        if x <= self.xs[0]:
            return self.ys[0]
        if x >= self.xs[-1]:
            return self.ys[-1]
        # PAV 拟合输出是阶梯函数: 每块内返回该块均值 (修复: 原实现误用线性插值)
        for i in range(len(self.xs) - 1):
            if self.xs[i] <= x < self.xs[i + 1]:
                return self.ys[i]
        return self.ys[-1]


_ODDS_CALIB_SOURCE_FULL = 'historical_odds.full_terminal'
_ODDS_CALIB_SOURCE_FALLBACK = 'sporttery_history.frozen_archive'
_ODDS_CALIB_MIN_PROB = 1e-4


def _odds_rows_full(lake):
    """全量历史库终赔: odds_change_history 取每场最大 seq 的 had 终赔 + 赛果。"""
    return lake.query(
        "SELECT o.h AS h, o.d AS d, o.a AS a, m.result AS result "
        "FROM (SELECT match_db_id, arg_max(h, seq) AS h, arg_max(d, seq) AS d, "
        "arg_max(a, seq) AS a FROM historical_odds__odds_change_history "
        "WHERE odds_type='had' AND h>1 AND d>1 AND a>1 GROUP BY match_db_id) o "
        "JOIN historical_odds__historical_matches m ON m.id=o.match_db_id "
        "WHERE m.result IN ('H','D','A')")


def _odds_rows_archive(lake):
    """旧冻结归档 fallback: sporttery_history__matches.close_h/d/a + winFlag。"""
    return lake.query(
        "SELECT close_h, close_d, close_a, winFlag FROM sporttery_history__matches "
        "WHERE odds_fetched=1 AND winFlag IN ('H','D','A') "
        "AND close_h>1 AND close_d>1 AND close_a>1")


def fit_odds_calibrator(min_samples=None, *, strict=False):
    """学习 隐含概率→真实频率 的 isotonic 校准。

    数据源优先级:
      1) 全量历史库: historical_odds__odds_change_history 每场最大 seq 的 had 终赔
         + historical_odds__historical_matches.result (当前 16302 场)
      2) fallback: Parquet 冻结归档 sporttery_history__matches.close_h/d/a + winFlag
         (仅 1074 场, 覆盖 2025-02-16~2026-11-01)
    返回 {'h','d','a': {'xs','ys'}, 'n', 'source', 'fitted_at'} 或 None。
    strict=True 时异常/样本不足向上抛出, 供 train_all 记录真实失败原因。
    """
    min_samples = min_samples or MIN_SAMPLES['odds_cal']
    from storage.lake.query import LakeStale
    from storage.lake.full_query import FullLakeReader

    rows, source, errors = None, None, []
    # 1) 全量终赔源
    try:
        with FullLakeReader() as lake:
            full = _odds_rows_full(lake)
        if full:
            rows = [(r['h'], r['d'], r['a'], r['result']) for r in full]
            source = _ODDS_CALIB_SOURCE_FULL
    except LakeStale as exc:
        errors.append(f'LakeStale: {exc}')
        _log(f'赔率校准器全量源跳过 (湖仓过期): {str(exc)[:140]}')
        if strict:
            raise
    except Exception as exc:
        errors.append(f'{type(exc).__name__}: {exc}')
        _log(f'赔率校准器全量源失败: {type(exc).__name__}: {str(exc)[:140]}')
        if strict:
            raise
    # 2) 冻结归档 fallback (仅在全量源不可用/样本不足时)
    if not rows or len(rows) < min_samples:
        try:
            with FullLakeReader() as lake:
                archived = _odds_rows_archive(lake)
            if archived:
                rows = [(r['close_h'], r['close_d'], r['close_a'], r['winFlag'])
                        for r in archived]
                source = _ODDS_CALIB_SOURCE_FALLBACK
        except Exception as exc:
            errors.append(f'fallback {type(exc).__name__}: {exc}')
            _log(f'赔率校准器归档源失败: {type(exc).__name__}: {str(exc)[:140]}')
            if strict and not rows:
                raise
    if not rows or len(rows) < min_samples:
        msg = f'odds_calibrator 样本不足: n={0 if not rows else len(rows)} < {min_samples}'
        _log(msg + (f' (errors={errors})' if errors else ''))
        if strict:
            raise ValueError(msg)
        return None
    buckets = {'H': ([], []), 'D': ([], []), 'A': ([], [])}
    for h, d, a, flag in rows:
        tot = 1 / h + 1 / d + 1 / a
        for cls, odds in (('H', h), ('D', d), ('A', a)):
            buckets[cls][0].append((1 / odds) / tot)          # 去水后隐含概率
            buckets[cls][1].append(1.0 if flag == cls else 0.0)
    out = {
        'n': len(rows),
        'source': source,
        'fitted_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
    }
    for cls in 'HDA':
        xs, ys = buckets[cls]
        out[cls.lower()] = Isotonic().fit(xs, ys).__dict__
    if errors:
        out['fallback_reason'] = '; '.join(errors)[:240]
    return out


_ODDS_CALIB_ORDER_EPS = 1e-6


def apply_odds_calibrator(probs, calib):
    """对 [w,d,l] 概率逐类校准后重新归一化 (保序, 边界钳制)。

    三类各自拟合的 isotonic 曲线在样本稀疏区是阶梯平台, 相互之间会交叉:
    训练集 1074 条里有 341 条 (31.8%) 出现 "输入 h>a 但输出 out_h<out_a" 的
    排序颠倒 (如 [0.359,0.313,0.328] → [0.277,0.322,0.401])。排序被颠倒会
    触发下游 lambda_direction_conflict, 把 λ 主客方向整个翻转。

    修复:
      1) 输入先归一化, 输出按 [floor, 1-floor] 钳制, 避免 isotonic 端点 0/1
         把概率压成 0/1 (旧实现 [0.85,0.10,0.05]→[1,0,0], 对数损失无穷);
      2) 按输入概率降序对校准输出做非增 PAV 池化 (保序投影), 保证输出排序
         与输入一致;
      3) 池化结果先抬到 floor 再叠加严格递减的 1e-6 微扰 (eps*(2-pos)),
         最后归一化。
    """
    if not calib:
        return probs
    total_in = sum(float(x) for x in probs)
    if total_in <= 0:
        return probs
    norm = [max(float(x), 1e-9) / total_in for x in probs]
    floor = _ODDS_CALIB_MIN_PROB
    raw = []
    for i, cls in enumerate('hda'):
        iso = Isotonic()
        iso.xs, iso.ys = calib[cls]['xs'], calib[cls]['ys']
        v = float(iso.predict(norm[i]))
        raw.append(min(1.0 - floor, max(floor, v)))

    order = sorted(range(3), key=lambda i: (-norm[i], i))
    # 输入降序 → 对校准输出做非增 PAV 池化 (权重取输入概率)
    blocks = []  # [sum(w*y), sum(w), start, end]
    for pos, idx in enumerate(order):
        w = max(norm[idx], 1e-9)
        blocks.append([raw[idx] * w, w, pos, pos])
        while (len(blocks) > 1 and
               blocks[-2][0] / blocks[-2][1] < blocks[-1][0] / blocks[-1][1] - 1e-12):
            b = blocks.pop()
            blocks[-1][0] += b[0]
            blocks[-1][1] += b[1]
            blocks[-1][3] = b[3]

    v_ordered = [0.0] * 3
    for swy, sw, s, e in blocks:
        v = swy / sw
        for pos in range(s, e + 1):
            v_ordered[pos] = v
    # v_ordered 非增; 先做下限保护再叠加 eps*(2-pos) 严格递减 → 下沉后仍严格保序
    eps = _ODDS_CALIB_ORDER_EPS
    out_ordered = [max(v_ordered[pos], floor) + eps * (2 - pos) for pos in range(3)]

    res = [0.0] * 3
    for pos, idx in enumerate(order):
        res[idx] = max(out_ordered[pos], floor)
    s = sum(res)
    return [p / s for p in res] if s > 0 else probs


# ======================================================================
# 升级3: Glicko-2 近况评分 (Glickman 标准算法, 修正 v/Δ/μ 尺度 + Illinois 波动率迭代)
# ======================================================================
# 修复说明 (2026-08-11): 旧实现存在三处致命错误
#   1. v 含 q² (应无) → v 放大 1/q²≈3万倍 → 1/v≈0 → rd 永不收缩
#   2. Δ 与 μ 更新含 q (缩放尺度下应无) → 每场 μ 仅移动 ~0.003 → 连胜/连败输出恒 ≈0.5
#   3. Illinois 波动率迭代: B 初始化错用 a±3.0 (应为 ln(Δ²-φ²-v)), 缺 f(A)/2 防停滞修正,
#      存在永真死代码 → 不保证收敛
# 正确公式 (缩放尺度 μ=r/173.7178, φ=RD/173.7178, 173.7178=1/q):
#   v = 1/Σg(φj)²E(1-E);  Δ = v·Σg(φj)(s-E);  φ'=1/√(1/φ*²+1/v);  μ'=μ+φ'²·Σg(φj)(s-E)
_GLICKO_Q = math.log(10) / 400


def _glicko_g(rd):
    """g(φ): 对手不确定性对期望得分的衰减因子 (φ 为缩放尺度)"""
    return 1 / math.sqrt(1 + 3 * _GLICKO_Q ** 2 * rd ** 2 / math.pi ** 2)


def _glicko_e(mu, mu_j, rd_j):
    """E(μ,μj,φj): 对对手 j 的期望得分 (logistic 评分差模型)"""
    return 1 / (1 + math.exp(-_glicko_g(rd_j) * (mu - mu_j)))


def _glicko2_volatility(phi, sigma, delta, v, tau):
    """Glicko-2 step 5: 波动率 σ 迭代 — 标准 Illinois 算法 (含 f(A)/2 防停滞修正)。

    f(x) = e^x·(Δ²-φ²-v-e^x) / (2·(φ²+v+e^x)²) - (x-ln(σ²))/τ²
    括号初始化: Δ²>φ²+v 时 B=ln(Δ²-φ²-v), 否则沿 a-k·τ 向下找 f<0 的界
    """
    a = math.log(sigma ** 2)

    def f(x):
        ex = math.exp(x)
        num = ex * (delta ** 2 - phi ** 2 - v - ex)
        den = 2 * (phi ** 2 + v + ex) ** 2
        return num / den - (x - a) / tau ** 2

    A = a
    if delta ** 2 > phi ** 2 + v:
        B = math.log(delta ** 2 - phi ** 2 - v)
    else:
        k = 1
        while f(a - k * tau) < 0 and k < 100:   # k 上限防死循环
            k += 1
        B = a - k * tau
    fA, fB = f(A), f(B)
    for _ in range(100):
        if abs(B - A) < 1e-6:
            break
        # 防退化: 端点函数值相等时 regula falsi 无意义 (原 +1e-300 会放大出天文数字,
        # 导致后续 exp(C) 溢出), 退化为二分
        denom = fB - fA
        if abs(denom) < 1e-12:
            C = (A + B) / 2.0
        else:
            C = A + (A - B) * fA / denom
        C = max(-50.0, min(50.0, C))  # 防 exp 溢出
        fC = f(C)
        if fC * fB < 0:
            A, fA = B, fB          # 根在 (B,C): 区间右移
        else:
            fA = fA / 2.0          # Illinois 修正: 同端滞留时函数值减半, 防停滞
        B, fB = C, fC
    return math.exp(A / 2)


def glicko2_form(results, base_mu=0.0, base_rd=1.2, base_phi=0.06, tau=0.5,
                 opp_scale=3.0, opp_rd=0.6):
    """近况赛果序列 → Glicko-2 评分 (标准算法, 逐场在线更新, 每场一个 mini-period)

    results: [(score, opp_strength)] 按时间从近到远
        score∈{1,0.5,0} (胜/平/负); opp_strength∈[0,1], 0.5=平均对手(未知时缺省),
        越接近 1 对手越强 → 赢强队比赢弱队获得更多提升 (含金量差异)
    返回 (mu, rd, expected_vs_avg):
        mu  缩放评分 (≈评分差/173.72), 正值=近况强于平均
        rd  评分不确定性 ∈(0,1.2], 场数越多越小 → 上游据此调混合权重
        expected_vs_avg  对平均对手(rd=opp_rd)的期望胜率 ∈[0,1], 供近况修正
    """
    mu, phi, sigma = base_mu, base_rd, base_phi
    for score, opp in results:
        mu_j = max(0.0, min(1.0, opp)) - 0.5      # 对手强度 → [-0.5, 0.5]
        mu_j *= opp_scale                          # 缩放尺度评分差 (±1.5 ≈ ±260 分)
        g = _glicko_g(opp_rd)
        e = _glicko_e(mu, mu_j, opp_rd)
        v = 1.0 / (g * g * e * (1 - e))            # step 3 (缩放尺度, 无 q²)
        delta = v * g * (score - e)                # step 4 (无 q)
        sigma = _glicko2_volatility(phi, sigma, delta, v, tau)   # step 5
        phi_star = math.sqrt(phi * phi + sigma * sigma)          # step 6 预周期
        phi = 1.0 / math.sqrt(1.0 / (phi_star * phi_star) + 1.0 / v)  # step 7
        mu = mu + phi * phi * g * (score - e)      # step 8 (无 q)
    return mu, phi, _glicko_e(mu, 0.0, opp_rd)


# ======================================================================
# 升级4: 对赛战绩贝塔-二项收缩
# ======================================================================
def h2h_beta_shrink(wins, draws, losses, prior_wdl=None, prior_n=None):
    """小样本对赛战绩 → 后验均值收缩。

    prior_n: 伪样本强度 (越大收缩越强); prior_wdl: 联赛/全局基准
    (缺省从 predictions/bayesian_params.json → h2h 读取)。
    """
    if prior_wdl is None or prior_n is None:
        from engine.bayesian_config import load_bayesian_params
        _cfg = load_bayesian_params()['h2h']
        if prior_wdl is None:
            prior_wdl = tuple(_cfg['prior_wdl'])
        if prior_n is None:
            prior_n = float(_cfg['prior_n'])
    n = wins + draws + losses
    tot = n + prior_n
    return [(wins + prior_n * prior_wdl[0]) / tot,
            (draws + prior_n * prior_wdl[1]) / tot,
            (losses + prior_n * prior_wdl[2]) / tot]


# ======================================================================
# 升级5: Dixon-Coles 攻防强度 (比值法 IPF + 时间衰减)
# P-A: IPF 核抽出共享; dc_ratio_fit=旧库回退路径, dc_mle_fit=全量库+ξ选优
# ======================================================================
def _dc_ipf_fit(games, iters=30):
    """DC 攻防强度 IPF 迭代核心 (Dixon-Coles 1997: IPF 收敛到带衰减权重的 Poisson MLE 解)。

    games: [(home, away, hs, as_, w)] — w 为时间衰减权重。
    按队索引预分组, 每轮迭代只扫各队自身场次 (8k+ 场全量库也可秒级收敛)。
    返回 {'teams','home_adv_ratio','avg_h','avg_a','n','fitted_at'} 或 None。
    """
    if not games:
        return None
    wsum = sum(g[4] for g in games)
    avg_h = sum(g[2] * g[4] for g in games) / wsum
    avg_a = sum(g[3] * g[4] for g in games) / wsum
    home_adv = avg_h / max(1e-9, avg_a)  # 主场进球/客场进球 比值作为主场系数参考

    teams = sorted({g[0] for g in games} | {g[1] for g in games})
    # 按队预分组: team -> [(is_home, opponent, goals_for, goals_against, w)]
    team_games = {t: [] for t in teams}
    played = {t: 0.0 for t in teams}
    for home, away, hs, as_, w in games:
        team_games[home].append((1, away, hs, as_, w))
        team_games[away].append((0, home, as_, hs, w))  # 客队视角: 进球=as_, 失球=hs
        played[home] += w
        played[away] += w

    att = {t: 1.0 for t in teams}
    dfn = {t: 1.0 for t in teams}
    # P-A: 双归一化 + 界内裁剪 — 全量库含61联赛/杯赛/国家队, 图仅靠杯赛桥弱连接,
    # 不约束时 IPF 沿桥发散 (def 溢出 1e+163)。att/def 同归一 + 裁剪到 [0.2,3.0]
    # (DC强度比超出3倍无实际意义), 保证大图数值稳定; 连通小库上不影响收敛值。
    _CLIP_LO, _CLIP_HI = 0.2, 3.0
    for _ in range(iters):
        for t in teams:
            scored = conceded = base_s = base_c = 0.0
            for is_home, opp, gf, ga, w in team_games[t]:
                if is_home:
                    scored += w * gf
                    base_s += w * avg_h * dfn[opp]
                    conceded += w * ga
                    base_c += w * avg_a * att[opp]
                else:
                    scored += w * gf
                    base_s += w * avg_a * dfn[opp]
                    conceded += w * ga
                    base_c += w * avg_h * att[opp]
            if base_s > 0:
                att[t] = scored / base_s
            if base_c > 0:
                dfn[t] = conceded / base_c
        m = sum(att.values()) / len(att)
        att = {t: max(_CLIP_LO, min(_CLIP_HI, v / m)) for t, v in att.items()}
        md = sum(dfn.values()) / len(dfn)
        dfn = {t: max(_CLIP_LO, min(_CLIP_HI, v / md)) for t, v in dfn.items()}

    # 小样本收缩: 出场权重不足的球队向 1.0 (联赛均值) 收缩, 避免极端比值
    K_SHRINK = 3.0  # 约3场加权样本才达到半强度
    for t in teams:
        f = played[t] / (played[t] + K_SHRINK)
        att[t] = 1.0 + (att[t] - 1.0) * f
        dfn[t] = 1.0 + (dfn[t] - 1.0) * f

    return {'teams': {t: {'att': round(att[t], 4), 'def': round(dfn[t], 4)} for t in teams},
            'home_adv_ratio': round(home_adv, 4), 'avg_h': round(avg_h, 4),
            'avg_a': round(avg_a, 4), 'n': len(games),
            'fitted_at': datetime.now().strftime('%Y-%m-%d')}


def dc_ratio_fit(min_samples=None, decay_xi=0.0045, iters=30):
    """(回退路径) 从 Parquet 湖仓冻结归档拟合各队 attack/defence 强度 (比值迭代法)。

    attack_i: 相对联赛均值的进攻倍率; defence_i: 失球倍率 (越小防守越好)
    时间衰减: w = exp(-xi * 距今天数); 主客场分开
    返回 {'teams': {name: {'att':float,'def':float}}, 'home_adv':float, 'avg_h':float,'avg_a':float,'n':int}
    """
    min_samples = min_samples or MIN_SAMPLES['dc_fit']
    try:
        from storage.lake.full_query import FullLakeReader
        with FullLakeReader() as lake:
            rows = lake.query(
                "SELECT matchDate, home, away, score FROM sporttery_history__matches "
                "WHERE score IS NOT NULL AND (score LIKE '%:%' OR score LIKE '%-%')")
    except Exception:
        return None
    games = []
    today = datetime.now().date()
    for row in rows:
        dt, home, away, score = row['matchDate'], row['home'], row['away'], row['score']
        try:
            # 修复: 复合比分串(两回合如 "1-0(2-1)")原实现 int('0(2') 抛异常整场丢弃,
            # 改用正则只取首个 "x-y" 比分, 忽略括号内加总。
            m = re.match(r'\s*(\d+)\s*[-:]\s*(\d+)', str(score))
            if not m:
                continue
            hs, as_ = int(m.group(1)), int(m.group(2))
            days = (today - datetime.strptime(dt, '%Y-%m-%d').date()).days
            games.append((home, away, hs, as_, math.exp(-decay_xi * max(0, days))))
        except Exception:
            continue
    if len(games) < min_samples:
        return None
    return _dc_ipf_fit(games, iters=iters)


def _load_historical_games(db_path=HISTORICAL_ODDS_DB):
    """P-A: 从 historical_matches 全量库加载赛果 (只读)。

    返回 [(home, away, hs, as_, date)] 按日期升序; 库缺失/异常返回 []。
    """
    if not os.path.exists(db_path):
        return []
    conn = None
    try:
        conn = _db_connect(db_path, read_only=True)
        rows = conn.execute(
            "SELECT home_team, away_team, home_score, away_score, match_date "
            "FROM historical_matches "
            "WHERE home_score IS NOT NULL AND away_score IS NOT NULL "
            "  AND match_date IS NOT NULL AND match_date != ''").fetchall()
    except Exception:
        return []
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    games = []
    for home, away, hs, as_, dt in rows:
        try:
            d = datetime.strptime(str(dt)[:10], '%Y-%m-%d').date()
            games.append((str(home), str(away), int(hs), int(as_), d))
        except Exception:
            continue
    # 全字段确定性排序: 保证 SQLite 与 Parquet 湖仓双后端逐项可复现
    games.sort(key=lambda g: (g[4], g[0], g[1], g[2], g[3]))
    return games


def _dc_holdout_ll(model, games):
    """样本外对数似然: λ_h=att_h·def_a·avg_h, λ_a=att_a·def_h·avg_a (与 dc_lambda 运行时同口径)。
    两队都在模型中才评估; 返回 (场均LL, 评估场数)。"""
    def _pois_ll(k, lam):
        lam = max(1e-6, lam)
        return -lam + k * math.log(lam) - math.lgamma(k + 1)
    teams = model['teams']
    tot, n = 0.0, 0
    for home, away, hs, as_, _d in games:
        th, ta = teams.get(home), teams.get(away)
        if not th or not ta:
            continue
        tot += _pois_ll(hs, th['att'] * ta['def'] * model['avg_h'])
        tot += _pois_ll(as_, ta['att'] * th['def'] * model['avg_a'])
        n += 1
    return (tot / n if n else -9e9), n


def dc_mle_fit(db_path=HISTORICAL_ODDS_DB, min_samples=None, iters=30,
               xi_grid=(0.0045, 0.0065, 0.009, 0.012), holdout_frac=0.2,
               games=None):
    """P-A: DC 攻防强度时间衰减 MLE — historical_matches 全量库 + ξ 样本外网格选优。

    games: 可选外部注入 [(home, away, hs, as_, date)], 用于从 Parquet 湖仓等
           扫描型数据源重训; 为 None 时保持原 SQLite 读路径不变。

    与 dc_ratio_fit (回退路径) 的差异:
      1) 数据源: sporttery_history.matches (~1k场/90队) → historical_matches (8k+场/61联赛)
      2) ξ 不再固定 0.0045: 按时间切尾部 holdout_frac 作验证集, 网格选样本外
         对数似然最优 ξ (验证集权重以切点为基准, 模拟当时预测), 再全量重训
      3) IPF 迭代 = 带衰减权重 Poisson MLE 的收敛算法 (Dixon-Coles 1997)
    ξ 网格封顶 0.012 (半衰期≈58天): 实测 ξ→0.06 样本外LL仍单调改善, 但此时
      有效窗口仅2-3场, 与λ链路已有的近况因子双重计入; 强度参数应表征中期水准。
    输出 schema 与 dc_ratio_fit 完全一致 (dc_lambda 运行时零改动),
    附 'xi'/'holdout_ll'/'src' 元信息; 库缺失/样本不足返回 None (上游回退)。
    """
    min_samples = min_samples or MIN_SAMPLES['dc_fit']
    games = games if games is not None else _load_historical_games(db_path)
    if len(games) < min_samples:
        return None

    d_min, d_max = games[0][4], games[-1][4]
    span = max(1, (d_max - d_min).days)
    cutoff = d_max - timedelta(days=int(span * holdout_frac))
    train = [g for g in games if g[4] < cutoff]
    holdout = [g for g in games if g[4] >= cutoff]
    if len(train) < min_samples:
        train, holdout = games, []

    best_xi, best_ll = 0.0065, -9e9  # 无验证集时取 DC 1997 经典值
    ll_report = {}
    for xi in xi_grid:
        g_w = [(h, a, hs, as_, math.exp(-xi * max(0, (cutoff - d).days)))
               for h, a, hs, as_, d in train]
        m = _dc_ipf_fit(g_w, iters=iters)
        if not m:
            continue
        ll, n_ev = _dc_holdout_ll(m, holdout)
        ll_report[xi] = [round(ll, 4), n_ev]
        if holdout and ll > best_ll:
            best_ll, best_xi = ll, xi

    today = datetime.now().date()
    g_all = [(h, a, hs, as_, math.exp(-best_xi * max(0, (today - d).days)))
             for h, a, hs, as_, d in games]
    model = _dc_ipf_fit(g_all, iters=iters)
    if not model:
        return None
    model['xi'] = best_xi
    model['holdout_ll'] = ll_report
    model['src'] = 'historical_matches'
    return model


def dc_lambda(dc, home, away, shrink=0.5):
    """由攻防强度计算 λ主/λ客; 未知球队回退 None (上游用市场λ)。
    shrink: 与市场λ的混合权重由调用方决定, 这里只返回纯DC估计。"""
    if not dc:
        return None
    th, ta = dc['teams'].get(home), dc['teams'].get(away)
    if not th or not ta:
        return None
    lam_h = th['att'] * ta['def'] * dc['avg_h']
    lam_a = ta['att'] * th['def'] * dc['avg_a']
    return round(lam_h, 4), round(lam_a, 4)


# ======================================================================
# 升级6: 二元泊松比分矩阵 (共同冲击 λ3 建模进球相关性)
# ======================================================================
def bp_matrix(lam_h, lam_a, rho=0.12, max_goals=8):
    """二元泊松 P(X=x,Y=y), λ1=λh-λ3, λ2=λa-λ3, λ3=rho*min(λh,λa)

    与独立泊松相比: 同分平局(0-0/1-1)概率上调, 更符合真实足球数据。
    返回 {(h,a): p} 已归一化。
    """
    lam3 = max(0.0, rho * min(lam_h, lam_a))
    l1, l2 = max(1e-6, lam_h - lam3), max(1e-6, lam_a - lam3)

    def pois(k, lam):
        # lgamma 实现: 与 engine.math.poisson 统一, 大 k 数值稳定 (P6)
        return math.exp(-lam + k * math.log(lam) - math.lgamma(k + 1))

    mat = {}
    for x in range(max_goals + 1):
        for y in range(max_goals + 1):
            p = 0.0
            for k in range(min(x, y) + 1):
                # Karlis & Ntzoufras 二元泊松卷积: X=X1+X3, Y=X2+X3 (三者独立)
                # P(X=x,Y=y) = Σ_k P1(x-k)·P2(y-k)·P3(k) — 不含组合数因子
                p += pois(x - k, l1) * pois(y - k, l2) * pois(k, lam3)
            mat[(x, y)] = p  # (P6) 移除无意义的 * math.exp(-0)
    s = sum(mat.values())
    return {k: v / s for k, v in mat.items()} if s > 0 else mat


def matrix_wdl(mat):
    w = sum(p for (h, a), p in mat.items() if h > a)
    d = sum(p for (h, a), p in mat.items() if h == a)
    l = sum(p for (h, a), p in mat.items() if h < a)
    return [w, d, l]


# ======================================================================
# 升级8: HHAD 与比分矩阵同源
# ======================================================================
def hhad_from_matrix(mat, goal_line):
    """从统一比分矩阵按让球线求和: 净胜+goalLine>0 让胜 / =0 让平 / <0 让负"""
    w = sum(p for (h, a), p in mat.items() if (h - a) + goal_line > 0)
    d = sum(p for (h, a), p in mat.items() if (h - a) + goal_line == 0)
    l = sum(p for (h, a), p in mat.items() if (h - a) + goal_line < 0)
    s = w + d + l
    return [w / s, d / s, l / s] if s > 0 else [1 / 3] * 3


# ======================================================================
# 升级9: 平局窗口 logistic 模型
# ======================================================================
class DrawWindowModel:
    """输入特征 [P平, Δ], 输出 P(HHAD判别优于HAD)。
    样本不足时回退 None → 上游使用硬阈值规则。"""

    def __init__(self):
        self.w = None

    def fit(self, X, Y, lr=0.1, epochs=800, l2=1e-3):
        n, dim = len(X), len(X[0]) + 1
        Xb = [list(x) + [1.0] for x in X]
        w = [0.0] * dim
        for _ in range(epochs):
            grad = [0.0] * dim
            for xi, yi in zip(Xb, Y):
                z = sum(wj * xj for wj, xj in zip(w, xi))
                p = 1 / (1 + math.exp(-max(-30, min(30, z))))
                for j in range(dim):
                    grad[j] += (p - yi) * xi[j]
            for j in range(dim):
                w[j] -= lr * (grad[j] / n + l2 * w[j])
        self.w = w
        return self

    def predict(self, x):
        if not self.w:
            return None
        z = sum(wj * xj for wj, xj in zip(self.w, list(x) + [1.0]))
        return 1 / (1 + math.exp(-max(-30, min(30, z))))


def _verified_probabilities(value):
    try:
        parts = [float(x.strip().replace('%', '')) / 100 for x in str(value).split('/')]
    except (TypeError, ValueError):
        return None
    if (len(parts) != 3 or any(not math.isfinite(p) or not 0 <= p <= 1 for p in parts)
            or abs(sum(parts) - 1.0) > 0.020000000001):
        return None
    total = sum(parts)
    return [part / total for part in parts]


def build_draw_window_samples(db_path=REGRESSION_DB):
    """从回归库构造样本: 特征 + 标签(该场HHAD命中而HAD未命中=1)。
    需要 verify_history 含 pred 概率与双玩法命中标记。"""
    if not os.path.exists(db_path):
        return None
    try:
        uri = Path(db_path).resolve().as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(verify_history)")]
            need = {'pred_had_probs', 'had_hit', 'hhad_hit'}
            if not need.issubset(set(cols)):
                return None
            rows = conn.execute(
                "SELECT pred_had_probs, had_hit, hhad_hit FROM verify_history "
                "WHERE had_hit IS NOT NULL AND hhad_hit IS NOT NULL AND "
                + latest_verified_history_filter()).fetchall()
    except Exception:
        return None
    X, Y = [], []
    for p_str, had_hit, hhad_hit in rows:
        parts = _verified_probabilities(p_str)
        if parts is None:
            continue
        sp = sorted(parts, reverse=True)
        # 修复 train/serve 错位: 训练样本无让球/联赛率字段, 原实现用常量占位,
        # 导致推理时 abs(handicap) 注入从未学习的偏移。改为只用可训练的两维特征。
        X.append([parts[1], sp[0] - sp[1]])
        Y.append(1.0 if (hhad_hit and not had_hit) else 0.0)
    return (X, Y) if len(X) >= MIN_SAMPLES['draw_window'] else None


# ======================================================================
# 升级10: 置信度 ECE 校准 (Δ→实际命中率 isotonic)
# ======================================================================
def fit_confidence_calibrator(db_path=REGRESSION_DB):
    """从 verify_history 学习主推方向边际 → 命中率的 isotonic 映射。
    需要列 pred_had_probs、pred_had_dir 与 had_hit。不足样本返回 None。"""
    if not os.path.exists(db_path):
        return None
    try:
        uri = Path(db_path).resolve().as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(verify_history)")]
            if not {'pred_had_probs', 'pred_had_dir', 'had_hit'}.issubset(set(cols)):
                return None
            rows = conn.execute(
                "SELECT pred_had_probs, pred_had_dir, had_hit FROM verify_history "
                "WHERE had_hit IS NOT NULL AND " + latest_verified_history_filter()).fetchall()
    except Exception:
        return None
    xs, ys = [], []
    for p_str, pred_dir, hit in rows:
        parts = _verified_probabilities(p_str)
        if parts is None:
            continue
        idx = ('胜', '平', '负').index(pred_dir) if pred_dir in ('胜', '平', '负') else parts.index(max(parts))
        margin = parts[idx] - max(p for i, p in enumerate(parts) if i != idx)
        xs.append(margin)
        ys.append(1.0 if hit else 0.0)
    if len(xs) < MIN_SAMPLES['conf_ece']:
        return None
    iso = Isotonic().fit(xs, ys)
    return {'xs': iso.xs, 'ys': iso.ys, 'n': len(xs),
            'source': 'verify_history',
            'fitted_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S')}


def calibrated_confidence(delta, calib):
    """Δ → 校准后的期望命中率 (供星级映射/封顶判断)"""
    if not calib:
        return None
    iso = Isotonic()
    iso.xs, iso.ys = calib['xs'], calib['ys']
    return iso.predict(delta)


# ======================================================================
# 统一训练入口 (离线/定时调用)
# ======================================================================
# 平局窗口模型阈值: 用训练集预测分布的分位数 (默认 85% 分位) 确定, 避免再出现
# 固定 0.6 阈值在 sigmoid 输出域内不可达的死分支。存储于 params['draw_window']['threshold']。
DRAW_WINDOW_THRESHOLD_QUANTILE = 0.85
DRAW_WINDOW_THRESHOLD_MIN = 0.30
DRAW_WINDOW_THRESHOLD_MAX = 0.60


def draw_window_threshold(preds):
    """按训练预测分布确定触发阈值 (分位数, 上下限内)。"""
    vals = sorted(float(p) for p in preds if p is not None)
    if not vals:
        return DRAW_WINDOW_THRESHOLD_MAX
    idx = int(DRAW_WINDOW_THRESHOLD_QUANTILE * (len(vals) - 1))
    return round(max(DRAW_WINDOW_THRESHOLD_MIN,
                     min(DRAW_WINDOW_THRESHOLD_MAX, vals[idx])), 3)


def train_all(verbose=True, dc_games=None):
    """重训全部数据驱动参数并保存。样本不足/失败的项保留旧值并显式记录。

    dc_games: 可选外部注入的 DC 赛果 (如从 Parquet 湖仓加载), 默认 SQLite。
    顶层 trained_at 仅在全部子模型成功时更新; 失败/跳过写入 training_status,
    防止「湖仓过期导致 odds_calibrator 被静默跳过却刷新 trained_at」的假象。
    """
    params = _load_params()
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    status = {}
    all_ok = True

    def _record(name, ok, **extra):
        nonlocal all_ok
        status[name] = {'ok': bool(ok), **extra}
        if not ok:
            all_ok = False

    # 1) 赔率校准器 (strict: 失败向上抛出, 不静默吞掉)
    try:
        calib = fit_odds_calibrator(strict=True)
        params['odds_calibrator'] = calib
        _record('odds_calibrator', True, n=calib.get('n'),
                source=calib.get('source'), fitted_at=calib.get('fitted_at'))
        if verbose:
            _log(f"赔率校准器已训练 (n={calib['n']}, src={calib.get('source')})")
    except Exception as exc:
        err = f'{type(exc).__name__}: {exc}'
        _record('odds_calibrator', False, error=err[:240])
        _log(f"赔率校准器训练失败, 保留旧参数: {err[:200]}")

    # 2) DC 攻防强度
    try:
        dc = dc_mle_fit(games=dc_games)  # P-A: 优先 historical_matches 全量库 + ξ样本外选优
        if not dc:
            dc = dc_ratio_fit()    # 回退: 湖仓冻结归档固定ξ
        if dc:
            params['dc_model'] = dc
            _record('dc_model', True, n=dc.get('n'), src=dc.get('src'),
                    fitted_at=dc.get('fitted_at'))
            if verbose:
                _log(f"DC攻防强度已拟合 (n={dc['n']}, 球队={len(dc['teams'])}, "
                     f"src={dc.get('src', 'parquet_archive')}, ξ={dc.get('xi', 0.0045)})")
        else:
            _record('dc_model', False, error='insufficient_data')
            _log("DC攻防强度拟合无结果, 保留旧参数")
    except Exception as exc:
        err = f'{type(exc).__name__}: {exc}'
        _record('dc_model', False, error=err[:240])
        _log(f"DC攻防强度拟合失败, 保留旧参数: {err[:200]}")

    # 3) 置信度 ECE 校准
    try:
        conf = fit_confidence_calibrator()
        if conf:
            params['conf_calibrator'] = conf
            _record('conf_calibrator', True, n=conf.get('n'),
                    source=conf.get('source'), fitted_at=conf.get('fitted_at'))
            if verbose:
                _log(f"置信度校准器已训练 (n={conf['n']})")
        else:
            _record('conf_calibrator', False, error='insufficient_data')
            _log("置信度校准器样本不足, 保留旧参数")
    except Exception as exc:
        err = f'{type(exc).__name__}: {exc}'
        _record('conf_calibrator', False, error=err[:240])
        _log(f"置信度校准器训练失败, 保留旧参数: {err[:200]}")

    # 4) 平局窗口模型 (重标分位数阈值, 避免固定 0.6 死分支)
    try:
        samples = build_draw_window_samples()
        if samples:
            X, Y = samples
            m = DrawWindowModel().fit(X, Y)
            preds = [m.predict(x) for x in X]
            threshold = draw_window_threshold(preds)
            params['draw_window'] = {
                'w': m.w, 'n': len(X), 'threshold': threshold,
                'source': 'verify_history', 'fitted_at': now,
            }
            _record('draw_window', True, n=len(X), threshold=threshold,
                    source='verify_history', fitted_at=now)
            if verbose:
                _log(f"平局窗口模型已训练 (n={len(X)}, 阈值={threshold}, "
                     f"最高预测={max(preds):.3f})")
        else:
            _record('draw_window', False, error='insufficient_data')
            _log("平局窗口样本不足, 保留旧参数")
    except Exception as exc:
        err = f'{type(exc).__name__}: {exc}'
        _record('draw_window', False, error=err[:240])
        _log(f"平局窗口模型训练失败, 保留旧参数: {err[:200]}")

    params['training_status'] = status
    params['last_training_attempt'] = now
    if all_ok:
        params['trained_at'] = now
    else:
        _log(f"部分子模型失败/跳过, 保留 trained_at={params.get('trained_at')}")
    _save_params(params)
    return params


def load_upgrades():
    """预测侧统一加载入口: 返回参数字典 (缺项=回退)"""
    return _load_params()


if __name__ == '__main__':
    p = train_all()
    print(f"参数已保存: {PARAMS_PATH} (keys: {list(p.keys())})")
