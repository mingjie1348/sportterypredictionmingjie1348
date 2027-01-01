"""presentation.consistency — 只读一致性看板

用途:
  读取一份 pred_*.json, 计算五玩法之间的口径一致性指标并输出独立 HTML。
  只读输入文件, 不修改任何预测数值, 不写数据库。

用法:
  python presentation/consistency.py predictions/pred_20261108_周日.json [out.html]
"""
import json
import os
import re
import sys
from datetime import datetime
from html import escape

_WORKSPACE = os.environ.get('SPORTTERY_WORKSPACE') or os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))
if _WORKSPACE not in sys.path:
    sys.path.insert(0, _WORKSPACE)

from domain.textfmt import top3_sum as _top3_sum_impl  # noqa: E402

from engine.xg import classify_xg_source  # noqa: E402


def _pct_list(text):
    """把 '12%/34%/54%' 解析成 [0.12,0.34,0.54]; 失败返回 None。"""
    if not text:
        return None
    nums = re.findall(r'([\d.]+)\s*%', str(text))
    if len(nums) != 3:
        return None
    return [float(x) / 100.0 for x in nums]


def _wdl_list(text):
    """把比分 wdl '12.1/33.3/54.6' 解析成 [0.121,0.333,0.546]。"""
    if not text:
        return None
    try:
        parts = [float(x) for x in str(text).split('/')]
    except ValueError:
        return None
    if len(parts) != 3:
        return None
    return [x / 100.0 for x in parts]


def _top3_sum(text):
    """前三项覆盖率: 兼容 '1-2:8.9 1-1:8.2' / '3球:21.6% 2球:19.5%' 两种写法。

    合并点 2: 委托 domain.textfmt.top3_sum (CRS/TTG/HAFU 统一解析), 行为一致。
    """
    return _top3_sum_impl(text)


def _argmax(v):
    return max(range(len(v)), key=lambda i: v[i]) if v else None


def _dir_from_idx(i):
    return ['胜', '平', '负'][i] if i in (0, 1, 2) else None


def _strip_dir(d):
    return (str(d or '')).replace('让', '').replace('受让', '')[-1:] or None


def _max_abs_diff(a, b):
    return round(max(abs(x - y) for x, y in zip(a, b)) * 100, 1) if a and b else None


def _policy_reason(had):
    """从 market_first.policies 提取主推与概率argmax不一致的原因(排除市场锚本身)。

    旧版 pred 没有 dir_reason 字段时用于现算, 与新版字段口径一致。
    """
    mf = had.get('market_first') or {}
    items = [str(x) for x in (mf.get('policies') or [])
             if x and not str(x).startswith('市场锚')]
    return '；'.join(items) if items else None


