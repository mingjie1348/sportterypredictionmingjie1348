#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""构建静态门户站点 site/ — 供 GitHub Pages 自动部署。

纯标准库实现，无第三方依赖。扫描仓库内的预测 JSON 与 HTML 报告，生成带
搜索/筛选的单页门户。所有动态文本均做 HTML 转义，输入路径走白名单校验，
并做目录穿越防护；站点不引用任何外部脚本/字体，可离线预览。

用法:
    python scripts/build_site.py                 # 输出到 <repo>/site
    python scripts/build_site.py --out /tmp/site # 自定义输出目录
"""
import argparse
import html
import json
import re
import shutil
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))  # 独立运行时可 import storage
from storage.json_store import atomic_write_json  # noqa: E402

PRED_DIR = ROOT / 'predictions'

# 文件名白名单: 数字/字母/中文/下划线/短横/空格/点/括号
SAFE_NAME_RE = re.compile(r'^[0-9A-Za-z_\-\u4e00-\u9fa5.（）() ]+\.html?$', re.I)
PRED_FILE_RE = re.compile(r'^pred_([0-9A-Za-z_\u4e00-\u9fa5]+)\.json$')
DATE_RE = re.compile(r'(\d{8})')

# 报告来源: (相对路径glob, 分类, 复制模式)  模式 single=单文件 / dir=整目录
REPORT_SOURCES = [
    ('outputs/bet_guide/*.html', '投注指南', 'single'),
    ('outputs/verify/*.html', '验证报告', 'single'),
    ('outputs/v2/*.html', 'V2 影子', 'single'),
    ('baseline/**/*_verify_analysis.html', '历史验证', 'single'),
    ('fusion-status-report/fusion-status-report.html', '系统报告', 'dir'),
    ('match-009-swot-analysis/match-009-swot-analysis.html', '系统报告', 'dir'),
]

# 单文件报告允许的源根目录 (目录穿越防护)
ALLOWED_REPORT_ROOTS = (
    ROOT / 'outputs' / 'bet_guide',
    ROOT / 'outputs' / 'verify',
    ROOT / 'outputs' / 'v2',
    ROOT / 'baseline',
)


def _text(value, limit=200):
    """把任意值收敛为安全短文本。"""
    if value is None:
        return ''
    return str(value).strip()[:limit]


def _slug(name, category, seq):
    """生成 ASCII 安全的目标文件名, 避免中文路径在 URL 中的编码问题。"""
    date = DATE_RE.search(name)
    tag = {'投注指南': 'bet', '验证报告': 'verify', 'V2 影子': 'v2',
           '历史验证': 'hist', '系统报告': 'report'}.get(category, 'doc')
    stamp = date.group(1) if date else f'{seq:03d}'
    return f'{tag}_{stamp}_{seq:03d}.html'


def _is_under(path, root):
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def collect_predictions():
    """提取每个预测批次的摘要与场次明细。"""
    batches = []
    for path in sorted(PRED_DIR.glob('pred_*.json')):
        m = PRED_FILE_RE.match(path.name)
        if not m:
            continue
        try:
            with path.open('r', encoding='utf-8') as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        meta = data.get('meta') or {}
        results = data.get('results') or {}
        if not isinstance(meta, dict) or not isinstance(results, dict):
            continue

        matches = []
        leagues = set()
        singles = 0
        for key, info in meta.items():
            if not isinstance(info, dict):
                continue
            res = results.get(key) or {}
            had = res.get('HAD') or {}
            hhad = res.get('HHAD') or {}
            score = res.get('score') or {}
            goals = res.get('goals') or {}
            if info.get('betting_single'):
                singles += 1
            league = _text(info.get('league'), 40)
            if league:
                leagues.add(league)
            matches.append({
                'no': _text(key, 24),
                'league': league,
                'home': _text(info.get('home'), 40),
                'away': _text(info.get('away'), 40),
                'time': _text(info.get('match_time'), 12),
                'date': _text(info.get('match_date'), 20),
                'hadDir': _text(had.get('dir'), 8),
                'hadOdds': had.get('odds') if isinstance(had.get('odds'), (int, float)) else None,
                'conf': _text(had.get('conf'), 12),
                'hhadDir': _text(hhad.get('dir'), 12),
                'top3': [str(x) for x in (score.get('top3') or [])[:3]],
                'ou': _text(goals.get('over_under'), 16),
            })
        matches.sort(key=lambda x: x['no'])
        saved = _text(data.get('saved_at'), 32)
        batches.append({
            'id': m.group(1),
            'file': path.name,
            'savedAt': saved,
            'matchDate': matches[0]['date'] if matches else '',
            'matches': matches,
            'stats': {
                'count': len(matches),
                'leagues': len(leagues),
                'singles': singles,
            },
        })

    batches.sort(key=lambda b: (b['matchDate'], b['savedAt'], b['id']), reverse=True)
    return batches


def collect_backtest():
    """提取回测/验证结果: 验证统计趋势 + V2 影子回测 + 复查结论。

    只读数据库与 JSON, 全部做类型转换与长度裁剪, 不把原始大字段带进页面。
    """
    result = {'verify': [], 'verify_summary': {}, 'v2': [], 'recheck': [],
              'available': False}

    # ---- 1. 验证统计 (verify_stats) ----
    # 数据源优先级: regression.db (本地有库, 顺带导出快照) → verify_stats_snapshot.json
    # (CI 无数据库时用它, 该 JSON 由本地流水线导出并入库)。
    snapshot_path = PRED_DIR / 'verify_stats_snapshot.json'
    verify_rows = []
    db_path = PRED_DIR / 'regression.db'
    if db_path.is_file():
        try:
            conn = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)
            conn.row_factory = sqlite3.Row
            try:
                rows = conn.execute(
                    'SELECT verify_date, total, has_pred, had_hits, had_rate, '
                    'hhad_rate, avg_roi, avg_rps, guide_rate, primary_rate, '
                    'brier_score FROM verify_stats WHERE has_pred > 0 '
                    'ORDER BY verify_date DESC LIMIT 40').fetchall()
                for r in rows:
                    verify_rows.append({
                        'date': _text(r['verify_date'], 16),
                        'total': int(r['total'] or 0),
                        'has_pred': int(r['has_pred'] or 0),
                        'had_rate': _num(r['had_rate'], 1),
                        'hhad_rate': _num(r['hhad_rate'], 1),
                        'roi': _num(r['avg_roi'], 2),
                        'rps': _num(r['avg_rps'], 4),
                        'guide_rate': _num(r['guide_rate'], 1),
                        'primary_rate': _num(r['primary_rate'], 1),
                        'brier': _num(r['brier_score'], 4),
                    })
            finally:
                conn.close()
        except sqlite3.Error:
            pass
        # 导出快照供 CI 使用 (仅在有库时覆盖, 原子写)
        if verify_rows:
            try:
                atomic_write_json(snapshot_path, {
                    'generated_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                    'source': 'regression.db.verify_stats',
                    'rows': verify_rows,
                }, ensure_ascii=False)
            except OSError:
                pass
    if not verify_rows and snapshot_path.is_file():
        try:
            snap = json.loads(snapshot_path.read_text(encoding='utf-8'))
            verify_rows = [r for r in (snap.get('rows') or []) if isinstance(r, dict)]
        except (OSError, ValueError):
            pass

    result['verify'] = verify_rows
    # 汇总 (用近 N 批的算术均值展示趋势)
    valid = [v for v in verify_rows if v['had_rate'] is not None]
    rates = [v['had_rate'] for v in valid]
    rois = [v['roi'] for v in verify_rows if v['roi'] is not None]
    result['verify_summary'] = {
        'batches': len(verify_rows),
        'matches': sum(v['has_pred'] for v in verify_rows),
        'avg_rate': round(sum(rates) / len(rates), 1) if rates else None,
        'best_rate': max(rates) if rates else None,
        'avg_roi': round(sum(rois) / len(rois), 2) if rois else None,
    }

    # ---- 2. v2_backtest.json (市场基线 vs 影子模型) ----
    v2_path = PRED_DIR / 'v2_backtest.json'
    if v2_path.is_file():
        try:
            data = json.loads(v2_path.read_text(encoding='utf-8'))
            for res in (data.get('results') or [])[:6]:
                if not isinstance(res, dict):
                    continue
                scores = res.get('scores') or {}
                score_map = {}
                for name, payload in scores.items():
                    if isinstance(payload, dict):
                        score_map[name] = {
                            'logloss': _num(payload.get('logloss')),
                            'rps': _num(payload.get('rps')),
                            'accuracy': _num(payload.get('accuracy')),
                        }
                result['v2'].append({
                    'market': _text(res.get('market'), 8),
                    'n': int(res.get('n') or 0),
                    'verdict': _text(res.get('verdict'), 200),
                    'gate_passed': bool(res.get('historical_gate_passed')),
                    'scores': score_map,
                })
        except (OSError, ValueError):
            pass

    # ---- 3. recheck_report.json (复查四步) ----
    rc_path = PRED_DIR / 'recheck_report.json'
    if rc_path.is_file():
        try:
            data = json.loads(rc_path.read_text(encoding='utf-8'))
            step_labels = {
                'trap_stats': '陷阱实测', 'shadow_ab': '影子评估',
                'selection': '选场口径', 'calibration': '概率校准',
            }
            for key, payload in (data.get('steps') or {}).items():
                if not isinstance(payload, dict):
                    continue
                result['recheck'].append({
                    'label': step_labels.get(key, key),
                    'ok': bool(payload.get('ok')),
                    'elapsed_s': _num(payload.get('elapsed_s')),
                })
            result['recheck_generated'] = _text(data.get('generated_at'), 24)
        except (OSError, ValueError):
            pass

    result['available'] = bool(result['verify'] or result['v2'] or result['recheck'])
    return result


def _num(value, digits=4):
    """安全转 float (保留 digits 位), 失败返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return None


def collect_reports(out_dir):
    """收集并复制报告, 返回报告索引。"""
    reports = []
    seq = 0
    for pattern, category, mode in REPORT_SOURCES:
        for src in sorted(ROOT.glob(pattern)):
            if not src.is_file() or not SAFE_NAME_RE.match(src.name):
                continue
            if mode == 'single':
                if not any(_is_under(src, root) for root in ALLOWED_REPORT_ROOTS):
                    continue
                seq += 1
                target = _slug(src.name, category, seq)
                dest = out_dir / 'reports' / target
                try:
                    shutil.copy2(src, dest)
                except OSError:
                    continue
                reports.append({
                    'title': src.stem,
                    'category': category,
                    'url': 'reports/' + target,
                    'mtime': datetime.fromtimestamp(src.stat().st_mtime, timezone.utc)
                    .strftime('%Y-%m-%d'),
                    'dirMode': False,
                })
            else:
                # 目录模式: 复制报告所在目录(含 assets/_shared), 保留相对引用
                seq += 1
                folder = f'{_slug(src.name, category, seq)[:-5]}_d'
                dest_dir = out_dir / 'reports' / folder
                try:
                    if dest_dir.exists():
                        shutil.rmtree(dest_dir)
                    # 排除大体积二进制字体: 静态门户用系统字体回退即可,
                    # 避免把几十 MB 的 .ttc 上传后拖慢 Pages 加载
                    shutil.copytree(src.parent, dest_dir,
                                    ignore=shutil.ignore_patterns(
                                        '*.pyc', '__pycache__',
                                        '*.ttc', '*.ttf', '*.otf', 'fonts'))
                except OSError:
                    continue
                reports.append({
                    'title': category + ' · ' + src.parent.name,
                    'category': category,
                    'url': f'reports/{folder}/{src.name}',
                    'mtime': datetime.fromtimestamp(src.stat().st_mtime, timezone.utc)
                    .strftime('%Y-%m-%d'),
                    'dirMode': True,
                })

    reports.sort(key=lambda r: (r['mtime'], r['title']), reverse=True)
    return reports


