"""verification.report — 验证报告生成 (HTML/SVG) 与经验总结

从 v215_verify.py 迁入, 行为完全一致。报告口径常量随迁:
HAD.conf=post_swot / HHAD.conf=pre_swot, 两口径不可互换。
"""
import html
import math
import time

from engine.formatting import format_odds_display, normalize_odds, stars_to_score
from verification.core import PRED_HAD_STAR_CALIBER, PRED_HHAD_STAR_CALIBER, calibrate_confidence
from verification.stats import (_CAL_DIRS, calculate_brier_score,
                                recompute_primary_hit, verify_kelly_bets)


HTML_CSS = """
:root {
  --bg: #0f1117; --bg2: #1a1d27; --bg3: #252937;
  --ink: #e8eaed; --muted: #8b92a5; --rule: #2d3142;
  --accent: #00d4aa; --green: #4ade80; --red: #f87171; --yellow: #ffd93d;
}
* { margin: 0; padding: 0; box-sizing: border-box; }
body {
  background: var(--bg); color: var(--ink);
  font-family: -apple-system, "Segoe UI", "Noto Sans CJK SC", "Microsoft YaHei", sans-serif;
  line-height: 1.7; font-size: 15px;
}
.container { max-width: 900px; margin: 0 auto; padding: 2rem 1.5rem 4rem; }
.hero { text-align: center; padding: 3rem 1rem 2rem; border-bottom: 1px solid var(--rule); margin-bottom: 2.5rem; }
.hero h1 { font-size: 1.8rem; font-weight: 800; margin-bottom: 0.5rem; }
.hero .subtitle { color: var(--muted); font-size: 0.95rem; }
.hero .badge {
  display: inline-block; padding: 0.3rem 1rem;
  background: rgba(0,212,170,0.12); border: 1px solid rgba(0,212,170,0.3);
  border-radius: 100px; color: var(--accent); font-size: 0.85rem; font-weight: 600; margin-top: 0.75rem;
}
.section { margin-bottom: 2.5rem; }
.section h2 {
  font-size: 1.25rem; font-weight: 700; margin-bottom: 1rem;
  padding-bottom: 0.5rem; border-bottom: 1px solid var(--rule);
  display: flex; align-items: center; gap: 0.5rem;
}
.section h2 .num { color: var(--accent); font-family: "SF Mono", monospace; font-size: 0.9rem; }
table { width: 100%; border-collapse: collapse; font-size: 0.9rem; }
th {
  text-align: left; padding: 0.6rem 0.75rem; color: var(--muted);
  font-weight: 600; font-size: 0.82rem; text-transform: uppercase;
  letter-spacing: 0.03em; border-bottom: 1px solid var(--rule);
}
td { padding: 0.7rem 0.75rem; border-bottom: 1px solid var(--rule); }
tr:hover td { background: rgba(255,255,255,0.02); }
.score { font-family: "SF Mono", monospace; font-weight: 700; font-size: 1rem; }
.hit { color: var(--green); font-weight: 700; }
.miss { color: var(--red); font-weight: 700; }
.na { color: var(--muted); font-weight: 600; }
.tag {
  display: inline-block; padding: 0.15rem 0.5rem; border-radius: 4px;
  font-size: 0.78rem; font-weight: 600;
}
.tag-blue { background: rgba(0,212,170,0.12); color: var(--accent); }
.stat-grid {
  display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
  gap: 1rem; margin-bottom: 1.5rem;
}
.stat-card {
  background: var(--bg2); border: 1px solid var(--rule); border-radius: 12px;
  padding: 1.2rem 1.25rem; text-align: center;
}
.stat-card .value { font-size: 2rem; font-weight: 800; font-family: "SF Mono", monospace; margin-bottom: 0.25rem; }
.stat-card .label { color: var(--muted); font-size: 0.82rem; }
.stat-card.green .value { color: var(--green); }
.stat-card.red .value { color: var(--red); }
.stat-card.accent .value { color: var(--accent); }
.stat-card.yellow .value { color: var(--yellow); }
.callout {
  background: rgba(0,212,170,0.06); border-left: 3px solid var(--accent);
  border-radius: 0 8px 8px 0; padding: 1rem 1.25rem; margin: 1rem 0; font-size: 0.9rem;
}
.callout.warning { background: rgba(255,217,61,0.06); border-left-color: var(--yellow); }
.callout strong { color: var(--ink); }
.meta { color: var(--muted); font-size: 0.85rem; line-height: 1.65; margin: 0.5rem 0 1rem; }
.lessons { counter-reset: lesson; }
.lessons li {
  list-style: none; position: relative; padding-left: 2.5rem;
  margin-bottom: 0.75rem; font-size: 0.9rem;
}
.lessons li::before {
  counter-increment: lesson; content: counter(lesson);
  position: absolute; left: 0; top: 0; width: 1.8rem; height: 1.8rem;
  background: var(--bg3); border-radius: 50%; display: flex;
  align-items: center; justify-content: center; font-size: 0.78rem;
  font-weight: 700; color: var(--accent); font-family: "SF Mono", monospace;
}
.match-card {
  background: var(--bg2); border: 1px solid var(--rule); border-radius: 12px;
  padding: 1.5rem; margin-bottom: 1.2rem;
}
.match-card .header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 1rem; }
.match-card .match-id { font-family: "SF Mono", monospace; color: var(--accent); font-weight: 700; font-size: 0.85rem; }
.match-card .league { color: var(--muted); font-size: 0.85rem; }
.match-card .teams { font-size: 1.1rem; font-weight: 700; margin-bottom: 0.5rem; }
.match-card .score-row {
  font-size: 1.3rem; font-weight: 800; font-family: "SF Mono", monospace;
  color: var(--yellow); margin-bottom: 0.5rem;
}
.detail-table { font-size: 0.85rem; }
.detail-table th { font-size: 0.78rem; }
.detail-table td { padding: 0.5rem 0.75rem; }
footer { margin-top: 3rem; padding-top: 1.5rem; border-top: 1px solid var(--rule); text-align: center; color: var(--muted); font-size: 0.82rem; }
@media (max-width: 600px) { .stat-grid { grid-template-columns: 1fr 1fr; } .container { padding: 1rem; } .hero h1 { font-size: 1.4rem; } }
"""


def _reliability_svg(bins, size=300):
    """可靠性图 (SVG): 45°完全校准线 + 实际点, 点径随样本量"""
    if not bins:
        return ''
    pad = 34
    inner = size - 2 * pad

    def _x(v):
        return pad + v * inner

    def _y(v):
        return size - pad - v * inner

    out = [f'<svg viewBox="0 0 {size} {size}" width="100%" style="max-width:340px" '
           f'xmlns="http://www.w3.org/2000/svg">']
    out.append(f'<rect x="{pad}" y="{pad}" width="{inner}" height="{inner}" '
               f'fill="#fafbfc" stroke="#dfe4ea"/>')
    for t in (0.25, 0.5, 0.75):
        out.append(f'<line x1="{_x(t):.1f}" y1="{pad}" x2="{_x(t):.1f}" y2="{size-pad}" stroke="#eef1f4"/>')
        out.append(f'<line x1="{pad}" y1="{_y(t):.1f}" x2="{size-pad}" y2="{_y(t):.1f}" stroke="#eef1f4"/>')
    out.append(f'<line x1="{_x(0):.1f}" y1="{_y(0):.1f}" x2="{_x(1):.1f}" y2="{_y(1):.1f}" '
               f'stroke="#95a5a6" stroke-dasharray="5,4"/>')
    mx = max(b['count'] for b in bins) or 1
    for b in bins:
        r = 4 + 7 * math.sqrt(b['count'] / mx)
        color = '#27ae60' if abs(b['gap']) < 0.05 else ('#e67e22' if abs(b['gap']) < 0.10 else '#c0392b')
        cx, cy = _x(b['mean_pred']), _y(b['actual_rate'])
        out.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{r:.1f}" fill="{color}" '
                   f'fill-opacity="0.55" stroke="{color}"/>')
        out.append(f'<text x="{cx:.1f}" y="{cy - r - 4:.1f}" font-size="10" fill="#555" '
                   f'text-anchor="middle">n={b["count"]}</text>')
    out.append(f'<text x="{size/2:.0f}" y="{size-8}" font-size="11" fill="#666" text-anchor="middle">预测概率 →</text>')
    out.append(f'<text x="12" y="{size/2:.0f}" font-size="11" fill="#666" '
               f'transform="rotate(-90 12 {size/2:.0f})" text-anchor="middle">实际命中率 →</text>')
    out.append('</svg>')
    return ''.join(out)


