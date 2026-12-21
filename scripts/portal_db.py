#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""统一门户数据库 (纯数据库设计) — 构建期单一数据源。

把原先散落在 pred_*.json、regression.db、各种快照 JSON 与 HTML/PDF 报告里的
数据, 全部汇入一个 SQLite 库 predictions/portal.db。门户构建 (build_site.py)
只读这个库, 不再扫描/复制任何 HTML、PDF 报告文件。

设计要点:
- 纯标准库 (sqlite3/json), 无第三方依赖, CI 现场可建库。
- 数据源均为已入库的结构化纯文本 (pred_*.json + *_snapshot.json +
  v2_backtest.json + recheck_report.json), 因此 CI 无 regression.db 也能建库。
- 本地有 regression.db 时, 先导出逐场/统计快照 (供 CI 与历史留存), 再建库。
- portal.db 是构建期产物, 受 .gitignore (predictions/*.db) 忽略, 不入库、
  不部署; 线上站点只含 index.html + assets, 数据以转义内联 JSON 嵌入。

用法:
    python scripts/portal_db.py --build            # 建/重建库
    python scripts/portal_db.py --stats            # 打印各表行数
    python scripts/portal_db.py --payload          # 输出页面 payload (JSON)
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from storage.json_store import atomic_write_json  # noqa: E402

PRED_DIR = ROOT / 'predictions'
DB_PATH = PRED_DIR / 'portal.db'
REGRESSION_DB = PRED_DIR / 'regression.db'
VD_SNAPSHOT = PRED_DIR / 'verify_details_snapshot.json'
VS_SNAPSHOT = PRED_DIR / 'verify_stats_snapshot.json'
V2_PATH = PRED_DIR / 'v2_backtest.json'
RECHECK_PATH = PRED_DIR / 'recheck_report.json'

PRED_FILE_RE = re.compile(r'^pred_([0-9A-Za-z_\u4e00-\u9fa5]+)\.json$')

SCHEMA = '''
CREATE TABLE IF NOT EXISTS meta(
  key TEXT PRIMARY KEY, value TEXT
);
CREATE TABLE IF NOT EXISTS batches(
  id TEXT PRIMARY KEY, file TEXT, saved_at TEXT, match_date TEXT, dates TEXT,
  n_matches INTEGER, n_leagues INTEGER, n_singles INTEGER
);
CREATE TABLE IF NOT EXISTS matches(
  batch_id TEXT NOT NULL, no TEXT NOT NULL, league TEXT, home TEXT, away TEXT,
  match_time TEXT, match_date TEXT,
  had_dir TEXT, had_odds REAL, had_p TEXT, conf TEXT,
  hhad_dir TEXT, hhad_handicap REAL, hhad_p TEXT,
  top3 TEXT, wdl TEXT, main_dir TEXT, total_expected REAL, ou TEXT,
  kelly_ev REAL, agreement REAL, difficulty REAL, dq TEXT,
  PRIMARY KEY(batch_id, no)
);
CREATE TABLE IF NOT EXISTS verify_detail(
  pred_file TEXT NOT NULL, match_key TEXT NOT NULL, verify_date TEXT, match_date TEXT,
  had_result TEXT, hhad_result TEXT, home_score REAL, away_score REAL,
  had_hit REAL, hhad_hit REAL, score_hit REAL, roi REAL, rps REAL,
  guide_hit REAL, primary_hit REAL, goal_line TEXT, total_goals REAL,
  PRIMARY KEY(pred_file, match_key)
);
CREATE TABLE IF NOT EXISTS verify_stats(
  verify_date TEXT PRIMARY KEY, total INTEGER, has_pred INTEGER,
  had_rate REAL, hhad_rate REAL, roi REAL, rps REAL,
  guide_rate REAL, primary_rate REAL, brier REAL
);
CREATE TABLE IF NOT EXISTS v2_backtest(
  market TEXT PRIMARY KEY, n INTEGER, verdict TEXT, gate_passed INTEGER, scores TEXT
);
CREATE TABLE IF NOT EXISTS recheck(
  label TEXT PRIMARY KEY, ok INTEGER, elapsed_s REAL
);
CREATE INDEX IF NOT EXISTS idx_matches_batch ON matches(batch_id);
CREATE INDEX IF NOT EXISTS idx_verify_pred ON verify_detail(pred_file);
'''


def _text(value, limit=200):
    if value is None:
        return ''
    return str(value).strip()[:limit]


def _num(value, digits=4):
    if value is None or isinstance(value, bool):
        return None
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return None


def _top3(value):
    if isinstance(value, (list, tuple)):
        return [str(x).split(':')[0] for x in value[:3]]
    s = _text(value, 120)
    if not s:
        return []
    return [seg.split(':')[0] for seg in s.split() if seg][:3]


def _load_json(path):
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


# ---------------------------------------------------------------------------
# 快照导出 (本地有 regression.db 时) / 读取 (CI 无库时)
# ---------------------------------------------------------------------------

def export_snapshots():
    """从 regression.db 导出逐场/统计快照; 无库时保持不变。"""
    if not REGRESSION_DB.is_file():
        return
    try:
        conn = sqlite3.connect(f'file:{REGRESSION_DB}?mode=ro', uri=True)
        conn.row_factory = sqlite3.Row
        try:
            vd = []
            for r in conn.execute(
                    'SELECT pred_file, match_key, verify_date, match_date, '
                    'had_result, hhad_result, home_score, away_score, had_hit, '
                    'hhad_hit, score_hit, roi_return, rps_score, guide_hit, '
                    'primary_hit, goal_line, total_goals FROM verify_history '
                    "WHERE pred_file IS NOT NULL AND pred_file != '无'"):
                vd.append({
                    'pf': _text(r['pred_file'], 80), 'mk': _text(r['match_key'], 24),
                    'vd': _text(r['verify_date'], 16), 'md': _text(r['match_date'], 16),
                    'hadResult': _text(r['had_result'], 8),
                    'hhadResult': _text(r['hhad_result'], 12),
                    'hs': _num(r['home_score'], 0), 'as': _num(r['away_score'], 0),
                    'hadHit': _num(r['had_hit'], 0), 'hhadHit': _num(r['hhad_hit'], 0),
                    'scoreHit': _num(r['score_hit'], 0), 'roi': _num(r['roi_return'], 2),
                    'rps': _num(r['rps_score'], 4), 'guideHit': _num(r['guide_hit'], 0),
                    'primaryHit': _num(r['primary_hit'], 0),
                    'goalLine': _text(r['goal_line'], 12), 'tg': _num(r['total_goals'], 0),
                })
            if vd:
                atomic_write_json(VD_SNAPSHOT, {
                    'generated_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                    'source': 'regression.db.verify_history', 'rows': vd,
                }, ensure_ascii=False)

            vs = []
            for r in conn.execute(
                    'SELECT verify_date, total, has_pred, had_rate, hhad_rate, '
                    'avg_roi, avg_rps, guide_rate, primary_rate, brier_score '
                    'FROM verify_stats WHERE has_pred > 0 '
                    'ORDER BY verify_date DESC LIMIT 40'):
                vs.append({
                    'date': _text(r['verify_date'], 16), 'total': int(r['total'] or 0),
                    'has_pred': int(r['has_pred'] or 0),
                    'had_rate': _num(r['had_rate'], 1), 'hhad_rate': _num(r['hhad_rate'], 1),
                    'roi': _num(r['avg_roi'], 2), 'rps': _num(r['avg_rps'], 4),
                    'guide_rate': _num(r['guide_rate'], 1),
                    'primary_rate': _num(r['primary_rate'], 1),
                    'brier': _num(r['brier_score'], 4),
                })
            if vs:
                atomic_write_json(VS_SNAPSHOT, {
                    'generated_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                    'source': 'regression.db.verify_stats', 'rows': vs,
                }, ensure_ascii=False)
        finally:
            conn.close()
    except sqlite3.Error:
        pass


def _snapshot_rows(path):
    data = _load_json(path)
    if not isinstance(data, dict):
        return []
    return [r for r in (data.get('rows') or []) if isinstance(r, dict)]


# ---------------------------------------------------------------------------
# 灌数
# ---------------------------------------------------------------------------

def _ingest_batches(conn):
    batch_rows, match_rows = [], []
    for path in sorted(PRED_DIR.glob('pred_*.json')):
        m = PRED_FILE_RE.match(path.name)
        if not m:
            continue
        data = _load_json(path)
        if not isinstance(data, dict):
            continue
        meta = data.get('meta') or {}
        results = data.get('results') or {}
        if not isinstance(meta, dict) or not isinstance(results, dict):
            continue
        leagues, singles, dates = set(), 0, set()
        n_for_batch = 0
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
            n_for_batch += 1
            match_rows.append((
                m.group(1), _text(key, 24), league, _text(info.get('home'), 40),
                _text(info.get('away'), 40), _text(info.get('match_time'), 12), mdate,
                _text(had.get('dir'), 8),
                had.get('odds') if isinstance(had.get('odds'), (int, float)) else None,
                _text(had.get('p'), 24), _text(had.get('conf'), 12),
                _text(hhad.get('dir'), 12), _num(hhad.get('handicap'), 1),
                _text(hhad.get('p'), 24), json.dumps(_top3(score.get('top3')), ensure_ascii=False),
                _text(score.get('wdl'), 24), _text(score.get('main_dir'), 8),
                _num(goals.get('total_expected'), 1), _text(goals.get('over_under'), 16),
                _num((kelly.get('HAD') or {}).get('ev'), 2),
                _num(res.get('model_agreement'), 3), _num(res.get('difficulty'), 1),
                _text(dq.get('quality'), 8),
            ))
        mdates = sorted(dates)
        batch_rows.append((
            m.group(1), path.name, _text(data.get('saved_at'), 32),
            mdates[0] if mdates else '', json.dumps(mdates, ensure_ascii=False),
            n_for_batch, len(leagues), singles,
        ))
    conn.executemany(
        'INSERT OR REPLACE INTO batches(id,file,saved_at,match_date,dates,'
        'n_matches,n_leagues,n_singles) VALUES(?,?,?,?,?,?,?,?)', batch_rows)
    conn.executemany(
        'INSERT OR REPLACE INTO matches(batch_id,no,league,home,away,match_time,'
        'match_date,had_dir,had_odds,had_p,conf,hhad_dir,hhad_handicap,hhad_p,'
        'top3,wdl,main_dir,total_expected,ou,kelly_ev,agreement,difficulty,dq) '
        'VALUES(' + ','.join(['?'] * 23) + ')', match_rows)
    return len(batch_rows), len(match_rows)


def _ingest_verify_detail(conn):
    rows = []
    for r in _snapshot_rows(VD_SNAPSHOT):
        if not (r.get('pf') and r.get('mk')):
            continue
        rows.append((
            r['pf'], r['mk'], r.get('vd'), r.get('md'), r.get('hadResult'),
            r.get('hhadResult'), r.get('hs'), r.get('as'), r.get('hadHit'),
            r.get('hhadHit'), r.get('scoreHit'), r.get('roi'), r.get('rps'),
            r.get('guideHit'), r.get('primaryHit'), r.get('goalLine'), r.get('tg'),
        ))
    conn.executemany(
        'INSERT OR REPLACE INTO verify_detail(pred_file,match_key,verify_date,'
        'match_date,had_result,hhad_result,home_score,away_score,had_hit,hhad_hit,'
        'score_hit,roi,rps,guide_hit,primary_hit,goal_line,total_goals) '
        'VALUES(' + ','.join(['?'] * 17) + ')', rows)
    return len(rows)


def _ingest_verify_stats(conn):
    rows = []
    for r in _snapshot_rows(VS_SNAPSHOT):
        if not r.get('date'):
            continue
        rows.append((r['date'], r.get('total'), r.get('has_pred'), r.get('had_rate'),
                     r.get('hhad_rate'), r.get('roi'), r.get('rps'),
                     r.get('guide_rate'), r.get('primary_rate'), r.get('brier')))
    conn.executemany(
        'INSERT OR REPLACE INTO verify_stats(verify_date,total,has_pred,had_rate,'
        'hhad_rate,roi,rps,guide_rate,primary_rate,brier) '
        'VALUES(' + ','.join(['?'] * 10) + ')', rows)
    return len(rows)


def _ingest_v2(conn):
    data = _load_json(V2_PATH)
    rows = []
    if isinstance(data, dict):
        for res in (data.get('results') or [])[:6]:
            if not isinstance(res, dict):
                continue
            score_map = {}
            for name, payload in (res.get('scores') or {}).items():
                if isinstance(payload, dict):
                    score_map[name] = {
                        'logloss': _num(payload.get('logloss')),
                        'rps': _num(payload.get('rps')),
                        'accuracy': _num(payload.get('accuracy')),
                    }
            rows.append((_text(res.get('market'), 8), int(res.get('n') or 0),
                         _text(res.get('verdict'), 200),
                         1 if res.get('historical_gate_passed') else 0,
                         json.dumps(score_map, ensure_ascii=False)))
    conn.executemany(
        'INSERT OR REPLACE INTO v2_backtest(market,n,verdict,gate_passed,scores) '
        'VALUES(?,?,?,?,?)', rows)
    return len(rows)


def _ingest_recheck(conn):
    data = _load_json(RECHECK_PATH)
    labels = {'trap_stats': '陷阱实测', 'shadow_ab': '影子评估',
              'selection': '选场口径', 'calibration': '概率校准'}
    rows, generated = [], ''
    if isinstance(data, dict):
        generated = _text(data.get('generated_at'), 24)
        for key, payload in (data.get('steps') or {}).items():
            if isinstance(payload, dict):
                rows.append((labels.get(key, key), 1 if payload.get('ok') else 0,
                             _num(payload.get('elapsed_s'))))
    conn.executemany('INSERT OR REPLACE INTO recheck(label,ok,elapsed_s) VALUES(?,?,?)', rows)
    if generated:
        conn.execute('INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)',
                     ('recheck_generated', generated))
    return len(rows)


def build(db_path=None, export=True):
    """从结构化源 (重) 建统一门户库, 返回统计 dict。"""
    db_path = Path(db_path) if db_path else DB_PATH
    if export:
        export_snapshots()  # 本地有库时刷新快照, CI 无库则跳过
    if db_path.exists():
        db_path.unlink()
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(SCHEMA)
        _ingest_batches(conn)
        stats = {
            'batches': conn.execute('SELECT count(*) FROM batches').fetchone()[0],
            'matches': conn.execute('SELECT count(*) FROM matches').fetchone()[0],
            'verify_detail': _ingest_verify_detail(conn),
            'verify_stats': _ingest_verify_stats(conn),
            'v2': _ingest_v2(conn),
            'recheck': _ingest_recheck(conn),
        }
        conn.execute('INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)',
                     ('built_at', datetime.now(timezone.utc).isoformat(timespec='seconds')))
        conn.execute('INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)',
                     ('schema_version', '1'))
        conn.commit()
    finally:
        conn.close()
    return stats


def ensure(db_path=None):
    """确保库存在; 不存在则现场建库。"""
    db_path = Path(db_path) if db_path else DB_PATH
    if not db_path.is_file():
        return build(db_path)
    return None


# ---------------------------------------------------------------------------
# 读库 → 页面 payload (前端结构兼容既有 app.js)
# ---------------------------------------------------------------------------

def _rows(conn, sql, args=()):
    conn.row_factory = sqlite3.Row
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


def read_payload(db_path=None):
    """从统一库读出构建页面所需的全部数据。"""
    db_path = Path(db_path) if db_path else DB_PATH
    ensure(db_path)
    conn = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)
    try:
        conn.row_factory = sqlite3.Row
        vd = {}
        for r in conn.execute('SELECT * FROM verify_detail'):
            vd.setdefault(r['pred_file'], {})[r['match_key']] = dict(r)

        batches = []
        for b in conn.execute('SELECT * FROM batches ORDER BY match_date DESC, saved_at DESC, id DESC'):
            ms = []
            for m in conn.execute('SELECT * FROM matches WHERE batch_id=? ORDER BY no', (b['id'],)):
                v = vd.get(b['file'], {}).get(m['no'])
                verify = None
                if v:
                    verify = {
                        'hadResult': v['had_result'], 'hhadResult': v['hhad_result'],
                        'hs': v['home_score'], 'as': v['away_score'],
                        'hadHit': v['had_hit'], 'hhadHit': v['hhad_hit'],
                        'scoreHit': v['score_hit'], 'roi': v['roi'], 'rps': v['rps'],
                        'guideHit': v['guide_hit'], 'primaryHit': v['primary_hit'],
                        'goalLine': v['goal_line'], 'tg': v['total_goals'],
                        'vd': v['verify_date'],
                    }
                try:
                    top3 = json.loads(m['top3']) if m['top3'] else []
                except (ValueError, TypeError):
                    top3 = []
                ms.append({
                    'no': m['no'], 'league': m['league'], 'home': m['home'],
                    'away': m['away'], 'time': m['match_time'], 'date': m['match_date'],
                    'hadDir': m['had_dir'], 'hadOdds': m['had_odds'],
                    'hadP': m['had_p'], 'conf': m['conf'],
                    'hhadDir': m['hhad_dir'], 'hhadHandicap': m['hhad_handicap'],
                    'hhadP': m['hhad_p'], 'top3': top3, 'wdl': m['wdl'],
                    'mainDir': m['main_dir'], 'totalExpected': m['total_expected'],
                    'ou': m['ou'], 'kellyEv': m['kelly_ev'],
                    'agreement': m['agreement'], 'difficulty': m['difficulty'],
                    'dq': m['dq'], 'verify': verify,
                })
            vms = [x['verify'] for x in ms if x['verify']]
            def _rate(field):
                vals = [v[field] for v in vms if v.get(field) is not None]
                return round(sum(1 for x in vals if x >= 1) / len(vals) * 100, 1) if vals else None
            rois = [v['roi'] for v in vms if v.get('roi') is not None]
            rpss = [v['rps'] for v in vms if v.get('rps') is not None]
            backtest = {
                'verified': len(vms), 'total': len(ms),
                'hadRate': _rate('hadHit'), 'hhadRate': _rate('hhadHit'),
                'scoreRate': _rate('scoreHit'),
                'avgRoi': round(sum(rois) / len(rois), 2) if rois else None,
                'avgRps': round(sum(rpss) / len(rpss), 4) if rpss else None,
                'hits': sum(1 for v in vms if (v.get('hadHit') or 0) >= 1),
            }
            try:
                dates = json.loads(b['dates']) if b['dates'] else []
            except (ValueError, TypeError):
                dates = []
            batches.append({
                'id': b['id'], 'file': b['file'], 'savedAt': b['saved_at'],
                'matchDate': b['match_date'], 'dates': dates, 'matches': ms,
                'stats': {'count': b['n_matches'], 'leagues': b['n_leagues'],
                          'singles': b['n_singles']},
                'backtest': backtest,
            })

        verify = []
        for r in conn.execute('SELECT * FROM verify_stats ORDER BY verify_date DESC'):
            verify.append({
                'date': r['verify_date'], 'total': r['total'], 'has_pred': r['has_pred'],
                'had_rate': r['had_rate'], 'hhad_rate': r['hhad_rate'], 'roi': r['roi'],
                'rps': r['rps'], 'guide_rate': r['guide_rate'],
                'primary_rate': r['primary_rate'], 'brier': r['brier'],
            })
        rates = [v['had_rate'] for v in verify if v['had_rate'] is not None]
        rois = [v['roi'] for v in verify if v['roi'] is not None]
        verify_summary = {
            'batches': len(verify),
            'matches': sum(v['has_pred'] for v in verify),
            'avg_rate': round(sum(rates) / len(rates), 1) if rates else None,
            'best_rate': max(rates) if rates else None,
            'avg_roi': round(sum(rois) / len(rois), 2) if rois else None,
        }
        v2 = []
        for r in conn.execute('SELECT * FROM v2_backtest'):
            try:
                scores = json.loads(r['scores']) if r['scores'] else {}
            except (ValueError, TypeError):
                scores = {}
            v2.append({'market': r['market'], 'n': r['n'], 'verdict': r['verdict'],
                       'gate_passed': bool(r['gate_passed']), 'scores': scores})
        recheck = [{'label': r['label'], 'ok': bool(r['ok']), 'elapsed_s': r['elapsed_s']}
                   for r in conn.execute('SELECT * FROM recheck')]
        meta = {r['key']: r['value'] for r in conn.execute('SELECT * FROM meta')}
        table_counts = {
            t: conn.execute(f'SELECT count(*) FROM {t}').fetchone()[0]
            for t in ('batches', 'matches', 'verify_detail', 'verify_stats',
                      'v2_backtest', 'recheck')
        }
    finally:
        conn.close()

    backtest_global = {
        'verify': verify, 'verify_summary': verify_summary, 'v2': v2,
        'recheck': recheck, 'recheck_generated': meta.get('recheck_generated'),
        'available': bool(verify or v2 or recheck),
    }
    return {
        'batches': batches,
        'backtest': backtest_global,
        'db': {'tables': table_counts, 'built_at': meta.get('built_at'),
               'schema_version': meta.get('schema_version'), 'name': 'portal.db'},
    }


def main(argv=None):
    p = argparse.ArgumentParser(description='统一门户数据库')
    p.add_argument('--build', action='store_true', help='(重)建库')
    p.add_argument('--stats', action='store_true', help='打印各表行数')
    p.add_argument('--payload', action='store_true', help='输出页面 payload JSON')
    p.add_argument('--db', help='自定义库路径')
    args = p.parse_args(argv)
    db = args.db or str(DB_PATH)
    if args.build:
        s = build(db)
        print('[portal_db] 建库完成:', json.dumps(s, ensure_ascii=False))
    if args.stats:
        ensure(db)
        c = sqlite3.connect(f'file:{db}?mode=ro', uri=True)
        for t in ('batches', 'matches', 'verify_detail', 'verify_stats', 'v2_backtest', 'recheck'):
            print(f'  {t}: {c.execute(f"SELECT count(*) FROM {t}").fetchone()[0]}')
        c.close()
    if args.payload:
        print(json.dumps(read_payload(db), ensure_ascii=False))
    if not (args.build or args.stats or args.payload):
        p.print_help()
    return 0


if __name__ == '__main__':
    sys.exit(main())
