#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
gen_bet_guide_html.py — 投注指南 (HTML, 方案 B 展示层)
=============================================================
本文件不再自行做判定: 选场、方向、串数、容错规则全部来自
engine/bet_decision.py (与 v215_simulate.py 共用同一口径), 这里只负责渲染。

当前口径 (方案 B, 以模拟投注为准):
  - 星级择优选场: primary_bet 与 HHAD 方向比置信度取高者, 最低 ★★
  - 方向: primary_bet(概率≥30% 且置信度不低于 HHAD 半星) > HHAD > HAD
  - 串数: 由选中场次最低星级决定 (5★→5串1 / ≥4★→4串1 / ≥3★→3串1 / 否则2串1)
  - 金额: 资金未配置, stake/multiplier/potential_payout 一律 None, 页面显示 —
  - 容错串: 3场≥★★★½→3串4 / 4场≥★★★★→4串5 / 5场≥★★★★½→5串6, 命中第一条即止
  - 星级口径: 页面置信度取预测文件 conf —— HAD.conf=post_swot (SWOT 融合后),
    HHAD.conf=pre_swot (SWOT 融合前); 库内 pred_snapshots.stars=pre_swot, 不混读

资金与注额未配置: 页面不再输出金额, 只展示注单结构。
容错串已剔除与主串完全重合的全串注 (4串5→4串4 / 3串4→3串3 / 5串6→5串5),
票内不再出现同一组合被投两次; 页面标注按剔除后的实际结构命名。

用法:
  python3 gen_bet_guide_html.py <pred_json路径>        # 指定预测文件
  python3 gen_bet_guide_html.py                        # 最新预测文件
