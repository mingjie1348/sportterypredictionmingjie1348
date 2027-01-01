"""verification.core — 单场验证/评分 (从 v215_verify.py 迁入)

覆盖 HAD/HHAD 命中验证、主推命中验证、置信度校准与 RPS。
行为与拆分前完全一致; 依赖统计工具来自 verification.stats。

星级口径声明 (与 data.pred_log.STARS_CALIBER_* 同词表):
  HAD.conf  → post_swot (预测文件已在 SWOT 融合后写回, 原值在 conf_old)
  HHAD.conf → pre_swot  (SWOT 融合不调整 HHAD)
报表/校准分档使用这些 conf 时必须按此口径解读, 不得与库内 pre_swot 星级混算。
"""
import math
import re

from domain.textfmt import top3_options as _top3_options
from engine.formatting import parse_pct_triple, stars_to_score
from engine.thresholds import (CALIBRATION_EXPECTED, CALIBRATION_LABELS,
                               CALIBRATION_TIERS, star_tier_calibration)
from verification.directions import cmp_dir as _cmp_dir, norm_dir as _norm_dir
from verification.stats import _CAL_DIRS, _cal_parse_probs, _wilson_interval

PRED_HAD_STAR_CALIBER = 'post_swot'
PRED_HHAD_STAR_CALIBER = 'pre_swot'


def _pred_degraded_from_meta(meta):
    """从预测 meta 提取降级来源标记; 无降级证据时返回 None(不猜测、不填默认值)。"""
    if not isinstance(meta, dict):
        return None
    if meta.get('primary_source_available') is False:
        ps = (meta.get('primary_source') or '').strip()
        return f'primary_source_unavailable:{ps}' if ps else 'primary_source_unavailable'
    return None


