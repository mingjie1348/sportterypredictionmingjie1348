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
import sqlite3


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
        conn = sqlite3.connect(path)
        c = conn.cursor()
        c.execute("""SELECT pred_had_probs, pred_had_p, had_result FROM verify_history
            WHERE (pred_had_probs IS NOT NULL AND pred_had_probs != ''
                   OR pred_had_p IS NOT NULL AND pred_had_p != '')
              AND had_result IN ('胜','平','负')""")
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
    if not os.path.exists(DB_PATH):
        return None

    conn = None
    try:
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()

        feedback = {}

        # 1. 整体命中率 (用于设定层次先验)
        c.execute('''SELECT COUNT(*), SUM(had_hit) FROM verify_history
            WHERE pred_had_dir != '' AND pred_had_dir != '无预测' ''')
        row = c.fetchone()
        total, hits = row[0] or 0, row[1] or 0
        if total < 3:
            return None
        feedback['overall_rate'] = round(hits / total * 100, 1)
        feedback['sample_size'] = total

        # 层次先验: 用全局命中率设定Beta参数 (虚拟样本数=5)
        prior_strength = 5.0
        global_rate = hits / total if total > 0 else 0.333
        prior_a = global_rate * prior_strength
        prior_b = (1 - global_rate) * prior_strength

        def _bayesian(h, n):
            """计算Beta-Binomial后验均值和95%CI"""
            if n == 0:
                return 0.333, 0.0, 1.0
            a = prior_a + h
            b = prior_b + (n - h)
            mean = a / (a + b)
            # 正态近似CI
            var = a * b / ((a + b) ** 2 * (a + b + 1))
            std = math.sqrt(max(var, 1e-10))
            ci_lo = max(0.0, mean - 1.96 * std)
            ci_hi = min(1.0, mean + 1.96 * std)
            return mean, ci_lo, ci_hi

        # 2. 联赛命中率 (贝叶斯)
        if league:
            c.execute('''SELECT COUNT(*), SUM(had_hit) FROM verify_history
                WHERE pred_had_dir != '' AND league = ?''', (league,))
            row = c.fetchone()
            lg_total, lg_hits = row[0] or 0, row[1] or 0
            if lg_total >= 1:
                bayes_rate, ci_lo, ci_hi = _bayesian(lg_hits or 0, lg_total)
                feedback['league_rate'] = round(bayes_rate * 100, 1)
                feedback['league_samples'] = lg_total
                feedback['league_ci'] = f"{ci_lo*100:.0f}%-{ci_hi*100:.0f}%"

        # 3. 方向命中率 (贝叶斯)
        if had_dir:
            c.execute('''SELECT COUNT(*), SUM(had_hit) FROM verify_history
                WHERE pred_had_dir = ?''', (had_dir,))
            row = c.fetchone()
            dir_total, dir_hits = row[0] or 0, row[1] or 0
            if dir_total >= 1:
                bayes_rate, ci_lo, ci_hi = _bayesian(dir_hits or 0, dir_total)
                feedback['direction_rate'] = round(bayes_rate * 100, 1)
                feedback['direction_samples'] = dir_total
                feedback['direction_ci'] = f"{ci_lo*100:.0f}%-{ci_hi*100:.0f}%"

        # 4. 置信度校准 (贝叶斯)
        if conf_score >= 4.0:
            # 覆盖 4.0★(★★★★)/4.5★(★★★★½)/5.0★(★★★★★) 三档, 用 GLOB 精确排除高星误匹配
            c.execute('''SELECT COUNT(*), SUM(had_hit) FROM verify_history
                WHERE pred_had_dir != '' AND (
                    pred_had_conf GLOB '*★★★★★'
                    OR pred_had_conf GLOB '*★★★★½'
                    OR (pred_had_conf GLOB '*★★★★'
                        AND pred_had_conf NOT GLOB '*★★★★★'
                        AND pred_had_conf NOT GLOB '*★★★★½')
                )''')
            row = c.fetchone()
            hc_total, hc_hits = row[0] or 0, row[1] or 0
            if hc_total >= 1:
                bayes_rate, ci_lo, ci_hi = _bayesian(hc_hits or 0, hc_total)
                feedback['high_conf_rate'] = round(bayes_rate * 100, 1)
                feedback['high_conf_samples'] = hc_total
                feedback['high_conf_ci'] = f"{ci_lo*100:.0f}%-{ci_hi*100:.0f}%"
                # Ultra 7.7: 放宽阈值 0.55→0.50, 更早触发校准警告
                if bayes_rate < 0.50:
                    feedback['calibration_warning'] = '高置信度贝叶斯命中率偏低, 置信度评级可能过拟合'

        # 5. 赔率区间命中率 (贝叶斯)
        if odds and odds > 0:
            odds_min = max(1.0, odds - 0.3)
            odds_max = odds + 0.3
            c.execute('''SELECT COUNT(*), SUM(had_hit) FROM verify_history
                WHERE pred_had_dir != '' AND pred_had_odds BETWEEN ? AND ?''',
                (odds_min, odds_max))
            row = c.fetchone()
            o_total, o_hits = row[0] or 0, row[1] or 0
            if o_total >= 1:
                bayes_rate, ci_lo, ci_hi = _bayesian(o_hits or 0, o_total)
                feedback['odds_range_rate'] = round(bayes_rate * 100, 1)
                feedback['odds_range_samples'] = o_total
                feedback['odds_range_ci'] = f"{ci_lo*100:.0f}%-{ci_hi*100:.0f}%"

        if len(feedback) <= 2:
            return None

        # 生成建议 (基于贝叶斯后验, 更稳健)
        # Ultra 7.7: 放宽预警阈值 — 实证显示旧阈值(40/35/55)过保守
        recs = []
        if 'league_rate' in feedback and feedback['league_rate'] < 50:
            ci = feedback.get('league_ci', '?')
            recs.append(f"{league}贝叶斯命中率{feedback['league_rate']}%(CI:{ci})偏低")
        if 'direction_rate' in feedback and feedback['direction_rate'] < 45:
            ci = feedback.get('direction_ci', '?')
            recs.append(f"{had_dir}方向贝叶斯命中率{feedback['direction_rate']}%(CI:{ci})偏低")
        if 'high_conf_rate' in feedback and feedback['high_conf_rate'] < 55:
            ci = feedback.get('high_conf_ci', '?')
            recs.append(f"高置信度贝叶斯命中率{feedback['high_conf_rate']}%(CI:{ci})偏低")

        feedback['recommendation'] = '；'.join(recs) if recs else '历史规律正常(贝叶斯)'

        return feedback
    except Exception:
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass
