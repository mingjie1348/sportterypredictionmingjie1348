#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
gen_verify_analysis_html.py — 直观版验证分析报告生成器 (HTML, 数据驱动)
======================================================================
从 predictions/regression.db 的 verify_history 读取赛果+预测+命中数据,
生成一份直观可视化的验证分析报告 (替代原纯表格 PDF 的分析呈现)。

用法:
  python3 gen_verify_analysis_html.py 2026-08-11                 # 指定日期
  python3 gen_verify_analysis_html.py                            # 最近一次验证
输出:
  {SPORTTERY_WORKSPACE|脚本目录}/outputs/verify/verify_analysis_YYYYMMDD.html

数据源: verify_history 表 (had_hit/hhad_hit/score_hit/tg_hit/hf_hit, 五玩法命中)
       及 pred_* 预测字段 / actual_* 实际字段 / roi_return/rps_score/log_loss 指标

展示层说明 (本次改造):
  - 只调整呈现方式, 不修改任何统计口径、权重、阈值或预测逻辑。
  - 所有比率仍由同一批字段直接汇总; 新增的 ROI 盈亏拆分与跨批次趋势
    只是对库里已有 roi_return / verify_stats 的重新组织。
  - 胜平负存在两种分母: 逐场口径(全部场次) 与 verify_stats 批次口径
    (排除未开盘场次)。两者均在报告中标注, 不做换算。

记录层说明: verify_history/verify_stats 始终保存「最新 run」(读取逻辑无需改动);
           历史 run 追加在 verify_history_archive/verify_stats_archive,
           需要追溯旧 run 时按 run_id/verified_at 查询归档表, 本报告只读最新 run。