def verify_prediction(pred_data, result_data):
    """验证单场预测
    返回验证结果字典
    """
    pred = pred_data['prediction']

    # 预测的HAD方向
    # 星级口径: HAD.conf 取预测文件 (已过 Phase 5 SWOT 融合, 原值在 conf_old)
    #           → post_swot; HHAD 不受 SWOT 调整 → pre_swot。两者不可互换。
    pred_had = pred.get('HAD', {})
    pred_had_dir = pred_had.get('dir', '')  # 胜/平/负

    # 预测的HHAD方向 (conf 口径 pre_swot, 见上)
    pred_hhad = pred.get('HHAD', {})
    pred_hhad_dir = pred_hhad.get('dir', '')  # 让胜/让平/让负

    # 实际结果
    actual_had = result_data['had_result']
    actual_hhad = result_data['hhad_result']

    # 验证
    # Ultra 13.5: HAD未开盘/无方向时 had_hit=None (不参与命中率统计, 避免误判为未命中)
    _had_valid = _norm_dir(pred_had_dir) in ('胜', '平', '负')
    if not _had_valid or _norm_dir(actual_had) not in ('胜', '平', '负'):
        # 无有效预测方向, 或赛果方向缺失 → 不判定 (None), 不写成未命中
        had_hit = None
    else:
        had_hit = _cmp_dir(pred_had_dir, actual_had)
    # Ultra 13.5: HHAD方向归一化 — 受让胜/让胜→胜, 受让平/让平→平, 受让负/让负→负
    # (受让盘(+1)与让盘(-1)的末字才是方向, 直接字符串比较会误判 007 受让胜=让胜)
    # 归一化统一走模块级 _norm_dir; 无法归一的标签返回 None → 判为不可判定(不写成未中)
    _hhad_valid = _norm_dir(pred_hhad_dir) in ('胜', '平', '负')
    if not _hhad_valid or not actual_hhad:
        # 无有效让球方向, 或让球盘/让球赛果缺失 → 不判定 (None), 不写成未命中
        hhad_hit = None
    else:
        hhad_hit = _cmp_dir(pred_hhad_dir, actual_hhad)

    # 比分预测验证 (top3)
    score_pred = pred.get('score', {})
    top3_str = score_pred.get('top3', '')
    _hs = result_data.get('home_score')
    _as = result_data.get('away_score')
    # 比分缺失 → '数据未获取' + score_hit=None (禁止 "None-None"/0 占位)
    actual_score = f"{_hs}-{_as}" if _hs is not None and _as is not None else '数据未获取'

    # 解析top3比分 (P2-4: 兼容 '2-1:18.5%' / '2-1(18%)' / '2-1：18%' 等展示格式, 避免漏采)
    # 合并点 2: 统一走 domain.textfmt (CRS/TTG/HAFU 同构格式), 选项形状等价旧正则
    top3_scores = _top3_options(top3_str, opt_re=r'\d+-\d+')
    if _hs is None or _as is None or not top3_scores:
        score_hit = None
    else:
        score_hit = actual_score in top3_scores

    # 总进球验证
    actual_total = result_data['total_goals']

    # 半全场验证 (Pro 3.2)
    pred_hf = pred.get('half_full') or {}
    pred_hf_main = pred_hf.get('main', '')  # 如 "胜胜(35.2%)"
    # P2-3: 白名单正则提取半全场组合 (兼容前导空格/展示前缀); 不匹配 → '' (不可判定 None, 不误判 False)
    _hf_m = re.match(r'\s*(?:主推[:：]?\s*)?([胜平负])([胜平负])', str(pred_hf_main or ''))
    pred_hf_combo = f'{_hf_m.group(1)}{_hf_m.group(2)}' if _hf_m else ''

    # 计算实际半全场结果 (半场缺失 → 不判定, hf_hit=None, 禁止按 0:0 处理)
    half_home = result_data.get('half_home')
    half_away = result_data.get('half_away')
    actual_hf_combo = ''
    hf_hit = None
    _actual_ft = _norm_dir(actual_had)
    if (half_home is not None and half_away is not None
            and _actual_ft in ('胜', '平', '负')):
        if half_home > half_away:
            actual_ht = '胜'
        elif half_home == half_away:
            actual_ht = '平'
        else:
            actual_ht = '负'
        actual_hf_combo = f"{actual_ht}{_actual_ft}"
        hf_hit = pred_hf_combo == actual_hf_combo if pred_hf_combo else None

    # 总进球数验证 (Pro 3.2: 体彩第三种玩法)
    pred_tg = pred.get('total_goals', {})
    pred_tg_main = pred_tg.get('main', '')  # 如 "3球(23.5%)"
    # 提取预测总进球数 (如 "3球" → "3", "7+球" → "7+")
    pred_tg_combo = ''
    if pred_tg_main:
        m = re.match(r'(\d+\+?)球', pred_tg_main)
        if m:
            pred_tg_combo = m.group(1)

    # 计算实际总进球数类别 (总进球缺失 → 不判定, tg_hit=None)
    actual_tg_label = ''
    # P2-2: total_goals=-1 是「赛果未获取」占位, 不得当作合法标签 ('-1')
    if actual_total is not None and actual_total >= 0:
        actual_tg_label = '7+' if actual_total >= 7 else str(actual_total)

    tg_hit = (pred_tg_combo == actual_tg_label
              if pred_tg_combo and actual_tg_label else None)

    # 检查实际总进球数是否在预测Top3中
    # (合并点 2: 统一解析; 旧正则 (\d+\+?)球 的分组不含'球'后缀, 这里去尾保持等价)
    pred_tg_top3_str = pred_tg.get('top3', '')
    pred_tg_top3_labels = []
    if pred_tg_top3_str:
        pred_tg_top3_labels = [o[:-1] for o in _top3_options(pred_tg_top3_str,
                                                             opt_re=r'\d+\+?球')]
    tg_top3_hit = (actual_tg_label in pred_tg_top3_labels
                   if pred_tg_top3_labels and actual_tg_label else None)

    # Ultra 6.0: 验证cross_market主推方向
    cross_market = pred.get('cross_market', {})
    primary_bet = cross_market.get('primary_bet') if cross_market else None
    pb_hit = None
    if primary_bet:
        pb_option = primary_bet.get('option', '')
        pb_market = primary_bet.get('market', '')
        if pb_market == 'HAD':
            pb_hit = _cmp_dir(pb_option.replace('HAD', ''), actual_had)
        elif pb_market == 'HHAD':
            pb_hit = _cmp_dir(pb_option.replace('HHAD', ''), actual_hhad)
        elif pb_market == 'HAD双选' and actual_had in ('胜', '平', '负'):
            if '胜平' in pb_option:
                pb_hit = actual_had in ('胜', '平')
            elif '平负' in pb_option:
                pb_hit = actual_had in ('平', '负')
            elif '胜负' in pb_option:
                pb_hit = actual_had in ('胜', '负')
        elif pb_market == 'HHAD双选':
            hhad_result = _norm_dir(actual_hhad)
            if hhad_result is not None:
                if '让胜让平' in pb_option:
                    pb_hit = hhad_result in ('胜', '平')
                elif '让胜让负' in pb_option:
                    pb_hit = hhad_result in ('胜', '负')
                elif '让平让负' in pb_option:
                    pb_hit = hhad_result in ('平', '负')

    result = {
        'key': '',
        'home': result_data['home'],
        'away': result_data['away'],
        'league': result_data['league'],
        'actual_score': actual_score,
        # 半场缺失 → '' (入库解析为 NULL), 禁止拼成 "None-None"
        'half_score': (f"{half_home}-{half_away}"
                       if half_home is not None and half_away is not None else ''),
        'actual_had': actual_had,
        'actual_hhad': actual_hhad,
        'actual_hf': actual_hf_combo,
        'actual_tg': actual_tg_label,
        'goal_line': result_data['goal_line'],
        'total_goals': actual_total,
        'pred_had_dir': pred_had_dir,
        'pred_had_odds': pred_had.get('odds'),
        'pred_had_conf': pred_had.get('conf'),
        'pred_had_p': pred_had.get('p'),
        'pred_hhad_dir': pred_hhad_dir,
        'pred_hhad_odds': pred_hhad.get('odds'),
        'pred_hhad_conf': pred_hhad.get('conf'),
        'pred_hhad_p': pred_hhad.get('p'),
        'pred_hf_combo': pred_hf_combo,
        'pred_hf_main': pred_hf_main,
        'pred_tg_main': pred_tg_main,
        'pred_tg_top3': pred_tg.get('top3', ''),
        'pred_top3': top3_str,
        'pred_score_main': score_pred.get('main_dir') or '',
        'pred_market_gl': score_pred.get('market_gl_str') or '',
        'pred_file': pred_data['file'],
        'had_hit': had_hit,
        'hhad_hit': hhad_hit,
        'score_hit': score_hit,
        'hf_hit': hf_hit,
        'tg_hit': tg_hit,
        'tg_top3_hit': tg_top3_hit,
        'had_odds': result_data['had_odds'],
        'pb_hit': pb_hit,
        'pb_option': primary_bet.get('option', '') if primary_bet else '',
        'pb_market': primary_bet.get('market', '') if primary_bet else '',
        'pb_odds': primary_bet.get('odds') if primary_bet else None,
        'prediction': pred,
        'difficulty': pred.get('difficulty'),
        'model_agreement': pred.get('model_agreement'),
    }
    return result


