"""engine.confidence_calc — 置信度计算编排

从 v215_e2e.py `predict_match` 迁入，行为完全一致。
封装: bookmaker_intent 计算 + compute_confidence 调用 + 输出拆包。
仅返回下游实际使用的字段 (丢弃 had_conf_score/hhad_conf_score/had_delta 等死变量);
had_poisson_consistent 与扣星前/后分数仅用于 λ 冲突 A/B 星级诊断。
"""
from engine.confidence import compute_confidence
from engine.intent import analyze_bookmaker_intent


def run_confidence_calc(ctx, *, confidence_fn=compute_confidence,
                        intent_fn=analyze_bookmaker_intent, feedback_fn=None,
                        mu=None, upgrades=None, upg_params=None):
    """计算置信度并返回下游所需字段。

    ctx 必须包含:
      had_probs, hhad_final_probs, had_min_idx, hhad_final_idx,
      dq, _xg_is_proxy, _xg_data, _xg_home, _xg_away, scores,
      model_agreement, hhad, had_dir, hhad_dir, odds, hhad_odds_val,
      cup_leg_penalty_info, sp, had, had_open, had_dirs,
      v611_notes, v611_flags

    返回 dict: had_conf, hhad_conf, had_hit_rate, hhad_hit_rate,
               consistency_note, difficulty, historical_feedback, bookmaker_intent
    (v611_notes/v611_flags 在原容器上就地 extend/update)
    """
    had = ctx['had']; had_open = ctx['had_open']; had_dirs = ctx['had_dirs']
    sp = ctx['sp']
    v611_notes = ctx['v611_notes']; v611_flags = ctx['v611_flags']

    # Ultra 13.12: 庄家意图五档 — 初赔→即时赔资金动量 × 模型方向
    _bk_init_odds = sp.get('sporttery_bonus', {}).get('had_init')
    bookmaker_intent = intent_fn(
        had if had_open else None, _bk_init_odds,
        ctx['had_min_idx'] if had_open else None, had_dirs,
        had_probs=ctx.get('fused_probs') or ctx.get('had_probs'))

    _conf_ctx = {
        'had_probs': ctx['had_probs'], 'hhad_final_probs': ctx['hhad_final_probs'],
        'had_min_idx': ctx['had_min_idx'], 'hhad_final_idx': ctx['hhad_final_idx'],
        'dq': ctx['dq'], '_xg_is_proxy': ctx['_xg_is_proxy'], '_xg_data': ctx['_xg_data'],
        '_xg_home': ctx['_xg_home'], '_xg_away': ctx['_xg_away'], 'scores': ctx['scores'],
        'model_agreement': ctx['model_agreement'], 'hhad': ctx['hhad'],
        'had_dir': ctx['had_dir'], 'hhad_dir': ctx['hhad_dir'], 'odds': ctx['odds'],
        'hhad_odds_val': ctx['hhad_odds_val'], 'bookmaker_intent': bookmaker_intent,
        'cup_leg_penalty_info': ctx['cup_leg_penalty_info'], 'sp': sp,
        # V4 修复 (2027-01-01): 顶档护栏市场分歧需三腿去水隐含概率
        'had': ctx.get('had'),
    }
    _conf = confidence_fn(
        _conf_ctx, feedback_fn=feedback_fn,
        mu=mu, upgrades=upgrades, upg_params=upg_params)

    v611_notes.extend(_conf['notes'])
    v611_flags.update(_conf['flags'])

    return {
        'had_conf': _conf['had_conf'],
        'hhad_conf': _conf['hhad_conf'],
        'had_hit_rate': _conf['had_hit_rate'],
        'hhad_hit_rate': _conf['hhad_hit_rate'],
        'consistency_note': _conf['consistency_note'],
        'had_poisson_consistent': _conf['had_poisson_consistent'],
        'poisson_had_idx': _conf['poisson_had_idx'],
        'had_score_pre_poisson': _conf['had_score_pre_poisson'],
        'had_score_post_poisson': _conf['had_score_post_poisson'],
        'difficulty': _conf['difficulty'],
        'historical_feedback': _conf['historical_feedback'],
        'bookmaker_intent': bookmaker_intent,
    }
