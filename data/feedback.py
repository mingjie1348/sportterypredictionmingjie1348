"""data.feedback — 历史验证库（regression.db）反馈查询

从 v215_e2e.py 迁入，行为完全一致：
  - query_draw_bias: 平局偏差在线反馈（进程级缓存）
  - query_historical_feedback: 贝叶斯历史命中率反馈

数据库路径可通过 db_path 注入；缺省按 SPORTTERY_WORKSPACE 环境变量，
否则使用项目根目录（本包的上一级）。
"""
import math
import os
import re
import time

from engine.feedback_rules import (evaluate_feedback_triggers,
                                   get_feedback_rules)
from engine.formatting import stars_to_score
from engine.thresholds import STAR_TIER_HIGH
from storage import sqlite as sqlite_store
from verification.db_utils import latest_verified_history_filter
from verification.stats import bayesian_hit_rate, beta_cdf


_GOAL_BIAS_CACHE = {'value': None}
_PRED_JSON_CACHE = {}


def query_goal_bias(db_path=None):
    """总进球期望偏差在线反馈 (P-D) — 校准闭环

    从 verify_history 关联 pred JSON 的 goals.total_expected, 统计:
      实际总进球 - 预测总期望 的平均偏差。
    样本 >= 30 时返回有界修正量 (±0.25 球, 半速收敛 ×0.5), 叠加到 lam_total:
      偏差为负 → 模型系统性高估进球, 下调 λ
      偏差为正 → 模型系统性低估进球, 上调 λ
    结果进程级缓存, 每次运行只查一次。任何异常返回 0.0 (零变化)。
    """
    if _GOAL_BIAS_CACHE['value'] is not None:
        return _GOAL_BIAS_CACHE['value']
    _GOAL_BIAS_CACHE['value'] = 0.0
    conn = None
    try:
        path = db_path or _default_db_path()
        if not os.path.exists(path):
            return 0.0
        conn = sqlite_store.connect(path, read_only=True)
        latest_history = latest_verified_history_filter()
        rows = conn.execute(
            "SELECT match_key, pred_file, actual_tg FROM verify_history "
            "WHERE actual_tg IS NOT NULL AND actual_tg != '' "
            "  AND pred_file IS NOT NULL AND pred_file != '' AND "
            + latest_history).fetchall()
        base = os.path.dirname(path)
        diffs = []
        for mk, pf, atg in rows:
            try:
                fp = pf if os.path.isabs(pf) else os.path.join(base, pf)
                if not os.path.exists(fp):
                    fp = os.path.join(base, os.path.basename(pf))
                if not os.path.exists(fp):
                    continue
                if fp not in _PRED_JSON_CACHE:
                    import json
                    with open(fp, encoding='utf-8') as f:
                        _PRED_JSON_CACHE[fp] = json.load(f)
                res = _PRED_JSON_CACHE[fp].get('results', {}).get(mk)
                if not res:
                    continue
                te = res.get('goals', {}).get('total_expected')
                if te is None:
                    continue
                diffs.append(float(atg) - float(te))
            except Exception:
                continue
        n = len(diffs)
        if n < 30:
            return 0.0
        bias = sum(diffs) / n
        corr = max(-0.25, min(0.25, bias * 0.5))
        print(f"[goal-bias] n={n} 实际-预测均值={bias:+.3f}球 修正={corr:+.3f}球")
        _GOAL_BIAS_CACHE['value'] = corr
        return corr
    except Exception:
        return 0.0
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _default_db_path():
    """regression.db 缺省路径: SPORTTERY_WORKSPACE 优先, 否则项目根目录"""
    root = os.environ.get('SPORTTERY_WORKSPACE') or os.path.dirname(
        os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(root, 'predictions', 'regression.db')


_DRAW_BIAS_CACHE = {'value': None}


def query_draw_bias(db_path=None):
    """平局偏差在线反馈 (Ultra 6.5) — 校准闭环

    从 verify_history 统计: 实际平局率 vs 平均预测平局概率。
    样本 >= 30 时返回有界修正量 (±0.03), 叠加到 target_draw:
      实际平局率低于预测 → 负修正 (模型高估平局, 下调目标)
      实际平局率高于预测 → 正修正 (模型低估平局, 上调目标)
    修正量 = 偏差 × 0.5 (半速收敛, 防止单期波动过拟合)。
    结果进程级缓存, 每次运行只查一次库。
    """
    if _DRAW_BIAS_CACHE['value'] is not None:
        return _DRAW_BIAS_CACHE['value']
    _DRAW_BIAS_CACHE['value'] = 0.0
    conn = None
    try:
        path = db_path or _default_db_path()
        if not os.path.exists(path):
            return 0.0
        conn = sqlite_store.connect(path, read_only=True)
        c = conn.cursor()
        latest_history = latest_verified_history_filter()
        c.execute("""SELECT pred_had_probs, pred_had_p, had_result FROM verify_history
            WHERE (pred_had_probs IS NOT NULL AND pred_had_probs != ''
                   OR pred_had_p IS NOT NULL AND pred_had_p != '')
              AND had_result IN ('胜','平','负') AND """ + latest_history)
        rows = c.fetchall()
        preds, draws = [], 0
        for probs_s, p_s, r in rows:
            # 优先用独立概率字段 pred_had_probs, 失败再用 pred_had_p 显示字符串
            m = re.findall(r'(\d+(?:\.\d+)?)%', str(probs_s or p_s))
            if len(m) == 3:
                preds.append(float(m[1]) / 100.0)
                draws += (r == '平')
        n = len(preds)
        if n < 30:
            return 0.0
        bias = draws / n - sum(preds) / n
        corr = max(-0.03, min(0.03, bias * 0.5))
        print(f"[draw-bias] n={n} 实际平局率={draws/n:.1%} 预测均值={sum(preds)/n:.1%} 修正={corr:+.1%}")
        _DRAW_BIAS_CACHE['value'] = corr
        return corr
    except Exception:
        return 0.0
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


# Ultra-Opt: verify_history 进程内预加载缓存
# 原实现每场预测都会 sqlite3.connect + 5 次全表扫描(同一张表同一种形态),
# 本机实测约 8.5ms/场。改为首次调用时一次性读入所需列, 之后全部在内存里统计。
# 缓存按 DB 路径隔离; 库缺失/不可读/有效样本不足时缓存 None(语义仍是「返回 None」),
# None 结果保留 _FEEDBACK_CACHE_TTL 秒后重新探测, 避免运行期新建的库永远不可用。
_FEEDBACK_CACHE = {}
_FEEDBACK_CACHE_TTL = 30.0


def _match_high_conf(conf):
    """高置信反馈只接收可证明的 4.0 星及以上标准文本。"""
    score = stars_to_score(conf)
    return score is not None and score >= STAR_TIER_HIGH


def _load_feedback_agg(db_path):
    """一次性读取 verify_history 并预分组 (口径与原 5 条 SQL 完全一致)

    返回 None: 库不存在 / 打开或读取失败 / 有效样本(overall 口径)不足 3 条
    返回 dict:
      all_hits   : pred_had_dir != '' 且 != '无预测' 的行 had_hit (整体命中率口径)
      by_league  : {联赛: [had_hit...]}     仅 pred_had_dir != '' 的行
      by_dir     : {方向: [had_hit...]}
      high_conf  : pred_had_dir != '' 且星级落在高置信三档的行 had_hit
      odds_rows  : [(pred_had_odds, had_hit)] 仅 pred_had_dir != '' 且赔率非空的行
    """
    if not os.path.exists(db_path):
        return None
    conn = None
    try:
        conn = sqlite_store.connect(db_path, read_only=True)
        latest_history = latest_verified_history_filter()
        rows = conn.execute(
            'SELECT pred_had_dir, league, had_hit, pred_had_conf, pred_had_odds '
            'FROM verify_history WHERE ' + latest_history).fetchall()
    except Exception:
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    all_hits = []
    by_league, by_dir = {}, {}
    high_conf, odds_rows = [], []
    for pred_dir, lg, hit, conf, od in rows:
        if pred_dir is None or pred_dir in ('', '无预测') or hit is None:
            continue
        all_hits.append(hit)
        if lg is not None:
            by_league.setdefault(lg, []).append(hit)
        by_dir.setdefault(pred_dir, []).append(hit)
        if _match_high_conf(conf):
            high_conf.append(hit)
        if od is not None:
            odds_rows.append((od, hit))

    if len(all_hits) < 3:
        return None
    return {'all_hits': all_hits, 'by_league': by_league, 'by_dir': by_dir,
            'high_conf': high_conf, 'odds_rows': odds_rows}


def _get_feedback_agg(db_path):
    """取预加载结果 (同一 DB 路径只读一次; None 结果按 TTL 重新探测)"""
    ent = _FEEDBACK_CACHE.get(db_path)
    if ent is not None:
        if ent['data'] is not None:
            return ent['data']
        if time.monotonic() - ent['loaded_at'] < _FEEDBACK_CACHE_TTL:
            return None
    data = _load_feedback_agg(db_path)
    _FEEDBACK_CACHE[db_path] = {'data': data, 'loaded_at': time.monotonic()}
    return data


def query_historical_feedback(league, had_dir, conf_score, odds, db_path=None):
    """查询历史验证数据获取反馈 — 贝叶斯更新版 (Ultra 6.1)

    用Beta-Binomial共轭模型替代频率统计。
    小样本自动收缩向全局均值, 提供可信区间。

    层次贝叶斯:
        全局先验: Beta(α₀, β₀), α₀/β₀ 由全局命中率设定 (虚拟样本数=5)
        联赛后验: Beta(α₀+hits, β₀+misses)
        方向后验: Beta(α₀+hits, β₀+misses)

    参数:
      league: 联赛名
      had_dir: 预测方向 (胜/平/负)
      conf_score: 置信度分数 (1.0-5.0)
      odds: 预测赔率

    返回: dict 或 None (无历史数据时)
    """
    # Ultra-Opt: 通用路径 (旧版硬编码Linux路径, Windows上历史反馈从未生效)
    DB_PATH = db_path or _default_db_path()
    # Ultra-Opt: 改用进程内预加载结果, 不再每次 connect + 5 次全表扫描
    agg = _get_feedback_agg(DB_PATH)
    if agg is None:
        return None

    try:
        feedback = {}

        # 1. 整体命中率 (用于设定层次先验)
        _all = agg['all_hits']
        total = len(_all)
        hits = sum(v for v in _all if v is not None)
        if total < 3:
            return None
        feedback['overall_rate'] = round(hits / total * 100, 1)
        feedback['sample_size'] = total

        # 层次先验: 用全局命中率设定Beta参数 (虚拟样本数=prior_strength)
        _rules = get_feedback_rules()
        prior_strength = _rules['prior_strength']
        global_rate = hits / total if total > 0 else 0.333
        prior_a = global_rate * prior_strength
        prior_b = (1 - global_rate) * prior_strength

        def _bayesian(h, n):
            """Beta-Binomial 精确后验: 返回 (均值, CI下界, CI上界, α, β)

            B-P0-4: 与验证端 bayesian_hit_rate 共用同一实现 (精确 Beta 分位),
            预测期 historical_feedback.*_ci 与验证报告口径一致。
            """
            res = bayesian_hit_rate(h, n, prior_alpha=prior_a, prior_beta=prior_b)
            return (res['posterior_mean'], res['ci_lower'], res['ci_upper'],
                    prior_a + h, prior_b + (n - h))

        # B-P0-5: 判定阈值 (单一来源)
        _warn_lv = _rules['high_conf_warning_level']
        _sev_lv = _rules['high_conf_severe_level']
        _cap_lv = _rules['high_conf_cap_level']

        # 2. 联赛命中率 (贝叶斯)
        if league:
            _lg = agg['by_league'].get(league, ())
            lg_total = len(_lg)
            lg_hits = sum(v for v in _lg if v is not None)
            if lg_total >= 1:
                bayes_rate, ci_lo, ci_hi, pa, pb = _bayesian(lg_hits or 0, lg_total)
                feedback['league_rate'] = round(bayes_rate * 100, 1)
                feedback['league_samples'] = lg_total
                feedback['league_ci'] = f"{ci_lo*100:.0f}%-{ci_hi*100:.0f}%"
                feedback['league_p_below_global'] = round(
                    beta_cdf(global_rate, pa, pb), 4)

        # 3. 方向命中率 (贝叶斯)
        if had_dir:
            _dir = agg['by_dir'].get(had_dir, ())
            dir_total = len(_dir)
            dir_hits = sum(v for v in _dir if v is not None)
            if dir_total >= 1:
                bayes_rate, ci_lo, ci_hi, pa, pb = _bayesian(dir_hits or 0, dir_total)
                feedback['direction_rate'] = round(bayes_rate * 100, 1)
                feedback['direction_samples'] = dir_total
                feedback['direction_ci'] = f"{ci_lo*100:.0f}%-{ci_hi*100:.0f}%"
                feedback['direction_p_below_global'] = round(
                    beta_cdf(global_rate, pa, pb), 4)

        # 4. 置信度校准 (贝叶斯)
        if conf_score >= 4.0:
            # 覆盖 4.0★(★★★★)/4.5★(★★★★½)/5.0★(★★★★★) 三档, 星级筛选已在预加载时完成
            _hc = agg['high_conf']
            hc_total = len(_hc)
            hc_hits = sum(v for v in _hc if v is not None)
            if hc_total >= 1:
                bayes_rate, ci_lo, ci_hi, pa, pb = _bayesian(hc_hits or 0, hc_total)
                feedback['high_conf_rate'] = round(bayes_rate * 100, 1)
                feedback['high_conf_samples'] = hc_total
                feedback['high_conf_ci'] = f"{ci_lo*100:.0f}%-{ci_hi*100:.0f}%"
                feedback['high_conf_p_below_50'] = round(beta_cdf(_warn_lv, pa, pb), 4)
                feedback['high_conf_p_below_45'] = round(beta_cdf(_sev_lv, pa, pb), 4)
                feedback['high_conf_p_below_40'] = round(beta_cdf(_cap_lv, pa, pb), 4)

        # 5. 赔率区间命中率 (贝叶斯)
        if odds and odds > 0:
            odds_min = max(1.0, odds - 0.3)
            odds_max = odds + 0.3
            # 与 SQL BETWEEN 一致: 非数值赔率(如历史脏数据里的 TEXT)不参与区间比较
            _sell = [hit for od, hit in agg['odds_rows']
                     if isinstance(od, (int, float)) and odds_min <= od <= odds_max]
            o_total = len(_sell)
            o_hits = sum(v for v in _sell if v is not None)
            if o_total >= 1:
                bayes_rate, ci_lo, ci_hi, pa, pb = _bayesian(o_hits or 0, o_total)
                feedback['odds_range_rate'] = round(bayes_rate * 100, 1)
                feedback['odds_range_samples'] = o_total
                feedback['odds_range_ci'] = f"{ci_lo*100:.0f}%-{ci_hi*100:.0f}%"

        if len(feedback) <= 2:
            return None

        # B-P0-5: 统计判定 (概率阈值 + 每场总扣星上限), 与 confidence 共用规则
        _trig = evaluate_feedback_triggers(feedback)
        if _trig['warning']:
            feedback['calibration_warning'] = '高置信度贝叶斯命中率偏低, 置信度评级可能过拟合'
        feedback['triggers'] = _trig['triggers']
        feedback['penalty_stars'] = _trig['penalty']
        if _trig['cap_score'] is not None:
            feedback['cap_score'] = _trig['cap_score']

        # 生成建议 (基于后验概率判定)
        trigger_set = set(_trig['triggers'])
        recs = []
        if 'league' in trigger_set:
            ci = feedback.get('league_ci', '?')
            recs.append(f"{league}贝叶斯命中率{feedback['league_rate']}%(CI:{ci})"
                        f"显著低于全局{feedback['overall_rate']}%")
        if 'direction' in trigger_set:
            ci = feedback.get('direction_ci', '?')
            recs.append(f"{had_dir}方向贝叶斯命中率{feedback['direction_rate']}%(CI:{ci})"
                        f"显著低于全局{feedback['overall_rate']}%")
        if trigger_set & {'calibration_warning', 'high_conf_45', 'high_conf_40'}:
            ci = feedback.get('high_conf_ci', '?')
            recs.append(f"高置信度贝叶斯命中率{feedback['high_conf_rate']}%(CI:{ci})偏低"
                        f"(P(θ<{_warn_lv:.0%})={feedback.get('high_conf_p_below_50')})")

        feedback['recommendation'] = '；'.join(recs) if recs else '历史规律正常(贝叶斯)'

        return feedback
    except Exception:
        return None