def _ultra61_html(cal_analysis, conf_matrix, boot_ci, bayes_overall, logistic_factors, cusum_out, sig_out, rps_out, conf_strat=None):
    """生成Ultra 6.1高级验证模型的HTML区块"""

    parts = []

    # 1. 贝叶斯估计 + Bootstrap CI
    parts.append('<div class="callout">')
    if bayes_overall:
        parts.append(f'<strong>贝叶斯命中率:</strong> {bayes_overall.get("interpretation", "N/A")}<br>')
        parts.append(f'&nbsp;&nbsp;后验均值={bayes_overall.get("posterior_mean", 0)*100:.1f}%, '
                      f'95%CI=[{bayes_overall.get("ci_lower", 0)*100:.0f}%-{bayes_overall.get("ci_upper", 0)*100:.0f}%], '
                      f'收缩因子={bayes_overall.get("shrinkage", 0):.3f}')
        _pb = bayes_overall.get('p_above_baseline')
        _bl = bayes_overall.get('baseline')
        if _pb is not None and _bl is not None:
            _excl = bayes_overall.get('credible_excludes_baseline')
            _c_bayes = '#27ae60' if _excl else '#c0392b'
            parts.append(f'<br>&nbsp;&nbsp;P(θ&gt;{_bl*100:.1f}%) = <strong>{_pb:.3f}</strong> '
                         f'(n={bayes_overall.get("n", 0)}), '
                         f'可信区间<b style="color:{_c_bayes}">'
                         f'{"已排除随机水平" if _excl else "未排除随机水平"}</b>')
    if boot_ci:
        parts.append(f'<br><strong>Bootstrap CI:</strong> {boot_ci.get("interpretation", "N/A")}')
        # Ultra 15.0: 方法对比 + 指标级 CI 表
        if boot_ci.get('percentile'):
            _pc = boot_ci['percentile']
            _bc = boot_ci.get('bca') or (boot_ci.get('ci_lower'), boot_ci.get('ci_upper'))
            _wl = boot_ci.get('wilson') or (0, 0)
            parts.append('<table><thead><tr><th>CI 方法</th><th>下界</th><th>上界</th>'
                         '<th>说明</th></tr></thead><tbody>')
            parts.append(f'<tr><td>percentile</td><td>{_pc[0]*100:.1f}%</td><td>{_pc[1]*100:.1f}%</td>'
                         '<td>旧口径, 未校正偏差</td></tr>')
            parts.append(f'<tr><td><strong>BCa(主口径)</strong></td><td><strong>{_bc[0]*100:.1f}%</strong></td>'
                         f'<td><strong>{_bc[1]*100:.1f}%</strong></td>'
                         f'<td>偏差 z0={boot_ci.get("z0")}, 加速度 a={boot_ci.get("acceleration")}</td></tr>')
            parts.append(f'<tr><td>Wilson</td><td>{_wl[0]*100:.1f}%</td><td>{_wl[1]*100:.1f}%</td>'
                         '<td>解析式参考</td></tr></tbody></table>')
        _bm = boot_ci.get('metrics') or {}
        if _bm:
            _NAMES = {'had_hit_rate': 'HAD命中率', 'hhad_hit_rate': 'HHAD命中率',
                      'rps': 'RPS', 'log_loss': 'Log Loss', 'brier': 'Brier',
                      'macro_f1': 'macro-F1', 'roi': 'ROI'}
            parts.append('<table><thead><tr><th>指标</th><th>均值</th>'
                         '<th>percentile 95%CI</th><th>BCa 95%CI</th></tr></thead><tbody>')
            for _k, _mv in _bm.items():
                _pc2, _bc2 = _mv['percentile'], _mv['bca']
                if _k in ('had_hit_rate', 'hhad_hit_rate', 'macro_f1', 'roi'):
                    _mean = f'{_mv["mean"]*100:.1f}%'
                    _pci = f'[{_pc2[0]*100:.1f}%, {_pc2[1]*100:.1f}%]'
                    _bci = f'[{_bc2[0]*100:.1f}%, {_bc2[1]*100:.1f}%]'
                else:
                    _mean = f'{_mv["mean"]:.4f}'
                    _pci = f'[{_pc2[0]:.4f}, {_pc2[1]:.4f}]'
                    _bci = f'[{_bc2[0]:.4f}, {_bc2[1]:.4f}]'
                parts.append(f'<tr><td>{_NAMES.get(_k, _k)}</td><td>{_mean}</td>'
                             f'<td>{_pci}</td><td><strong>{_bci}</strong></td></tr>')
            parts.append('</tbody></table>')
            parts.append('<div class="callout"><strong>指标级 CI 用法:</strong> '
                         '若模型 Log Loss / RPS 的 CI 与市场对应区间重叠, '
                         '则"模型优于市场"的差异不可采信。</div>')
    parts.append('</div>')

    # 2. 统计显著性 (Ultra 14.0: 多基线 + CI + 效应量 + 功效 + 分层FDR + 配对McNemar)
    if sig_out:
        cls = 'callout' if sig_out.get('significant') else 'callout warning'
        parts.append(f'<div class="{cls}"><strong>统计显著性:</strong> {sig_out.get("conclusion", "N/A")}</div>')
        _ci = sig_out.get('wilson_ci')
        _ci_txt = (f'95% CI [{_ci[0]*100:.1f}%, {_ci[1]*100:.1f}%]'
                   if _ci else '95% CI —（无有效样本）')
        _pw = sig_out.get('power') or {}
        _kw = (f'{_ci_txt} &nbsp;|&nbsp; '
               f'效应量 Cohen\'s h={sig_out.get("cohens_h", 0):.3f} &nbsp;|&nbsp; '
               f'n={sig_out.get("total", 0)} 可检出最小差={_pw.get("mde_pp")}pp'
               + (f' &nbsp;|&nbsp; 检出当前提升需 n≈{_pw.get("required_n_80")}' if _pw.get('required_n_80') else ''))
        parts.append(f'<div class="callout"><strong>估计精度:</strong> {_kw}</div>')
        _bl = sig_out.get('baselines') or {}
        if _bl:
            parts.append('<table><thead><tr><th>对照基线</th><th>基线值</th><th>z</th>'
                         '<th>p 值</th><th>结论</th></tr></thead><tbody>')
            for _bn, _bv in _bl.items():
                _c = '#c0392b' if not _bv['significant'] else '#27ae60'
                parts.append(f'<tr><td>{_bn}</td><td>{_bv["baseline"]*100:.1f}%</td>'
                             f'<td>{_bv["z"]:.2f}</td><td>{_bv["p"]:.4f}</td>'
                             f'<td style="color:{_c}">{"显著" if _bv["significant"] else "不显著"}</td></tr>')
            parts.append('</tbody></table>')
        _mc = sig_out.get('mcnemar') or {}
        if _mc.get('available'):
            _c2 = 'callout' if _mc.get('significant') else 'callout warning'
            parts.append(f'<div class="{_c2}"><strong>配对 McNemar (vs 市场):</strong> '
                         f'{_mc.get("conclusion", "")} &nbsp;|&nbsp; 模型命中率 '
                         f'{_mc.get("model_rate", 0)*100:.1f}% vs 市场 {_mc.get("market_rate", 0)*100:.1f}%</div>')
        elif _mc.get('note'):
            parts.append(f'<div class="callout warning"><strong>配对 McNemar:</strong> {_mc["note"]}</div>')
        _st = sig_out.get('stratified') or []
        if _st:
            parts.append('<table><thead><tr><th>分层</th><th>组</th><th>n</th><th>命中率</th>'
                         '<th>p</th><th>FDR校正p</th><th>校正后显著</th></tr></thead><tbody>')
            _rows = []
            for _grp in _st:
                for _it in _grp['items']:
                    _rows.append((_grp['label'], _it))
            for _lb, _it in _rows[:16]:
                _c3 = '#27ae60' if _it['significant_adj'] else '#7f8c8d'
                parts.append(f'<tr><td>{_lb}</td><td>{_it["name"]}</td><td>{_it["n"]}</td>'
                             f'<td>{_it["rate"]*100:.1f}%</td><td>{_it["p"]:.4f}</td>'
                             f'<td>{_it["p_adj"]:.4f}</td>'
                             f'<td style="color:{_c3}">{"是" if _it["significant_adj"] else "否"}</td></tr>')
            parts.append('</tbody></table>')
            parts.append('<div class="callout warning"><strong>多重比较提示:</strong> '
                         '未经 FDR 校正的"分层显著"不可直接采信——分层越多，族错误率越高。</div>')
        if sig_out.get('hhad'):
            _hh = sig_out['hhad']
            _cls2 = 'callout' if _hh.get('significant') else 'callout warning'
            parts.append(f'<div class="{_cls2}"><strong>HHAD 显著性:</strong> {_hh.get("conclusion", "N/A")}</div>')

    # 3. RPS和Log Loss
    if rps_out and rps_out.get('rps') is not None:
        parts.append(f'<div class="callout"><strong>RPS分数:</strong> {rps_out.get("rps")} | '
                      f'<strong>Log Loss:</strong> {rps_out.get("log_loss")} | {rps_out.get("interpretation", "")}</div>')

    # 4. 校准分析 (Ultra 19.0: 显著性 + 分层 + 可靠性图 + 重校准)
    if cal_analysis:
        if cal_analysis.get('available') is False:
            parts.append(f'<div class="callout warning"><strong>校准分析:</strong> '
                         f'{cal_analysis.get("reason", "无有效概率样本")}</div>')
        else:
            cls = 'callout' if cal_analysis.get('reliable') else 'callout warning'
            parts.append(f'<div class="{cls}"><strong>校准分析:</strong> '
                         f'{cal_analysis.get("interpretation", "N/A")}</div>')
            for a in cal_analysis.get('alerts') or []:
                ac = 'callout warning' if a.get('level') == 'warning' else 'callout'
                icon = '⚠' if a.get('level') == 'warning' else 'ℹ'
                parts.append(f'<div class="{ac}"><small>{icon} {a.get("message")}</small></div>')

            bins = cal_analysis.get('bins') or []
            if bins:
                parts.append(_reliability_svg(bins))

            # 整体校准检验
            sl = cal_analysis.get('slope') or {}
            hl = cal_analysis.get('hl') or {}
            _ece = cal_analysis.get('ece') or 0
            _grade = '优秀' if _ece < 0.05 else ('良好' if _ece < 0.10 else '需关注')
            parts.append('<table><thead><tr><th>整体校准检验</th><th>统计量</th>'
                         '<th>判定</th></tr></thead><tbody>')
            parts.append(f'<tr><td>ECE 等宽 / 等频</td><td>{cal_analysis.get("ece")} / '
                         f'{cal_analysis.get("ece_adaptive")}</td><td>{_grade}</td></tr>')
            if sl:
                parts.append(f'<tr><td>校准斜率 (理想=1)</td><td>{sl.get("slope")} '
                             f'(z={sl.get("slope_z")})</td>'
                             f'<td>{"显著偏离" if sl.get("significant") else "无显著偏离"}</td></tr>')
            _z = cal_analysis.get('spiegelhalter_z')
            if _z is not None:
                parts.append(f'<tr><td>Spiegelhalter Z</td><td>{_z}</td>'
                             f'<td>{"显著" if abs(_z) > 1.96 else "不显著"}</td></tr>')
            if hl.get('chi2') is not None:
                _hl_tag = '显著偏离' if (hl.get('p') or 1) < 0.05 else '校准良好'
                parts.append(f'<tr><td>Hosmer-Lemeshow χ²</td><td>{hl.get("chi2")} '
                             f'(df={hl.get("df")})</td><td>p={hl.get("p")} → {_hl_tag}</td></tr>')
            parts.append('</tbody></table>')

            # 等宽分箱表 (含 Wilson CI)
            if bins:
                parts.append('<table><thead><tr><th>概率区间</th><th>n</th><th>预测</th>'
                             '<th>实际</th><th>偏差</th><th>实际95%CI</th><th>偏差显著</th>'
                             '</tr></thead><tbody>')
                for b in bins:
                    gap_color = 'green' if abs(b['gap']) < 0.05 else ('orange' if abs(b['gap']) < 0.10 else 'red')
                    _ci = b.get('ci95') or [0, 0]
                    parts.append(f'<tr><td>{b["bin_range"]}</td><td>{b["count"]}</td>'
                                 f'<td>{b["mean_pred"]*100:.0f}%</td><td>{b["actual_rate"]*100:.0f}%</td>'
                                 f'<td style="color:{gap_color}">{b["gap"]*100:+.0f}%</td>'
                                 f'<td>[{_ci[0]*100:.0f}%,{_ci[1]*100:.0f}%]</td>'
                                 f'<td>{"是" if b.get("ci_excludes_pred") else "否"}</td></tr>')
                parts.append('</tbody></table>')

            # 类别校准 (one-vs-rest)
            pc = cal_analysis.get('per_class') or {}
            if pc:
                parts.append('<table><thead><tr><th>类别</th><th>n</th><th>平均预测</th>'
                             '<th>实际频率</th><th>偏差</th><th>类别ECE</th></tr></thead><tbody>')
                for cname in _CAL_DIRS:
                    c = pc.get(cname)
                    if not c:
                        continue
                    color = 'green' if abs(c['gap']) < 0.03 else ('orange' if abs(c['gap']) < 0.06 else 'red')
                    parts.append(f'<tr><td>{cname}</td><td>{c["n"]}</td>'
                                 f'<td>{c["mean_pred"]*100:.1f}%</td><td>{c["actual_rate"]*100:.1f}%</td>'
                                 f'<td style="color:{color}">{c["gap"]*100:+.1f}pp</td>'
                                 f'<td>{c["ece"]}</td></tr>')
                parts.append('</tbody></table>')

            # 置信度分档
            tiers = cal_analysis.get('tiers') or []
            if tiers:
                parts.append('<table><thead><tr><th>置信度档</th><th>n</th><th>预测</th>'
                             '<th>实际</th><th>偏差</th><th>95%CI</th><th>显著</th>'
                             '</tr></thead><tbody>')
                for t in tiers:
                    color = 'green' if abs(t['gap']) < 0.05 else ('orange' if abs(t['gap']) < 0.10 else 'red')
                    _ci = t.get('ci95') or [0, 0]
                    parts.append(f'<tr><td>{t["level"]}</td><td>{t["n"]}</td>'
                                 f'<td>{t["mean_pred"]*100:.1f}%</td><td>{t["actual_rate"]*100:.1f}%</td>'
                                 f'<td style="color:{color}">{t["gap"]*100:+.1f}pp</td>'
                                 f'<td>[{_ci[0]*100:.0f}%,{_ci[1]*100:.0f}%]</td>'
                                 f'<td>{"是" if t.get("significant") else "否"}</td></tr>')
                parts.append('</tbody></table>')

            # 四档引导层级
            levels = cal_analysis.get('by_level') or {}
            if levels:
                parts.append('<table><thead><tr><th>四档层级</th><th>n</th><th>预测</th>'
                             '<th>实际</th><th>偏差</th></tr></thead><tbody>')
                for lv, d in sorted(levels.items()):
                    color = 'green' if abs(d['gap']) < 0.05 else ('orange' if abs(d['gap']) < 0.10 else 'red')
                    parts.append(f'<tr><td>{lv}</td><td>{d["n"]}</td>'
                                 f'<td>{d["mean_pred"]*100:.1f}%</td><td>{d["actual_rate"]*100:.1f}%</td>'
                                 f'<td style="color:{color}">{d["gap"]*100:+.1f}pp</td></tr>')
                parts.append('</tbody></table>')

            # HHAD 校准
            hhad = cal_analysis.get('hhad')
            if hhad:
                parts.append(f'<div class="callout"><small><strong>HHAD 校准:</strong> '
                             f'ECE={hhad.get("ece")}, MCE={hhad.get("mce")}, '
                             f'n={hhad.get("n")}</small></div>')

            # 重校准可行性
            rec = cal_analysis.get('recalibration') or {}
            if rec.get('available'):
                rcls = 'callout warning' if rec.get('deploy') else 'callout'
                _ld = rec.get('logloss_delta')
                _cd = rec.get('cv_ece_delta')
                _lds = f'{_ld:+.4f}' if _ld is not None else 'N/A'
                _cds = f'{_cd:+.4f}' if _cd is not None else 'N/A'
                parts.append(f'<div class="{rcls}"><strong>重校准验证:</strong> '
                             f'{rec.get("reason")}<br><small>样本内LogLoss '
                             f'{rec.get("logloss_raw")}→{rec.get("logloss_recal")} ({_lds}); '
                             f'交叉验证ECE {rec.get("cv_ece_raw")}→{rec.get("cv_ece_recal")} '
                             f'({_cds})</small></div>')
            elif rec.get('reason'):
                parts.append(f'<div class="callout"><small><strong>重校准验证:</strong> '
                             f'{rec.get("reason")}</small></div>')

            # 预测端 isotonic 置信度校准器
            cc = cal_analysis.get('conf_calibrator') or {}
            if cc.get('available'):
                _cc_ece = cc.get('ece') or 0
                _ccls = 'callout' if _cc_ece < 0.10 else 'callout warning'
                parts.append(f'<div class="{_ccls}"><small><strong>预测端置信度校准器:</strong> '
                             f'{cc.get("interpretation")}</small></div>')

            # 累计口径
            cum = cal_analysis.get('cumulative') or {}
            if cum.get('available'):
                tier_ece = cum.get('tier_ece')
                tier_text = f'{tier_ece:.4f}' if tier_ece is not None else 'N/A(无有效星级)'
                parts.append(f'<div class="callout"><small><strong>累计校准 (含历史):</strong> '
                             f'n={cum.get("n")}, ECE={cum.get("ece")}, '
                             f'置信度分档ECE={tier_text}, 平局偏差='
                             f'{(cum.get("draw") or {}).get("gap")}</small></div>')

    # 5. 混淆矩阵
    if conf_matrix:
        parts.append(f'<div class="callout"><strong>混淆矩阵:</strong> {conf_matrix.get("interpretation", "N/A")}</div>')
        # 零预测类警告
        if conf_matrix.get('zero_pred_classes'):
            zp = '/'.join(conf_matrix['zero_pred_classes'])
            parts.append(f'<div class="callout warning"><strong>⚠ 零预测类警告:</strong> '
                         f'模型从未预测过"{zp}", 该类召回率为 0%, 属系统性漏判, 需检查类别先验/阈值。</div>')
        matrix = conf_matrix.get('matrix', {})
        row_dist = conf_matrix.get('row_dist', {})
        support = conf_matrix.get('support', {})
        pred_count = conf_matrix.get('pred_count', {})
        directions = ['胜', '平', '负']
        # 双口径表头: 每格 = 计数(行%)
        parts.append('<table><thead><tr><th>预测\\实际</th>')
        for d in directions:
            parts.append(f'<th>{d}</th>')
        parts.append('<th>预测数</th><th>精确率</th><th>召回率</th><th>F1</th></tr></thead><tbody>')
        for d in directions:
            parts.append(f'<tr><td><strong>{d}</strong></td>')
            for d2 in directions:
                val = matrix.get(d, {}).get(d2, 0)
                pct = row_dist.get(d, {}).get(d2, 0)
                cls = 'hit' if d == d2 and val > 0 else ''
                parts.append(f'<td class="{cls}">{val}<br><small>{pct:.0f}%</small></td>')
            prec = conf_matrix.get('precision', {}).get(d, 0)
            rec = conf_matrix.get('recall', {}).get(d, 0)
            f1 = conf_matrix.get('f1', {}).get(d, 0)
            pc = pred_count.get(d, 0)
            parts.append(f'<td>{pc}</td><td>{prec*100:.0f}%</td><td>{rec*100:.0f}%</td>'
                         f'<td>{f1*100:.0f}%</td></tr>')
        # 实际样本(support)行
        parts.append('<tr><td><strong>实际样本</strong></td>')
        for d2 in directions:
            parts.append(f'<td>{support.get(d2, 0)}</td>')
        parts.append('<td colspan="4"><small>macro-F1='
                     f'{conf_matrix.get("macro_f1", 0)*100:.0f}% | weighted-F1='
                     f'{conf_matrix.get("weighted_f1", 0)*100:.0f}%</small></td></tr>')
        parts.append('</tbody></table>')
        # 混淆对排名
        ranking = conf_matrix.get('confusion_ranking', [])
        if ranking:
            parts.append('<div class="callout"><strong>混淆对排名 (按次数):</strong></div>')
            parts.append('<table><thead><tr><th>预测→实际</th><th>次数</th>'
                         '<th>占错误比</th><th>偏差含义</th></tr></thead><tbody>')
            for item in ranking:
                parts.append(f'<tr><td>{item["pred"]} → {item["actual"]}</td>'
                             f'<td>{item["count"]}</td>'
                             f'<td>{item["share_of_errors_pct"]:.1f}%</td>'
                             f'<td>{item["meaning"]}</td></tr>')
            parts.append('</tbody></table>')
        # 分层混淆矩阵
        if conf_strat:
            for group_name, group_label, strata in [
                ('by_confidence', '置信度分层', conf_strat.get('by_confidence', {})),
                ('by_league', '联赛分层(样本≥20)', conf_strat.get('by_league', {})),
            ]:
                if not strata:
                    continue
                parts.append(f'<div class="callout"><strong>{group_label}混淆矩阵:</strong></div>')
                parts.append('<table><thead><tr><th>分层</th><th>样本</th><th>准确率</th>'
                             '<th>预测胜→胜/平/负</th><th>预测平→胜/平/负</th>'
                             '<th>预测负→胜/平/负</th></tr></thead><tbody>')
                for sname, sdata in strata.items():
                    m = sdata.get('matrix', {})
                    cells = []
                    for pd in directions:
                        cells.append(' / '.join(str(m.get(pd, {}).get(ad, 0)) for ad in directions))
                    parts.append(f'<tr><td>{sname}</td><td>{sdata.get("total", 0)}</td>'
                                 f'<td>{sdata.get("accuracy", 0)*100:.1f}%</td>'
                                 f'<td>{cells[0]}</td><td>{cells[1]}</td><td>{cells[2]}</td></tr>')
                parts.append('</tbody></table>')

    # 6. 因子分析
    if logistic_factors and logistic_factors.get('importance'):
        parts.append(f'<div class="callout"><strong>因子分析:</strong> {logistic_factors.get("interpretation", "N/A")}</div>')
        parts.append('<table><thead><tr><th>因子</th><th>标准化系数</th><th>OR</th>'
                     '<th>SE</th><th>z</th><th>p</th><th>FDR p</th><th>结论</th></tr></thead><tbody>')
        for stat in logistic_factors.get('factor_stats') or []:
            _sig = stat.get('significant')
            _color = '#27ae60' if _sig else '#7f8c8d'
            parts.append(f'<tr><td>{stat["factor"]}</td><td>{stat["coef"]:+.4f}</td>'
                         f'<td>{stat["odds_ratio"]:.4f}</td><td>{stat["se"]:.4f}</td>'
                         f'<td>{stat["z"]:+.2f}</td><td>{stat["p"]:.4f}</td>'
                         f'<td>{stat.get("p_bh", 1):.4f}</td>'
                         f'<td style="color:{_color}">{"显著" if _sig else "不显著"}</td></tr>')
        parts.append('</tbody></table>')
        _lr = logistic_factors.get('lr_test') or {}
        if _lr:
            _cls_lr = 'callout' if _lr.get('significant') else 'callout warning'
            parts.append(f'<div class="{_cls_lr}"><strong>整体似然比检验:</strong> '
                         f'LR={_lr.get("lr_stat")}, df={_lr.get("df")}, '
                         f'p={_lr.get("p"):.4f} — '
                         f'{"模型整体显著" if _lr.get("significant") else "模型整体不显著, 因子无法解释命中差异"}</div>')
        if not logistic_factors.get('n_significant'):
            parts.append('<div class="callout warning"><strong>结论:</strong> '
                         'BH 校正后无显著因子 — 赔率/置信度/难度/一致性在当前样本下均不能'
                         '稳定区分命中与未中, 不应据系数大小调整预测权重。</div>')

    # 7. CUSUM漂移检测 (Ultra 8.0: 早期预警+连续低命中; Ultra 18.0: 基线自适应)
    if cusum_out:
        _improving = str(cusum_out.get('drift_direction') or '').startswith('上升')
        if cusum_out.get('drift_detected') and not _improving:
            cls = 'callout warning'
        elif cusum_out.get('early_warning') or cusum_out.get('consecutive_low'):
            cls = 'callout warning'
        else:
            cls = 'callout'
        _cusum_note = ' (改善方向, 无需干预)' if _improving else ''
        parts.append(f'<div class="{cls}"><strong>CUSUM漂移检测:</strong> '
                     f'{cusum_out.get("interpretation", "N/A")}{_cusum_note}</div>')
        if cusum_out.get('target_rate') is not None:
            parts.append(f'<div class="callout"><small>目标水平={cusum_out.get("target_rate")} '
                         f'({cusum_out.get("target_source", "")}), '
                         f'批次={cusum_out.get("n_batches", 0)}</small></div>')

    return '\n'.join(parts)