def calibrate_confidence(verified_matches):
    """置信度校准分析 (Pro 3.1: 5星制)
    
    按置信度分为3档校准命中率:
    高 (4.0★+): 应 >= 60%
    中 (2.5-3.5★): 应 >= 45%
    低 (<2.5★, 含 ½): 应 < 50%

    返回: {
        'calibration': [
            {'level': '★★★★+', 'total': N, 'hits': N, 'rate': X%, 'expected': '>=60%', 'status': 'good/warn'},
            ...
        ],
        'summary': '...',
    }
    """
    # P1-8: 分档阈值与标签统一由 engine.thresholds 定义
    conf_groups = {level: [] for level in CALIBRATION_TIERS}
    skipped_no_stars = 0
    skipped_no_result = 0
    for v in verified_matches:
        score = stars_to_score(v.get('pred_had_conf'))
        if score is None:
            skipped_no_stars += 1
            continue
        if v.get('had_hit') is None:
            skipped_no_result += 1
            continue
        conf_groups[star_tier_calibration(score)].append(v)

    results = []
    expected_map = CALIBRATION_EXPECTED
    label_map = CALIBRATION_LABELS
    for level in CALIBRATION_TIERS:
        matches = conf_groups[level]
        if not matches:
            continue
        hits = sum(1 for v in matches if v.get('had_hit'))
        rate = hits / len(matches) * 100
        threshold = expected_map[level]
        if level == '低(<2.5)':
            status = 'good' if rate < 50 else 'warn'
        else:
            status = 'good' if rate >= threshold else 'warn'
        # Ultra 19.0: 小样本区间 + 与实际预测概率的偏差
        lo, hi = _wilson_interval(hits, len(matches))
        pred_probs = []
        prob_hits = 0
        for v in matches:
            probs = _cal_parse_probs(v.get('pred_had_p', ''))
            d = str(v.get('pred_had_dir') or '')
            if probs and d in _CAL_DIRS:
                pred_probs.append(probs[_CAL_DIRS.index(d)])
                prob_hits += 1 if v.get('had_hit') else 0
        n_with_prob = len(pred_probs)
        mean_pred = (sum(pred_probs) / n_with_prob) if n_with_prob else None
        # P2-7: gap / significant 统一用「有可解析概率的样本」子集 (与 mean_pred 同分母),
        # 原实现用整档命中率对比子集均值, 两个分母不一致。
        rate_prob = (prob_hits / n_with_prob) if n_with_prob else None
        lo_p, hi_p = _wilson_interval(prob_hits, n_with_prob) if n_with_prob else (0.0, 0.0)
        gap = (rate_prob - mean_pred) if mean_pred is not None else None
        results.append({
            'level': label_map[level], 'total': len(matches), 'hits': hits,
            'n_with_prob': n_with_prob,
            'rate': round(rate, 1), 'expected': f'>={threshold}%' if threshold > 0 else '<50%',
            'status': status,
            'ci95': [round(lo, 4), round(hi, 4)],
            'rate_with_prob': round(rate_prob * 100, 1) if rate_prob is not None else None,
            'mean_pred': round(mean_pred, 4) if mean_pred is not None else None,
            'gap': round(gap, 4) if gap is not None else None,
            'significant': bool(mean_pred is not None and (hi_p < mean_pred or lo_p > mean_pred)),
        })

    # 生成摘要
    if not results:
        summary = '无置信度数据，无法校准。'
    else:
        parts = []
        for r in results:
            tag = '达标' if r['status'] == 'good' else '未达标'
            parts.append(f"{r['level']} {r['hits']}/{r['total']}={r['rate']}%({tag})")
        summary = '；'.join(parts)
    if skipped_no_stars:
        summary += f'；跳过无星级/缺失 {skipped_no_stars} 场'
    if skipped_no_result:
        summary += f'；跳过赛果不可判定 {skipped_no_result} 场'

    # 分档加权校准误差: 权重与 gap 均基于「有概率样本」n_with_prob, 与全局 ece 分母口径一致
    _num_ece = _den_ece = 0.0
    for r in results:
        n_p = r.get('n_with_prob') or 0
        if r.get('gap') is None or n_p <= 0:
            continue
        _num_ece += n_p * abs(r['gap'])
        _den_ece += n_p
    tier_ece = round(_num_ece / _den_ece, 4) if _den_ece else None

    return {'calibration': results, 'summary': summary, 'tier_ece': tier_ece,
            'skipped_no_stars': skipped_no_stars,
            'skipped_no_result': skipped_no_result}