"""

import html as _html
import os
import sqlite3
import sys

_WORKSPACE = os.environ.get('SPORTTERY_WORKSPACE') or os.path.dirname(os.path.abspath(__file__))
REGRESSION_DB = os.path.join(_WORKSPACE, 'predictions', 'regression.db')
# 交付物统一输出到 outputs/verify/ (生成物不入库, 见 .gitignore)
REPORT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'outputs', 'verify')

PLAY_KEYS = ['had', 'hhad', 'score', 'ttg', 'hf']
PLAY_LABELS = {'had': '胜平负', 'hhad': '让球胜平负', 'score': '比分',
               'ttg': '总进球', 'hf': '半全场'}
PLAY_SHORT = {'had': '胜平负', 'hhad': '让球', 'score': '比分',
              'ttg': '总进球', 'hf': '半全场'}
HIT_COLS = {'had': 'had_hit', 'hhad': 'hhad_hit', 'score': 'score_hit',
            'ttg': 'tg_hit', 'hf': 'hf_hit'}

# 数据源标记中出现这些词时, 判定为「数据降级」(仅用于展示分类)
_BAD_SOURCE_MARKS = ('fallback', 'degrad', 'unknown', 'none', 'mock', '估算', '降级')


def _e(v):
    """HTML 转义, 防止队名/方向中的特殊字符破坏结构。"""
    return _html.escape('' if v is None else str(v))


def _f(v, nd=1):
    try:
        return f'{float(v):.{nd}f}'
    except (TypeError, ValueError):
        return 'N/A'


def _pctv(v, nd=1):
    """把 0-100 的比率值格式化为百分比; None/非法 -> N/A。"""
    try:
        return f'{float(v):.{nd}f}%'
    except (TypeError, ValueError):
        return 'N/A'


def _prob_of(p_str, direction):
    """从 '56%/23%/21%' 中取预测方向的模型概率, 仅用于展示。

    方向取末字: 胜/平/负; 兼容 让胜/受让负/让平 等。
    """
    if not p_str:
        return None
    parts = str(p_str).split('/')
    if len(parts) != 3:
        return None
    idx = {'胜': 0, '平': 1, '负': 2}.get((direction or '').strip()[-1:])
    if idx is None:
        return None
    try:
        return float(parts[idx].replace('%', ''))
    except (TypeError, ValueError):
        return None


def _odds_txt(o):
    """赔率展示: None/0 视为缺失, 不显示 @0.0。"""
    try:
        v = float(o or 0)
    except (TypeError, ValueError):
        v = 0.0
    return f'{v:g}' if v > 0 else '赔率缺失'


def _row_state(r):
    """返回该场的展示状态: normal / unopened / no_odds / degraded。"""
    d = (r['pred_had_dir'] or '').strip()
    src = (r['data_source'] or '').strip().lower()
    try:
        odds = float(r['pred_had_odds'] or 0)
    except (TypeError, ValueError):
        odds = 0.0
    if d not in ('胜', '平', '负'):
        return 'unopened'
    if odds <= 0:
        return 'no_odds'
    if not src or any(k in src for k in _BAD_SOURCE_MARKS):
        return 'degraded'
    return 'normal'


def _mark(v):
    """命中三态: 1 -> ✓, 0 -> ✗, None -> 不参与。"""
    if v is None:
        return '—', 'na'
    return ('✓', 'hit') if v == 1 else ('✗', 'miss')


def _rate_bar(label, hit, tot):
    pct = (hit / tot * 100) if tot else 0
    cls = 'rf-hi' if pct >= 60 else ('rf-mid' if pct >= 40 else 'rf-low')
    return (f'<div class="rate"><div class="rlabel">{label}</div>'
            f'<div class="rtrack" role="img" aria-label="{label} 命中 {hit}/{tot}，{pct:.1f}%">'
            f'<div class="rfill {cls}" style="width:{max(pct, 1.5):.1f}%"></div></div>'
            f'<div class="rval"><b>{hit}</b><span>/{tot}</span> · {pct:.1f}%</div></div>')


def _pred_line(label, direction, odds, p_str, actual, hit, unopened=False):
    """单条预测行 (HAD / HHAD)。"""
    mark, mcls = _mark(hit)
    if unopened:
        raw = (direction or '').strip()
        disp = raw if raw in ('未开盘', '无预测') else '未开盘'
        return (f'<div class="pline na"><span class="pl">{label}</span>'
                f'<span class="pd">{disp}</span>'
                f'<span class="pr">实际 {_e(actual)} · 不参与命中/ROI</span></div>')
    odds_txt = _odds_txt(odds)
    odds_html = (f'<span class="po">@{odds_txt}</span>' if odds_txt != '赔率缺失'
                 else '<span class="po po-na">赔率缺失</span>')
    p = _prob_of(p_str, direction)
    p_html = f'<span class="pp">P {p:.0f}%</span>' if p is not None else ''
    line_cls = 'hit' if hit == 1 else ('miss' if hit == 0 else 'na')
    return (f'<div class="pline {line_cls}"><span class="pl">{label}</span>'
            f'<span class="pd">{_e(direction)}</span>{odds_html}{p_html}'
            f'<span class="pr">实际 {_e(actual)} <span class="{mcls}">{mark}</span></span></div>')


def _build_match_card(r):
    state = _row_state(r)
    score = f"{r['home_score']}-{r['away_score']}"
    n_hit = sum(1 for k in PLAY_KEYS if r[HIT_COLS[k]] == 1)
    if state == 'unopened':
        card_cls = 'unopened'
    elif r['had_hit'] == 1:
        card_cls = 'win'
    else:
        card_cls = 'lose'

    if state == 'unopened':
        raw = (r['pred_had_dir'] or '').strip()
        label = '未开盘' if raw == '未开盘' else '无有效预测'
        chip = f'<span class="chip c-unopened">胜平负{label} · 仅其他玩法参与评估</span>'
    elif state == 'no_odds':
        chip = '<span class="chip c-noodds">赔率缺失 · 命中照判 · 不计入 ROI</span>'
    elif state == 'degraded':
        chip = '<span class="chip c-degraded">数据降级 · 按现有数据评估</span>'
    else:
        chip = ''

    had_line = _pred_line('胜平负', r['pred_had_dir'], r['pred_had_odds'],
                          r['pred_had_p'], r['actual_had'] or r['had_result'],
                          r['had_hit'], unopened=(state == 'unopened'))
    hhad_line = _pred_line('让球', r['pred_hhad_dir'], r['pred_hhad_odds'],
                           r['pred_hhad_p'], r['actual_hhad'] or r['hhad_result'],
                           r['hhad_hit'])

    plays = ''
    for k in PLAY_KEYS:
        mark, mcls = _mark(r[HIT_COLS[k]])
        plays += (f'<span class="play p-{mcls}" title="{PLAY_LABELS[k]} '
                  f'{"命中" if mcls == "hit" else ("未中" if mcls == "miss" else "不参与统计")}">'
                  f'{PLAY_SHORT[k]}<span class="pv">{mark}</span></span>')

    return (f'<article class="match {card_cls}">'
            f'<div class="mh"><span class="mk">{_e(r["match_key"])}</span>'
            f'<span class="mt">{_e(r["home"])} <i>vs</i> {_e(r["away"])}</span>'
            f'<span class="ms">{score}</span></div>'
            f'{chip}'
            f'<div class="plines">{had_line}{hhad_line}</div>'
            f'<div class="plays">{plays}<span class="psum">{n_hit}/5 命中</span></div>'
            f'</article>')


def _batch_card(s, current_date):
    total = s['total']
    low = total is not None and total < 20
    had_rate = s['had_rate']
    # 逐场口径: 直接用批次命中数/场次; 与批次 rate 不同则标注
    alt_html = ''
    try:
        disp = int(s['had_hits']) / int(total) * 100
        if had_rate is not None and abs(disp - float(had_rate)) > 0.05:
            alt_html = (f'<span class="balt">逐场 {disp:.1f}%（{int(s["had_hits"])}/{total}）</span>')
    except (TypeError, ValueError, ZeroDivisionError):
        pass
    flag = ('<span class="bflag blow">样本不足 · 仅陈列</span>' if low
            else '<span class="bflag">样本充足</span>')
    if s['verify_date'] == current_date:
        flag += '<span class="bflag bcur">本批</span>'
    roi = s['avg_roi']
    roi_cls = 'neg' if (roi is not None and float(roi) < 0) else 'pos'
    return (f'<div class="batch{(" low" if low else "")}">'
            f'<div class="bhead"><b>{s["verify_date"]}</b><span class="bn">{total} 场</span>{flag}</div>'
            f'<div class="bgrid">'
            f'<div><span class="bk">胜平负</span><b>{_pctv(had_rate)}</b>'
            f'<span class="bs">{s["had_hits"]}/{total}</span>{alt_html}</div>'
            f'<div><span class="bk">让球</span><b>{_pctv(s["hhad_rate"])}</b>'
            f'<span class="bs">{s["hhad_hits"]}/{total}</span></div>'
            f'<div><span class="bk">比分Top3</span><b>{_pctv(s["score_rate"])}</b>'
            f'<span class="bs">{s["score_hits"]}/{total}</span></div>'
            f'<div><span class="bk">总进球</span><b>{_pctv(s["tg_rate"])}</b>'
            f'<span class="bs">{s["tg_hits"]}/{total}</span></div>'
            f'<div><span class="bk">半全场</span><b>{_pctv(s["hf_rate"])}</b>'
            f'<span class="bs">{s["hf_hits"]}/{total}</span></div>'
            f'</div>'
            f'<div class="bfoot"><span>ROI <b class="{roi_cls}">'
            f'{("%+.1f%%" % float(roi)) if roi is not None else "N/A"}</b></span>'
            f'<span>Brier {_f(s["brier_score"], 3)}</span>'
            f'<span>RPS {_f(s["avg_rps"], 3)}</span></div></div>')


CSS = """
@page{size:A4;margin:12mm}
*{box-sizing:border-box;margin:0;padding:0}
html{-webkit-text-size-adjust:100%}
body{font-family:-apple-system,"PingFang SC","Microsoft YaHei","Noto Sans CJK SC",sans-serif;
  background:#f1f5f9;color:#0f172a;padding:14px;max-width:980px;margin:0 auto;
  font-size:14px;line-height:1.55;-webkit-print-color-adjust:exact;print-color-adjust:exact}
