"""V2 回测 JSON 的只读 HTML 报告适配器。"""
from __future__ import annotations

from html import escape


def _fmt(value, digits=4):
    if value is None:
        return '—'
    if isinstance(value, float):
        return f'{value:.{digits}f}'
    return escape(str(value))


def _table(headers, rows):
    head = ''.join(f'<th>{escape(str(h))}</th>' for h in headers)
    body = ''.join('<tr>' + ''.join(f'<td>{_fmt(v)}</td>' for v in row) + '</tr>'
                   for row in rows)
    return f'<div class="table-wrap"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


def render_report(report):
    results = report.get('results') or []
    summary_rows = []
    fold_rows = []
    period_rows = []
    odds_rows = []
    league_rows = []
    bin_rows = []
    selection_rows = []
    for result in results:
        scores = result.get('scores') or {}
        market = scores.get('market') or {}
        candidate = scores.get('calibrated') or {}
        delta = result.get('calibrated_vs_market') or {}
        summary_rows.append([
            result.get('market'), result.get('n'),
            market.get('logloss'), candidate.get('logloss'),
            market.get('rps'), candidate.get('rps'),
            market.get('brier'), candidate.get('brier'),
            market.get('hit'), candidate.get('hit'),
            market.get('ece'), candidate.get('ece'),
            f"{_fmt(delta.get('dlogloss'))} [{_fmt((delta.get('dlogloss_ci') or [None, None])[0])}, "
            f"{_fmt((delta.get('dlogloss_ci') or [None, None])[1])}]",
            result.get('verdict'),
        ])
        for fold in result.get('folds') or []:
            fold_rows.append([
                result.get('market'), fold.get('start'), fold.get('end'), fold.get('n'),
                fold.get('train_n'), fold.get('weight'), fold.get('temperature'),
                fold.get('market_logloss'), fold.get('calibrated_logloss'),
                fold.get('market_rps'), fold.get('calibrated_rps'),
            ])
        consistency = result.get('period_consistency') or {}
        for period_kind in ('folds', 'years'):
            periods = consistency.get(period_kind) or {}
            for segment in periods.get('segments') or []:
                period_rows.append([
                    result.get('market'), '滚动折' if period_kind == 'folds' else '年份',
                    segment.get('label'), segment.get('n'),
                    segment.get('dlogloss'), segment.get('drps'),
                    segment.get('eligible'), segment.get('positive'),
                ])
        for item in result.get('odds_calibration') or []:
            odds_rows.append([
                result.get('market'), item.get('odds_band'), item.get('n'),
                item.get('mean_selected_odds'), item.get('market_hit'),
                item.get('calibrated_hit'), item.get('market_mean_conf'),
                item.get('calibrated_mean_conf'),
            ])
        for item in result.get('by_league') or []:
            league_rows.append([
                result.get('market'), item.get('league'), item.get('n'),
                item.get('market_logloss'), item.get('calibrated_logloss'),
                item.get('market_rps'), item.get('calibrated_rps'),
            ])
        for item in result.get('calibration_bins') or []:
            bin_rows.append([
                result.get('market'), item.get('bin'), item.get('n'),
                item.get('mean_conf'), item.get('hit_rate'),
            ])
        for selection in result.get('selection_comparisons') or []:
            for source in ('market', 'candidate'):
                item = selection.get(source) or {}
                selection_rows.append([
                    result.get('market'), selection.get('name'), source,
                    item.get('bets'), item.get('hit_rate'), item.get('roi'),
                    item.get('avg_odds'), item.get('profit_units'),
                    selection.get('droi_per_match') if source == 'candidate' else None,
                    f"[{_fmt((selection.get('droi_ci') or [None, None])[0])}, "
                    f"{_fmt((selection.get('droi_ci') or [None, None])[1])}]"
                    if source == 'candidate' else None,
                ])
    dataset = report.get('dataset') or {}
    return f'''<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>V2 时间外回测报告</title>
<style>
:root{{color-scheme:light dark;font-family:system-ui,-apple-system,"Segoe UI",sans-serif}}
body{{max-width:1500px;margin:24px auto;padding:0 18px;line-height:1.5}}
h1{{margin-bottom:4px}}h2{{margin-top:30px;font-size:1.15rem}}
.meta,.note{{color:#6b7280}}.banner{{padding:12px 16px;border:1px solid #d97706;border-radius:8px;background:#fffbeb;color:#92400e;margin:18px 0}}
.table-wrap{{overflow:auto;border:1px solid #9ca3af55;border-radius:8px;margin-top:10px}}
table{{border-collapse:collapse;width:100%;font-size:.86rem;white-space:nowrap}}th,td{{padding:8px 10px;border-bottom:1px solid #9ca3af33;text-align:right}}th:first-child,td:first-child,th:last-child,td:last-child{{text-align:left}}th{{background:#6b728018}}tr:last-child td{{border-bottom:0}}
@media(prefers-color-scheme:dark){{.banner{{background:#422006;color:#fbbf24}}}}
</style></head><body>
<h1>V2 时间外回测报告</h1>
<div class="meta">生成 {_fmt(report.get('generated_at'))} · 数据 {_fmt(report.get('source'))} · 快照 {_fmt(report.get('snapshot_mode'))}</div>
<div class="banner">影子评估：未改生产模型、选场或阈值。历史门控通过也不代表可直接上线，仍需独立前向验证。</div>
<p class="note">样本 {_fmt(dataset.get('n_matches'))} 场 / {_fmt(dataset.get('n_samples'))} 条；日期 {_fmt((dataset.get('date_range') or ['—', '—'])[0])} → {_fmt((dataset.get('date_range') or ['—', '—'])[1])}。OOS 起点 {_fmt(report.get('valid_from'))}，每折 {_fmt(report.get('fold_days'))} 天，最少训练 {_fmt(report.get('min_train'))} 条。</p>
<h2>总体对比</h2>{_table(['市场','OOS n','市场 LL','候选 LL','市场 RPS','候选 RPS','市场 Brier','候选 Brier','市场命中','候选命中','市场 ECE','候选 ECE','ΔLL [95%CI]','结论'], summary_rows)}
<p class="note">历史门控使用比赛日聚类 bootstrap，并要求 LogLoss/RPS 置信区间上界小于 0、达到最小改善幅度，且所有纳入门控的滚动折与年份两项损失均下降。</p>
<h2>滚动折表现</h2>{_table(['市场','开始','结束','n','训练 n','模型权重','温度','市场 LL','候选 LL','市场 RPS','候选 RPS'], fold_rows)}
<h2>分折与分年一致性</h2>
<p class="note">Δ 为候选减市场；两项损失均下降才记为正向。任一合格滚动折或年份非正向，严格门控即不通过。</p>
{_table(['市场','区间类型','区间','n','ΔLogLoss','ΔRPS','纳入门控','两项均改善'], period_rows)}
<h2>赔率分箱校准</h2>{_table(['市场','赔率区间','n','所选均赔','市场命中','候选命中','市场置信','候选置信'], odds_rows)}
<h2>概率分箱校准</h2>{_table(['市场','分箱','n','候选置信','实际命中'], bin_rows)}
<h2>统一选场影子对比</h2>
<p class="note">探索性策略网格，未在独立前向集预注册：value 要求正 EV；confidence / low_odds 允许 EV≥-100%，仅用于同口径命中率对照，不代表推荐。每场至多一注，未下注记 0；ROI 以单位注额为单位，不配置金额。</p>
{_table(['市场','策略','概率源','注数','命中率','ROI','均赔','累计单位盈亏','候选-市场 每场ΔROI','95%CI'], selection_rows)}
<h2>联赛分解（n≥50）</h2>{_table(['市场','联赛','n','市场 LL','候选 LL','市场 RPS','候选 RPS'], league_rows)}
</body></html>'''