def write_assets(out_dir):
    """写入静态资源 (CSS/JS), 无外部依赖。"""
    assets = out_dir / 'assets'
    assets.mkdir(parents=True, exist_ok=True)

    css = r'''*{box-sizing:border-box;margin:0;padding:0}
:root{--bg:#f4f6fb;--card:#fff;--ink:#16233b;--sub:#64748b;--line:#e5eaf2;--brand:#2563eb;--brand2:#0ea5e9;--ok:#16a34a;--warn:#d97706;--shadow:0 1px 3px rgba(16,24,40,.06),0 8px 24px rgba(16,24,40,.04)}
@media(prefers-color-scheme:dark){:root{--bg:#0f1524;--card:#182136;--ink:#e8eefc;--sub:#93a4c4;--line:#2a3854;--brand:#60a5fa;--brand2:#38bdf8;--ok:#4ade80;--warn:#fbbf24;--shadow:0 1px 3px rgba(0,0,0,.3)}}
body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;background:var(--bg);color:var(--ink);line-height:1.6;-webkit-font-smoothing:antialiased}
.wrap{max-width:1120px;margin:0 auto;padding:0 20px}
header{background:linear-gradient(135deg,var(--brand),var(--brand2));color:#fff;padding:34px 0 30px;box-shadow:var(--shadow)}
h1{font-size:26px;font-weight:800;letter-spacing:.5px}
.sub{opacity:.9;font-size:13px;margin-top:6px}
.badge{display:inline-block;background:rgba(255,255,255,.18);border:1px solid rgba(255,255,255,.3);border-radius:999px;padding:3px 11px;font-size:11px;margin-left:10px;vertical-align:middle}
main{padding:26px 0 60px}
.cards{display:grid;grid-template-columns:repeat(4,1fr);gap:14px;margin-bottom:24px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px;box-shadow:var(--shadow)}
.card .num{font-size:28px;font-weight:800;color:var(--brand)}
.card .lbl{font-size:12px;color:var(--sub);margin-top:2px}
.toolbar{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-bottom:18px}
input,select{background:var(--card);color:var(--ink);border:1px solid var(--line);border-radius:10px;padding:10px 13px;font-size:14px;outline:none}
input:focus,select:focus{border-color:var(--brand)}
input[type=search]{flex:1;min-width:220px}
.hint{font-size:12px;color:var(--sub)}
.batch{background:var(--card);border:1px solid var(--line);border-radius:14px;margin-bottom:14px;box-shadow:var(--shadow);overflow:hidden}
.batch-head{display:flex;align-items:center;gap:12px;padding:15px 18px;cursor:pointer;user-select:none;flex-wrap:wrap}
.batch-head:hover{background:rgba(37,99,235,.04)}
.batch-title{font-weight:800;font-size:16px}
.meta{font-size:12px;color:var(--sub)}
.pill{font-size:11px;background:rgba(37,99,235,.1);color:var(--brand);border-radius:999px;padding:2px 9px;font-weight:700}
.pill.g{background:rgba(22,163,74,.12);color:var(--ok)}
.pill.o{background:rgba(217,119,6,.12);color:var(--warn)}
.chevron{margin-left:auto;color:var(--sub);transition:transform .2s;transform:rotate(90deg)}
.batch.open .chevron{transform:rotate(-90deg)}
.batch-body{display:none;border-top:1px solid var(--line);overflow-x:auto}
.batch.open .batch-body{display:block}
table{width:100%;border-collapse:collapse;font-size:13px;min-width:720px}
th,td{text-align:left;padding:9px 12px;border-bottom:1px solid var(--line);white-space:nowrap}
th{color:var(--sub);font-weight:600;font-size:12px;background:rgba(127,140,170,.06)}
tr:last-child td{border-bottom:none}
.dir{font-weight:800}
.dir.win{color:var(--ok)}.dir.lose{color:#dc2626}.dir.draw{color:var(--warn)}
.stars{color:#f59e0b;font-size:12px}
.sec{font-size:19px;font-weight:800;margin:30px 0 14px;display:flex;align-items:center;gap:9px}
.sec:before{content:"";width:4px;height:18px;background:var(--brand);border-radius:2px}
.reports{display:grid;grid-template-columns:repeat(3,1fr);gap:12px}
.report{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px;box-shadow:var(--shadow);text-decoration:none;color:inherit;display:block;transition:transform .15s,border-color .15s}
.report:hover{transform:translateY(-2px);border-color:var(--brand)}
.bt-grid{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-bottom:16px}
.bt-kpi{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:15px 16px;box-shadow:var(--shadow)}
.bt-kpi .v{font-size:24px;font-weight:800;color:var(--brand)}
.bt-kpi .v.pos{color:var(--ok)}.bt-kpi .v.neg{color:#dc2626}
.bt-kpi .k{font-size:12px;color:var(--sub);margin-top:3px}
.bt-panel{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px;box-shadow:var(--shadow);margin-bottom:16px;overflow-x:auto}
.trend{display:flex;align-items:flex-end;gap:6px;height:150px;padding:8px 0 26px;position:relative;min-width:520px}
.trend .bar{flex:1;min-width:14px;background:linear-gradient(180deg,var(--brand2),var(--brand));border-radius:5px 5px 0 0;position:relative;transition:opacity .15s;cursor:default}
.trend .bar:hover{opacity:.75}
.trend .bar span{position:absolute;top:-18px;left:50%;transform:translateX(-50%);font-size:10px;color:var(--sub);white-space:nowrap}
.trend .bar em{position:absolute;bottom:-22px;left:50%;transform:translateX(-50%);font-size:9px;color:var(--sub);font-style:normal;white-space:nowrap}
.trend .axis{position:absolute;left:0;right:0;border-top:1px dashed var(--line)}
.bt-table{width:100%;min-width:560px}
.v2-grid{display:grid;grid-template-columns:repeat(2,1fr);gap:12px}
.v2-card{border:1px solid var(--line);border-radius:10px;padding:14px}
.v2-card h4{font-size:14px;margin-bottom:8px}
.v2-row{display:flex;justify-content:space-between;font-size:12px;padding:4px 0;border-bottom:1px dashed var(--line)}
.v2-row:last-child{border-bottom:none}
.v2-row b{color:var(--ink)}
.chip-ok{display:inline-block;font-size:10px;background:rgba(22,163,74,.12);color:var(--ok);border-radius:999px;padding:2px 8px;font-weight:700}
.chip-no{display:inline-block;font-size:10px;background:rgba(217,119,6,.12);color:var(--warn);border-radius:999px;padding:2px 8px;font-weight:700}
.report .r-t{font-weight:700;font-size:13.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.report .r-m{font-size:11.5px;color:var(--sub);margin-top:5px}
.empty{text-align:center;color:var(--sub);padding:40px;font-size:14px}
footer{text-align:center;color:var(--sub);font-size:12px;padding:24px 0 40px;border-top:1px solid var(--line)}
@media(max-width:760px){.cards{grid-template-columns:repeat(2,1fr)}.reports{grid-template-columns:1fr}h1{font-size:21px}}
'''
    (assets / 'style.css').write_text(css, encoding='utf-8')

    js = r'''(function(){
  var DATA=JSON.parse(document.getElementById('site-data').textContent);
  var batches=DATA.batches||[],reports=DATA.reports||[];
  function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,function(c){return{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]})}
  function dirCls(d){return d==='胜'?'win':d==='负'?'lose':d==='平'?'draw':''}
  function stars(c){return c&&c.indexOf('★')>=0?'<span class="stars">'+esc(c)+'</span>':esc(c||'')}
  function matchRows(list){
    return '<table><thead><tr><th>编号</th><th>联赛</th><th>对阵</th><th>时间</th><th>胜平负</th><th>赔率</th><th>信心</th><th>让球</th><th>比分TOP3</th><th>大小球</th></tr></thead><tbody>'+
      list.map(function(m){
        return '<tr><td>'+esc(m.no)+'</td><td>'+esc(m.league)+'</td><td><b>'+esc(m.home)+'</b> vs '+esc(m.away)+'</td><td>'+esc(m.time)+'</td>'+
          '<td><span class="dir '+dirCls(m.hadDir)+'">'+esc(m.hadDir||'-')+'</span></td><td>'+esc(m.hadOdds==null?'-':m.hadOdds)+'</td><td>'+stars(m.conf)+'</td>'+
          '<td>'+esc(m.hhadDir||'-')+'</td><td>'+esc((m.top3||[]).join(' / ')||'-')+'</td><td>'+esc(m.ou||'-')+'</td></tr>'
      }).join('')+'</tbody></table>'
  }
  function renderBatches(list){
    var box=document.getElementById('batches');
    if(!list.length){box.innerHTML='<div class="empty">没有匹配的预测记录</div>';return}
    box.innerHTML=list.map(function(b,i){
      var s=b.stats||{};
      return '<div class="batch'+(i===0?' open':'')+'"><div class="batch-head">'+
        '<span class="batch-title">'+esc(b.id)+'</span>'+
        '<span class="meta">'+esc(b.matchDate||b.savedAt)+'</span>'+
        '<span class="pill">'+s.count+' 场</span>'+
        '<span class="pill">'+s.leagues+' 联赛</span>'+
        (s.singles?'<span class="pill g">'+s.singles+' 单关</span>':'')+
        '<span class="chevron">▾</span></div>'+
        '<div class="batch-body">'+matchRows(b.matches||[])+'</div></div>'
    }).join('');
    Array.prototype.forEach.call(box.querySelectorAll('.batch-head'),function(h){
      h.addEventListener('click',function(){h.parentNode.classList.toggle('open')})
    })
  }
  function renderReports(list){
    var box=document.getElementById('reports');
    if(!list.length){box.innerHTML='<div class="empty">暂无报告</div>';return}
    box.innerHTML=list.map(function(r){
      return '<a class="report" href="'+encodeURI(r.url)+'" target="_blank" rel="noopener">'+
        '<div class="r-t">'+esc(r.title)+'</div>'+
        '<div class="r-m"><span class="pill">'+esc(r.category)+'</span> &nbsp;'+esc(r.mtime)+'</div></a>'
    }).join('')
  }
  function num(v,d){return v==null?'-':Number(v).toFixed(d==null?1:d)}
  function renderBacktest(bt){
    var box=document.getElementById('backtest');
    if(!bt||!bt.available){box.innerHTML='<div class="empty">暂无回测/验证数据</div>';return}
    var vs=bt.verify_summary||{}, html='';
    // KPI
    html+='<div class="bt-grid">'+
      '<div class="bt-kpi"><div class="v">'+num(vs.batches,0)+'</div><div class="k">验证批次</div></div>'+
      '<div class="bt-kpi"><div class="v">'+num(vs.matches,0)+'</div><div class="k">验证场次</div></div>'+
      '<div class="bt-kpi"><div class="v">'+num(vs.avg_rate)+'%</div><div class="k">平均胜平负命中率</div></div>'+
      '<div class="bt-kpi"><div class="v '+(vs.avg_roi>=0?'pos':'neg')+'">'+num(vs.avg_roi,1)+'%</div><div class="k">平均 ROI</div></div>'+
      '</div>';
    // 命中率趋势柱状图 (近 20 批)
    var trend=(bt.verify||[]).slice(0,20).reverse();
    if(trend.length){
      var max=Math.max.apply(null,trend.map(function(v){return v.had_rate||0}).concat([1]));
      html+='<div class="bt-panel"><div class="r-t" style="margin-bottom:10px">胜平负命中率趋势 (近 '+trend.length+' 批)</div><div class="trend">'+
        '<div class="axis" style="top:'+(150-150*0.6)+'px"></div>'+
        trend.map(function(v){
          var h=Math.max(3,Math.round((v.had_rate||0)/max*130));
          return '<div class="bar" style="height:'+h+'px" title="'+esc(v.date)+': '+num(v.had_rate)+'%">'+
            '<span>'+num(v.had_rate,0)+'</span><em>'+esc((v.date||'').slice(5))+'</em></div>'
        }).join('')+'</div></div>';
      // 明细表
      html+='<div class="bt-panel"><div class="r-t" style="margin-bottom:10px">验证明细</div><table class="bt-table"><thead><tr>'+
        '<th>验证日</th><th>场次</th><th>HAD命中</th><th>HHAD命中</th><th>ROI</th><th>RPS</th><th>主推命中</th></tr></thead><tbody>'+
        (bt.verify||[]).slice(0,20).map(function(v){
          return '<tr><td>'+esc(v.date)+'</td><td>'+v.has_pred+'</td><td>'+num(v.had_rate)+'%</td>'+
            '<td>'+num(v.hhad_rate)+'%</td><td>'+num(v.roi,1)+'%</td><td>'+num(v.rps,3)+'</td>'+
            '<td>'+num(v.primary_rate)+'%</td></tr>'
        }).join('')+'</tbody></table></div>';
    }
    // V2 影子回测
    if((bt.v2||[]).length){
      html+='<div class="r-t" style="margin:22px 0 10px">V2 时间外回测 (市场基线 vs 影子模型)</div><div class="v2-grid">'+
        bt.v2.map(function(v){
          var sc=v.scores||{}, row=function(k,label){
            var o=sc[k]; return o?'<div class="v2-row"><span>'+label+'</span><b>RPS '+num(o.rps,3)+' · LL '+num(o.logloss,3)+'</b></div>':''
          };
          return '<div class="v2-card"><h4>'+esc(v.market)+' <span class="'+(v.gate_passed?'chip-ok':'chip-no')+'">'+
            (v.gate_passed?'门控通过':'维持基线')+'</span></h4>'+
            '<div class="v2-row"><span>OOS 样本</span><b>'+fmtN(v.n)+'</b></div>'+
            row('market','市场基线')+row('model','影子模型')+row('blend','融合模型')+
            '<div style="font-size:11px;color:var(--sub);margin-top:8px">'+esc(v.verdict)+'</div></div>'
        }).join('')+'</div>';
    }
    // 复查四步
    if((bt.recheck||[]).length){
      html+='<div class="bt-panel" style="margin-top:16px"><div class="r-t" style="margin-bottom:8px">定期复查'+
        (bt.recheck_generated?' · '+esc(bt.recheck_generated):'')+'</div><div style="display:flex;gap:10px;flex-wrap:wrap">'+
        bt.recheck.map(function(r){
          return '<span class="'+(r.ok?'chip-ok':'chip-no')+'">'+esc(r.label)+'</span>'
        }).join('')+'</div></div>';
    }
    box.innerHTML=html
  }
  function fmtN(n){return (n||0).toLocaleString('zh-CN')}
  function apply(){
    var q=(document.getElementById('q').value||'').trim().toLowerCase();
    var league=document.getElementById('league').value;
    var filtered=batches.filter(function(b){
      if(league&&!(b.matches||[]).some(function(m){return m.league===league}))return false;
      if(!q)return true;
      return (b.id||'').toLowerCase().indexOf(q)>=0||(b.matches||[]).some(function(m){
        return [m.no,m.home,m.away,m.league].some(function(v){return (v||'').toLowerCase().indexOf(q)>=0})
      })
    });
    renderBatches(filtered);
    document.getElementById('shown').textContent='显示 '+filtered.length+' / '+batches.length+' 批次'
  }
  var leagues={};
  batches.forEach(function(b){(b.matches||[]).forEach(function(m){if(m.league)leagues[m.league]=1})});
  var sel=document.getElementById('league');
  Object.keys(leagues).sort().forEach(function(l){
    var o=document.createElement('option');o.value=l;o.textContent=l;sel.appendChild(o)
  });
  document.getElementById('q').addEventListener('input',apply);
  sel.addEventListener('change',apply);
  renderReports(reports);
  renderBacktest(DATA.backtest);
  apply();
  document.getElementById('gen-time').textContent=DATA.generatedAt||'';
})();
'''
    (assets / 'app.js').write_text(js, encoding='utf-8')