def _match_metrics(key, r, meta=None):
    meta = meta or {}
    had = r.get('HAD') or {}
    hhad = r.get('HHAD') or {}
    score = r.get('score') or {}
    goals = r.get('goals') or {}
    half = r.get('half_full') or {}
    xg = r.get('xg_data') or {}

    had_p = _pct_list(had.get('p'))
    score_wdl = _wdl_list(score.get('wdl'))
    hhad_p = _pct_list(hhad.get('p'))
    hhad_poisson = _wdl_list(hhad.get('poisson'))

    # P1b: 优先消费统一概率状态对象 (管线原生记录, 未取整);
    # 存量文件无 prob_state 字段时回退到上面的展示字符串现算, 结果不变
    ps = r.get('prob_state') or {}
    ps_had = ps.get('had') or {}
    ps_hhad = ps.get('hhad') or {}
    ps_plays = ps.get('plays') or {}
    ps_score = ps_plays.get('score') or {}
    ps_half = ps_plays.get('half_full') or {}
    if ps_had.get('final'):
        had_p = ps_had['final']
    if ps_score.get('wdl'):
        score_wdl = ps_score['wdl']
    if ps_hhad.get('final_probs'):
        hhad_p = ps_hhad['final_probs']
    if ps_hhad.get('matrix_probs'):
        hhad_poisson = ps_hhad['matrix_probs']

    m = {'key': key, 'league': meta.get('league') or r.get('league'),
         'home': meta.get('home'), 'away': meta.get('away')}

    m['had_sum'] = round(sum(had_p) * 100, 1) if had_p else None
    m['hhad_sum'] = round(sum(hhad_p) * 100, 1) if hhad_p else None
    m['wdl_sum'] = round(sum(score_wdl) * 100, 1) if score_wdl else None
    m['score_top3_sum'] = _top3_sum(score.get('top3'))
    m['half_top3_sum'] = _top3_sum(half.get('top3'))
    m['tg_top3_sum'] = _top3_sum((r.get('total_goals') or {}).get('top3'))

    m['had_vs_wdl_diff'] = _max_abs_diff(had_p, score_wdl)
    m['had_vs_wdl_dir_same'] = (_argmax(had_p) == _argmax(score_wdl)
                                if had_p and score_wdl else None)

    m['hhad_vs_poisson_diff'] = _max_abs_diff(hhad_p, hhad_poisson)
    m['hhad_vs_poisson_dir_same'] = (_argmax(hhad_p) == _argmax(hhad_poisson)
                                     if hhad_p and hhad_poisson else None)

    had_dir = _strip_dir(had.get('dir'))
    hf_main = str(half.get('main') or '')
    # P1b: 全场方向优先取 prob_state.half_full.ft_dir (与解析 main 字符串等价)
    hf_ft = ps_half.get('ft_dir') or (hf_main[1] if len(hf_main) >= 2 else None)
    m['half_vs_had_dir_same'] = (hf_ft == had_dir if hf_ft and had_dir else None)

    m['score_ou'] = score.get('main_dir')
    m['goals_ou'] = goals.get('over_under')
    m['score_vs_goals_ou_same'] = (m['score_ou'] == m['goals_ou']
                                   if m['score_ou'] and m['goals_ou'] else None)

    # HAD 主推方向 vs 自身概率 argmax (老文件无 dir_reason 字段则现算)
    if had_p:
        pa_dir = _dir_from_idx(_argmax(had_p))
    else:
        pa_dir = None
    m['dir'] = had_dir
    # P1b: 概率argmax优先取 prob_state 原生记录
    m['prob_argmax_dir'] = (had.get('prob_argmax_dir')
                            or ps_had.get('final_argmax_dir') or pa_dir)
    m['dir_matches'] = (had_dir == m['prob_argmax_dir']
                        if had_dir and m['prob_argmax_dir'] else None)
    # P1b: 原因优先取 prob_state.rules (before/after+原因), 兼容旧字段与现算
    _ps_reasons = [str(x.get('reason')) for x in (ps.get('rules') or [])
                   if x.get('stage') == 'had' and x.get('reason')]
    m['dir_reason'] = (had.get('dir_reason')
                       or ('；'.join(_ps_reasons) if _ps_reasons else None)
                       or _policy_reason(had))
    m['prob_state_used'] = bool(ps_had.get('final'))

    # xG 来源真实性: 两侧明细优先于旧文件可能误标的 goals.xg_source。
    src = classify_xg_source(xg.get('home'), xg.get('away'))
    m['xg_source'] = src if src is not None else goals.get('xg_source')
    # 旧版 pred 的 using_xg 在 proxy 时也写 True, 这里按"有真实xG数据"重新判定
    m['using_xg_recorded'] = goals.get('using_xg')
    m['using_xg'] = bool(m['xg_source'] == 'real')

    # 大小球口径
    m['score_basis'] = score.get('judge_basis')
    m['goals_basis'] = goals.get('over_under_basis')
    m['score_line'] = score.get('judge_line') or score.get('market_gl_str')
    # 旧格式 goals 未存独立盘口线: 与比分同用 market_goal_line
    m['goals_line'] = goals.get('over_under_line') or m['score_line']
    return m


