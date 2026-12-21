"""verification.core — 单场验证/评分 (从 v215_verify.py 迁入)

覆盖 HAD/HHAD 命中验证、投注指南验证、ROI、置信度校准与 RPS。
行为与拆分前完全一致; 依赖统计工具来自 verification.stats。

星级口径声明 (与 data.pred_log.STARS_CALIBER_* 同词表):
  HAD.conf  → post_swot (预测文件已在 SWOT 融合后写回, 原值在 conf_old)
  HHAD.conf → pre_swot  (SWOT 融合不调整 HHAD)
报表/校准分档使用这些 conf 时必须按此口径解读, 不得与库内 pre_swot 星级混算。
"""
import math
import re

from engine.formatting import normalize_odds, stars_to_score
from engine.four_tier import _parse_probs, classify
from verification.directions import cmp_dir as _cmp_dir, norm_dir as _norm_dir
from verification.stats import (_CAL_DIRS, _cal_parse_probs, _wilson_interval,
                                recompute_primary_hit)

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
        had_hit = pred_had_dir == actual_had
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

    # 解析top3比分
    top3_scores = re.findall(r'(\d+-\d+):\d+\.\d', top3_str)
    if _hs is None or _as is None or not top3_scores:
        score_hit = None
    else:
        score_hit = actual_score in top3_scores

    # 总进球验证
    actual_total = result_data['total_goals']

    # 半全场验证 (Pro 3.2)
    pred_hf = pred.get('half_full') or {}
    pred_hf_main = pred_hf.get('main', '')  # 如 "胜胜(35.2%)"
    # 提取预测组合 (前两个字)
    pred_hf_combo = pred_hf_main[:2] if len(pred_hf_main) >= 2 else ''

    # 计算实际半全场结果 (半场缺失 → 不判定, hf_hit=None, 禁止按 0:0 处理)
    half_home = result_data.get('half_home')
    half_away = result_data.get('half_away')
    actual_hf_combo = ''
    hf_hit = None
    if half_home is not None and half_away is not None and actual_had:
        if half_home > half_away:
            actual_ht = '胜'
        elif half_home == half_away:
            actual_ht = '平'
        else:
            actual_ht = '负'
        actual_ft = actual_had  # 全场结果 = HAD结果
        actual_hf_combo = f"{actual_ht}{actual_ft}"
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
    if actual_total is not None:
        actual_tg_label = '7+' if actual_total >= 7 else str(actual_total)

    tg_hit = (pred_tg_combo == actual_tg_label
              if pred_tg_combo and actual_tg_label else None)

    # 检查实际总进球数是否在预测Top3中
    pred_tg_top3_str = pred_tg.get('top3', '')
    pred_tg_top3_labels = []
    if pred_tg_top3_str:
        pred_tg_top3_labels = re.findall(r'(\d+\+?)球', pred_tg_top3_str)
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
    # Pro 3.0: 计算单场投注ROI
    result['roi'] = calculate_roi(result)
    return result