def render_index(out_dir, payload):
    """渲染首页, 数据以转义后的内联 JSON 提供 (兼容 file:// 预览)。"""
    raw = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
    # 防止数据中的 </script> 提前闭合内联脚本块
    raw = raw.replace('<', '\\u003c')
    total_matches = sum(b['stats']['count'] for b in payload['batches'])
    total_leagues = len({m['league'] for b in payload['batches'] for m in b['matches'] if m['league']})

    doc = f'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="description" content="竞彩足球预测数据与报告静态门户">
<title>{html.escape(payload['siteName'])}</title>
<link rel="stylesheet" href="assets/style.css">
</head>
<body>
<header><div class="wrap">
  <h1>⚽ {html.escape(payload['siteName'])}<span class="badge">STATIC PORTAL</span></h1>
  <div class="sub">预测数据 · 投注指南 · 验证报告 — 由 GitHub Actions 自动生成并发布</div>
</div></header>
<main class="wrap">
  <div class="cards">
    <div class="card"><div class="num">{len(payload['batches'])}</div><div class="lbl">预测批次</div></div>
    <div class="card"><div class="num">{total_matches}</div><div class="lbl">预测场次</div></div>
    <div class="card"><div class="num">{total_leagues}</div><div class="lbl">覆盖联赛</div></div>
    <div class="card"><div class="num">{len(payload['reports'])}</div><div class="lbl">分析报告</div></div>
  </div>

  <div class="sec">预测记录</div>
  <div class="toolbar">
    <input type="search" id="q" placeholder="搜索球队 / 联赛 / 场次编号…" aria-label="搜索">
    <select id="league" aria-label="联赛筛选"><option value="">全部联赛</option></select>
    <span class="hint" id="shown"></span>
  </div>
  <div id="batches"></div>

  <div class="sec">回测与验证</div>
  <div id="backtest"></div>

  <div class="sec">分析报告</div>
  <div class="reports" id="reports"></div>