def generate_html_report(verified_matches, stats, date_str, brier_result=None, calibration=None, kelly_result=None,
                        cal_analysis=None, conf_matrix=None, boot_ci=None, bayes_overall=None,
                        logistic_factors=None, cusum_out=None, sig_out=None, rps_out=None,
                        conf_strat=None, skill_out=None, roi_out=None, primary_out=None,
                        cusum_rps=None, xg_out=None):
    """生成HTML验证报告
    brier_result / calibration / kelly_result 可由调用方(main)预先计算后传入,
    避免重复计算(终端输出/HTML报告/数据库复用同一份结果); 未传入时回退到本地计算(向后兼容)。
    """
    # HAD/HHAD 或主推任一有预测即纳入; 不能因 HAD 未开盘漏掉 HHAD-only 场次。
    pred_matches = [v for v in verified_matches
                    if v.get('pred_had_dir') not in (None, '', '无预测')
                    or v.get('pred_hhad_dir') not in (None, '', '无预测')
                    or v.get('pb_option') or v.get('primary_bet')]
    total = len(pred_matches) if pred_matches else len(verified_matches)
    had_hits = sum(1 for v in pred_matches if v['had_hit'])
    hhad_hits = sum(1 for v in pred_matches if v['hhad_hit'])
    score_hits = sum(1 for v in pred_matches if v['score_hit'])
    hf_hits = sum(1 for v in pred_matches if v.get('hf_hit'))
    tg_hits = sum(1 for v in pred_matches if v.get('tg_hit'))
    # 分母统一: 各玩法只统计有有效判定(hit 非 None)的场次
    had_den = sum(1 for v in pred_matches if v.get('had_hit') is not None)
    hhad_den = sum(1 for v in pred_matches if v.get('hhad_hit') is not None)
    score_den = sum(1 for v in pred_matches if v.get('score_hit') is not None)
    hf_den = sum(1 for v in pred_matches if v.get('hf_hit') is not None)
    tg_den = sum(1 for v in pred_matches if v.get('tg_hit') is not None)

    # 生成HTML
    rows_html = []
    for v in verified_matches:
        had_class = 'na' if v['had_hit'] is None else ('hit' if v['had_hit'] else 'miss')
        hhad_class = 'na' if v['hhad_hit'] is None else ('hit' if v['hhad_hit'] else 'miss')
        hf_class = 'na' if v.get('hf_hit') is None else ('hit' if v['hf_hit'] else 'miss')
        tg_class = 'na' if v.get('tg_hit') is None else ('hit' if v['tg_hit'] else 'miss')
        had_text = '不可判定' if v['had_hit'] is None else ('命中' if v['had_hit'] else '未中')
        hhad_text = '不可判定' if v['hhad_hit'] is None else ('命中' if v['hhad_hit'] else '未中')
        actual_hf = v.get('actual_hf', '')
        pred_hf = v.get('pred_hf_combo', '')
        hf_str = ('不可判定' if v.get('hf_hit') is None
                  else ('命中' if v['hf_hit'] else '未中'))
        actual_tg = v.get('actual_tg', '')
        pred_tg = v.get('pred_tg_main', '')
        tg_str = ('不可判定' if v.get('tg_hit') is None
                  else ('命中' if v['tg_hit'] else '未中'))
        # Ultra 3.0: 可预测性评分 (difficulty 0-100, 越高越难预测)
        diff = v.get('difficulty')
        difficulty_display = f"{int(diff)}" if isinstance(diff, (int, float)) else '-'
        # Ultra 6.0: 主推命中情况
        pb_option_display = v.get('pb_option', '')
        if not pb_option_display and v.get('primary_bet'):
            pb_option_display = f"{v.get('primary_market') or ''}{v['primary_bet']}"
        pb_hit_flag = recompute_primary_hit(v)
        if pb_option_display:
            if pb_hit_flag is None:
                pb_class, pb_text = 'na', '不可判定'
            else:
                pb_class, pb_text = ('hit', '命中') if pb_hit_flag else ('miss', '未中')
            # L8: 对插入HTML的队名/方向做转义, 防止特殊字符破坏结构
            pb_cell = f'<td class="{pb_class}">{html.escape(str(pb_option_display))} {pb_text}</td>'
        else:
            pb_cell = '<td>-</td>'
        rows_html.append(f"""
        <tr>
          <td><span class="tag tag-blue">{html.escape(str(v['key']))}</span></td>
          <td>{html.escape(str(v['home']))} vs {html.escape(str(v['away']))}</td>
          <td class="score">{html.escape(str(v['actual_score']))}</td>
          <td>{html.escape(str(v['actual_had']))}</td>
          <td class="{had_class}">{html.escape(str(v['pred_had_dir']))}</td>
          <td class="{had_class}">{had_text}</td>
          <td>{html.escape(str(v['actual_hhad']))}</td>
          <td class="{hhad_class}">{html.escape(str(v['pred_hhad_dir']))}</td>
          <td class="{hhad_class}">{hhad_text}</td>
          <td>{html.escape(str(actual_tg))}球</td>
          <td class="{tg_class}">{html.escape(str(pred_tg))}</td>
          <td class="{tg_class}">{tg_str}</td>
          <td>{html.escape(str(actual_hf))}</td>
          <td class="{hf_class}">{html.escape(str(pred_hf))}</td>
          <td class="{hf_class}">{hf_str}</td>
          <td>{html.escape(str(difficulty_display))}</td>
          {pb_cell}
        </tr>""")

    had_rate = had_hits / had_den * 100 if had_den else None
    hhad_rate = hhad_hits / hhad_den * 100 if hhad_den else None
    score_rate = score_hits / score_den * 100 if score_den else None
    hf_rate = hf_hits / hf_den * 100 if hf_den else None
    tg_rate = tg_hits / tg_den * 100 if tg_den else None
    had_rate_text = f'{had_rate:.0f}%' if had_rate is not None else 'N/A'
    hhad_rate_text = f'{hhad_rate:.0f}%' if hhad_rate is not None else 'N/A'
    score_rate_text = f'{score_rate:.0f}%' if score_rate is not None else 'N/A'
    hf_rate_text = f'{hf_rate:.0f}%' if hf_rate is not None else 'N/A'
    hhad_card_class = ('green' if hhad_rate is not None and hhad_rate >= 50
                       else ('red' if hhad_rate is not None else 'accent'))
    hf_card_class = 'green' if hf_rate is not None and hf_rate >= 30 else 'accent'
    tg_card_class = 'green' if tg_rate is not None and tg_rate >= 30 else 'accent'

    # Pro 3.0: 高级验证指标 (ROI / Brier / 置信度校准 / Kelly)
    bet_matches = [v for v in verified_matches if ((v.get('roi') or {}).get('bet') or 0) > 0]
    total_bet = sum((v.get('roi') or {}).get('bet', 0) for v in bet_matches)
    total_ret = sum((v.get('roi') or {}).get('return', 0) for v in bet_matches)
    cum_roi = (total_ret / total_bet * 100) if total_bet > 0 else None
    if brier_result is None:
        brier_result = calculate_brier_score(verified_matches)
    brier_val = brier_result.get('brier')
    brier_interp = brier_result.get('interpretation', '')
    if calibration is None:
        calibration = calibrate_confidence(verified_matches)
    if kelly_result is None:
        kelly_result = verify_kelly_bets(verified_matches)

    # Ultra 18.0: 顶部 ROI 使用本批有效赔率口径; 缺省回退本批 roi 字段
    _had_roi = (roi_out or {}).get('had') or {}
    if _had_roi.get('available'):
        cum_roi = _had_roi['roi'] * 100
    if cum_roi is None:
        roi_card_class = 'accent'
        roi_value = 'N/A'
    elif cum_roi > 0:
        roi_card_class = 'green'
        roi_value = f"{cum_roi:+.1f}%"
    else:
        roi_card_class = 'red'
        roi_value = f"{cum_roi:+.1f}%"
    brier_value = f"{brier_val}" if brier_val is not None else 'N/A'

    # Ultra 16.0: Brier BSS + Murphy 分解 HTML
    brier_detail_html = ''
    if brier_val is not None and brier_result.get('decomposition'):
        _dec = brier_result['decomposition']
        _bss = brier_result.get('bss_clim')
        _bss_u = brier_result.get('bss_uniform')
        _bin = brier_result.get('brier_binary')
        # 小样本时 bss_clim/bss_uniform 可能为 None, 表格显示 "-" 而非崩溃
        _bss_txt = f'{_bss:+.4f}' if _bss is not None else '-'
        _bss_u_txt = f'{_bss_u:+.4f}' if _bss_u is not None else '-'
        _rows = [
            '<table><thead><tr><th>口径/分解</th><th>数值</th><th>含义</th></tr></thead><tbody>',
            f'<tr><td><strong>multiclass Brier(主口径)</strong></td><td><strong>{brier_val}</strong></td>'
            '<td>3 类概率全量误差, 与 Bootstrap 口径统一</td></tr>',
            f'<tr><td>binary Brier(legacy)</td><td>{_bin}</td>'
            '<td>旧口径, 仅 argmax 方向, 系统性低估误差</td></tr>',
            f'<tr><td>BSS vs 气候基准</td><td>{_bss_txt}</td>'
            f'<td>基准 BS={brier_result.get("bs_clim")}, &gt;0 才优于"永远猜分布"</td></tr>',
            f'<tr><td>BSS vs 均匀基准</td><td>{_bss_u_txt}</td><td>基准 BS=0.6667</td></tr>',
            f'<tr><td>Reliability 校准误差</td><td>{_dec.get("reliability")}</td>'
            '<td>越小越好; 概率与频率的偏离</td></tr>',
            f'<tr><td>Resolution 区分度</td><td>{_dec.get("resolution")}</td>'
            '<td>越大越好; 拉开不同场次差异的能力</td></tr>',
            f'<tr><td>Uncertainty 不确定性</td><td>{_dec.get("uncertainty")}</td>'
            '<td>数据固有, 等于气候基准 BS</td></tr>',
            '</tbody></table>',
            '<div class="callout">恒等式: BS = REL − RES + UNC(分箱近似, 实测偏差&lt;0.002, '
            '来自箱内概率异质性)。若 REL 占主导 → 需要概率校准; 若 RES 过低 → 模型缺乏区分度。</div>',
        ]
        if brier_result.get('hhad_brier') is not None:
            _rows.insert(4, f'<tr><td>HHAD multiclass Brier</td><td>{brier_result["hhad_brier"]}</td>'
                            f'<td>让球胜平负, BSS={brier_result.get("hhad_bss")}</td></tr>')
        brier_detail_html = ''.join(_rows)

    # Ultra 17.0: 四指标技能分 + 时间趋势 HTML
    skill_section_html = ''
    if skill_out and skill_out.get('available'):
        _ov = skill_out['overall']
        _sp = ['<h3>四指标基准技能分</h3>',
               '<table><thead><tr><th>指标</th><th>模型</th><th>基准</th><th>技能</th></tr></thead><tbody>']
        _sp.append(f'<tr><td>HAD 命中率</td><td>{_ov["had_hit_rate"]*100:.1f}%</td>'
                   f'<td>多数类 {_ov["majority_baseline"]*100:.1f}%</td>'
                   f'<td>{_ov["had_delta_majority_pp"]:+.1f}pp</td></tr>')
        if _ov.get('market_hit_rate') is not None:
            _paired_n = f'n={_ov["market_n"]}' if _ov.get('market_n') is not None else '同口径'
            _sp.append(f'<tr><td>HAD vs 市场(配对{_paired_n})</td>'
                       f'<td>{_ov["market_model_hit_rate"]*100:.1f}%</td>'
                       f'<td>市场 {_ov["market_hit_rate"]*100:.1f}%</td>'
                       f'<td>{_ov["had_delta_market_pp"]:+.1f}pp</td></tr>')
        if _ov.get('hhad_hit_rate') is not None:
            _hh_base = (f'{_ov["hhad_majority"]*100:.1f}%'
                        if _ov.get('hhad_majority') is not None else 'N/A')
            _hh_delta = (f'{_ov["hhad_delta_majority_pp"]:+.1f}pp'
                         if _ov.get('hhad_delta_majority_pp') is not None else 'N/A')
            _sp.append(f'<tr><td>HHAD 命中率</td><td>{_ov["hhad_hit_rate"]*100:.1f}%</td>'
                       f'<td>多数类 {_hh_base}</td><td>{_hh_delta} '
                       f'(有效{_ov["hhad_n"]}/{skill_out["total_n"]}场, 覆盖率{_ov["hhad_coverage"]*100:.0f}%)</td></tr>')
        _rpss_clim = (f'{_ov["rpss_clim"]:+.4f}' if _ov.get('rpss_clim') is not None else 'N/A')
        _sp.append(f'<tr><td>RPS</td><td>{_ov["rps"]}</td><td>气候/均匀基准</td>'
                   f'<td>RPSS={_rpss_clim} / {_ov["rpss_uniform"]:+.4f}</td></tr>')
        _sp.append(f'<tr><td>macro-F1</td><td>{_ov["macro_f1"]}</td>'
                   f'<td>多数类 {_ov["macro_f1_majority_baseline"]}</td>'
                   f'<td>结构上限{_ov["macro_f1_ceiling"]}, '
                   f'达成率{_ov["macro_f1_ceiling_ratio"]*100:.0f}%</td></tr>')
        _sp.append('</tbody></table>')
        _sp.append('<div class="callout">HAD/HHAD 技能为相对多数类或市场的命中率差值(pp); '
                   'RPSS &gt;0 表示优于对应基准, RPS 越低越好。HHAD 分母仅含方向归一化后可判定的场次。</div>')
        _deltas = (skill_out.get('trend') or {}).get('deltas') or {}
        if _deltas:
            _NAMES = {'had_hit_rate': 'HAD命中率', 'hhad_hit_rate': 'HHAD命中率',
                      'rps': 'RPS', 'macro_f1': 'macro-F1'}
            _sp.append('<h3>前后半时间趋势</h3>'
                       '<table><thead><tr><th>指标</th><th>前半</th><th>后半</th>'
                       '<th>变化</th><th>方向</th></tr></thead><tbody>')
            for _k, _dv in _deltas.items():
                _cls = ('hit' if _dv['direction'] == '改善'
                        else ('miss' if _dv['direction'] == '退化' else ''))
                _sp.append(f'<tr><td>{_NAMES.get(_k, _k)}</td><td>{_dv["first"]}</td>'
                           f'<td>{_dv["second"]}</td><td>{_dv["delta"]:+.4f}</td>'
                           f'<td class="{_cls}">{_dv["direction"]}</td></tr>')
            _sp.append('</tbody></table>')
        _rolling = skill_out.get('rolling') or []
        if _rolling:
            _sp.append('<h3>非重叠滚动窗口</h3>'
                       '<table><thead><tr><th>窗口</th><th>n</th><th>HAD</th><th>HHAD</th>'
                       '<th>RPS</th><th>macro-F1</th></tr></thead><tbody>')
            for _w in _rolling:
                _hh = f'{_w["hhad"]*100:.1f}%' if _w.get('hhad') is not None else '—'
                _sp.append(f'<tr><td>{_w["range"]}</td><td>{_w["n"]}</td>'
                           f'<td>{_w["had"]*100:.1f}%</td><td>{_hh}</td>'
                           f'<td>{_w["rps"]}</td><td>{_w["macro_f1"]}</td></tr>')
            _sp.append('</tbody></table>')
        skill_section_html = ''.join(_sp)

    # Ultra 18.0: 本批 ROI / 主推方向校准 / RPS 漂移 决策区
    decision_section_html = ''
    if roi_out and roi_out.get('available'):
        _dp = ['<h3>本批 ROI 与最大回撤 (固定1注)</h3>',
               '<table><thead><tr><th>策略</th><th>注数</th><th>命中率</th>'
               '<th>净收益(注)</th><th>ROI</th><th>ROI 95%CI（比赛日聚类）</th>'
               '<th>最大回撤(注)</th></tr></thead><tbody>']
        for _label, _key in (('HAD', 'had'), ('PDF主推', 'primary'), ('四档引导', 'guide')):
            _r = roi_out.get(_key) or {}
            if not _r.get('available'):
                continue
            _ci = _r.get('roi_ci95')
            _ci_text = (f'[{_ci[0]*100:+.1f}%, {_ci[1]*100:+.1f}%]' if _ci
                        else 'N/A（有效比赛日不足）')
            _color = '#27ae60' if _r['roi'] > 0 else '#c0392b'
            _dp.append(f'<tr><td>{_label}</td><td>{_r["n"]}</td>'
                       f'<td>{_r["hit_rate"]*100:.1f}%</td><td>{_r["net"]:+.2f}</td>'
                       f'<td style="color:{_color}"><strong>{_r["roi"]*100:+.2f}%</strong></td>'
                       f'<td>{_ci_text}</td>'
                       f'<td>{_r["max_drawdown"]:.2f}</td></tr>')
        _dp.append('</tbody></table>')

        _had = roi_out.get('had') or {}
        if _had.get('by_odds'):
            _dp.append('<table><thead><tr><th>赔率档</th><th>注数</th><th>命中</th>'
                       '<th>ROI</th></tr></thead><tbody>')
            for _bucket, _v in _had['by_odds'].items():
                _color = '#27ae60' if _v['roi'] > 0 else '#c0392b'
                _dp.append(f'<tr><td>{_bucket}</td><td>{_v["n"]}</td><td>{_v["hits"]}</td>'
                           f'<td style="color:{_color}">{_v["roi"]*100:+.2f}%</td></tr>')
            _dp.append('</tbody></table>')
        if _had.get('curve'):
            _dp.append('<table><thead><tr><th>验证日</th><th>当日净收益</th>'
                       '<th>累计净收益</th></tr></thead><tbody>')
            for _c in _had['curve']:
                _color = '#27ae60' if _c['cum'] >= 0 else '#c0392b'
                _dp.append(f'<tr><td>{_c["date"]}</td><td>{_c["net"]:+.2f}</td>'
                           f'<td style="color:{_color}"><strong>{_c["cum"]:+.2f}</strong></td></tr>')
            _dp.append('</tbody></table>')
        _dp.append(f'<div class="callout"><small>{roi_out.get("interpretation", "")}</small></div>')
        decision_section_html += ''.join(_dp)

    if primary_out and primary_out.get('available'):
        _po = primary_out
        _dp2 = ['<h3>主推方向命中与概率校准</h3>',
                f'<div class="callout"><strong>主推:</strong> {_po.get("interpretation", "")}</div>',
                '<table><thead><tr><th>口径</th><th>n</th><th>命中</th><th>命中率</th>'
                '<th>95%CI</th></tr></thead><tbody>']
        for _label, _key in (('PDF主推', 'primary'), ('四档引导', 'guide')):
            _r = _po.get(_key) or {}
            if not _r.get('n'):
                continue
            _rci = _r.get('ci95') or [0, 0]
            _dp2.append(f'<tr><td>{_label}</td><td>{_r["n"]}</td><td>{_r["hits"]}</td>'
                        f'<td>{( _r["rate"] or 0)*100:.1f}%</td>'
                        f'<td>[{_rci[0]*100:.1f}%, {_rci[1]*100:.1f}%]</td></tr>')
        _dp2.append('</tbody></table>')

        if _po.get('by_level'):
            _dp2.append('<table><thead><tr><th>四档层级</th><th>n</th><th>命中率</th>'
                        '<th>95%CI</th></tr></thead><tbody>')
            for _lvl, _r in _po['by_level'].items():
                _rci = _r.get('ci95') or [0, 0]
                _dp2.append(f'<tr><td>{_lvl}</td><td>{_r["n"]}</td>'
                            f'<td>{(_r["rate"] or 0)*100:.1f}%</td>'
                            f'<td>[{_rci[0]*100:.1f}%, {_rci[1]*100:.1f}%]</td></tr>')
            _dp2.append('</tbody></table>')

        if _po.get('calibration'):
            _dp2.append('<table><thead><tr><th>隐含胜率档</th><th>n</th><th>实际命中</th>'
                        '<th>隐含胜率</th><th>均价</th><th>Wilson下界EV</th></tr></thead><tbody>')
            for _c in _po['calibration']:
                _color = '#27ae60' if _c['ev_lower'] > 0 else '#c0392b'
                _dp2.append(f'<tr><td>{_c["bin"]}</td><td>{_c["n"]}</td>'
                            f'<td>{_c["actual"]*100:.1f}%</td>'
                            f'<td>{_c["implied"]*100:.1f}%</td>'
                            f'<td>{_c["avg_odds"]:.2f}</td>'
                            f'<td style="color:{_color}">{_c["ev_lower"]:+.3f}</td></tr>')
            _dp2.append('</tbody></table>')
        _th = _po.get('threshold') or {}
        _cls_th = 'callout' if _th.get('recommended_min_implied') else 'callout warning'
        _dp2.append(f'<div class="{_cls_th}"><strong>动态门槛:</strong> '
                    f'{_th.get("reason", "N/A")}</div>')
        decision_section_html += ''.join(_dp2)

    if cusum_rps and cusum_rps.get('available'):
        _cls_rps = 'callout warning' if cusum_rps.get('drift_detected') else 'callout'
        decision_section_html += (
            f'<div class="{_cls_rps}"><strong>RPS 漂移(CUSUM):</strong> '
            f'{cusum_rps.get("interpretation", "")}</div>')

    # Ultra 20.1: xG/λ 质量 — 赛前滚动统计重算 λ, 与真实进球对比
    if xg_out and xg_out.get('available'):
        _xg = ['<h3>xG / λ 质量 (赛前滚动统计)</h3>']
        _cls_xg = 'callout' if xg_out.get('real_n') else 'callout warning'
        _xg.append(f'<div class="{_cls_xg}"><strong>数据来源:</strong> '
                   f'{xg_out.get("note", "")}</div>')
        _xg.append('<table><thead><tr><th>指标</th><th>值</th><th>说明</th></tr></thead><tbody>')
        _xg.append(f'<tr><td>Poisson NLL</td><td>{xg_out["nll"]:.4f}</td>'
                   f'<td>每队次负对数似然, 越低越好</td></tr>')
        _xg.append(f'<tr><td>MAE</td><td>{xg_out["mae"]:.4f}</td>'
                   f'<td>场均 |λ-实际进球|</td></tr>')
        _bias_color = '#c0392b' if max(abs(xg_out['bias_home']),
                                       abs(xg_out['bias_away'])) > 0.10 else '#27ae60'
        _xg.append(f'<tr><td>bias 主 / 客</td>'
                   f'<td style="color:{_bias_color}">{xg_out["bias_home"]:+.3f} / '
                   f'{xg_out["bias_away"]:+.3f}</td>'
                   f'<td>正=高估, 负=低估 (已乘主场优势, 对齐生产口径)</td></tr>')
        _lb_color = '#c0392b' if abs(xg_out['level_bias']) > 0.15 else '#27ae60'
        _tb_color = '#c0392b' if abs(xg_out['tilt_bias']) > 0.15 else '#27ae60'
        _xg.append(f'<tr><td>水平 / 倾角偏差</td>'
                   f'<td><span style="color:{_lb_color}">{xg_out["level_bias"]:+.3f}</span> / '
                   f'<span style="color:{_tb_color}">{xg_out["tilt_bias"]:+.3f}</span></td>'
                   f'<td>水平=总λ-总进球; 倾角=(λ主-λ客)-(实际主-实际客); '
                   f'bias主=水平/2+倾角/2</td></tr>')
        _xg.append(f'<tr><td>RPS</td><td>{xg_out["rps"]:.4f}</td>'
                   f'<td>由 λ 推出的 1X2 概率与实际赛果</td></tr>')
        _xg.append(f'<tr><td>λ vs 实际</td><td>主 {xg_out["lam_mean_home"]:.2f} / '
                   f'{xg_out["goals_mean_home"]:.2f} · 客 {xg_out["lam_mean_away"]:.2f} / '
                   f'{xg_out["goals_mean_away"]:.2f}</td>'
                   f'<td>含主场优势 (HA均值 {xg_out.get("home_adv_mean", 1.15):.3f}); '
                   f'中性口径 λ主 {xg_out.get("lam_mean_home_neutral", 0):.2f} / '
                   f'λ客 {xg_out.get("lam_mean_away_neutral", 0):.2f}</td></tr>')
        _xg.append(f'<tr><td>样本</td><td>{xg_out["n"]}</td>'
                   f'<td>真实xG {xg_out["real_n"]} / '
                   f'proxy占位符(非真实Understat) {xg_out["proxy_n"]}, '
                   f'缺统计 {xg_out.get("missing", 0)}</td></tr>')
        _xg.append('</tbody></table>')
        if xg_out.get('by_league'):
            _xg.append('<table><thead><tr><th>联赛</th><th>n</th><th>NLL</th>'
                       '<th>MAE</th><th>RPS</th></tr></thead><tbody>')
            for _lg, _d in xg_out['by_league'].items():
                _xg.append(f'<tr><td>{html.escape(str(_lg))}</td><td>{_d["n"]}</td>'
                           f'<td>{_d["nll"]:.4f}</td><td>{_d["mae"]:.4f}</td>'
                           f'<td>{_d["rps"]:.4f}</td></tr>')
            _xg.append('</tbody></table>')
        decision_section_html += ''.join(_xg)

    # Pro 3.0: 构建置信度校准表格行 (Ultra 19.0: 补预测概率/CI/偏差)
    calib_rows = []
    for r in calibration.get('calibration', []):
        status_cls = 'hit' if r['status'] == 'good' else 'miss'
        status_text = '达标' if r['status'] == 'good' else '未达标'
        _mp = r.get('mean_pred')
        _gap = r.get('gap')
        _ci = r.get('ci95') or [0, 0]
        _mp_s = f'{_mp*100:.1f}%' if _mp is not None else '—'
        if _gap is None:
            _gap_s = '—'
        else:
            _gc = 'green' if abs(_gap) < 0.05 else ('orange' if abs(_gap) < 0.10 else 'red')
            _gap_s = f'<span style="color:{_gc}">{_gap*100:+.1f}pp</span>'
        calib_rows.append(
            f"<tr><td>{r['level']}</td><td>{r['total']}</td><td>{r['hits']}</td>"
            f"<td>{r['rate']}%</td><td>{r['expected']}</td>"
            f"<td>{_mp_s}</td><td>[{_ci[0]*100:.0f}%,{_ci[1]*100:.0f}%]</td>"
            f"<td>{_gap_s}</td>"
            f"<td class=\"{status_cls}\">{status_text}</td></tr>"
        )
    calib_rows_html = ''.join(calib_rows) if calib_rows else '<tr><td colspan="9">无置信度数据</td></tr>'

    # Pro 3.0: 构建Kelly验证表格行
    if kelly_result:
        kelly_rows = []
        for b in kelly_result.get('bets', []):
            hit_cls = 'hit' if b.get('hit') else 'miss'
            kelly_rows.append(
                f"<tr><td><span class=\"tag tag-blue\">{b.get('key','')}</span></td>"
                f"<td>{b.get('stake')}</td><td>{b.get('odds')}</td>"
                f"<td class=\"{hit_cls}\">{'命中' if b.get('hit') else '未中'}</td>"
                f"<td class=\"{hit_cls}\">{b.get('return')}</td></tr>"
            )
        kelly_profit_cls = 'green' if kelly_result.get('profitable') else 'red'
        kelly_section_html = f"""
<div class="section">
  <h2><span class="num">04</span> Kelly投注验证</h2>
  <div class="stat-grid">
    <div class="stat-card accent"><div class="value">{kelly_result.get('total_stake')}</div><div class="label">总投注(%)</div></div>
    <div class="stat-card {kelly_profit_cls}"><div class="value">{kelly_result.get('total_return')}</div><div class="label">总收益(%)</div></div>
    <div class="stat-card {kelly_profit_cls}"><div class="value">{kelly_result.get('roi')}%</div><div class="label">Kelly ROI</div></div>
  </div>
  <table>
    <thead><tr><th>场次</th><th>投注(%)</th><th>赔率</th><th>结果</th><th>收益(%)</th></tr></thead>
    <tbody>{''.join(kelly_rows)}</tbody>
  </table>
</div>
"""
    else:
        kelly_section_html = """
<div class="section">
  <h2><span class="num">04</span> Kelly投注验证</h2>
  <div class="callout warning"><strong>无 Kelly 投注数据</strong>: 本次验证未发现标记为 value=True 的Kelly投注。</div>
</div>
"""

    html_output = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>赛果验证报告 Ultra 6.1 — {date_str}</title>
