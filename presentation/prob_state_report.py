"""presentation.prob_state_report — 统一概率状态对象报告 (真实存量数据)

用途:
  读取一份 pred_*.json, 用 engine.prob_state.reconstruct_from_result 逐场重建
  prob_state (只填 pred 实际存过的值, 未存一律 None), 跑 check_state 自检,
  输出 prob_state JSON 与 HTML 报告。只读输入, 不写数据库, 不改预测文件。

用法:
  python presentation/prob_state_report.py predictions/pred_20261108_周日.json
"""
import json
import os
import sys
from datetime import datetime
from html import escape

_WORKSPACE = os.environ.get('SPORTTERY_WORKSPACE') or os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))
if _WORKSPACE not in sys.path:
    sys.path.insert(0, _WORKSPACE)

from engine.prob_state import reconstruct_from_result, check_state


def _fmt_vec(v, nd=1):
    if not v:
        return '—'
    return '/'.join(f'{x * 100:.{nd}f}' for x in v)


def _max_pull(pre, fin):
    if not pre or not fin:
        return None
    return round(max(abs(a - b) for a, b in zip(pre, fin)) * 100, 1)


def build_report(pred_data):
    results = pred_data.get('results') or {}
    meta = pred_data.get('meta') or {}
    states = {}
    rows = []
    for key, r in results.items():
        # P1b: 管线原生 prob_state 优先; 存量文件无该字段时从存量展示字段重建
        ps_native = r.get('prob_state')
        if isinstance(ps_native, dict) and isinstance(ps_native.get('had'), dict):
            d = ps_native
            if not d.get('self_check'):
                d = dict(d)
                d['self_check'] = check_state(d)
        else:
            d = reconstruct_from_result(key, r).to_dict()
        states[key] = d
        sc = d['self_check']
        had = d['had']
        hh = d['hhad']
        m = meta.get(key) or {}
        rows.append({
            'key': key, 'league': m.get('league'),
            'home': m.get('home'), 'away': m.get('away'),
            'pre': had.get('model_pre_anchor'), 'fin': had.get('final'),
            'lam': had.get('anchor_lambda_model'),
            'pull_pp': _max_pull(had.get('model_pre_anchor'), had.get('final')),
            'argmax': sc['argmax'].get('HAD'), 'decided': sc['argmax'].get('HAD_decided'),
            'rules': d['rules'],
            'hhad_matrix': hh.get('matrix_probs'), 'hhad_final': hh.get('final_probs'),
            'hhad_flip': (hh.get('matrix_argmax_dir') != hh.get('final_argmax_dir')
                          if hh.get('matrix_argmax_dir') and hh.get('final_argmax_dir') else None),
            'sums': sc['prob_sum_pct'], 'conflicts': sc['conflicts'],
            'complete': sc['complete'],
        })
    n = len(rows)
    pulls = [x['pull_pp'] for x in rows if x['pull_pp'] is not None]
    conflict_types = {}
    all_conflicts = []
    for x in rows:
        for c in x['conflicts']:
            conflict_types[c['type']] = conflict_types.get(c['type'], 0) + 1
            all_conflicts.append((x['key'], c['type'], c['detail']))
    rules_all = [(x['key'], r['name'], r['before_dir'], r['after_dir'], r['reason'])
                 for x in rows for r in x['rules']]
    sum_off = sum(1 for x in rows
                  if any(v is not None and abs(v - 100) > 1.5
                         for k, v in x['sums'].items()))
    summary = {
        'n': n,
        'lam_set': sum(1 for x in rows if x['lam'] is not None),
        'pull_avg': round(sum(pulls) / len(pulls), 1) if pulls else None,
        'pull_max': max(pulls) if pulls else None,
        'pull_ge5': sum(1 for x in pulls if x >= 5),
        'rules_n': len(rules_all),
        'hhad_flip': sum(1 for x in rows if x['hhad_flip'] is True),
        'hhad_flip_n': sum(1 for x in rows if x['hhad_flip'] is not None),
        'sum_off': sum_off,
        'complete': sum(1 for x in rows if x['complete']),
        'conflict_types': conflict_types,
    }
    return {'states': states, 'rows': rows, 'summary': summary,
            'rules_all': rules_all, 'all_conflicts': all_conflicts}


def _card(label, value, sub=''):
    return (f'<div class="card"><div class="label">{escape(str(label))}</div>'
            f'<div class="value">{escape(str(value))}</div>'
            f'<div class="sub">{escape(str(sub))}</div></div>')


def _table(rows, headers):
    th = ''.join(f'<th>{escape(h)}</th>' for h in headers)
    body = ''.join('<tr>' + ''.join(f'<td>{escape(str(c if c is not None else "—"))}</td>'
                                   for c in row) + '</tr>' for row in rows)
    return f'<table><thead><tr>{th}</tr></thead><tbody>{body}</tbody></table>'