h1{font-size:20px;font-weight:800;letter-spacing:.4px}
.sub{color:#64748b;font-size:13px;margin-top:4px}
.statestrip{display:flex;flex-wrap:wrap;gap:6px;margin-top:10px}
.pill{font-size:12px;padding:3px 9px;border-radius:999px;background:#e2e8f0;color:#334155;font-weight:600}
.pill.ok{background:#dcfce7;color:#166534}
.pill.gray{background:#f1f5f9;color:#64748b;border:1px solid #e2e8f0}
.pill.amber{background:#fef3c7;color:#92400e}
.pill.blue{background:#dbeafe;color:#1e40af}
.card{background:#fff;border-radius:14px;padding:16px;margin:12px 0;box-shadow:0 1px 4px rgba(15,23,42,.07)}
.sec{font-size:15px;font-weight:800;display:flex;justify-content:space-between;align-items:baseline;
  gap:8px;flex-wrap:wrap;margin-bottom:10px}
.secnote{font-weight:400;font-size:12px;color:#64748b}
.rates{display:grid;gap:8px}
.rate{display:grid;grid-template-columns:76px 1fr 108px;align-items:center;gap:8px}
.rlabel{font-size:13px;color:#334155;font-weight:600}
.rtrack{height:14px;background:#eef2f7;border-radius:8px;overflow:hidden}
.rfill{height:100%;border-radius:8px}
.rf-hi{background:#16a34a}.rf-mid{background:#f59e0b}.rf-low{background:#dc2626}
.rval{font-size:13px;text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.rval b{font-size:15px}
.rval span{color:#94a3b8;margin-left:1px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(120px,1fr));gap:8px;margin-top:12px}
.kpi{background:#f8fafc;border-radius:10px;padding:10px;text-align:center}
.kpi b{display:block;font-size:19px;font-variant-numeric:tabular-nums}
.kpi span{font-size:12px;color:#64748b;display:block}
.kpi em{font-style:normal;display:block;font-size:11.5px;color:#94a3b8;margin-top:2px}
.pos{color:#15803d}.neg{color:#b91c1c}
.note{font-size:12px;color:#475569;line-height:1.65;margin-top:10px;padding:9px 11px;
  background:#f8fafc;border-left:3px solid #cbd5e1;border-radius:6px}
.note.warn{background:#fffbeb;border-left-color:#f59e0b;color:#78350f}
.note b{color:#0f172a}
.roi-dual{display:grid;grid-template-columns:1fr 1fr;gap:10px}
@media(max-width:520px){.roi-dual{grid-template-columns:1fr}}
.bigbox{background:#f8fafc;border-radius:10px;padding:12px}
.bigbox .bl{font-size:12px;color:#64748b}
.bigbox .bv{font-size:26px;font-weight:800;font-variant-numeric:tabular-nums;margin-top:2px}
.bigbox .bs{font-size:12px;color:#94a3b8;margin-top:2px}
.split{display:grid;grid-template-columns:1fr 1fr 1fr;gap:8px;margin-top:10px}
@media(max-width:520px){.split{grid-template-columns:1fr}}
.split .d{background:#f8fafc;border-radius:8px;padding:9px 10px}
.split .dl{font-size:12px;color:#64748b}
.split .dv{font-size:16px;font-weight:800;font-variant-numeric:tabular-nums}
.split .d.net{background:#fff1f2}
.split .d.net.pos{background:#f0fdf4}
.trendbars{display:grid;gap:6px;margin:4px 0 12px}
.tb{display:grid;grid-template-columns:56px 1fr 86px;gap:8px;align-items:center;font-size:12.5px}
.tt{color:#475569;font-variant-numeric:tabular-nums}
.ttrack{height:12px;background:#eef2f7;border-radius:7px;overflow:hidden}
.tfill{height:100%;background:#1d4ed8;border-radius:7px}
.tb.low .tfill{background:repeating-linear-gradient(45deg,#93c5fd 0 5px,#bfdbfe 5px 10px)}
.tv{text-align:right;font-variant-numeric:tabular-nums;color:#0f172a;white-space:nowrap}
.tv em{font-style:normal;color:#94a3b8;font-size:11px}
.batchlist{display:grid;gap:8px}
.batch{border:1px solid #e2e8f0;border-radius:10px;padding:10px 11px}
.bhead{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.bhead b{font-size:13.5px}
.bn{color:#64748b;font-size:12px}
.bflag{font-size:11.5px;padding:2px 7px;border-radius:999px;background:#dcfce7;color:#166534}
.bflag.blow{background:#fef3c7;color:#92400e}
.bflag.bcur{background:#dbeafe;color:#1e40af}
.bgrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(86px,1fr));gap:6px;margin-top:8px}
.bgrid>div{background:#f8fafc;border-radius:7px;padding:6px 7px}
.bk{display:block;font-size:11.5px;color:#64748b}
.bgrid b{display:block;font-size:14px;font-variant-numeric:tabular-nums}
.bs{display:block;font-size:11.5px;color:#94a3b8}
.balt{display:block;font-size:11.5px;color:#b45309;line-height:1.35;margin-top:2px}
.bfoot{display:flex;gap:12px;flex-wrap:wrap;margin-top:8px;font-size:12px;color:#64748b}
.bfoot b{font-variant-numeric:tabular-nums}
.matchgrid{display:grid;grid-template-columns:1fr;gap:10px}
@media(min-width:700px){.matchgrid{grid-template-columns:1fr 1fr}}
.match{border:1px solid #e2e8f0;border-radius:12px;padding:11px 12px;background:#fff}
.match.win{background:#f7fdf9;border-color:#bbf7d0}
.match.lose{background:#fffafa;border-color:#fecdd3}
.match.unopened{background:#f8fafc;border-style:dashed;border-color:#cbd5e1}
.mh{display:flex;align-items:baseline;gap:8px;flex-wrap:wrap}
.mk{font-weight:800;font-size:12px;color:#334155;background:#f1f5f9;border-radius:5px;padding:1px 6px}
.mt{font-weight:600;font-size:13.5px}
.mt i{font-style:normal;color:#94a3b8;font-size:11px;margin:0 2px}
.ms{margin-left:auto;font-weight:800;font-size:17px;font-variant-numeric:tabular-nums}
.chip{display:inline-block;margin-top:6px;font-size:11.5px;padding:2px 8px;border-radius:6px}
.c-unopened{background:#e2e8f0;color:#475569}
.c-noodds{background:#fef3c7;color:#92400e}
.c-degraded{background:#dbeafe;color:#1e40af}
.plines{margin-top:8px;display:grid;gap:6px}
.pline{display:flex;flex-wrap:wrap;align-items:baseline;gap:6px;font-size:13px;
  padding:6px 8px;border-radius:8px;background:#f8fafc}
.pline.hit{background:#f0fdf4}
.pline.miss{background:#fef2f2}
.pline.na{background:#f1f5f9}
.pl{font-size:12px;color:#64748b;min-width:38px}
.pd{font-weight:800}
.po{color:#b45309;font-variant-numeric:tabular-nums}
.po-na{color:#94a3b8;font-weight:600}
.pp{color:#64748b;font-size:12px}
.pr{margin-left:auto;font-size:12px;color:#475569}
.plays{display:flex;flex-wrap:wrap;gap:5px;margin-top:8px;align-items:center}
.play{font-size:12px;padding:2px 7px;border-radius:999px;background:#f1f5f9;color:#475569}
.play .pv{font-weight:800;margin-left:3px}
.p-hit{background:#dcfce7;color:#166534}
.p-miss{background:#fee2e2;color:#991b1b}
.p-na{background:#f1f5f9;color:#94a3b8}
.psum{margin-left:auto;font-size:12px;color:#475569;font-weight:700}
.hit{color:#15803d;font-weight:800}
.miss{color:#b91c1c;font-weight:800}
.ins{background:#fffbeb;border-left:4px solid #f59e0b;padding:11px 13px;border-radius:8px;
  font-size:13px;margin:8px 0;line-height:1.7}
.ins.bad{background:#fef2f2;border-color:#dc2626}
.ins.good{background:#f0fdf4;border-color:#16a34a}
.ins.warn{background:#fffbeb;border-color:#f59e0b}
.legend{display:grid;gap:8px;font-size:12.5px;color:#475569;line-height:1.65}
.legend b{color:#0f172a}
.legend .lg{display:flex;gap:8px;align-items:flex-start}
.legend .tag{flex:none;min-width:64px;font-size:12px;font-weight:700;padding:2px 7px;
  border-radius:6px;text-align:center;background:#f1f5f9;color:#334155}
.foot{text-align:center;color:#94a3b8;font-size:12px;margin:18px 0;line-height:1.7}
a{color:#1d4ed8}
@media print{
  body{background:#fff;padding:0;max-width:none}
  .card{box-shadow:none;border:1px solid #dbe2ea;break-inside:avoid}
  .match{break-inside:avoid}
  .matchgrid{grid-template-columns:1fr 1fr}
  .foot{margin-top:10mm}
}
"""


def generate(verify_date=None):
    if not os.path.exists(REGRESSION_DB):
        print(f'[错误] 回归库不存在: {REGRESSION_DB}')
        return None
    conn = sqlite3.connect(REGRESSION_DB)
    conn.row_factory = sqlite3.Row
    if verify_date is None:
        verify_date = conn.execute(
            'SELECT verify_date FROM verify_history ORDER BY id DESC LIMIT 1').fetchone()
        verify_date = verify_date[0] if verify_date else None
    if not verify_date:
        print('[错误] 回归库无验证数据')
        conn.close()
        return None
    rows = conn.execute(
        'SELECT * FROM verify_history WHERE verify_date=? ORDER BY match_key', (verify_date,)).fetchall()
    stats_row = conn.execute(
        'SELECT * FROM verify_stats WHERE verify_date=? ORDER BY id DESC LIMIT 1', (verify_date,)).fetchone()
    # 跨批次趋势: 同一日期只保留最新一条批次统计
    trend_rows = conn.execute('SELECT * FROM verify_stats ORDER BY verify_date, id').fetchall()
    conn.close()
    if not rows:
        print(f'[错误] {verify_date} 无验证数据')
        return None

    # ---------------- 汇总统计 (口径与改造前完全一致) ----------------
    tot = len(rows)
    hits = {k: sum(1 for r in rows if r[HIT_COLS[k]] == 1) for k in PLAY_KEYS}
    # 无投注记录(roi_return=NULL, 通常为赔率缺失)不参与 ROI 分母
    roi_rows = [r for r in rows if r['roi_return'] is not None]
    roi_pct = (sum(r['roi_return'] for r in roi_rows) / len(roi_rows) * 100) if roi_rows else 0
    brier_vals = [r['brier_score'] for r in rows if r['brier_score'] is not None]
    rps_vals = [r['rps_score'] for r in rows if r['rps_score'] is not None]
    ll_vals = [r['log_loss'] for r in rows if r['log_loss'] is not None]
    brier = sum(brier_vals) / len(brier_vals) if brier_vals else None
    brier_note = ''
    # 逐场 brier_score 未落库时, 回退到 verify_stats 的批次口径 (只读, 不改库)
    if brier is None and stats_row is not None and stats_row['brier_score'] is not None:
        brier = stats_row['brier_score']
        brier_note = f'批次口径, n={tot}'
    rps = sum(rps_vals) / len(rps_vals) if rps_vals else None
    logloss = sum(ll_vals) / len(ll_vals) if ll_vals else None
    had_rate = hits['had'] / tot * 100 if tot else 0

    # 平局漏点统计 (逻辑保持不变)
    draw_rows = [r for r in rows if r['actual_had'] == '平' or r['had_result'] == '平']
    draw_missed = [r for r in draw_rows if r['pred_had_dir'] != '平']
    w_in_d = [r for r in draw_rows if r['pred_had_dir'] == '胜']  # 预测胜实际平

    # 展示层状态分类与 ROI 盈亏拆分
    states = {'normal': 0, 'unopened': 0, 'no_odds': 0, 'degraded': 0}
    for r in rows:
        states[_row_state(r)] += 1
    pos_rows = [r for r in roi_rows if r['roi_return'] > 0]
    neg_rows = [r for r in roi_rows if r['roi_return'] <= 0]
    pos_sum = sum(r['roi_return'] for r in pos_rows)
    neg_sum = sum(r['roi_return'] for r in neg_rows)
    net = pos_sum + neg_sum

    # 胜平负两种分母对照 (只标注, 不换算)
    had_scored = sum(1 for r in rows if r[HIT_COLS['had']] is not None)
    had_note_html = ''
    if had_scored and had_scored != tot:
        sys_rate = None
        if stats_row is not None and stats_row['had_rate'] is not None:
            sys_rate = float(stats_row['had_rate'])
        elif had_scored:
            sys_rate = hits['had'] / had_scored * 100
        had_note_html = (
            f'<div class="note warn"><b>胜平负两种分母：</b>本报告逐场口径为 '
            f'{hits["had"]}/{tot} = {had_rate:.1f}%；'
            f'verify_stats.had_rate 批次口径为 {hits["had"]}/{had_scored} = '
            f'{sys_rate:.1f}%（排除 {tot - had_scored} 场未开盘）。'
            f'两处分母不同，仅标注说明，未改动任何计算。</div>')

    # ---------------- 顶部状态条 ----------------
    status_strip = (
        f'<span class="pill ok">正常评估 {states["normal"]}</span>'
        f'<span class="pill gray">未开盘 {states["unopened"]}</span>'
        f'<span class="pill amber">赔率缺失 {states["no_odds"]}</span>'
        f'<span class="pill blue">数据降级 {states["degraded"]}</span>')

    # ---------------- 命中率条 ----------------
    rate_rows = ''.join(_rate_bar(PLAY_LABELS[k], hits[k], tot) for k in PLAY_KEYS)

    roi_cls = 'neg' if roi_pct < 0 else 'pos'
    brier_n = len(brier_vals) if brier_vals else tot
    rps_n = len(rps_vals) if rps_vals else tot
    kpi_brier = f'{brier:.3f}' if brier is not None else 'N/A'
    kpi_brier_label = f'Brier（{brier_note}）' if brier_note else 'Brier（越低越好）'
    kpi_rps = f'{rps:.3f}' if rps is not None else 'N/A'
    kpi_ll = f'{logloss:.2f}' if logloss is not None else 'N/A'

    if had_scored == tot:
        had_kpi_note = '逐场口径'
    elif had_scored:
        had_kpi_note = f'逐场口径 · 批次 {hits["had"] / had_scored * 100:.1f}%'
    else:
        had_kpi_note = '无有效胜平负'

    kpi_cards = (
        f'<div class="kpi"><b class="{roi_cls}">{roi_pct:+.1f}%</b>'
        f'<span>累计ROI（固定1单位）</span><em>可投注 {len(roi_rows)}/{tot} 场</em></div>'
        f'<div class="kpi"><b>{kpi_brier}</b><span>{kpi_brier_label}</span><em>n={brier_n}</em></div>'
        f'<div class="kpi"><b>{kpi_rps}</b><span>RPS（越低越好）</span><em>n={rps_n}</em></div>'
        f'<div class="kpi"><b>{had_rate:.1f}%</b><span>胜平负 · {hits["had"]}/{tot}</span>'
        f'<em>{had_kpi_note}</em></div>')

    # ---------------- 命中 vs 收益 ----------------
    if roi_rows:
        if roi_pct < 0:
            verdict = ('命中率并不能覆盖失误成本：盈利场次的总收益小于亏损场次的 -1 单位。'
                       '这就是「命中不错但亏钱」的来源。')
            verdict_cls = 'bad'
        else:
            verdict = ('命中与收益同向：盈利场次的总收益覆盖了亏损场次的投入。'
                       '命中率与 ROI 在此批次一致。')
            verdict_cls = 'good'
        sample_note = (f'<div class="note">可投注样本 {len(roi_rows)} 场'
                       f'{("，样本偏小，仅描述本批，不作趋势判断" if len(roi_rows) < 20 else "")}。'
                       f'盈亏由逐场 roi_return 直接相加，未改动原有口径。</div>')
        roi_dual = (
            f'<div class="roi-dual">'
            f'<div class="bigbox"><div class="bl">胜平负命中</div>'
            f'<div class="bv">{hits["had"]}/{tot} · {had_rate:.1f}%</div>'
            f'<div class="bs">逐场口径；批次口径见上方标注</div></div>'
            f'<div class="bigbox"><div class="bl">累计 ROI（固定1单位）</div>'
            f'<div class="bv {roi_cls}">{roi_pct:+.1f}%</div>'
            f'<div class="bs">可投注 {len(roi_rows)}/{tot} 场 · 净 {net:+.2f} 单位</div></div>'
            f'</div>'
            f'<div class="split">'
            f'<div class="d"><div class="dl">盈利场次（roi_return&gt;0）</div>'
            f'<div class="dv pos">{len(pos_rows)} 场 · {pos_sum:+.2f}</div></div>'
            f'<div class="d"><div class="dl">亏损场次（roi_return≤0）</div>'
            f'<div class="dv neg">{len(neg_rows)} 场 · {neg_sum:+.2f}</div></div>'
            f'<div class="d net{" pos" if net > 0 else ""}"><div class="dl">净收益</div>'
            f'<div class="dv {("pos" if net > 0 else "neg")}">{net:+.2f} 单位</div></div>'
            f'</div>'
            f'<div class="note {verdict_cls}"><b>结论：</b>{verdict}</div>'
            f'{sample_note}')
    else:
        roi_dual = '<div class="note">本批次没有可投注记录（roi_return 全为空），ROI 不适用。</div>'

    # ---------------- 跨批次趋势 ----------------
    seen = {}
    for s in trend_rows:
        seen[s['verify_date']] = s
    batches = [seen[d] for d in sorted(seen)]
    batch_cards = ''.join(_batch_card(s, verify_date) for s in batches)

    trend_bars = ''
    for s in batches:
        n = s['total'] or 0
        rate = float(s['had_rate']) if s['had_rate'] is not None else 0
        low = n < 20
        trend_bars += (
            f'<div class="tb{(" low" if low else "")}">'
            f'<span class="tt">{s["verify_date"][5:]}</span>'
            f'<div class="ttrack" role="img" aria-label="{s["verify_date"]} 胜平负批次命中率 {rate:.1f}%">'
            f'<div class="tfill" style="width:{max(rate, 1.5):.1f}%"></div></div>'
            f'<span class="tv">{rate:.1f}% <em>n={n}</em></span></div>')

    # 是否出现批次口径与逐场口径不一致 (用于趋势脚注)
    diff_batch = False
    for s in batches:
        try:
            if s['had_rate'] is not None and abs(int(s['had_hits']) / int(s['total']) * 100
                                                 - float(s['had_rate'])) > 0.05:
                diff_batch = True
        except (TypeError, ValueError, ZeroDivisionError):
            pass
    diff_note = ('<div class="note warn">标有「逐场」的批次，'
                 '批次口径与逐场口径分母不同，仅做标注，未换算。</div>' if diff_batch else '')

    # ---------------- 每场卡片 ----------------
    match_cards = ''.join(_build_match_card(r) for r in rows)

    # ---------------- 洞察 (保留原逻辑与数字) ----------------
    insights = []
    if draw_rows:
        insights.append(('bad',
            f"⚠️ <b>平局是最大漏点</b>：{tot} 场中 {len(draw_rows)} 场实际平局"
            f"（{', '.join(_e(r['match_key']) + ' ' + _e(r['home']) for r in draw_rows)}），胜平负漏判 {len(draw_missed)} 场"
            f"{'，「预测胜→实际平」' + str(len(w_in_d)) + ' 次' if w_in_d else ''}。"))
    # 让球盘判别力
    hhad_in_draw_hit = sum(1 for r in draw_rows if r['hhad_hit'] == 1)
    had_in_draw_hit = sum(1 for r in draw_rows if r['had_hit'] == 1)
    if draw_rows and hhad_in_draw_hit > had_in_draw_hit:
        insights.append(('good',
            f"✅ <b>让球盘在平局场次判别力更强</b>：平局场次让球命中 {hhad_in_draw_hit}/{len(draw_rows)} "
            f"vs 胜平负 {had_in_draw_hit}/{len(draw_rows)}——受让盘把强弱拉近，平局窗口天然更高。"))
    # 穿盘
    through = [r for r in rows if r['had_hit'] == 1 and r['hhad_hit'] == 0 and abs((r['home_score'] or 0) - (r['away_score'] or 0)) >= 2]
    if through:
        insights.append(('bad',
            f"⚠️ <b>让球盘大比分穿盘</b>：{', '.join(_e(r['match_key']) + ' ' + _e(r['home']) for r in through)} "
            f"净胜≥2球击穿让球盘预测。"))
    full_hit = [r for r in rows if sum(1 for k in PLAY_KEYS if r[HIT_COLS[k]] == 1) >= 4]
    if full_hit:
        insights.append(('good',
            f"✅ <b>高置信度场次可靠</b>：{', '.join(_e(r['match_key']) + ' ' + _e(r['home']) for r in full_hit)} 四中四/五中五。"))
    # 命中 vs 收益 (新增展示层结论, 数字全部来自逐场 roi_return)
    if roi_rows:
        if roi_pct < 0:
            insights.append(('bad',
                f"📉 <b>命中≠盈利</b>：胜平负 {hits['had']}/{tot}（{had_rate:.1f}%），"
                f"但盈利 {len(pos_rows)} 场共 {pos_sum:+.2f}，亏损 {len(neg_rows)} 场共 {neg_sum:+.2f}，"
                f"净 {net:+.2f} → ROI {roi_pct:+.1f}%。命中收益不足以覆盖每场 -1.00 的失误成本。"))
        else:
            insights.append(('good',
                f"📈 <b>命中与收益同向</b>：胜平负 {hits['had']}/{tot}（{had_rate:.1f}%），"
                f"盈利 {len(pos_rows)} 场共 {pos_sum:+.2f}，亏损 {len(neg_rows)} 场共 {neg_sum:+.2f}，"
                f"净 {net:+.2f} → ROI {roi_pct:+.1f}%。"))
        if len(roi_rows) < 20:
            insights.append(('warn',
                f"🔎 <b>样本提示</b>：可投注样本仅 {len(roi_rows)} 场，以上结论只描述本批，不作趋势判断。"))
    insights.append(('warn',
        "📊 <b>建议</b>：平局概率≥28% 的场次附加「平+方向」双选兜底（不直推平），"
        "大比分倾向（预期进球≥2.5）的让球盘慎用让负。"))
    ins_html = ''.join(f'<div class="ins {cls}">{txt}</div>' for cls, txt in insights)

    # ---------------- 口径与状态说明 ----------------
    run_id = next((r['run_id'] for r in rows if r['run_id']), '')
    run_txt = f' · run {run_id}' if run_id else ''
    brier_caliber = (f'逐场均值 n={brier_n}；逐场缺失时回退批次值（{brier_note}）'
                     if brier_note else f'逐场均值 n={brier_n}')
    legend_html = (
        f'<div class="legend">'
        f'<div class="lg"><span class="tag">命中率</span><div>分子=该玩法命中场次，分母=本批全部 '
        f'{tot} 场。胜平负若含未开盘场次，逐场口径与 verify_stats 批次口径不同，已在命中率区标注。</div></div>'
        f'<div class="lg"><span class="tag">未开盘</span>'
        f'<div>胜平负无盘口/无方向：<b>不参与胜平负命中统计与 ROI</b>，'
        f'让球、比分、总进球、半全场仍照常评估。</div></div>'
        f'<div class="lg"><span class="tag" style="background:#fef3c7;color:#92400e">赔率缺失</span>'
        f'<div>有预测方向但赔率为 0/空：命中照常判定，<b>但不计入 ROI 的分子分母</b>，'
        f'因此 ROI 的可投注场次数可能小于总场次。</div></div>'
        f'<div class="lg"><span class="tag" style="background:#dbeafe;color:#1e40af">数据降级</span>'
        f'<div>data_source 为空或含 fallback 标记：按现有字段评估，不推断、不补默认值。</div></div>'
        f'<div class="lg"><span class="tag">ROI</span><div>逐场 roi_return 求和 / 可投注场次；'
        f'固定 1 单位，未开盘与赔率缺失场次不计入。</div></div>'
        f'<div class="lg"><span class="tag">Brier</span><div>{brier_caliber}；'
        f'RPS n={rps_n}{f"，LogLoss {kpi_ll}" if logloss is not None else ""}。</div></div>'
        f'<div class="lg"><span class="tag">字段</span><div>「@」后为预测赔率；'
        f'<b>P</b> 为模型对该预测方向给出的概率（pred_*_p 字段，仅展示）；'
        f'「—」表示该玩法不参与统计。</div></div>'
        f'</div>')

    # ---------------- 组装 ----------------
    html = f'''<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light">
<title>竞彩验证报告 {verify_date}</title><style>{CSS}</style></head><body>
<header>
<h1>⚽ 竞彩预测验证报告</h1>
<div class="sub">{verify_date} · {tot} 场 · 赛后实际赛果对照</div>
<div class="statestrip">{status_strip}</div>
</header>
<main>

<div class="card"><h2 class="sec"><span>🎯 五大玩法命中率</span>
<span class="secnote">分子/分母 + 百分比；未开盘场次已单独标注</span></h2>
<div class="rates">{rate_rows}</div>
{had_note_html}
<div class="kpis">{kpi_cards}</div></div>

<div class="card"><h2 class="sec"><span>💸 命中 vs 收益</span>
<span class="secnote">命中率高不等于赚钱，关键看单场盈利能否覆盖失误</span></h2>
{roi_dual}</div>

<div class="card"><h2 class="sec"><span>📈 跨批次趋势</span>
<span class="secnote">来自 verify_stats 批次统计（只读）</span></h2>
<div class="trendbars">{trend_bars}</div>
<div class="batchlist">{batch_cards}</div>
<div class="note warn">样本不足（n&lt;20）的批次仅陈列，不用于「提升/下降」判断；本报告不改变任何批次统计口径。</div>
{diff_note}</div>

<div class="card"><h2 class="sec"><span>📋 每场预测 vs 实际</span>
<span class="secnote">未开盘 ≠ 预测错误；赔率缺失 ≠ 未中</span></h2>
<div class="matchgrid">{match_cards}</div>
<div class="note">玩法徽标：<b>✓</b> 命中 · <b>✗</b> 未中 · <b>—</b> 该玩法不参与统计。灰底虚线卡=胜平负未开盘。</div></div>

<div class="card"><h2 class="sec"><span>💡 关键洞察</span></h2>{ins_html}</div>

<div class="card"><h2 class="sec"><span>📐 口径与状态说明</span></h2>{legend_html}</div>

</main>

<div class="foot">数据源：predictions/regression.db · verify_history 最新 run{run_txt}<br>
基于 {verify_date} {tot} 场实测 · 本报告仅调整展示层，未改动统计口径/权重/阈值 · 仅供研究学习，不构成投注建议</div>
</body></html>'''

    date_tag = verify_date.replace('-', '')
    out_path = os.path.join(REPORT_DIR, f'verify_analysis_{date_tag}.html')
    os.makedirs(REPORT_DIR, exist_ok=True)
    with open(out_path, 'w', encoding='utf-8') as f:
        f.write(html)
    print(f'[报告] 已生成: {out_path} ({tot}场, HAD {hits["had"]}/{tot})')
    return out_path


if __name__ == '__main__':
    vd = sys.argv[1] if len(sys.argv) > 1 else None
    generate(vd)