<style>
{HTML_CSS}
</style>
</head>
<body>
<div class="container">

<div class="hero">
  <h1>赛果验证报告 Ultra 6.1</h1>
  <div class="subtitle">{date_str} | Ultra 6.1 策略验证 | 贝叶斯更新 · 校准分析 · 混淆矩阵 · CUSUM漂移检测</div>
  <div class="badge">HAD命中率 {had_hits}/{had_den} = {had_rate_text}</div>
</div>

<div class="section">
  <h2><span class="num">01</span> 命中率总览</h2>
  <div class="stat-grid">
    <div class="stat-card green">
      <div class="value">{had_hits}/{had_den}</div>
      <div class="label">HAD命中</div>
    </div>
    <div class="stat-card {hhad_card_class}">
      <div class="value">{hhad_hits}/{hhad_den}</div>
      <div class="label">HHAD命中</div>
    </div>
    <div class="stat-card accent">
      <div class="value">{had_rate_text}</div>
      <div class="label">HAD命中率</div>
    </div>
    <div class="stat-card {hhad_card_class}">
      <div class="value">{hhad_rate_text}</div>
      <div class="label">HHAD命中率</div>
    </div>
    <div class="stat-card yellow">
      <div class="value">{score_hits}/{score_den}</div>
      <div class="label">比分命中(Top3)</div>
    </div>
    <div class="stat-card {hf_card_class}">
      <div class="value">{hf_hits}/{hf_den}</div>
      <div class="label">半全场命中</div>
    </div>
    <div class="stat-card {tg_card_class}">
      <div class="value">{tg_hits}/{tg_den}</div>
      <div class="label">总进球命中</div>
    </div>
    <div class="stat-card {roi_card_class}">
      <div class="value">{roi_value}</div>
      <div class="label">本批 HAD ROI(固定1单位)</div>
    </div>
    <div class="stat-card accent">
      <div class="value">{brier_value}</div>
      <div class="label">Brier分数（本批） ({brier_interp})</div>
    </div>
  </div>
  <table>
    <thead>
      <tr>
        <th>场次</th><th>对阵</th><th>比分</th>
        <th>实际HAD</th><th>预测HAD</th><th>验证</th>
        <th>实际HHAD</th><th>预测HHAD</th><th>验证</th>
        <th>实际总进球</th><th>预测总进球</th><th>验证</th>
        <th>实际半全场</th><th>预测半全场</th><th>验证</th>
        <th>可预测性</th><th>主推</th>
      </tr>
    </thead>
    <tbody>
      {''.join(rows_html)}
    </tbody>
  </table>
