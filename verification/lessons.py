"""verification.lessons — 基于验证结果的纯文本回归分析 (全数据模式)

产出写入 verify_stats.lessons 数据库字段, 不生成任何 PDF/HTML 报告文件。
口径: 只统计有预测/可判定的场次, 不可判定场次不计入分母。
"""
from engine.formatting import normalize_odds, stars_to_score
from engine.thresholds import STAR_TIER_HIGH
from verification.stats import recompute_primary_hit


def generate_lessons(verified_matches, stats):
    """根据验证结果自动生成回归分析文本 (Ultra 2.0: 只统计有预测的场次)"""
    lessons = []
    # HAD/HHAD 或主推任一有预测即纳入; 不能因 HAD 未开盘漏掉 HHAD 主推。
    pred_matches = [v for v in verified_matches
                    if v.get('pred_had_dir') not in (None, '', '无预测')
                    or v.get('pred_hhad_dir') not in (None, '', '无预测')
                    or v.get('pb_option') or v.get('primary_bet')]

    total = len(pred_matches)
    had_hits = sum(1 for v in pred_matches if v['had_hit'])
    hhad_hits = sum(1 for v in pred_matches if v['hhad_hit'])
    score_hits = sum(1 for v in pred_matches if v['score_hit'])
    had_den = sum(1 for v in pred_matches if v.get('had_hit') is not None)
    hhad_den = sum(1 for v in pred_matches if v.get('hhad_hit') is not None)
    score_den = sum(1 for v in pred_matches if v.get('score_hit') is not None)

    if total == 0:
        return '本次验证无有效预测数据。'

    had_rate = had_hits / had_den * 100 if had_den else None
    hhad_rate = hhad_hits / hhad_den * 100 if hhad_den else None
    had_rate_text = f'{had_rate:.0f}%' if had_rate is not None else 'N/A'
    hhad_rate_text = f'{hhad_rate:.0f}%' if hhad_rate is not None else 'N/A'
    score_rate_text = f'{score_hits / score_den * 100:.0f}%' if score_den else 'N/A'
    lessons.append(f'整体命中率: HAD {had_rate_text} ({had_hits}/{had_den}), '
                   f'HHAD {hhad_rate_text} ({hhad_hits}/{hhad_den})。'
                   f'比分Top3命中率 {score_hits}/{score_den} = {score_rate_text}。')

    low_odds_matches = [v for v in pred_matches if v.get('had_hit') is not None
                        and (odds := normalize_odds(v.get('pred_had_odds'))) is not None
                        and odds < 1.8]
    if low_odds_matches:
        low_hits = sum(1 for v in low_odds_matches if v['had_hit'])
        low_rate = low_hits / len(low_odds_matches) * 100
        lessons.append(f'低赔率(≤1.80)主胜/客胜: {low_hits}/{len(low_odds_matches)} = {low_rate:.0f}%。'
                       '低赔率方向在本次验证中' + ('表现稳定' if low_rate >= 70 else '存在风险') + '。')

    high_odds_matches = [v for v in pred_matches if v.get('had_hit') is not None
                         and (odds := normalize_odds(v.get('pred_had_odds'))) is not None
                         and odds > 2.5]
    if high_odds_matches:
        high_hits = sum(1 for v in high_odds_matches if v['had_hit'])
        high_rate = high_hits / len(high_odds_matches) * 100
        lessons.append(f'高赔率(>2.50)方向: {high_hits}/{len(high_odds_matches)} = {high_rate:.0f}%。'
                       '高赔率方向' + ('有价值' if high_rate >= 40 else '风险较高，建议谨慎') + '。')

    both_rows = [v for v in pred_matches
                 if v.get('had_hit') is not None and v.get('hhad_hit') is not None]
    both_correct = sum(1 for v in both_rows if v['had_hit'] and v['hhad_hit'])
    both_wrong = sum(1 for v in both_rows if not v['had_hit'] and not v['hhad_hit'])
    lessons.append(f'HAD与HHAD同时命中: {both_correct}/{len(both_rows)}，'
                   f'同时未中: {both_wrong}/{len(both_rows)}。'
                   '当HAD和HHAD方向一致时置信度更高。')

    hhad_let_win = [v for v in pred_matches
                    if v.get('hhad_hit') is not None and v['pred_hhad_dir'] == '让胜']
    hhad_let_loss = [v for v in pred_matches
                     if v.get('hhad_hit') is not None and v['pred_hhad_dir'] == '让负']
    hhad_let_draw = [v for v in pred_matches
                     if v.get('hhad_hit') is not None and v['pred_hhad_dir'] == '让平']

    for dir_name, matches_list in [('让胜', hhad_let_win), ('让负', hhad_let_loss), ('让平', hhad_let_draw)]:
        if matches_list:
            hits = sum(1 for v in matches_list if v['hhad_hit'])
            rate = hits / len(matches_list) * 100
            lessons.append(f'HHAD{dir_name}方向: {hits}/{len(matches_list)} = {rate:.0f}%。')

    total_goals_list = [v['total_goals'] for v in pred_matches
                        if isinstance(v.get('total_goals'), (int, float))
                        and v['total_goals'] >= 0]
    if total_goals_list:
        avg_goals = sum(total_goals_list) / len(total_goals_list)
        over_2_5 = sum(1 for g in total_goals_list if g >= 3)
        under_2_5 = sum(1 for g in total_goals_list if g <= 2)
        lessons.append(f'总进球分析: 场均{avg_goals:.1f}球, 大2.5球 {over_2_5}场, 小2.5球 {under_2_5}场。')

    high_conf = [v for v in pred_matches
                 if v.get('had_hit') is not None
                 and (score := stars_to_score(v.get('pred_had_conf'))) is not None
                 and score >= STAR_TIER_HIGH]
    if high_conf:
        hc_hits = sum(1 for v in high_conf if v['had_hit'])
        hc_rate = hc_hits / len(high_conf) * 100
        lessons.append(f'高置信度(★★★★+)预测: {hc_hits}/{len(high_conf)} = {hc_rate:.0f}%。'
                       '高置信度预测' + ('可靠性高' if hc_rate >= 70 else '需进一步验证') + '。')

    pb_matches = [v for v in pred_matches
                  if v.get('pb_option') or v.get('primary_bet')]
    pb_resolved = [v for v in pb_matches if recompute_primary_hit(v) is not None]
    if pb_matches:
        unresolved = len(pb_matches) - len(pb_resolved)
        if not pb_resolved:
            lessons.append(f'主推命中率: 不可判定（0/{len(pb_matches)} 可判定）, 不可判定场次不计入分母。')
        else:
            pb_hits = sum(1 for v in pb_resolved if recompute_primary_hit(v))
            pb_rate = pb_hits / len(pb_resolved) * 100
            note = f'; 另有 {unresolved} 场不可判定, 不计入分母' if unresolved else ''
            lessons.append(f'主推命中率: {pb_hits}/{len(pb_resolved)} = {pb_rate:.0f}%{note}。'
                           '主推方向' + ('可靠性高' if pb_rate >= 60 else '需优化') + '。')

    if not lessons:
        lessons.append('数据不足，无法生成回归分析。')

    return '\n'.join(lessons)


__all__ = ['generate_lessons']