def render_html(pred_data, rep, out_path):
    s = rep['summary']
    n = s['n']
    name = os.path.basename(pred_data.get('_file_name') or 'pred_*.json')

    cards = ''.join([
        _card('市场锚 λ', f'{s["lam_set"]}/{n}', 'dq≥75 → 0.5'),
        _card('锚拉拽幅度', f'均值 {s["pull_avg"]}pp', f'≥5pp {s["pull_ge5"]}/{n} · 最大 {s["pull_max"]}pp'),
        _card('规则覆盖', f'{s["rules_n"]} 条', '禁平/偏离门槛/低置信'),
        _card('HHAD 阶段翻转', f'{s["hhad_flip"]}/{s["hhad_flip_n"]}', '矩阵argmax → 最终argmax 方向改变'),
        _card('概率和偏差>1.5pp', f'{s["sum_off"]}/{n}', 'HAD/HHAD/比分wdl'),
        _card('五玩法记录完整', f'{s["complete"]}/{n}', 'prob_state 四玩法段齐全'),
    ] + [_card(f'冲突·{k}', v, 'check_state 自检') for k, v in sorted(s['conflict_types'].items())])

    had_rows = [[x['key'], x['league'], _fmt_vec(x['pre']), x['lam'], _fmt_vec(x['fin'], 0),
                 x['pull_pp'], x['argmax'], x['decided'],
                 len(x['rules'])] for x in rep['rows']]
    had_table = _table(had_rows, ['场次', '联赛', '锚前融合(胜/平/负)%', 'λ', '最终(胜/平/负)%',
                                  '锚拉拽pp', 'argmax', '主推', '规则数'])

    rule_rows = rep['rules_all']
    rule_table = (_table(rule_rows, ['场次', '规则', '覆盖前', '覆盖后', '原因'])
                  if rule_rows else '<p class="ok">本批无规则覆盖。</p>')

    hh_rows = [[x['key'], _fmt_vec(x['hhad_matrix']), _fmt_vec(x['hhad_final'], 0),
                '翻转' if x['hhad_flip'] else '一致'] for x in rep['rows']]
    hh_table = _table(hh_rows, ['场次', '让球矩阵(让胜/让平/让负)%', 'HHAD最终%', '方向'])

    sum_rows = [[x['key'], x['sums'].get('HAD'), x['sums'].get('HHAD'),
                 x['sums'].get('score_wdl'),
                 x['sums'].get('total_goals') or '—',
                 x['sums'].get('half_full') or '—'] for x in rep['rows']]
    sum_table = _table(sum_rows, ['场次', 'HAD合计%', 'HHAD合计%', '比分wdl合计%',
                                  '总进球(未存)', '半全场(未存)'])

    cf_rows = rep['all_conflicts']
    cf_table = (_table(cf_rows, ['场次', '类型', '说明'])
                if cf_rows else '<p class="ok">自检无冲突。</p>')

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
<title>统一概率状态报告 (P1)</title><style>{css}</style></head><body>
<header><h1>统一概率状态报告 (P1 · 真实存量重建)</h1>
<p>{escape(name)} · {n} 场 · 生成时间 {escape(datetime.now().strftime('%Y-%m-%d %H:%M:%S'))}<br/>
来源: engine.prob_state.reconstruct_from_result 从既有 pred 逐场重建, 只读原文件, 不写数据库。<br/>
口径: 只填 pred 实际存过的值; 未存的一律 "—" (市场锚概率、HHAD 平局校准中间态、总进球/半全场完整概率和)。
精度: 锚前为 4 位小数, HAD/HHAD 最终为展示层 0 位小数, wdl 为 1 位小数。</p></header>
<div class="cards">{cards}</div>
<section><h2>1. HAD 三段态 (锚前 → 锚后) 与主推</h2>{had_table}
<div class="note">锚拉拽pp = 市场锚混合前后融合概率的最大单方向差。模型融合态取自 market_first.model_probs_pre (原样存储值);
市场锚概率本身 pred 未存储, 故本报告不展示 (下次联网跑将由管线原生记录)。</div></section>
<section><h2>2. 规则覆盖明细 (before → after + 原因)</h2>{rule_table}</section>
<section><h2>3. HHAD 让球矩阵 vs 最终 (阶段口径差异)</h2>{hh_table}
<div class="note">矩阵为三源融合前让球概率, 最终为让球平局校准+矛盾信号调整后; 方向翻转为显式记录, 不代表错误。
HHAD 平局校准中间态 pred 未存储, 故仅有前后两端。</div></section>
<section><h2>4. 概率和 (百分比)</h2>{sum_table}
<div class="note">总进球/半全场的完整概率和 pred 未存 (仅存 top3 展示字符串), 按"缺失 None"原则不展示。
HAD/HHAD 为 0 位小数展示值, 合计 99/101 属展示取整。</div></section>
<section><h2>5. check_state 自检冲突明细</h2>{cf_table}</section>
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
    rep = build_report(data)

    base = os.path.basename(pred_file).replace('pred_', 'prob_state_').replace('.json', '')
    out_dir = os.path.dirname(pred_file) or '.'
    json_path = os.path.join(out_dir, base + '.json')
    html_path = os.path.join(out_dir, base + '.html')
    payload = {
        'source_pred': data['_file_name'],
        'reconstructed_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'note': '从存量 pred 重建; 未存储字段一律 None (市场锚概率/HHAD校准中间态/TTG/HAFU概率和)',
        'states': rep['states'],
    }
    with open(json_path, 'w', encoding='utf-8') as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    render_html(data, rep, html_path)

    s = rep['summary']
    print(f'prob_state JSON: {json_path}')
    print(f'prob_state 报告: {html_path}')
    print(f'  场次 {s["n"]} | λ已记录 {s["lam_set"]} | 锚拉拽均值 {s["pull_avg"]}pp '
          f'(≥5pp {s["pull_ge5"]}, 最大 {s["pull_max"]}pp) | 规则 {s["rules_n"]} 条 | '
          f'HHAD翻转 {s["hhad_flip"]}/{s["hhad_flip_n"]} | 概率和偏差>1.5pp {s["sum_off"]}/{s["n"]} | '
          f'冲突 ' + ', '.join(f'{k}×{v}' for k, v in sorted(s['conflict_types'].items())))
    return 0


if __name__ == '__main__':
    sys.exit(main())