</div>
"""

    # 逐场详细分析
    detail_cards = []
    for v in verified_matches:
        detail_cards.append(f"""
  <div class="match-card">
    <div class="header">
      <span class="match-id">{v['key']} {v['home']} vs {v['away']}</span>
      <span class="league">{v['league']} | 来源: {v['pred_file']}</span>
    </div>
    <div class="teams">{v['home']} {v['actual_score']} {v['away']}</div>
    <div class="score-row">{' : '.join(v['actual_score'].split('-')) if '-' in v['actual_score'] else v['actual_score']}</div>
    <table class="detail-table">
      <thead>
        <tr><th>预测项</th><th>预测</th><th>概率</th><th>赔率</th><th>实际</th><th>结果</th></tr>
      </thead>
      <tbody>
        <tr>
          <td>HAD</td>
          <td>{v['pred_had_dir']}</td>
          <td>{v['pred_had_p'] if v['pred_had_p'] is not None else '—'}</td>
          <td>{format_odds_display(v['pred_had_odds'])}</td>
          <td>{v['actual_had']}</td>
          <td class="{'na' if v['had_hit'] is None else ('hit' if v['had_hit'] else 'miss')}">{'不参与' if v['had_hit'] is None else ('命中' if v['had_hit'] else '未中')}</td>
        </tr>
        <tr>
          <td>HHAD{('(让' + str(int(abs(v['goal_line']))) + '球)') if v['goal_line'] is not None else '(让球盘未获取)'}</td>
          <td>{v['pred_hhad_dir']}</td>
          <td>{v['pred_hhad_p'] if v['pred_hhad_p'] is not None else '—'}</td>
          <td>{format_odds_display(v['pred_hhad_odds'])}</td>
          <td>{v['actual_hhad']}</td>
          <td class="{'na' if v['hhad_hit'] is None else ('hit' if v['hhad_hit'] else 'miss')}">{'不参与' if v['hhad_hit'] is None else ('命中' if v['hhad_hit'] else '未中')}</td>
        </tr>
        <tr>
          <td>比分Top3</td>
          <td colspan="3">{v['pred_top3']}</td>
          <td>{v['actual_score']}</td>
          <td class="{'na' if v['score_hit'] is None else ('hit' if v['score_hit'] else 'miss')}">{'不参与' if v['score_hit'] is None else ('命中' if v['score_hit'] else '未中')}</td>
        </tr>
        <tr>
          <td>盘口</td>
          <td colspan="2">{v['pred_market_gl']}</td>
          <td>总进球: {v['total_goals']}</td>
          <td colspan="2">半场: {v['half_score']}</td>
        </tr>
      </tbody>
    </table>
  </div>""")

    html_output += f"""
