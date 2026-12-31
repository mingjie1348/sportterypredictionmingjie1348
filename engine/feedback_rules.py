"""engine.feedback_rules — 历史命中率反馈的统计判定规则 (单一来源)

B-P0-5: 反馈判定不再用"点估计 < 绝对阈值", 改为 Beta-Binomial 后验概率判定:
  - 组命中率低于全局: P(θ_group < θ_global) >= prob_below_global (0.85)
  - 高置信校准警告:   P(θ_highconf < 0.50) >= warning_prob (0.90)
  - 高置信严重偏低:   P(θ_highconf < 0.45 / 0.40) >= severe_prob (0.90)
并对同一场的历史反馈总扣星设上限 (max_penalty_per_match = 1.0★)。

阈值与最小样本只在这里定义; data/feedback.py (判定/输出字段) 与
engine/confidence.py (扣星) 共用同一份规则。
P1-4 起可由 predictions/bayesian_params.json 覆盖 (见 engine/bayesian_config.py)。
"""
from __future__ import annotations

from engine.bayesian_config import load_bayesian_params

def get_feedback_rules():
    """当前生效的反馈规则 (predictions/bayesian_params.json 可覆盖)。"""
    return load_bayesian_params()['feedback']


# 兼容旧引用: 默认值副本; 运行时判定一律走 get_feedback_rules()
FEEDBACK_RULES = get_feedback_rules()


def evaluate_feedback_triggers(feedback, rules=None):
    """根据反馈 dict 中的后验概率字段判定触发项与扣星。

    返回 {'triggers': [str], 'penalty': float, 'cap_score': float|None,
          'warning': bool}
    """
    r = rules or get_feedback_rules()
    if not isinstance(feedback, dict):
        return {'triggers': [], 'penalty': 0.0, 'cap_score': None, 'warning': False}
    ms = r['min_samples']
    triggers = []

    if ((feedback.get('league_samples') or 0) >= ms['league']
            and (feedback.get('league_p_below_global') or 0.0) >= r['prob_below_global']):
        triggers.append('league')
    if ((feedback.get('direction_samples') or 0) >= ms['direction']
            and (feedback.get('direction_p_below_global') or 0.0) >= r['prob_below_global']):
        triggers.append('direction')

    warning = False
    if (feedback.get('high_conf_samples') or 0) >= ms['high_conf']:
        if (feedback.get('high_conf_p_below_50') or 0.0) >= r['warning_prob']:
            triggers.append('calibration_warning')
            warning = True
        if (feedback.get('high_conf_p_below_45') or 0.0) >= r['severe_prob']:
            triggers.append('high_conf_45')
        if (feedback.get('high_conf_p_below_40') or 0.0) >= r['severe_prob']:
            triggers.append('high_conf_40')

    penalty = min(len(triggers) * r['penalty_per_trigger'],
                  r['max_penalty_per_match'])
    cap = r['cap_score'] if 'high_conf_40' in triggers else None
    return {'triggers': triggers, 'penalty': round(penalty, 2),
            'cap_score': cap, 'warning': warning}