</main>
<footer class="wrap">生成时间：<span id="gen-time"></span> · 全自动流水线更新 · 数据截至最近一次发布</footer>
<script type="application/json" id="site-data">{raw}</script>
<script src="assets/app.js"></script>
</body>
</html>
'''
    (out_dir / 'index.html').write_text(doc, encoding='utf-8')
    (out_dir / '404.html').write_text(
        '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta http-equiv="refresh" content="0;url=./"><title>404</title></head>'
        '<body><p>页面不存在，<a href="./">返回首页</a></p></body></html>',
        encoding='utf-8')
    (out_dir / '.nojekyll').write_text('', encoding='utf-8')


def build(out_dir):
    if out_dir.exists():
        shutil.rmtree(out_dir)
    (out_dir / 'reports').mkdir(parents=True, exist_ok=True)
    (out_dir / 'assets').mkdir(parents=True, exist_ok=True)

    batches = collect_predictions()
    reports = collect_reports(out_dir)
    backtest = collect_backtest()
    payload = {
        'siteName': '竞彩预测数据中心',
        'generatedAt': datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC'),
        'batches': batches,
        'reports': reports,
        'backtest': backtest,
    }
    write_assets(out_dir)
    render_index(out_dir, payload)
    return payload


def main(argv=None):
    parser = argparse.ArgumentParser(description='生成静态门户站点')
    parser.add_argument('--out', default=str(ROOT / 'site'), help='输出目录')
    args = parser.parse_args(argv)
    out_dir = Path(args.out).resolve()
    payload = build(out_dir)
    print(f'[build_site] 输出目录: {out_dir}')
    print(f'[build_site] 预测批次: {len(payload["batches"])}')
    print(f'[build_site] 分析报告: {len(payload["reports"])}')
    print('[build_site] 完成')
    return 0


if __name__ == '__main__':
    sys.exit(main())