输出: outputs/bet_guide/bet_guide_YYYYMMDD_周X.html (生成物统一目录, 不入库)
"""

import os
import sys
import json
import glob
import html
import math
import re

from engine.formatting import format_odds_display, format_stars, stars_to_score

# Windows 控制台 GBK 编码兼容: 输出含 emoji 与中文, 强制 UTF-8 (失败则忽略)
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding='utf-8')
    except Exception:
        pass

_WORKSPACE = os.environ.get('SPORTTERY_WORKSPACE') or os.path.dirname(os.path.abspath(__file__))

# 周几排序 (避免中文字符 Unicode 排序得到 一/三/二/五/六/四/日 的错误顺序)
_WEEKDAY_ORDER = {'一': 0, '二': 1, '三': 2, '四': 3, '五': 4, '六': 5, '日': 6}

from engine.bet_decision import (  # noqa: E402
    build_all_bets, build_candidates,
)

# 注单类型 → 展示标签
_KIND_LABEL = {'single': '单关', 'main': '主串', 'coverage': '容错串', 'special': '高赔串'}


def _match_sort_key(x):
    """match_key 形如 '周四001' → 按 (周几, 编号) 排序"""
    wd = x[1] if len(x) >= 2 and x[0] == '周' else ''
    num = re.sub(r'\D', '', x)
    return (_WEEKDAY_ORDER.get(wd, 99), int(num) if num else 0)


def _risk_label(bet_type):
    """p_win 的实际含义: M串1 是全中, M串N 是至少中一注"""
    if bet_type == '单关':
        return '中奖概率'
    if str(bet_type).endswith('串1'):
        return '全部命中概率'
    return '至少中一注概率'


def _ev_class(v):
    if v is None:
        return ''
    return ' neg' if float(v) < 0 else ' pos'


def _format_probability(value):
    try:
        probability = float(value)
    except (TypeError, ValueError):
        return '—'
    return f'{probability:.1f}%' if math.isfinite(probability) else '—'


def _render_leg_row(m):
    """单腿行: 概率/赔率 + 逐腿 EV + 命中率 + 陷阱/数据质量/更优候选"""
    # 延迟导入以避免 presentation 包初始化时反向导入本模块。
    from presentation.formatters import format_leg_confidence

    ev = m.get('ev_pct')
    ev_html = (f'<span class="tk-ev{_ev_class(ev)}">EV {ev:+.1f}%</span>'
               if ev is not None else '<span class="tk-ev">EV —</span>')
    rate = m.get('conf_hit_rate')
    rate_html = (f'<span class="tk-rate">命中率 {rate:.1f}%</span>'
                 if isinstance(rate, (int, float)) else '')
    flags = []
    if m.get('trap_risk'):
        flags.append('<span class="tk-flag warn">陷阱风险</span>')
    for q in (m.get('data_quality') or []):
        flags.append(f'<span class="tk-flag info">{q}</span>')
    flag_html = ''.join(flags)
    alt_html = ''
    alt = m.get('primary_alt')
    if alt:
        _a_ev = alt.get('ev_pct')
        _a_ev_txt = (f' · EV {_a_ev:+.1f}%' if isinstance(_a_ev, (int, float)) else '')
        _a_rate = alt.get('conf_hit_rate')
        _a_rate_txt = (f' · 命中率 {_a_rate:.1f}%' if isinstance(_a_rate, (int, float)) else '')
        alt_html = (f'<div class="tk-alt">更优未选：{alt.get("option", "")} '
                    f'P={_format_probability(alt.get("prob"))} {format_odds_display(alt.get("odds"))}'
                    f'{_a_ev_txt}{_a_rate_txt}（primary_bet 概率更高，因星级口径落选）</div>')
    trap_note = m.get('trap_note') or ''
    trap_html = f'<div class="tk-trap">⚠️ {trap_note}</div>' if trap_note else ''
    confidence = html.escape(str(format_leg_confidence(
        m.get('market'), m.get('conf'), m.get('prob'))))
    return (f'<div class="tk-row"><span class="tk-no">{m["key"]}</span>'
            f'<span class="tk-team">{m["home"]} vs {m["away"]}</span>'
            f'<span class="tk-bet">{m["market"]} {m["option"]} {format_odds_display(m.get("odds"))}</span>'
            f'<span class="tk-p">{confidence}</span>'
            f'{rate_html}{ev_html}{flag_html}</div>{alt_html}{trap_html}')


def _render_bet_html(bet):
    """单张注单卡 (与 sim_bets 落库内容一致)"""
    kind = bet.get('kind')
    n_bets = bet.get('n_bets', 1)
    rows = ''.join(_render_leg_row(m) for m in bet['matches'])
    if bet['bet_type'] == '单关':
        cond = '该场猜对即中奖'
    elif bet['bet_type'].endswith('串1'):
        cond = f"{bet['legs']} 场全部猜对才中奖"
    else:
        cond = f"容错串关，错 1 场仍有奖金（{bet['bet_type']}）"
        orig = bet.get('orig_bet_type')
        if orig:
            cond += f"；已由 {orig} 剔除与主串重合的全中注，票内不再重复投同一组合"
        if bet.get('merged_main'):
            _mm = bet['legs']
            cond = (f"主串 {bet.get('merged_main_type', f'{_mm}串1')} 与容错串已合并为本票："
                    f"{_mm} 注 {_mm - 1}串1（错 1 场仍有奖金）+ 1 注 {_mm}串1（全中注），"
                    f"共 {bet['n_bets']} 注，同一组合不重复投注")
    # P-45: 高赔玩法串 (总进球/半全场/比分) 名称带玩法前缀
    _label = _KIND_LABEL.get(kind, "")
    if kind == 'special' and bet.get('special_market'):
        _label = f"高赔串·{bet['special_market']}"
    if bet.get('merged_main'):
        _label = '主串+容错串'
    risk_html = ''
    if bet.get('p_win') is not None:
        _win_label = _risk_label(bet['bet_type'])
        _ev_txt = f'{bet["ev"]:+.2f} 单位' if bet.get('ev') is not None else '—'
        _roi_txt = f'{bet["roi"]:+.1f}%' if bet.get('roi') is not None else '—'
        _risk_cls = ' neg' if (bet.get('roi') is not None and float(bet['roi']) < 0) else ''
        risk_html = (f'<div class="tk-note{_risk_cls}">风险画像（模型自评，非收益承诺）：'
                     f'相关性 ρ={bet["rho"]:.3f} · {_win_label} {bet["p_win"]:.1f}% · '
                     f'EV {_ev_txt} · ROI {_roi_txt}</div>')
    # 负 EV / 陷阱腿 / 数据质量徽标: 只提示, 不改变已选注单
    _badges = []
    _legs = bet.get('matches') or []
    if bet.get('roi') is not None and float(bet['roi']) < 0:
        _badges.append('<span class="tk-badge neg">负 EV</span>')
    if any(m.get('ev_pct') is not None and float(m['ev_pct']) < 0 for m in _legs):
        _badges.append('<span class="tk-badge neg">含负 EV 腿</span>')
    if any(m.get('trap_risk') for m in _legs):
        _badges.append('<span class="tk-badge warn">陷阱腿</span>')
    if any(m.get('data_quality') for m in _legs):
        _badges.append('<span class="tk-badge info">数据降级</span>')
    _badge_html = ''.join(_badges)
    _stake = bet.get('stake')
    _mult = bet.get('multiplier')
    _pot = bet.get('potential_payout')
    _share_txt = (f'{n_bets} 注 = {_stake:.2f} 元' if _stake is not None
                  else f'{n_bets} 注 · 金额未配置')
    _mult_txt = str(_mult) if _mult is not None else '—'
    _pot_txt = f'{_pot:.2f} 元' if _pot is not None else '—（资金未配置）'
    return (f'<div class="tk tk-{kind}">'
            f'<div class="tk-head"><span class="tk-name">{_label} '
            f'{bet["bet_type"]}</span>'
            f'<span class="tk-share">{_share_txt}</span>'
            f'<span class="tk-pass">{bet["legs"]} 场</span>{_badge_html}</div>'
            f'<div class="tk-legs">{rows}</div>'
            f'<div class="tk-sum">合计赔率 <b>{format_odds_display(bet.get("total_odds"))}</b>'
            f' · 倍数 {_mult_txt} · 全中潜在奖金 <b>{_pot_txt}</b></div>'
            f'{risk_html}<div class="tk-note">{cond}</div></div>')


def generate(pred_json=None):
    if pred_json is None:
        cands = sorted(glob.glob(os.path.join(_WORKSPACE, 'predictions', 'pred_*.json')),
                       key=os.path.getmtime)
        cands = [c for c in cands if '__v' not in c]  # 排除归档
        if not cands:
            print('[错误] 未找到预测文件')
            return None
        pred_json = cands[-1]
    if not os.path.exists(pred_json):
        print(f'[错误] 预测文件不存在: {pred_json}')
        return None

    with open(pred_json, encoding='utf-8') as f:
        d = json.load(f)
    res = d.get('results', {})
    meta_all = d.get('meta', {})
    base = os.path.basename(pred_json).replace('pred_', '').replace('.json', '')

    # 选场/方向/注单: 与 simulate 同一来源, 本文件不另算
    candidates = build_candidates(res, meta_all)
    bets = build_all_bets(candidates, res, meta_all)
    cand_map = {c['key']: c for c in candidates}

    # 场次在各注单中的角色 (主串与容错串共用场次时标注)
    roles = {}
    for b in bets:
        if b.get('merged_main'):
            label = f"主串+容错 {b['bet_type']}"
        else:
            label = f"{_KIND_LABEL.get(b.get('kind'), '')} {b['bet_type']}"
        for m in b['matches']:
            roles.setdefault(m['key'], []).append(label)

    _stakes = [b.get('stake') for b in bets]
    total_stake = sum(_stakes) if _stakes and all(s is not None for s in _stakes) else None
    n_single_bets = sum(1 for b in bets if b.get('kind') == 'single')
    n_special = sum(1 for b in bets if b.get('kind') == 'special')
    main_bet = next((b for b in bets if b.get('kind') == 'main'), None)
    cov_bet = next((b for b in bets if b.get('kind') == 'coverage'), None)

    # 每场明细: 全部场次都列出, 未入选注明原因
    rows_html = ''
    for key in sorted(res.keys(), key=_match_sort_key):
        m = res[key] or {}
        meta = meta_all.get(key, {}) or {}
        c = cand_map.get(key)
        risk_html = ''
        if c:
            rec = f'{c["market"]} {c["option"]} {format_odds_display(c.get("odds"))}'
            # 星级口径: build_candidates 取预测文件 conf —— HAD=post_swot, HHAD=pre_swot
            conf = format_stars(stars_to_score(c.get('conf'))) or '星级缺失'
            _rate = c.get('conf_hit_rate')
            _rate_txt = f'（模型命中率 {_rate:.1f}%）' if isinstance(_rate, (int, float)) else ''
            role = ' + '.join(roles.get(key, [])) or '—'
            cls = 'single'
            tag = '✅ 已入选'
            _rv = []
            if c.get('trap_risk'):
                _rv.append('<span class="mc-risk warn">陷阱风险</span>')
            for q in (c.get('data_quality') or []):
                _rv.append(f'<span class="mc-risk info">{q}</span>')
            _alt = c.get('primary_alt')
            if _alt:
                _a_ev = _alt.get('ev_pct')
                _a_ev_txt = f' · EV {_a_ev:+.1f}%' if isinstance(_a_ev, (int, float)) else ''
                _rv.append(
                    f'<span class="mc-risk alt">更优未选：{_alt.get("option", "")} '
                    f'P={_format_probability(_alt.get("prob"))} {format_odds_display(_alt.get("odds"))}{_a_ev_txt}</span>')
            risk_html = ''.join(_rv)
        else:
            rec = '— 不入注 —'
            conf = format_stars(stars_to_score((m.get('HAD') or {}).get('conf'))) or '星级缺失'
            role = '—'
            cls = 'avoid'
            tag = '🚫 未入选'
        rows_html += f'''<div class="mc {cls}">
  <div class="mc-top"><span class="mc-no">{key}</span>
    <span class="mc-time">{meta.get('match_time', '')}</span><span class="mc-lg">{meta.get('league', '')}</span>
    <span class="mc-teams"><b>{meta.get('home', '?')}</b> vs {meta.get('away', '?')}</span>
    <span class="mc-tag {cls}">{tag}</span></div>
  <div class="mc-rec">{rec}</div>
  <div class="mc-meta">置信度 {conf}{_rate_txt if c else ''} · 入注: {role}</div>
  {risk_html}
</div>'''

    bets_html = ''.join(_render_bet_html(b) for b in bets) if bets else \
        '<div class="tk-empty">本批次无满足条件的注单</div>'

    stat_html = (
        f'<div class="stat">'
        f'<div class="st s1"><b>{len(candidates)}</b><span>可投注场次</span></div>'
        f'<div class="st s1"><b>{n_single_bets}</b><span>官方单关</span></div>'
        f'<div class="st s2"><b>{main_bet["bet_type"] if main_bet else (cov_bet.get("merged_main_type", "—") if cov_bet and cov_bet.get("merged_main") else "—")}</b>'
        f'<span>{"主串关" if main_bet else ("主串·已并入" + cov_bet["bet_type"] if cov_bet and cov_bet.get("merged_main") else "主串关")}</span></div>'
        f'<div class="st s2"><b>{cov_bet["bet_type"] if cov_bet else "—"}</b>'
        f'<span>{"容错串关(含主串)" if cov_bet and cov_bet.get("merged_main") else "容错串关"}</span></div>'
        f'<div class="st s3"><b>{f"{total_stake:.0f}" if total_stake is not None else "—"}</b><span>合计投入(元)</span></div>'
        f'</div>'
    )

    shared_html = ''
    if main_bet and cov_bet:
        _mk = {m['key'] for m in main_bet['matches']}
        _ck = {m['key'] for m in cov_bet['matches']}
        shared = sorted(_mk & _ck)
        if shared:
            shared_html = (
                f'<div class="ins" style="border-color:#0ea5e9;background:#eff6ff">'
                f'🔁 <b>票内去重说明</b>：主串 {main_bet["bet_type"]} 与容错 {cov_bet["bet_type"]} '
                f'共用 {"、".join(shared)}；容错串已剔除与主串完全重合的全中注'
                f'（原 {cov_bet.get("orig_bet_type", "")}），两票的每注组合互不相同，'
                f'不存在同一组合被投两次。</div>')

    # 页面级风险横幅: 负 EV / 陷阱腿 / 数据降级 / 更优未选候选
    _neg_bets = [b for b in bets if b.get('roi') is not None and float(b['roi']) < 0]
    _trap_legs = [m for b in bets for m in b.get('matches', []) if m.get('trap_risk')]
    _degraded_legs = [m for b in bets for m in b.get('matches', []) if m.get('data_quality')]
    _alt_legs = [m for b in bets for m in b.get('matches', []) if m.get('primary_alt')]
    _warn_items = []
    if _neg_bets:
        _warn_items.append(
            f'<b>负 EV 注单 {len(_neg_bets)} 张</b>：'
            + '、'.join(f'{b["bet_type"]}({b["roi"]:+.1f}%)' for b in _neg_bets)
            + '；EV/ROI 为模型概率×固定赔率的无量纲估计，不是收益承诺。')
    if _trap_legs:
        _warn_items.append(
            f'<b>陷阱腿 {len(_trap_legs)} 条</b>：'
            + '、'.join(f'{m["key"]} {m["option"]}' for m in _trap_legs)
            + '；历史同侧 EV 偏负，已保留在主串时请自行复核。')
    if _degraded_legs:
        _warn_items.append(
            f'<b>数据降级 {len(_degraded_legs)} 条</b>：'
            + '、'.join(f'{m["key"]}({"、".join(m["data_quality"])})' for m in _degraded_legs)
            + '；降级概率按现有数据评估，开盘后应重算。')
    if _alt_legs:
        _warn_items.append(
            f'<b>更优未选候选 {len(_alt_legs)} 条</b>：'
            + '、'.join(f'{m["key"]} {m["primary_alt"].get("option", "")} '
                        f'P={_format_probability(m["primary_alt"].get("prob"))}' for m in _alt_legs)
            + '；因跨市场星级/口径差落选，建议先看明细再决定。')
    warn_html = ''.join(f'<div class="warnbox">{x}</div>' for x in _warn_items)

    html = f'''<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>投注指南 {base}</title><style>
*{{box-sizing:border-box;margin:0;padding:0}}
body{{font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;background:#f1f5f9;color:#1f2937;padding:14px;max-width:980px;margin:0 auto}}
h1{{font-size:21px;font-weight:800}}
.sub{{color:#64748b;font-size:12.5px;margin-top:4px}}
.card{{background:#fff;border-radius:14px;padding:16px;margin:14px 0;box-shadow:0 1px 4px rgba(15,23,42,.07)}}
.stat{{display:flex;gap:10px;margin-top:10px;flex-wrap:wrap}}
.st{{flex:1;min-width:110px;text-align:center;background:#f8fafc;border-radius:10px;padding:10px}}
.st b{{font-size:20px;display:block}}
.st span{{font-size:11px;color:#64748b}}
.st.s1 b{{color:#16a34a}} .st.s2 b{{color:#d97706}} .st.s3 b{{color:#dc2626}}
.mc{{background:#fff;border-radius:12px;padding:13px 14px;margin:10px 0;border-left:5px solid #cbd5e1;box-shadow:0 1px 3px rgba(15,23,42,.06)}}
.mc.single{{border-left-color:#16a34a}} .mc.avoid{{border-left-color:#d1d5db;background:#fafafa}}
.mc-top{{display:flex;align-items:center;gap:8px;flex-wrap:wrap}}
.mc-no{{font-weight:800;color:#334155;background:#eef2f7;border-radius:6px;padding:2px 8px;font-size:12px}}
.mc-time{{color:#0369a1;font-weight:700;font-size:12px;font-variant-numeric:tabular-nums}}
.mc-lg{{color:#64748b;font-size:11px}}
.mc-teams{{font-size:14px;flex:1}}
.mc-tag{{font-size:12px;font-weight:700;border-radius:6px;padding:3px 8px}}
.mc-tag.single{{background:#dcfce7;color:#15803d}} .mc-tag.avoid{{background:#f1f5f9;color:#475569}}
.mc-rec{{font-size:16px;font-weight:800;color:#0f172a;margin:9px 0 4px}}
.mc.avoid .mc-rec{{color:#64748b}}
.mc-meta{{font-size:11px;color:#64748b}}
.mc-risk{{display:inline-block;font-size:11px;border-radius:5px;padding:2px 6px;margin:4px 6px 0 0;line-height:1.4}}
.mc-risk.warn{{background:#fef3c7;color:#92400e}} .mc-risk.info{{background:#dbeafe;color:#1e40af}}
.mc-risk.alt{{background:#f5f3ff;color:#6d28d9;display:block}}
.sec{{font-size:15px;font-weight:800;margin:16px 0 4px}}
.warnbox{{padding:10px 12px;border-radius:8px;font-size:12.5px;line-height:1.65;margin:8px 0;
  border-left:4px solid #dc2626;background:#fef2f2;color:#7f1d1d}}
.ins{{padding:11px 13px;border-radius:8px;font-size:12.5px;margin:8px 0;line-height:1.7;border-left:4px solid #f59e0b;background:#fffbeb}}
.tk{{border-radius:10px;padding:10px 12px;margin:8px 0;border:1px solid #e2e8f0;background:#f8fafc}}
.tk-single{{border-color:#86efac;background:#f0fdf4}}
.tk-main{{border-color:#93c5fd;background:#f0f9ff}}
.tk-coverage{{border-color:#c4b5fd;background:#faf5ff}}
.tk-special{{border-color:#f59e0b;background:#fffbeb}}
.tk-head{{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:6px}}
.tk-name{{font-size:14.5px;font-weight:800}}
.tk-share{{font-size:11.5px;color:#475569;background:#eef2f7;border-radius:6px;padding:2px 7px}}
.tk-pass{{font-size:11.5px;color:#0f766e;background:#ccfbf1;border-radius:6px;padding:2px 7px}}
.tk-row{{display:flex;gap:8px;align-items:center;font-size:12.5px;padding:4px 0;border-bottom:1px dashed #e2e8f0;flex-wrap:wrap}}
.tk-row:last-child{{border-bottom:none}}
.tk-no{{font-weight:800;color:#334155;background:#fff;border:1px solid #e2e8f0;border-radius:5px;padding:1px 6px;font-size:11.5px}}
.tk-team{{flex:1;color:#1f2937}}
.tk-bet{{font-weight:800;color:#0f172a}}
.tk-p{{color:#64748b;font-size:11.5px}}
.tk-rate{{color:#64748b;font-size:11.5px}}
.tk-ev{{font-size:11.5px;font-variant-numeric:tabular-nums;color:#475569}}
.tk-ev.neg{{color:#b91c1c;font-weight:700}} .tk-ev.pos{{color:#15803d}}
.tk-flag{{font-size:10.5px;border-radius:4px;padding:1px 5px;font-weight:700}}
.tk-flag.warn{{background:#fef3c7;color:#92400e}} .tk-flag.info{{background:#dbeafe;color:#1e40af}}
.tk-badge{{font-size:10.5px;border-radius:999px;padding:2px 7px;font-weight:800}}
.tk-badge.neg{{background:#fee2e2;color:#991b1b}} .tk-badge.warn{{background:#fef3c7;color:#92400e}}
.tk-badge.info{{background:#dbeafe;color:#1e40af}}
.tk-alt{{font-size:11px;color:#6d28d9;background:#f5f3ff;border-radius:6px;padding:4px 7px;margin:3px 0 0 0;line-height:1.5}}
.tk-trap{{font-size:11px;color:#92400e;background:#fffbeb;border-radius:6px;padding:4px 7px;margin:3px 0 0 0;line-height:1.5}}
.tk-sum{{font-size:12.5px;color:#0f172a;margin-top:6px;padding:7px 9px;background:#fff;border-radius:8px;border:1px dashed #cbd5e1}}
.tk-note{{font-size:11.5px;color:#64748b;margin-top:5px;line-height:1.5}}
.tk-note.neg{{color:#b91c1c;font-weight:700}}
.tk-empty{{font-size:12.5px;color:#64748b;padding:6px 2px}}
.foot{{text-align:center;color:#475569;font-size:11px;margin:18px 0}}
</style></head><body>
<h1>🎯 投注指南（方案 B · 星级口径）</h1>
<div class="sub">{base} · {len(res)} 场 · 本页注单与「模拟投注」完全同一套（场次/方向/赔率/串数一致）</div>

<div class="card"><div class="sec" style="margin-top:0">⚠️ 方案说明</div>
<div class="ins"><b>资金/注额尚未配置</b>：本页只负责选场与注单结构（单关 → 主串 → 容错串），
金额字段（投入、倍数、潜在奖金）显示 <b>—</b>，不按 0 或历史固定注额兜底。
EV/ROI 是固定 1 单位/注的无量纲模型估计（EV 单位数 / ROI %），不是金额、不是收益承诺。
选场、方向、串数、注数不受资金配置影响。</div>
{stat_html}
{warn_html}
</div>

<div class="card"><div class="sec" style="margin-top:0">🎫 注单（与 sim_bets 落库一致）</div>
{bets_html}
{shared_html}
</div>

<div class="card"><div class="sec" style="margin-top:0">📏 口径规则</div>
<div class="ins" style="border-color:#64748b;background:#f8fafc">
<b>选场</b>：横向比较预测文件里的 primary_bet 与 HHAD 方向，置信度高者入选；primary_bet 需概率 ≥30% 且置信度不低于 HHAD 半星；最低 ★★，否则不入注。当前仍是跨市场星级比较，HAD=post_swot、HHAD=pre_swot，页面用“更优未选”暴露差异，真正改选场需影子 A/B 通过。<br>
<b>星级口径</b>：本页置信度取预测文件字段——HAD.conf 为 SWOT 融合后（post_swot，原值见 conf_old），HHAD.conf 为 SWOT 融合前（pre_swot）；pred_snapshots.stars 落库口径为 SWOT 前（pre_swot）。两种口径不混读、不互换。<br>
<b>票单来源口径</b>：本页票单由预测文件的 HAD.conf（post_swot）+ HHAD.conf（pre_swot）共同选出，归档口径记为 mixed；生产归档（Phase 5 前）为 pre_swot。两者口径不同，票单成员/串型不可直接对比。<br>
<b>概率口径</b>：pred_snapshots.probs 与 stars 独立标注来源（probs_caliber / stars_caliber），同一行两者可能不同时点；跨口径不混算。<br>
<b>无星级玩法</b>：比分 / 总进球 / 半全场在生产口径中不参与星级排序（stars 为 NULL），高赔串按模型概率选取，只展示 P 与 EV；不补造星级。<br>
<b>方向</b>：优先级 primary_bet &gt; HHAD 方向 &gt; HAD 方向；缺失赔率/赔率 ≤1.0 一律不入注（缺失即 None，不用固定值兜底）。<br>
<b>串数</b>：由选中场次的最低星级决定——全 ★★★★★→5串1，≥★★★★→4串1，≥★★★→3串1，否则 2串1；主串最多取置信度最高的 5 场。<br>
<b>金额</b>：资金未配置，stake / multiplier / potential_payout 一律为 None（展示 —），不设固定注额。<br>
<b>金额上限</b>：资金未配置，不做金额裁剪；出票结构仅由星级与容错规则决定。<br>
<b>风险画像</b>：ρ 为串关等效相关系数；p_win 对 M串1 是全部命中概率、对 M串N 是至少中一注概率；EV 为固定 1 单位/注的期望盈亏（单位数），ROI 为百分比，均不依赖资金配置。<br>
<b>负 EV / 陷阱 / 更优未选</b>：页面只提示，不改变当前选场结果；HAD 与 HHAD 的星级口径/市场不同，跨市场比较的 A/B 评估完成前，看到“更优未选”请先复核。<br>
<b>容错串</b>：3 场≥★★★½ → 3串4；4 场≥★★★★ → 4串5；5 场≥★★★★½ → 5串6；按此顺序命中第一条即止。<br>
<b>票内去重</b>：容错串剔除其中与主串重合的「全串注」（size = 场数），4串5→4串4（4注3串1）、3串4→3串3、5串6→5串5；bet_type 按实际结构标注。<br>
<b>官方单关</b>：betting_single 且 ★★★★+ 的场次可单场投注，最多 2 场。</div></div>

<div class="sec">📋 每场明细</div>
{rows_html}

<div class="foot">基于 {base} {len(res)} 场预测 · 星级口径注单展示 · 仅供研究学习，不构成投注建议</div>
</body></html>'''

    _out_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'outputs', 'bet_guide')
    os.makedirs(_out_dir, exist_ok=True)
    out_path = os.path.join(_out_dir, f'bet_guide_{base}.html')
    with open(out_path, 'w', encoding='utf-8') as f:
        f.write(html)
    print(f'[指南] 已生成: {out_path} (候选 {len(candidates)} 场 | 注单 {len(bets)} 张: 单关{n_single_bets} '
          f'主串{main_bet["bet_type"] if main_bet else "—"} 容错{cov_bet["bet_type"] if cov_bet else "—"} '
          f'高赔串{n_special} | 合计投入 {f"{total_stake:.0f}" if total_stake is not None else "—"} 元)')
    return out_path


if __name__ == '__main__':
    generate(sys.argv[1] if len(sys.argv) > 1 else None)