def verify_bet_guide(pred_data, result_data):
    """验证旧四档参考与 PDF 主推，两者不是当前方案 B 投注指南。

    旧四档仅用于历史对照，不参与当前注单生成：
      draw/single → HAD；cover → HHAD；avoid → 不买。
    PDF 主推读取 cross_market.primary_bet，与四档结果分开返回。

    返回 {level, bet, hit, guide_market, guide_source,
          primary_market, primary_bet, primary_hit}
    """
    pred = pred_data.get('prediction', {})
    meta = pred_data.get('meta', {})
    had = pred.get('HAD', {})
    hh = pred.get('HHAD', {})
    league = meta.get('league', '')
    handicap = hh.get('handicap')
    had_open = had.get('had_open', True)

    actual_had = result_data.get('had_result', '')
    actual_hhad = result_data.get('hhad_result', '')

    # ===== 旧四档参考 =====
    if not had_open:
        hh_dir = hh.get('dir', '')
        if hh_dir:
            level, bet, guide_market = 'single', hh_dir, 'HHAD'
            hit = _cmp_dir(hh_dir, actual_hhad)
        else:
            level, bet, hit, guide_market = 'avoid', '', None, ''
    else:
        w, dr, l = _parse_probs(had.get('p', '0/0/0'))
        argmax_p = max(w, dr, l)
        level, _reason, _ds, _dsr, _dv, _dvr = classify(dr, argmax_p, w, l, league)
        if level == 'draw':
            bet, guide_market = '平', 'HAD'
            hit = _cmp_dir('平', actual_had)
        elif level == 'single':
            bet, guide_market = had.get('dir', ''), 'HAD'
            hit = _cmp_dir(bet, actual_had) if bet else None
        elif level == 'cover':
            guide_market = 'HHAD'
            if handicap is not None:
                try:
                    bet = '受让胜' if float(handicap) > 0 else '让负'
                except (TypeError, ValueError):
                    bet = hh.get('dir', '')
            else:
                bet = hh.get('dir', '')
            hit = _cmp_dir(bet, actual_hhad) if bet else None
        else:  # avoid
            bet, hit, guide_market = '', None, ''

    # ===== PDF 主推 =====
    cmb = pred.get('cross_market') or {}
    pb = cmb.get('primary_bet') or {}
    primary_market = pb.get('market', '')
    primary_opt = pb.get('option', '')
    if primary_market == 'HAD':
        primary_bet = primary_opt.replace('HAD', '')
    elif primary_market == 'HHAD':
        primary_bet = primary_opt.replace('HHAD', '')
    else:
        primary_bet = ''
    primary_hit = recompute_primary_hit({
        'primary_market': primary_market,
        'pb_option': primary_opt,
        'actual_had': actual_had,
        'actual_hhad': actual_hhad,
    })

    return {'level': level, 'bet': bet, 'hit': hit,
            'guide_market': guide_market, 'guide_source': 'legacy_four_tier',
            'primary_market': primary_market, 'primary_bet': primary_bet, 'primary_hit': primary_hit}


# ============================================================
# Phase 4.5: Pro 3.0 高级验证指标
# ============================================================
def calculate_roi(verified_match):
    """计算单场比赛的投注ROI (基于Kelly投注)
    
    如果预测HAD命中: 返回 = (odds - 1) * stake
    如果未命中: 返回 = -stake
    stake使用固定1单位(简化计算)
    """
    pred_odds = normalize_odds(verified_match.get('pred_had_odds'))
    had_hit = verified_match.get('had_hit')
    if pred_odds is None or had_hit is None:
        return {'bet': None, 'return': None, 'roi': None, 'profitable': None}

    bet = 1.0  # 固定1单位投注
    if had_hit:
        ret = (pred_odds - 1) * bet
        roi = (ret / bet) * 100
    else:
        ret = -bet
        roi = -100.0

    return {
        'bet': bet,
        'return': round(ret, 2),
        'roi': round(roi, 1),
        'profitable': had_hit,
    }


