#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""构建静态门户站点 site/ — 供 GitHub Pages 自动部署。

纯标准库实现，无第三方依赖。扫描仓库内的预测 JSON 与 HTML 报告，生成带
搜索/筛选的单页门户。所有动态文本均做 HTML 转义，输入路径走白名单校验，
并做目录穿越防护；站点不引用任何外部脚本/字体，可离线预览。

核心布局: 每个「批次卡片」自包含该批次的全量预测结果与对应回测/验证明细
(逐场命中标记 + 批次命中率/ROI/RPS 摘要)，另有全局回测总览与报告区。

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

# 逐场验证明细快照: CI 无 regression.db 时用它构建卡片回测
VD_SNAPSHOT = PRED_DIR / 'verify_details_snapshot.json'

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


def _num(value, digits=4):
    """安全转 float (保留 digits 位), 失败返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return None


def _top3(value):
    """解析比分 TOP3: 兼容 '2-0:17.7 1-0:15.2 3-0:14.3' 字符串或列表。"""
    if isinstance(value, (list, tuple)):
        return [str(x).split(':')[0] for x in value[:3]]
    s = _text(value, 120)
    if not s:
        return []
    return [seg.split(':')[0] for seg in s.split() if seg][:3]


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


def collect_verify_details():
    """逐场验证明细: 从 regression.db.verify_history 导出, 无库时读快照。

    返回 {pred_file: {match_key: detail}}, 供批次卡片注入逐场命中结果。
    本地有库时原子写 verify_details_snapshot.json 供 CI 使用。
    """
    rows = []
    db_path = PRED_DIR / 'regression.db'
    cols = ('pred_file, match_key, verify_date, match_date, had_result, '
            'hhad_result, home_score, away_score, had_hit, hhad_hit, '
            'score_hit, roi_return, rps_score, guide_hit, primary_hit, '
            'goal_line, total_goals, pred_had_dir, pred_hhad_dir, '
            'pred_top3, pred_had_odds, pred_hhad_odds, home, away, league')
    if db_path.is_file():
        try:
            conn = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)
            conn.row_factory = sqlite3.Row
            try:
                for r in conn.execute(
                        f'SELECT {cols} FROM verify_history '
                        "WHERE pred_file IS NOT NULL AND pred_file != '无'").fetchall():
                    rows.append({
                        'pf': _text(r['pred_file'], 80),
                        'mk': _text(r['match_key'], 24),
                        'vd': _text(r['verify_date'], 16),
                        'md': _text(r['match_date'], 16),
                        'hadResult': _text(r['had_result'], 8),
                        'hhadResult': _text(r['hhad_result'], 12),
                        'hs': _num(r['home_score'], 0),
                        'as': _num(r['away_score'], 0),
                        'hadHit': _num(r['had_hit'], 0),
                        'hhadHit': _num(r['hhad_hit'], 0),
                        'scoreHit': _num(r['score_hit'], 0),
                        'roi': _num(r['roi_return'], 2),
                        'rps': _num(r['rps_score'], 4),
                        'guideHit': _num(r['guide_hit'], 0),
                        'primaryHit': _num(r['primary_hit'], 0),
                        'goalLine': _text(r['goal_line'], 12),
                        'tg': _num(r['total_goals'], 0),
                    })
            finally:
                conn.close()
        except sqlite3.Error:
            pass
        if rows:
            try:
                atomic_write_json(VD_SNAPSHOT, {
                    'generated_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                    'source': 'regression.db.verify_history',
                    'rows': rows,
                }, ensure_ascii=False)
            except OSError:
                pass
    if not rows and VD_SNAPSHOT.is_file():
        try:
            snap = json.loads(VD_SNAPSHOT.read_text(encoding='utf-8'))
            rows = [r for r in (snap.get('rows') or []) if isinstance(r, dict)]
        except (OSError, ValueError):
            pass

    by_file = {}
    for r in rows:
        if r.get('pf') and r.get('mk'):
            by_file.setdefault(r['pf'], {})[r['mk']] = r
    return by_file


def collect_predictions(vdetails):
    """提取每个预测批次的摘要、全量场次明细, 并注入逐场回测结果。"""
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

        vmap = vdetails.get(path.name, {})
        matches = []
        leagues = set()
        singles = 0
        dates = set()
        for key, info in meta.items():
            if not isinstance(info, dict):
                continue
            res = results.get(key) or {}
            had = res.get('HAD') or {}
            hhad = res.get('HHAD') or {}
            score = res.get('score') or {}
            goals = res.get('goals') or {}
            kelly = res.get('kelly') or {}
            dq = res.get('data_quality') or {}
            if info.get('betting_single'):
                singles += 1
            league = _text(info.get('league'), 40)
            if league:
                leagues.add(league)
            mdate = _text(info.get('match_date'), 20)
            if mdate:
                dates.add(mdate)
            # 逐场回测明细 (按 match_key = 场次编号关联)
            vd = vmap.get(_text(key, 24))
            verify = None
            if vd:
                verify = {k: vd.get(k) for k in (
                    'hadResult', 'hhadResult', 'hs', 'as', 'hadHit',
                    'hhadHit', 'scoreHit', 'roi', 'rps', 'guideHit',
                    'primaryHit', 'goalLine', 'tg', 'vd')}
            matches.append({
                'no': _text(key, 24),
                'league': league,
                'home': _text(info.get('home'), 40),
                'away': _text(info.get('away'), 40),
                'time': _text(info.get('match_time'), 12),
                'date': mdate,
                'hadDir': _text(had.get('dir'), 8),
                'hadOdds': had.get('odds') if isinstance(had.get('odds'), (int, float)) else None,
                'hadP': _text(had.get('p'), 24),
                'conf': _text(had.get('conf'), 12),
                'hhadDir': _text(hhad.get('dir'), 12),
                'hhadHandicap': _num(hhad.get('handicap'), 1),
                'hhadP': _text(hhad.get('p'), 24),
                'top3': _top3(score.get('top3')),
                'wdl': _text(score.get('wdl'), 24),
                'mainDir': _text(score.get('main_dir'), 8),
                'totalExpected': _num(goals.get('total_expected'), 1),
                'ou': _text(goals.get('over_under'), 16),
                'kellyEv': _num((kelly.get('HAD') or {}).get('ev'), 2),
                'agreement': _num(res.get('model_agreement'), 3),
                'difficulty': _num(res.get('difficulty'), 1),
                'dq': _text(dq.get('quality'), 8),
                'verify': verify,
            })
        matches.sort(key=lambda x: x['no'])
        saved = _text(data.get('saved_at'), 32)

        # 批次级回测聚合 (基于该批次有逐场验证的场次)
        vms = [mm['verify'] for mm in matches if mm['verify']]
        def _rate(field):
            vals = [v[field] for v in vms if v.get(field) is not None]
            return round(sum(1 for x in vals if x >= 1) / len(vals) * 100, 1) if vals else None
        rois = [v['roi'] for v in vms if v.get('roi') is not None]
        rpss = [v['rps'] for v in vms if v.get('rps') is not None]
        backtest = {
            'verified': len(vms),
            'total': len(matches),
            'hadRate': _rate('hadHit'),
            'hhadRate': _rate('hhadHit'),
            'scoreRate': _rate('scoreHit'),
            'avgRoi': round(sum(rois) / len(rois), 2) if rois else None,
            'avgRps': round(sum(rpss) / len(rpss), 4) if rpss else None,
            'hits': sum(1 for v in vms if (v.get('hadHit') or 0) >= 1),
        }
        batches.append({
            'id': m.group(1),
            'file': path.name,
            'savedAt': saved,
            'matchDate': matches[0]['date'] if matches else '',
            'dates': sorted(dates),
            'matches': matches,
            'stats': {
                'count': len(matches),
                'leagues': len(leagues),
                'singles': singles,
            },
            'backtest': backtest,
        })

    batches.sort(key=lambda b: (b['matchDate'], b['savedAt'], b['id']), reverse=True)
    return batches


def collect_backtest():
    """提取全局回测/验证结果: 验证统计趋势 + V2 影子回测 + 复查结论。"""
    result = {'verify': [], 'verify_summary': {}, 'v2': [], 'recheck': [],
              'available': False}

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
                seq += 1
                folder = f'{_slug(src.name, category, seq)[:-5]}_d'
                dest_dir = out_dir / 'reports' / folder
                try:
                    if dest_dir.exists():
                        shutil.rmtree(dest_dir)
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
:root{--bg:#eef2f9;--card:#fff;--ink:#17233d;--sub:#6b7a99;--line:#e6ecf6;--brand:#3b5bdb;--brand2:#0ea5e9;--hit:#e11d48;--miss:#0f9d58;--warn:#d97706;--chip:#f1f5fd;--shadow:0 2px 6px rgba(20,35,70,.05),0 14px 40px rgba(20,35,70,.06);--radius:16px}
@media(prefers-color-scheme:dark){:root{--bg:#0d1322;--card:#17203a;--ink:#e9eefc;--sub:#96a6c8;--line:#293657;--brand:#7c9bff;--brand2:#38bdf8;--hit:#fb7185;--miss:#34d399;--warn:#fbbf24;--chip:#202c4c;--shadow:0 2px 6px rgba(0,0,0,.3),0 14px 40px rgba(0,0,0,.28)}}
body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;background:var(--bg);color:var(--ink);line-height:1.6;-webkit-font-smoothing:antialiased}
.wrap{max-width:1240px;margin:0 auto;padding:0 22px}
header{background:linear-gradient(120deg,#3b5bdb,#0ea5e9 60%,#22d3ee);color:#fff;padding:30px 0 26px;box-shadow:var(--shadow);position:relative;overflow:hidden}
header:after{content:"";position:absolute;right:-60px;top:-80px;width:280px;height:280px;border-radius:50%;background:rgba(255,255,255,.09)}
h1{font-size:25px;font-weight:800;letter-spacing:.5px;display:flex;align-items:center;gap:10px}
.badge{display:inline-block;background:rgba(255,255,255,.2);border:1px solid rgba(255,255,255,.35);border-radius:999px;padding:3px 11px;font-size:11px;font-weight:700;vertical-align:middle}
.sub{opacity:.92;font-size:13px;margin-top:6px}
main{padding:24px 0 60px}
/* 概览 KPI */
.kpis{display:grid;grid-template-columns:repeat(6,1fr);gap:12px;margin-bottom:24px}
.kpi{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:15px 16px;box-shadow:var(--shadow)}
.kpi .v{font-size:25px;font-weight:800;color:var(--brand);line-height:1.2}
.kpi .v.red{color:var(--hit)}.kpi .v.green{color:var(--miss)}
.kpi .k{font-size:11.5px;color:var(--sub);margin-top:3px}
/* 分区标题 */
.sec{font-size:19px;font-weight:800;margin:32px 0 14px;display:flex;align-items:center;gap:9px;flex-wrap:wrap}
.sec:before{content:"";width:5px;height:19px;background:linear-gradient(var(--brand),var(--brand2));border-radius:3px}
.sec small{font-size:12px;font-weight:500;color:var(--sub)}
/* 工具条 */
.toolbar{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-bottom:16px}
input,select,button.btn{background:var(--card);color:var(--ink);border:1px solid var(--line);border-radius:10px;padding:9px 13px;font-size:13.5px;outline:none;font-family:inherit}
input:focus,select:focus{border-color:var(--brand)}
input[type=search]{flex:1;min-width:200px}
button.btn{cursor:pointer;transition:.15s}
button.btn:hover{border-color:var(--brand);color:var(--brand)}
button.btn.on{background:var(--brand);color:#fff;border-color:var(--brand)}
.hint{font-size:12px;color:var(--sub);margin-left:auto}
/* 卡片网格 */
.grid{display:grid;grid-template-columns:repeat(2,1fr);gap:16px}
.bcard{background:var(--card);border:1px solid var(--line);border-radius:var(--radius);box-shadow:var(--shadow);overflow:hidden;display:flex;flex-direction:column}
.bcard-head{padding:15px 17px;border-bottom:1px solid var(--line);background:linear-gradient(180deg,rgba(59,91,219,.045),transparent)}
.bcard-top{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.bcard-date{font-size:15px;font-weight:800;letter-spacing:.3px}
.bcard-id{font-size:11.5px;color:var(--sub);font-weight:600}
.pill{font-size:11px;background:var(--chip);color:var(--brand);border-radius:999px;padding:2px 9px;font-weight:700}
.pill.g{background:rgba(15,157,88,.12);color:var(--miss)}
.pill.o{background:rgba(217,119,6,.12);color:var(--warn)}
.pill.gray{background:var(--chip);color:var(--sub)}
.status{margin-left:auto;font-size:10.5px;font-weight:800;border-radius:999px;padding:3px 10px}
.status.done{background:rgba(225,29,72,.1);color:var(--hit)}
.status.wait{background:var(--chip);color:var(--sub)}
.bcard-meta{font-size:11.5px;color:var(--sub);margin-top:6px;display:flex;gap:14px;flex-wrap:wrap}
/* 回测摘要条 */
.bt-strip{display:grid;grid-template-columns:repeat(6,1fr);gap:1px;background:var(--line);border-bottom:1px solid var(--line)}
.bt-strip .cell{background:var(--card);padding:9px 6px;text-align:center}
.bt-strip .cell .v{font-size:15px;font-weight:800;line-height:1.25}
.bt-strip .cell .v.red{color:var(--hit)}.bt-strip .cell .v.green{color:var(--miss)}.bt-strip .cell .v.blue{color:var(--brand)}
.bt-strip .cell .k{font-size:10px;color:var(--sub);margin-top:1px}
.bt-empty{padding:11px 17px;font-size:12px;color:var(--sub);border-bottom:1px solid var(--line);background:var(--chip)}
/* 预测表 */
.tbl-wrap{overflow-x:auto;flex:1}
table{width:100%;border-collapse:collapse;font-size:12px;min-width:900px}
th,td{text-align:left;padding:8px 10px;border-bottom:1px solid var(--line);white-space:nowrap}
th{color:var(--sub);font-weight:700;font-size:10.5px;background:var(--chip);position:sticky;top:0;text-transform:uppercase;letter-spacing:.3px}
tr:last-child td{border-bottom:none}
tbody tr:hover{background:rgba(59,91,219,.03)}
.dir{font-weight:800}
.dir.win{color:var(--hit)}.dir.lose{color:var(--miss)}.dir.draw{color:var(--warn)}
.stars{color:#f59e0b;font-size:11px}
.mini{font-size:10px;color:var(--sub)}
.hit{color:var(--hit);font-weight:800}.miss{color:var(--miss);font-weight:800}.na{color:var(--sub)}
.score-real{font-weight:800;color:var(--ink)}
.verified-row{background:rgba(225,29,72,.028)}
.bcard-foot{padding:9px 17px;font-size:11px;color:var(--sub);border-top:1px solid var(--line);display:flex;gap:12px;flex-wrap:wrap}
.bcard-foot b{color:var(--ink)}
/* 全局回测 */
.bt-grid{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-bottom:16px}
.bt-kpi{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:15px 16px;box-shadow:var(--shadow)}
.bt-kpi .v{font-size:23px;font-weight:800;color:var(--brand)}
.bt-kpi .v.pos{color:var(--hit)}.bt-kpi .v.neg{color:var(--miss)}
.bt-kpi .k{font-size:12px;color:var(--sub);margin-top:3px}
.bt-panel{background:var(--card);border:1px solid var(--line);border-radius:var(--radius);padding:18px;box-shadow:var(--shadow);margin-bottom:16px;overflow-x:auto}
.trend{display:flex;align-items:flex-end;gap:6px;height:150px;padding:8px 0 26px;position:relative;min-width:520px}
.trend .bar{flex:1;min-width:14px;background:linear-gradient(180deg,var(--brand2),var(--brand));border-radius:5px 5px 0 0;position:relative;transition:opacity .15s}
.trend .bar:hover{opacity:.72}
.trend .bar span{position:absolute;top:-18px;left:50%;transform:translateX(-50%);font-size:10px;color:var(--sub);white-space:nowrap}
.trend .bar em{position:absolute;bottom:-22px;left:50%;transform:translateX(-50%);font-size:9px;color:var(--sub);font-style:normal;white-space:nowrap}
.trend .axis{position:absolute;left:0;right:0;border-top:1px dashed var(--line)}
.bt-table{width:100%;min-width:560px}
.v2-grid{display:grid;grid-template-columns:repeat(2,1fr);gap:12px}
.v2-card{border:1px solid var(--line);border-radius:10px;padding:14px}
.v2-card h4{font-size:14px;margin-bottom:8px}
.v2-row{display:flex;justify-content:space-between;font-size:12px;padding:4px 0;border-bottom:1px dashed var(--line)}
.v2-row:last-child{border-bottom:none}
.chip-ok{display:inline-block;font-size:10px;background:rgba(15,157,88,.12);color:var(--miss);border-radius:999px;padding:2px 8px;font-weight:700}
.chip-no{display:inline-block;font-size:10px;background:rgba(217,119,6,.12);color:var(--warn);border-radius:999px;padding:2px 8px;font-weight:700}
/* 报告 */
.reports{display:grid;grid-template-columns:repeat(3,1fr);gap:12px}
.report{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px;box-shadow:var(--shadow);text-decoration:none;color:inherit;display:block;transition:transform .15s,border-color .15s}
.report:hover{transform:translateY(-2px);border-color:var(--brand)}
.report .r-t{font-weight:700;font-size:13.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.report .r-m{font-size:11.5px;color:var(--sub);margin-top:5px}
.empty{text-align:center;color:var(--sub);padding:40px;font-size:14px}
.more{display:block;margin:20px auto 0;padding:10px 26px}
footer{text-align:center;color:var(--sub);font-size:12px;padding:24px 0 40px;border-top:1px solid var(--line)}
@media(max-width:1000px){.grid{grid-template-columns:1fr}.kpis{grid-template-columns:repeat(3,1fr)}}
@media(max-width:760px){.kpis{grid-template-columns:repeat(2,1fr)}.reports{grid-template-columns:1fr}h1{font-size:20px}.bt-grid{grid-template-columns:repeat(2,1fr)}.v2-grid{grid-template-columns:1fr}.bt-strip{grid-template-columns:repeat(3,1fr)}}
'''
    (assets / 'style.css').write_text(css, encoding='utf-8')

    js = r'''(function(){
  var DATA=JSON.parse(document.getElementById('site-data').textContent);
  var batches=DATA.batches||[],reports=DATA.reports||[];
  var PAGE=8,shownCount=PAGE;
  function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,function(c){return{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]})}
  function dirCls(d){return d==='胜'||d==='让胜'?'win':d==='负'||d==='让负'?'lose':d==='平'||d==='让平'?'draw':''}
  function stars(c){return c&&c.indexOf('★')>=0?'<span class="stars">'+esc(c)+'</span>':esc(c||'')}
  function num(v,d){return v==null?'-':Number(v).toFixed(d==null?1:d)}
  function hitMark(v){return v==null?'<span class="na">—</span>':(v>=1?'<span class="hit">✓</span>':'<span class="miss">✗</span>')}
  function fmtN(n){return (n||0).toLocaleString('zh-CN')}

  function matchRows(list){
    var head='<thead><tr><th>编号</th><th>联赛</th><th>对阵</th><th>胜平负</th><th>赔率</th><th>信心</th><th>概率</th><th>让球</th><th>比分TOP3</th><th>大小球</th><th>实际赛果</th><th>HAD</th><th>HHAD</th><th>比分</th><th>ROI</th></tr></thead>';
    var body=list.map(function(m){
      var v=m.verify||{};
      var real=(v.hs!=null&&v.as!=null)?'<span class="score-real">'+num(v.hs,0)+' : '+num(v.as,0)+'</span> <span class="mini">'+esc(v.hadResult||'')+'</span>':'<span class="na">—</span>';
      return '<tr'+(m.verify?' class="verified-row"':'')+'>'+
        '<td>'+esc(m.no)+'</td><td>'+esc(m.league)+'</td><td><b>'+esc(m.home)+'</b> vs '+esc(m.away)+'</td>'+
        '<td><span class="dir '+dirCls(m.hadDir)+'">'+esc(m.hadDir||'-')+'</span></td>'+
        '<td>'+esc(m.hadOdds==null?'-':m.hadOdds)+'</td><td>'+stars(m.conf)+'</td>'+
        '<td class="mini">'+esc(m.hadP||'-')+'</td>'+
        '<td>'+esc(m.hhadDir||'-')+(m.hhadHandicap!=null?' <span class="mini">'+num(m.hhadHandicap,1)+'</span>':'')+'</td>'+
        '<td>'+esc((m.top3||[]).join(' / ')||'-')+'</td><td>'+esc(m.ou||'-')+(m.totalExpected!=null?' <span class="mini">'+num(m.totalExpected,1)+'</span>':'')+'</td>'+
        '<td>'+real+'</td><td>'+hitMark(v.hadHit)+'</td><td>'+hitMark(v.hhadHit)+'</td><td>'+hitMark(v.scoreHit)+'</td>'+
        '<td>'+(v.roi==null?'<span class="na">—</span>':'<span class="'+(v.roi>=0?'hit':'miss')+'">'+num(v.roi,1)+'</span>')+'</td></tr>'
    }).join('');
    return '<table>'+head+'<tbody>'+body+'</tbody></table>'
  }

  function btStrip(bt){
    if(!bt||!bt.verified)return '<div class="bt-empty">该批次暂无逐场验证数据（赛果未回写 / 待验证）</div>';
    function cell(v,cls,k){return '<div class="cell"><div class="v '+cls+'">'+(v==null?'-':v)+'</div><div class="k">'+k+'</div></div>'}
    return '<div class="bt-strip">'+
      cell(bt.verified+'/'+bt.total,'blue','已验证场次')+
      cell(num(bt.hadRate)+'%','red','HAD命中率')+
      cell(num(bt.hhadRate)+'%','red','HHAD命中率')+
      cell(num(bt.scoreRate)+'%','red','比分命中率')+
      cell((bt.avgRoi==null?'-':(bt.avgRoi>=0?'+':'')+num(bt.avgRoi,1)+'%'),(bt.avgRoi!=null&&bt.avgRoi>=0?'red':'green'),'平均ROI')+
      cell(num(bt.avgRps,3),'blue','平均RPS')+'</div>'
  }

  function renderCard(b){
    var s=b.stats||{},bt=b.backtest||{};
    var done=bt.verified>0;
    var head='<div class="bcard-head"><div class="bcard-top">'+
      '<span class="bcard-date">'+esc(b.matchDate||b.id)+'</span>'+
      '<span class="bcard-id">批次 '+esc(b.id)+'</span>'+
      '<span class="pill">'+s.count+' 场</span>'+
      '<span class="pill">'+s.leagues+' 联赛</span>'+
      (s.singles?'<span class="pill g">'+s.singles+' 单关</span>':'')+
      '<span class="status '+(done?'done':'wait')+'">'+(done?'已回测 '+bt.verified+' 场':'待验证')+'</span></div>'+
      '<div class="bcard-meta"><span>预测文件 '+esc(b.file)+'</span>'+(b.savedAt?'<span>生成 '+esc(b.savedAt)+'</span>':'')+
      (done?'<span>命中 '+bt.hits+' 场</span>':'')+'</div></div>';
    var foot='<div class="bcard-foot"><span>每场含 <b>胜平负/让球/比分/大小球</b> 预测</span>'+
      '<span>回测列: <b>实际赛果 · HAD/HHAD/比分命中 · ROI</b></span></div>';
    return '<div class="bcard">'+head+btStrip(bt)+'<div class="tbl-wrap">'+matchRows(b.matches||[])+'</div>'+foot+'</div>'
  }

  function currentList(){
    var q=(document.getElementById('q').value||'').trim().toLowerCase();
    var league=document.getElementById('league').value;
    var st=document.getElementById('status').value;
    var order=document.getElementById('order').value;
    var arr=batches.filter(function(b){
      if(league&&!(b.matches||[]).some(function(m){return m.league===league}))return false;
      if(st==='done'&&!(b.backtest&&b.backtest.verified>0))return false;
      if(st==='wait'&&(b.backtest&&b.backtest.verified>0))return false;
      if(!q)return true;
      return (b.id||'').toLowerCase().indexOf(q)>=0||(b.matches||[]).some(function(m){
        return [m.no,m.home,m.away,m.league].some(function(v){return (v||'').toLowerCase().indexOf(q)>=0})
      })
    });
    // batches 已按 (matchDate,savedAt,id) 降序; sort 稳定 => 组内保持时间倒序
    if(order==='backtest'){
      arr=arr.slice().sort(function(a,b){
        return (b.backtest&&b.backtest.verified>0?1:0)-(a.backtest&&a.backtest.verified>0?1:0)
      })
    }
    return arr
  }
  function apply(reset){
    if(reset)shownCount=PAGE;
    var arr=currentList();
    var box=document.getElementById('batches');
    if(!arr.length){box.innerHTML='<div class="empty">没有匹配的批次卡片</div>'}
    else{box.innerHTML=arr.slice(0,shownCount).map(renderCard).join('')}
    var more=document.getElementById('more');
    if(more){more.style.display=shownCount<arr.length?'block':'none';more.textContent='加载更多 ('+Math.min(PAGE,arr.length-shownCount)+' / 剩余 '+(arr.length-shownCount)+')'}
    document.getElementById('shown').textContent='显示 '+Math.min(shownCount,arr.length)+' / '+arr.length+' 个批次卡片'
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
  function renderBacktest(bt){
    var box=document.getElementById('backtest');
    if(!bt||!bt.available){box.innerHTML='<div class="empty">暂无回测/验证数据</div>';return}
    var vs=bt.verify_summary||{}, h='';
    h+='<div class="bt-grid">'+
      '<div class="bt-kpi"><div class="v">'+num(vs.batches,0)+'</div><div class="k">验证批次</div></div>'+
      '<div class="bt-kpi"><div class="v">'+num(vs.matches,0)+'</div><div class="k">验证场次</div></div>'+
      '<div class="bt-kpi"><div class="v">'+num(vs.avg_rate)+'%</div><div class="k">平均胜平负命中率</div></div>'+
      '<div class="bt-kpi"><div class="v '+(vs.avg_roi>=0?'pos':'neg')+'">'+num(vs.avg_roi,1)+'%</div><div class="k">平均 ROI</div></div>'+
      '</div>';
    var trend=(bt.verify||[]).slice(0,20).reverse();
    if(trend.length){
      var max=Math.max.apply(null,trend.map(function(v){return v.had_rate||0}).concat([1]));
      h+='<div class="bt-panel"><div class="r-t" style="font-weight:700;margin-bottom:10px">胜平负命中率趋势 (近 '+trend.length+' 批)</div><div class="trend">'+
        '<div class="axis" style="top:'+(150-150*0.6)+'px"></div>'+
        trend.map(function(v){
          var hh=Math.max(3,Math.round((v.had_rate||0)/max*130));
          return '<div class="bar" style="height:'+hh+'px" title="'+esc(v.date)+': '+num(v.had_rate)+'%">'+
            '<span>'+num(v.had_rate,0)+'</span><em>'+esc((v.date||'').slice(5))+'</em></div>'
        }).join('')+'</div></div>';
      h+='<div class="bt-panel"><div class="r-t" style="font-weight:700;margin-bottom:10px">验证明细</div><table class="bt-table"><thead><tr>'+
        '<th>验证日</th><th>场次</th><th>HAD命中</th><th>HHAD命中</th><th>ROI</th><th>RPS</th><th>主推命中</th></tr></thead><tbody>'+
        (bt.verify||[]).slice(0,20).map(function(v){
          return '<tr><td>'+esc(v.date)+'</td><td>'+v.has_pred+'</td><td>'+num(v.had_rate)+'%</td>'+
            '<td>'+num(v.hhad_rate)+'%</td><td>'+num(v.roi,1)+'%</td><td>'+num(v.rps,3)+'</td>'+
            '<td>'+num(v.primary_rate)+'%</td></tr>'
        }).join('')+'</tbody></table></div>';
    }
    if((bt.v2||[]).length){
      h+='<div style="font-weight:700;font-size:14px;margin:22px 0 10px">V2 时间外回测 (市场基线 vs 影子模型)</div><div class="v2-grid">'+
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
    if((bt.recheck||[]).length){
      h+='<div class="bt-panel" style="margin-top:16px"><div class="r-t" style="font-weight:700;margin-bottom:8px">定期复查'+
        (bt.recheck_generated?' · '+esc(bt.recheck_generated):'')+'</div><div style="display:flex;gap:10px;flex-wrap:wrap">'+
        bt.recheck.map(function(r){
          return '<span class="'+(r.ok?'chip-ok':'chip-no')+'">'+esc(r.label)+'</span>'
        }).join('')+'</div></div>';
    }
    box.innerHTML=h
  }

  var leagues={};
  batches.forEach(function(b){(b.matches||[]).forEach(function(m){if(m.league)leagues[m.league]=1})});
  var sel=document.getElementById('league');
  Object.keys(leagues).sort().forEach(function(l){
    var o=document.createElement('option');o.value=l;o.textContent=l;sel.appendChild(o)
  });
  document.getElementById('q').addEventListener('input',function(){apply(true)});
  sel.addEventListener('change',function(){apply(true)});
  document.getElementById('status').addEventListener('change',function(){apply(true)});
  document.getElementById('order').addEventListener('change',function(){apply(true)});
  document.getElementById('more').addEventListener('click',function(){shownCount+=PAGE;apply(false)});
  renderReports(reports);
  renderBacktest(DATA.backtest);
  apply(true);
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
    verified_batches = sum(1 for b in payload['batches'] if b['backtest']['verified'] > 0)
    verified_matches = sum(b['backtest']['verified'] for b in payload['batches'])
    vs = payload['backtest'].get('verify_summary') or {}
    avg_rate = vs.get('avg_rate')
    avg_roi = vs.get('avg_roi')

    doc = f'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="description" content="竞彩足球预测数据与回测验证静态门户">
<title>{html.escape(payload['siteName'])}</title>
<link rel="stylesheet" href="assets/style.css">
</head>
<body>
<header><div class="wrap">
  <h1>⚽ {html.escape(payload['siteName'])}<span class="badge">PREDICTION + BACKTEST</span></h1>
  <div class="sub">每个批次卡片自包含全量预测结果与逐场回测验证 — 由 GitHub Actions 全自动生成发布</div>
</div></header>
<main class="wrap">
  <div class="kpis">
    <div class="kpi"><div class="v">{len(payload['batches'])}</div><div class="k">预测批次</div></div>
    <div class="kpi"><div class="v">{total_matches}</div><div class="k">预测场次</div></div>
    <div class="kpi"><div class="v">{total_leagues}</div><div class="k">覆盖联赛</div></div>
    <div class="kpi"><div class="v red">{verified_batches}</div><div class="k">已回测批次</div></div>
    <div class="kpi"><div class="v">{verified_matches}</div><div class="k">逐场验证</div></div>
    <div class="kpi"><div class="v {'red' if (avg_roi or 0) >= 0 else 'green'}">{(f'{avg_rate}%' if avg_rate is not None else '-')}</div><div class="k">平均 HAD 命中率</div></div>
  </div>

  <div class="sec">批次卡片 <small>预测结果 + 回测验证，逐场对照</small></div>
  <div class="toolbar">
    <input type="search" id="q" placeholder="搜索球队 / 联赛 / 场次编号 / 批次…" aria-label="搜索">
    <select id="league" aria-label="联赛筛选"><option value="">全部联赛</option></select>
    <select id="status" aria-label="回测状态"><option value="">全部状态</option><option value="done">仅已回测</option><option value="wait">仅待验证</option></select>
    <select id="order" aria-label="排序"><option value="backtest">已回测优先</option><option value="newest">最新日期优先</option></select>
    <span class="hint" id="shown"></span>
  </div>
  <div class="grid" id="batches"></div>
  <button class="btn more" id="more">加载更多</button>

  <div class="sec">全局回测与验证 <small>命中率趋势 · 验证明细 · V2 影子 · 定期复查</small></div>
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

    vdetails = collect_verify_details()
    batches = collect_predictions(vdetails)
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
    print(f'[build_site] 已回测批次: '
          f'{sum(1 for b in payload["batches"] if b["backtest"]["verified"] > 0)}')
    print(f'[build_site] 分析报告: {len(payload["reports"])}')
    print('[build_site] 完成')
    return 0


if __name__ == '__main__':
    sys.exit(main())