<div class="section">
  <h2><span class="num">02</span> 逐场详细分析</h2>
  {''.join(detail_cards)}
</div>

<div class="section">
  <h2><span class="num">03</span> 置信度校准 & Brier分数</h2>
  <div class="meta">星级口径: HAD.conf={PRED_HAD_STAR_CALIBER} (预测文件 SWOT 融合后) / HHAD.conf={PRED_HHAD_STAR_CALIBER} (SWOT 融合前)，两口径不可互换。比分 / 总进球 / 半全场无星级，不参与置信度分档；缺失星级不按低置信度处理。</div>
  <div class="callout">
    <strong>Brier分数: {brier_value} ({brier_interp})</strong> — 3 分类全量口径, 越低越好(0=完美, 均匀基准=0.667, 气候基准见下表)。
  </div>
  {brier_detail_html}
  {skill_section_html}
  {decision_section_html}
  <div class="callout warning">
    <strong>校准摘要:</strong> {calibration.get('summary', '无数据')}
  </div>
  <table>
    <thead><tr><th>置信度</th><th>场次</th><th>命中</th><th>命中率</th><th>预期</th>
    <th>预测概率</th><th>95%CI</th><th>偏差</th><th>状态</th></tr></thead>
    <tbody>{calib_rows_html}</tbody>
  </table>