def compute_consistency(pred_data):
    """计算一致性指标。返回 dict: matches / summary / offenders。"""
    results = pred_data.get('results') or {}
    meta = pred_data.get('meta') or {}
    matches = [_match_metrics(k, r, meta.get(k)) for k, r in results.items()]
    n = len(matches)

    def count(field, cond=lambda x: x is True):
        return sum(1 for m in matches if cond(m.get(field)))

    valid_had = [m['had_vs_wdl_diff'] for m in matches if m['had_vs_wdl_diff'] is not None]
    valid_hhad = [m['hhad_vs_poisson_diff'] for m in matches if m['hhad_vs_poisson_diff'] is not None]

    summary = {
        'n': n,
        'pred_file': pred_data.get('_file_name'),
        'saved_at': pred_data.get('saved_at') or pred_data.get('swot_fused_at'),
        'had_vs_wdl_n': len(valid_had),
        'had_vs_wdl_avg': round(sum(valid_had) / len(valid_had), 1) if valid_had else None,
        'had_vs_wdl_ge10': sum(1 for x in valid_had if x >= 10),
        'had_vs_wdl_max': max(valid_had) if valid_had else None,
        'had_vs_wdl_dir_same': count('had_vs_wdl_dir_same'),
        'hhad_vs_poisson_n': len(valid_hhad),
        'hhad_vs_poisson_avg': round(sum(valid_hhad) / len(valid_hhad), 1) if valid_hhad else None,
        'hhad_vs_poisson_ge10': sum(1 for x in valid_hhad if x >= 10),
        'half_vs_had_dir_same': count('half_vs_had_dir_same'),
        'score_vs_goals_ou_same': count('score_vs_goals_ou_same'),
        'dir_mismatch': sum(1 for m in matches if m['dir_matches'] is False),
        'xg_proxy': sum(1 for m in matches if m['xg_source'] == 'proxy'),
        'xg_shots_proxy': sum(1 for m in matches if m['xg_source'] == 'shots_proxy'),
        'xg_real': sum(1 for m in matches if m['xg_source'] == 'real'),
        'xg_none': sum(1 for m in matches if m['xg_source'] is None),
        'using_xg_true': sum(1 for m in matches if m['using_xg'] is True),
        'using_xg_recorded_true': sum(1 for m in matches if m['using_xg_recorded'] is True),
        'prob_state_used': sum(1 for m in matches if m.get('prob_state_used')),
        # P4: 跨玩法偏差告警 (与 result.consistency_alerts 同口径)
        'alerts_high': sum(1 for m in matches
                           if (m['had_vs_wdl_diff'] or 0) >= 15
                           or (m['hhad_vs_poisson_diff'] or 0) >= 15
                           or m['dir_matches'] is False),
        'alerts_mid': sum(1 for m in matches
                          if (10 <= (m['had_vs_wdl_diff'] or 0) < 15)
                          or (10 <= (m['hhad_vs_poisson_diff'] or 0) < 15)
                          or m['half_vs_had_dir_same'] is False
                          or m['score_vs_goals_ou_same'] is False),
    }

    offenders = {
        'had_vs_wdl': [m for m in matches if m['had_vs_wdl_diff'] and m['had_vs_wdl_diff'] >= 10],
        'hhad_vs_poisson': [m for m in matches if m['hhad_vs_poisson_diff'] and m['hhad_vs_poisson_diff'] >= 10],
        'ou_conflict': [m for m in matches if m['score_vs_goals_ou_same'] is False],
        'dir_mismatch': [m for m in matches if m['dir_matches'] is False],
        'sum_off': [m for m in matches if any(
            v is not None and abs(v - 100) > 1.0 for v in (m['had_sum'], m['hhad_sum'], m['wdl_sum']))],
    }
    return {'matches': matches, 'summary': summary, 'offenders': offenders}


def _card(label, value, sub=''):
    return (f'<div class="card"><div class="label">{escape(str(label))}</div>'
            f'<div class="value">{escape(str(value))}</div>'
            f'<div class="sub">{escape(str(sub))}</div></div>')


def _table(rows, headers, limit=None):
    if limit:
        rows = rows[:limit]
    th = ''.join(f'<th>{escape(h)}</th>' for h in headers)
    body = ''.join('<tr>' + ''.join(f'<td>{escape(str(c if c is not None else "—"))}</td>'
                                   for c in row) + '</tr>' for row in rows)
    return f'<table><thead><tr>{th}</tr></thead><tbody>{body}</tbody></table>'