def calibrate_confidence(verified_matches):
    """置信度校准分析 (Pro 3.1: 5星制)
    
    按置信度分为3档校准命中率:
    高 (4.0★+): 应 >= 60%
    中 (2.5-3.5★): 应 >= 45%
    低 (1.0-2.0★): 应 < 50%
    
    返回: {
        'calibration': [
            {'level': '★★★★+', 'total': N, 'hits': N, 'rate': X%, 'expected': '>=60%', 'status': 'good/warn'},
            ...
        ],
        'summary': '...',
    }
    """
    # Pro 3.1: 使用stars_to_score进行分组(兼容旧3星格式)
    conf_groups = {'高(4.0+)': [], '中(2.5-3.5)': [], '低(1.0-2.0)': []}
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
        if score >= 4.0:
            conf_groups['高(4.0+)'].append(v)
        elif score >= 2.5:
            conf_groups['中(2.5-3.5)'].append(v)
        else:
            conf_groups['低(1.0-2.0)'].append(v)

    results = []
    expected_map = {'高(4.0+)': 60, '中(2.5-3.5)': 45, '低(1.0-2.0)': 0}
    label_map = {'高(4.0+)': '★★★★+', '中(2.5-3.5)': '★★~★★★½', '低(1.0-2.0)': '★~★★'}
    for level in ['高(4.0+)', '中(2.5-3.5)', '低(1.0-2.0)']:
        matches = conf_groups[level]
        if not matches:
            continue
        hits = sum(1 for v in matches if v.get('had_hit'))
        rate = hits / len(matches) * 100
        threshold = expected_map[level]
        if level == '低(1.0-2.0)':
            status = 'good' if rate < 50 else 'warn'
        else:
            status = 'good' if rate >= threshold else 'warn'
        # Ultra 19.0: 小样本区间 + 与实际预测概率的偏差
        lo, hi = _wilson_interval(hits, len(matches))
        pred_probs = []
        for v in matches:
            probs = _cal_parse_probs(v.get('pred_had_p', ''))
            d = str(v.get('pred_had_dir') or '')
            if probs and d in _CAL_DIRS:
                pred_probs.append(probs[_CAL_DIRS.index(d)])
        mean_pred = (sum(pred_probs) / len(pred_probs)) if pred_probs else None
        gap = (rate / 100 - mean_pred) if mean_pred is not None else None
        results.append({
            'level': label_map[level], 'total': len(matches), 'hits': hits,
            'rate': round(rate, 1), 'expected': f'>={threshold}%' if threshold > 0 else '<50%',
            'status': status,
            'ci95': [round(lo, 4), round(hi, 4)],
            'mean_pred': round(mean_pred, 4) if mean_pred is not None else None,
            'gap': round(gap, 4) if gap is not None else None,
            'significant': bool(mean_pred is not None and (hi < mean_pred or lo > mean_pred)),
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

    # Ultra 19.0: 分档加权校准误差 (只统计有预测概率的档)
    _num_ece = _den_ece = 0.0
    for r in results:
        if r.get('gap') is None:
            continue
        _num_ece += r['total'] * abs(r['gap'])
        _den_ece += r['total']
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
        p_str = str(v.get('pred_had_p', ''))
        pred_dir = v.get('pred_had_dir', '')
        if not p_str or not pred_dir or p_str == 'N/A':
            continue
        
        try:
            probs = [float(x.strip().rstrip('%')) / 100 for x in p_str.split('/')]
            if len(probs) != 3 or sum(probs) <= 0:
                continue
            # 字符串概率保留位可能造成总和略偏离1, 先归一化保证 proper scoring rule 口径
            probs = [x / sum(probs) for x in probs]
        except:
            continue

        # 实际结果向量: 胜=[1,0,0], 平=[0,1,0], 负=[0,0,1]
        actual_idx = ['胜', '平', '负'].index(pred_dir) if pred_dir in ['胜','平','负'] else -1
        if actual_idx < 0:
            continue
        
        # 只验证实际命中的方向
        if v.get('had_hit'):
            actual = [0, 0, 0]
            actual[actual_idx] = 1
        else:
            # 未命中，需要找到实际结果
            actual_had = v.get('actual_had', '')
            if actual_had in ['胜', '平', '负']:
                actual = [0, 0, 0]
                actual_idx_actual = ['胜', '平', '负'].index(actual_had)
                actual[actual_idx_actual] = 1
            else:
                continue
        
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
    'verify_bet_guide',
    'calculate_roi',
    'calibrate_confidence',
    'calculate_rps',
    'PRED_HAD_STAR_CALIBER',
    'PRED_HHAD_STAR_CALIBER',
]