</div>
{kelly_section_html}
<div class="section">
  <h2><span class="num">04</span> Ultra 6.1 高级验证模型</h2>
{_ultra61_html(cal_analysis, conf_matrix, boot_ci, bayes_overall, logistic_factors, cusum_out, sig_out, rps_out, conf_strat)}
</div>
<div class="section">
  <h2><span class="num">05</span> 回归分析与教训</h2>
  <div class="callout warning">
    <strong>验证日期: {date_str}</strong><br>
    共验证 {total} 场比赛（各玩法按有效判定场次计算分母）, HAD {had_hits}/{had_den} = {had_rate_text}, HHAD {hhad_hits}/{hhad_den} = {hhad_rate_text}, 比分 {score_hits}/{score_den} = {score_rate_text}, 半全场 {hf_hits}/{hf_den} = {hf_rate_text}。
  </div>
  <ol class="lessons">
    {generate_lessons(verified_matches, stats)}
  </ol>
</div>

<footer>
  赛果验证报告 Ultra 6.1 | 贝叶斯更新 · 校准分析 · 混淆矩阵 · CUSUM漂移检测 | {time.strftime('%Y-%m-%d %H:%M:%S')}
</footer>

</div>
</body>
</html>"""
    return html_output


def generate_lessons(verified_matches, stats):
    """根据验证结果自动生成回归分析教训 (Ultra 2.0: 只统计有预测的场次)"""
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
        return ''.join(f'<li><strong>本次验证无有效预测数据。</strong></li>')

    # 教训1: 整体命中率 (分母=该玩法有效判定场次)
    had_rate = had_hits / had_den * 100 if had_den else None
    hhad_rate = hhad_hits / hhad_den * 100 if hhad_den else None
    had_rate_text = f'{had_rate:.0f}%' if had_rate is not None else 'N/A'
    hhad_rate_text = f'{hhad_rate:.0f}%' if hhad_rate is not None else 'N/A'
    score_rate_text = f'{score_hits / score_den * 100:.0f}%' if score_den else 'N/A'
    lessons.append(f"<strong>整体命中率: HAD {had_rate_text} ({had_hits}/{had_den}), "
                   f"HHAD {hhad_rate_text} ({hhad_hits}/{hhad_den})</strong>。"
                   f"比分Top3命中率 {score_hits}/{score_den} = {score_rate_text}。")

    # 教训2: 低赔率命中分析
    low_odds_matches = [v for v in pred_matches if v.get('had_hit') is not None
                        and (odds := normalize_odds(v.get('pred_had_odds'))) is not None
                        and odds < 1.8]
    if low_odds_matches:
        low_hits = sum(1 for v in low_odds_matches if v['had_hit'])
        low_rate = low_hits / len(low_odds_matches) * 100
        lessons.append(f"<strong>低赔率(≤1.80)主胜/客胜: {low_hits}/{len(low_odds_matches)} = {low_rate:.0f}%</strong>。"
                       "低赔率方向在本次验证中" + ("表现稳定" if low_rate >= 70 else "存在风险") + "。")

    # 教训3: 高赔率爆冷分析
    high_odds_matches = [v for v in pred_matches if v.get('had_hit') is not None
                         and (odds := normalize_odds(v.get('pred_had_odds'))) is not None
                         and odds > 2.5]
    if high_odds_matches:
        high_hits = sum(1 for v in high_odds_matches if v['had_hit'])
        high_rate = high_hits / len(high_odds_matches) * 100
        lessons.append(f"<strong>高赔率(>2.50)方向: {high_hits}/{len(high_odds_matches)} = {high_rate:.0f}%</strong>。"
                       "高赔率方向" + ("有价值" if high_rate >= 40 else "风险较高，建议谨慎") + "。")

    # 教训4: HAD与HHAD一致性 (仅统计两者都有有效判定的场次)
    both_rows = [v for v in pred_matches
                 if v.get('had_hit') is not None and v.get('hhad_hit') is not None]
    both_correct = sum(1 for v in both_rows if v['had_hit'] and v['hhad_hit'])
    both_wrong = sum(1 for v in both_rows if not v['had_hit'] and not v['hhad_hit'])
    lessons.append(f"<strong>HAD与HHAD同时命中: {both_correct}/{len(both_rows)}</strong>，"
                   f"同时未中: {both_wrong}/{len(both_rows)}。"
                   "当HAD和HHAD方向一致时置信度更高。")

    # 教训5: 让球方向分析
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
            lessons.append(f"<strong>HHAD{dir_name}方向: {hits}/{len(matches_list)} = {rate:.0f}%</strong>。")

    # 教训6: 总进球分析
    total_goals_list = [v['total_goals'] for v in pred_matches
                        if isinstance(v.get('total_goals'), (int, float))
                        and v['total_goals'] >= 0]
    if total_goals_list:
        avg_goals = sum(total_goals_list) / len(total_goals_list)
        over_2_5 = sum(1 for g in total_goals_list if g >= 3)
        under_2_5 = sum(1 for g in total_goals_list if g <= 2)
        lessons.append(f"<strong>总进球分析: 场均{avg_goals:.1f}球, 大2.5球 {over_2_5}场, 小2.5球 {under_2_5}场</strong>。")

    # 教训7: 置信度分析 (Pro 3.1: 5星制, 高=4.0★+)
    high_conf = [v for v in pred_matches
                 if v.get('had_hit') is not None
                 and (score := stars_to_score(v.get('pred_had_conf'))) is not None
                 and score >= 4.0]
    if high_conf:
        hc_hits = sum(1 for v in high_conf if v['had_hit'])
        hc_rate = hc_hits / len(high_conf) * 100
        lessons.append(f"<strong>高置信度(★★★★+)预测: {hc_hits}/{len(high_conf)} = {hc_rate:.0f}%</strong>。"
                       "高置信度预测" + ("可靠性高" if hc_rate >= 70 else "需进一步验证") + "。")

    # Ultra 6.0: 主推命中率
    pb_matches = [v for v in pred_matches
                  if v.get('pb_option') or v.get('primary_bet')]
    pb_resolved = [v for v in pb_matches if recompute_primary_hit(v) is not None]
    if pb_matches:
        unresolved = len(pb_matches) - len(pb_resolved)
        if not pb_resolved:
            lessons.append(f"<strong>主推命中率: 不可判定（0/{len(pb_matches)} 可判定）</strong>。"
                           "不可判定场次不计入分母。")
        else:
            pb_hits = sum(1 for v in pb_resolved if recompute_primary_hit(v))
            pb_rate = pb_hits / len(pb_resolved) * 100
            note = f"; 另有 {unresolved} 场不可判定, 不计入分母" if unresolved else ''
            lessons.append(f"<strong>主推命中率: {pb_hits}/{len(pb_resolved)} = {pb_rate:.0f}%</strong>{note}。"
                           "主推方向" + ("可靠性高" if pb_rate >= 60 else "需优化") + "。")

    if not lessons:
        lessons.append("<strong>数据不足，无法生成回归分析。</strong>")

    return ''.join(f'<li>{l}</li>' for l in lessons)


__all__ = [
    'HTML_CSS',
    '_reliability_svg',
    '_ultra61_html',
    'generate_html_report',
    'generate_lessons',
]