def render_html(pred_data, out_path):
    c = compute_consistency(pred_data)
    s = c['summary']
    n = s['n']
    m = c['matches']

    header = (
        f'<header><h1>五玩法一致性看板</h1>'
        f'<p>{escape(str(s["pred_file"] or "pred_*.json"))} · {n} 场 · '
        f'生成时间 {escape(datetime.now().strftime("%Y-%m-%d %H:%M:%S"))}<br/>'
        f'只读分析: 不修改任何概率/赔率/方向, 不写数据库<br/>'
        f'数据源: result.prob_state 优先 (原生未取整); 存量文件无该字段时回退展示字符串现算, 口径不变</p></header>'
    )

    cards = ''.join([
        _card('HAD vs 比分wdl', f'平均差 {s["had_vs_wdl_avg"]}pp',
              f'≥10pp {s["had_vs_wdl_ge10"]}/{s["had_vs_wdl_n"]} · 最大 {s["had_vs_wdl_max"]}pp'),
        _card('HHAD vs 自身矩阵', f'平均差 {s["hhad_vs_poisson_avg"]}pp',
              f'≥10pp {s["hhad_vs_poisson_ge10"]}/{s["hhad_vs_poisson_n"]}'),
        _card('半全场FT vs HAD', f'{s["half_vs_had_dir_same"]}/{n}', '方向一致场次'),
        _card('比分方向 vs 总进球OU', f'{s["score_vs_goals_ou_same"]}/{n}', '口径一致场次'),
        _card('概率和偏差>1pp', f'{len(c["offenders"]["sum_off"])}/{n}', 'HAD/HHAD/wdl 合计'),
        _card('xG 来源',
              f'proxy占位(射门) {s["xg_shots_proxy"]} / proxy占位(其它) {s["xg_proxy"]}'
              f' / real {s["xg_real"]} / 空 {s["xg_none"]}',
              '代理均非真实Understat'
              f' · 真实可用 using_xg=True {s["using_xg_true"]}/{n}'
              f' · 字段记录True {s["using_xg_recorded_true"]}'),
        _card('HAD 方向 vs 概率argmax', f'不一致 {s["dir_mismatch"]}/{n}', '原因见下表 dir_reason'),
        _card('prob_state 消费', f'{s["prob_state_used"]}/{n}', '优先读状态对象, 缺失回退现算'),
        _card('偏差告警 high', s['alerts_high'], '≥15pp 或 主推≠argmax'),
        _card('偏差告警 mid', s['alerts_mid'], '10~15pp 或 口径/方向冲突'),
    ])

    sum_rows = [[x['key'], x['had_sum'], x['hhad_sum'], x['wdl_sum'],
                 x['score_top3_sum'], x['half_top3_sum'], x['tg_top3_sum']] for x in m]
    sum_table = _table(
        sum_rows,
        ['场次', 'HAD合计%', 'HHAD合计%', '比分wdl合计%',
         '比分top3覆盖%', '半全场top3覆盖%', '总进球top3覆盖%'],
        limit=n)

    cross_rows = [[x['key'], x['had_vs_wdl_diff'], x['hhad_vs_poisson_diff'],
                   '一致' if x['half_vs_had_dir_same'] else '不一致',
                   f'{x["score_ou"] or "—"}/{x["goals_ou"] or "—"}',
                   x['xg_source'], x['using_xg']] for x in m]
    cross_table = _table(
        cross_rows,
        ['场次', 'HAD-vs-比分wdl(pp)', 'HHAD-vs-矩阵(pp)',
         '半全场FT-vs-HAD', '比分OU/总进球OU', 'xg_source', 'using_xg(按真实xG)'],
        limit=n)

    dir_rows = [[x['key'], x['dir'], x['prob_argmax_dir'], x['dir_reason']]
                for x in c['offenders']['dir_mismatch']]
    dir_table = (_table(dir_rows, ['场次', '主推dir', '概率argmax', 'dir_reason'])
                 if dir_rows else '<p class="ok">全部场次主推方向与自身概率 argmax 一致。</p>')

    ou_rows = [[x['key'], x['score_ou'], x['goals_ou'],
                x['score_line'], x['goals_line'], x['score_basis'], x['goals_basis']]
               for x in c['offenders']['ou_conflict']]
    ou_table = (_table(ou_rows, ['场次', '比分口径OU', '总进球口径OU',
                                 '比分盘口线', '总进球盘口线', '比分依据', '总进球依据'])
                if ou_rows else '<p class="ok">比分与总进球的大小方向口径全部一致。</p>')

    big_rows = [[x['key'], x['had_vs_wdl_diff'], x['hhad_vs_poisson_diff']]
                for x in c['offenders']['had_vs_wdl'] + c['offenders']['hhad_vs_poisson']]
    big_table = (_table(big_rows, ['场次', 'HAD-vs-比分wdl(pp)', 'HHAD-vs-矩阵(pp)'])
                 if big_rows else '<p class="ok">无明显跨玩法概率偏差(≥10pp)场次。</p>')

    css = """
body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','Microsoft YaHei',sans-serif;
background:#0f1419;color:#e6edf3;margin:0;padding:24px}
header h1{margin:0 0 6px;font-size:24px}header p{margin:0 0 20px;color:#8b949e;font-size:13px;line-height:1.6}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(210px,1fr));gap:12px;margin-bottom:24px}
.card{background:#161b22;border:1px solid #30363d;border-radius:10px;padding:14px}
.label{color:#8b949e;font-size:12px;margin-bottom:6px}.value{font-size:20px;font-weight:600;color:#58a6ff}
.sub{color:#8b949e;font-size:12px;margin-top:4px}
section{margin-bottom:26px}section h2{font-size:16px;border-left:3px solid #58a6ff;padding-left:8px}
table{border-collapse:collapse;width:100%;font-size:12px}
th,td{border:1px solid #30363d;padding:6px 8px;text-align:left}
th{background:#161b22;color:#8b949e;position:sticky;top:0}
tr:nth-child(even) td{background:#12171d}
.ok{color:#3fb950}
.note{color:#8b949e;font-size:12px;line-height:1.7;background:#161b22;border:1px solid #30363d;
border-radius:8px;padding:12px}
"""

    html = f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>五玩法一致性看板</title><style>{css}</style></head><body>
{header}<div class="cards">{cards}</div>
<section><h2>1. 五玩法概率和(百分比)</h2>{sum_table}
<div class="note">HAD/HHAD/比分wdl 为完整三向分布, 合计应≈100; top3 为展示前三项, 合计不等于100, 仅供完整性核对。</div></section>
<section><h2>2. 跨玩法一致性明细</h2>{cross_table}</section>
<section><h2>3. 主推方向与自身概率 argmax 不一致(含原因)</h2>{dir_table}
<div class="note">原因取 HAD.dir_reason; 旧版 pred 无该字段时由 HAD.market_first.policies 现算(排除"市场锚"项), 只读推断不改方向。</div></section>
<section><h2>4. 比分口径 vs 总进球期望口径冲突</h2>{ou_table}
<div class="note">P5 起已统一为唯一权威口径: 概率口径(P(总进球&gt;盘口线)&gt;50%), goals.over_under 与 score.main_dir 一致, 原期望口径降级为 over_under_by_expected 标注。新跑批中本项冲突应消失; 存量 pred 的冲突是统一前两种口径并存的历史记录。旧版 pred 未存 judge_basis/over_under_basis 与独立盘口线, 表中依据列显示 —, 盘口线按同一 market_goal_line 展示。</div></section>
<section><h2>5. ≥10pp 偏差场次</h2>{big_table}</section>
</body></html>"""

    with open(out_path, 'w', encoding='utf-8') as f:
        f.write(html)
    return out_path


def main(argv=None):
    argv = argv or sys.argv[1:]
    pred_file = argv[0] if argv else None
    if not pred_file:
        cands = sorted(os.path.join(_WORKSPACE, 'predictions', x)
                       for x in os.listdir(os.path.join(_WORKSPACE, 'predictions'))
                       if x.startswith('pred_') and x.endswith('.json'))
        if not cands:
            print('未找到 predictions/pred_*.json')
            return 2
        pred_file = cands[-1]
    with open(pred_file, encoding='utf-8') as f:
        data = json.load(f)
    data['_file_name'] = os.path.basename(pred_file)
    if len(argv) > 1:
        out_path = argv[1]
    else:
        base = os.path.basename(pred_file).replace('pred_', 'consistency_').replace('.json', '.html')
        out_path = os.path.join(os.path.dirname(pred_file) or '.', base)
    path = render_html(data, out_path)
    s = compute_consistency(data)['summary']
    print(f'一致性看板已生成: {path}')
    print(f'  场次 {s["n"]} | HAD-vs-比分平均差 {s["had_vs_wdl_avg"]}pp '
          f'(≥10pp {s["had_vs_wdl_ge10"]}/{s["had_vs_wdl_n"]}, 最大 {s["had_vs_wdl_max"]}pp) | '
          f'HHAD-vs-矩阵平均差 {s["hhad_vs_poisson_avg"]}pp '
          f'(≥10pp {s["hhad_vs_poisson_ge10"]}/{s["hhad_vs_poisson_n"]}) | '
          f'半全场一致 {s["half_vs_had_dir_same"]}/{s["n"]} | '
          f'比分/总进球OU一致 {s["score_vs_goals_ou_same"]}/{s["n"]} | '
          f'HAD方向≠argmax {s["dir_mismatch"]}/{s["n"]} | '
          f'xG proxy占位(射门) {s["xg_shots_proxy"]}/proxy占位(其它) {s["xg_proxy"]}'
          f'/real {s["xg_real"]}/空 {s["xg_none"]} '
          f'(代理均非真实Understat; 真实可用 {s["using_xg_true"]}, '
          f'字段记录True {s["using_xg_recorded_true"]})')
    return 0


if __name__ == '__main__':
    sys.exit(main())