def calculate_rps(verified_matches):
    """Ranked Probability Score (Ultra 6.0 — 替代二元Brier)
    
    RPS是评估有序多分类(负<平<胜)概率预测的proper scoring rule。
    比二元Brier更准确，因为足球1X2有自然顺序。
    
    RPS = (1/(r-1)) * Σ_{i=1}^{r-1} (Σ_{j=1}^{i} p_j - Σ_{j=1}^{i} a_j)^2
    
    其中r=3(胜/平/负), p_j=预测概率, a_j=实际结果(0或1)
    
    参考: Constantinou & Fenton (2012) [$TRAE_REF](https://ideas.repec.org/a/bpj/jqsprt/v8y2012i1n12.html)
    
    返回: {'rps': float, 'log_loss': float, 'interpretation': str}
    """
    rps_scores = []
    log_loss_scores = []
    
    for v in verified_matches:
        # 统一严格概率解析: 非法/NaN/非三向/总和偏离 100±2pp 一律跳过, 不静默吞异常
        probs = parse_pct_triple(v.get('pred_had_p'))
        if probs is None:
            continue

        # 实际结果向量直接由 actual_had 构造, 不依赖 pred_dir 与 had_hit 分支耦合
        actual_had = _norm_dir(v.get('actual_had'))
        if actual_had not in _CAL_DIRS:
            continue
        actual = [0, 0, 0]
        actual[_CAL_DIRS.index(actual_had)] = 1
        
        # RPS计算: 累积概率差
        rps = 0.0
        for i in range(2):  # r-1=2
            cum_pred = sum(probs[:i+1])
            cum_actual = sum(actual[:i+1])
            rps += (cum_pred - cum_actual) ** 2
        rps /= 2.0  # r-1=2
        rps_scores.append(rps)
        
        # Log Loss: -Σ a_j * log(p_j)
        log_loss = 0.0
        for j in range(3):
            if actual[j] > 0:
                log_loss -= actual[j] * math.log(max(probs[j], 1e-10))
        log_loss_scores.append(log_loss)
    
    if not rps_scores:
        return {'rps': None, 'log_loss': None, 'interpretation': '数据不足'}
    
    avg_rps = sum(rps_scores) / len(rps_scores)
    avg_ll = sum(log_loss_scores) / len(log_loss_scores)
    
    if avg_rps < 0.15:
        interp = '优秀'
    elif avg_rps < 0.20:
        interp = '良好'
    elif avg_rps < 0.25:
        interp = '一般'
    else:
        interp = '需改进'
    
    return {
        'rps': round(avg_rps, 4),
        'log_loss': round(avg_ll, 4),
        'interpretation': interp,
        'n_samples': len(rps_scores),
    }


__all__ = [
    '_pred_degraded_from_meta',
    'verify_prediction',
    'calibrate_confidence',
    'calculate_rps',
    'PRED_HAD_STAR_CALIBER',
    'PRED_HHAD_STAR_CALIBER',
]
