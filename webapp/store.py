"""webapp.store — 只读扫描: 预测文件 / 产物 / 数据库 / 标定文件

所有文件访问都经过白名单根目录检查 (outputs、predictions、baseline),
路径一律 resolve() 后校验, 拒绝 ../ 穿越与符号链接逃逸。
根目录与数据路径统一取自集中式布局注册表 storage.layout (统一存储基础)。
"""
import json
import re
import sqlite3
import sys
import threading
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from storage.layout import get_layout

CODE_ROOT = Path(__file__).resolve().parent.parent
LAYOUT = get_layout()
ROOT = LAYOUT.root
PRED_DIR = LAYOUT.predictions
OUT_DIR = LAYOUT.outputs
STATIC_DIR = Path(__file__).resolve().parent / 'static'

ALLOWED_ROOTS = (OUT_DIR, PRED_DIR, LAYOUT.baseline)
TEXT_EXT = {'.json', '.md', '.txt', '.log', '.csv', '.html', '.htm', '.yaml', '.yml'}
BINARY_EXT = {'.pdf', '.png', '.jpg', '.jpeg', '.svg'}

OUTPUT_KINDS = {
    'pred_pdf': ('pred_pdf', '预测 PDF'),
    'verify': ('verify', '验证报告'),
    'bet_guide': ('bet_guide', '投注指南'),
    'v2': ('v2', 'V2 影子报告'),
}

PRED_FILE_RE = re.compile(r'^pred_[0-9A-Za-z_\u4e00-\u9fa5]+\.json$')

_cache_lock = threading.Lock()
_pred_cache = {}  # name -> (mtime_ns, size, summary)


def _rel_url(path):
    rel = Path(path).resolve().relative_to(ROOT)
    return '/' + quote(rel.as_posix())


def resolve_artifact(rel_path):
    """把相对路径解析为白名单根目录内的真实文件; 越界/不存在/类型拒绝"""
    if not rel_path or not isinstance(rel_path, str):
        raise FileNotFoundError('缺少文件路径')
    candidate = (ROOT / rel_path).resolve()
    if not any(candidate == root.resolve() or root.resolve() in candidate.parents
               for root in ALLOWED_ROOTS):
        raise PermissionError('路径不在允许的目录内')
    if candidate.suffix.lower() not in TEXT_EXT | BINARY_EXT:
        raise PermissionError('不允许访问该文件类型')
    if not candidate.is_file():
        raise FileNotFoundError('文件不存在')
    return candidate


def _mtime(path):
    return datetime.fromtimestamp(path.stat().st_mtime).strftime('%Y-%m-%d %H:%M')


def _summarize_pred(path):
    stat = path.stat()
    key = (stat.st_mtime_ns, stat.st_size)
    with _cache_lock:
        cached = _pred_cache.get(path.name)
        if cached and cached[0] == key[0] and cached[1] == key[1]:
            return cached[2]
    data = {}
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    results = data.get('results') or {}
    meta = data.get('meta') or {}
    keys = list(results.keys())
    leagues = sorted({(meta.get(k) or {}).get('league') for k in keys} - {None, ''})
    weekdays = sorted({(meta.get(k) or {}).get('weekday') for k in keys} - {None, ''})
    summary = {
        'file': path.name,
        'size': stat.st_size,
        'mtime': _mtime(path),
        'saved_at': data.get('saved_at'),
        'engine_version': data.get('engine_version'),
        'n_matches': len(results),
        'keys': keys[:8],
        'leagues': leagues[:8],
        'weekdays': weekdays,
    }
    with _cache_lock:
        _pred_cache[path.name] = (key[0], key[1], summary)
    return summary


def list_predictions(limit=40):
    files = [p for p in PRED_DIR.glob('pred_*.json') if p.is_file()]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    out = []
    for path in files[:limit]:
        try:
            out.append(_summarize_pred(path))
        except OSError:
            continue
    return out


def list_outputs(kind):
    mapping = OUTPUT_KINDS.get(kind)
    if mapping is None:
        raise KeyError('未知产物类型')
    folder = OUT_DIR / mapping[0]
    if not folder.is_dir():
        return []
    files = [p for p in folder.iterdir() if p.is_file()]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    out = []
    for path in files[:200]:
        out.append({
            'name': path.name, 'size': path.stat().st_size, 'mtime': _mtime(path),
            'url': _rel_url(path),
            'viewable': path.suffix.lower() in ('.html', '.htm'),
        })
    return out


def artifact_text(rel_path, max_bytes=2_000_000):
    path = resolve_artifact(rel_path)
    if path.suffix.lower() not in TEXT_EXT:
        raise PermissionError('该文件不是文本文件')
    if path.stat().st_size > max_bytes:
        raise PermissionError('文件过大, 请直接下载查看')
    with open(path, 'r', encoding='utf-8', errors='replace') as f:
        return f.read(max_bytes)


def prediction_text(name):
    if not PRED_FILE_RE.match(name or ''):
        raise PermissionError('预测文件名不合法')
    return artifact_text(f'predictions/{name}')


DATA_FILES = [
    'advanced_calibration.json', 'model_upgrades_params.json', 'model_calibration.json',
    'team_names_db.json', 'drift_state.json', 'skill_state.json',
    'league_calibration.json', 'memory_store.json', 'first_leg_scores.json',
    'sporttery_pools_calibration.json', 'odds_change_analysis_calibration.json',
    'odds_movement_calibration.json', 'prob_state_latest.json',
    'v2_backtest.json', 'recheck_report.json', 'trap_stats.json', 'storage_health.json',
    'storage_migration.json',
]


def list_data_files():
    out = []
    for name in DATA_FILES:
        path = PRED_DIR / name
        if not path.is_file():
            continue
        out.append({'name': name, 'size': path.stat().st_size, 'mtime': _mtime(path),
                    'url': _rel_url(path)})
    # 其余校准类 JSON (不含预测文件)
    known = set(DATA_FILES)
    for path in sorted(PRED_DIR.glob('*.json')):
        name = path.name
        if name in known or name.startswith(('pred_', 'prob_state_')):
            continue
        if 'calib' in name or name.endswith('_state.json'):
            out.append({'name': name, 'size': path.stat().st_size, 'mtime': _mtime(path),
                        'url': _rel_url(path)})
    out.sort(key=lambda x: x['name'])
    return out


def _table_counts(conn, limit=40):
    try:
        names = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    except sqlite3.Error:
        return []
    rows = []
    for name in names[:limit]:
        try:
            count = conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
        except sqlite3.Error:
            count = None
        rows.append({'name': name, 'rows': count})
    return rows


def _db_file_overview(path, label, known):
    if not path.is_file():
        return {'label': label, 'path': str(path.relative_to(ROOT)), 'exists': False}
    info = {'label': label, 'path': str(path.relative_to(ROOT)), 'exists': True,
            'size': path.stat().st_size, 'mtime': _mtime(path), 'tables': []}
    try:
        conn = sqlite3.connect(f'file:{path}?mode=ro', uri=True)
        conn.row_factory = sqlite3.Row
        try:
            counts = {row['name']: row['rows'] for row in _table_counts(conn)}
            info['tables'] = [{'name': n, 'rows': counts.get(n)}
                              for n in known if n in counts]
            info['other_tables'] = len(counts)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        info['error'] = str(exc)[:120]
    return info


def db_overview():
    reg = _db_file_overview(
        PRED_DIR / 'regression.db', '回归验证库',
        ['verify_history', 'verify_stats', 'sim_bets'])
    snap = _db_file_overview(
        PRED_DIR / 'pred_snapshots.db', '预测快照库', ['pred_snapshots'])
    hhad = _db_file_overview(
        PRED_DIR / 'hhad_backtest.db', '让球回测库', ['hhad_snapshots'])
    hist = _db_file_overview(
        PRED_DIR / 'historical_odds.db', '历史赔率/数据源',
        ['historical_matches', 'understat_matches', 'team_xg', 'odds_change_history'])
    reg['latest_verify'] = None
    reg['sim_status'] = {}
    path = PRED_DIR / 'regression.db'
    if path.is_file():
        try:
            conn = sqlite3.connect(f'file:{path}?mode=ro', uri=True)
            try:
                row = conn.execute(
                    'SELECT verify_date, run_id FROM verify_stats '
                    'ORDER BY verify_date DESC LIMIT 1').fetchone()
                if row:
                    # 同一日期重跑会累积历史行; 按最新 run_id 统计本批场次
                    if row[1]:
                        n = conn.execute(
                            'SELECT COUNT(*) FROM verify_history WHERE verify_date=? AND run_id=?',
                            (row[0], row[1])).fetchone()[0]
                    else:
                        n = conn.execute(
                            'SELECT COUNT(*) FROM verify_history WHERE verify_date=?',
                            (row[0],)).fetchone()[0]
                    reg['latest_verify'] = {'date': row[0], 'matches': n}
                try:
                    sim_rows = conn.execute(
                        'SELECT status, COUNT(*) FROM sim_bets '
                        'WHERE COALESCE(legacy,0)=0 GROUP BY status').fetchall()
                    reg['sim_legacy'] = conn.execute(
                        'SELECT COUNT(*) FROM sim_bets WHERE legacy=1').fetchone()[0]
                except sqlite3.Error:
                    # 旧库尚无 legacy 列
                    sim_rows = conn.execute(
                        'SELECT status, COUNT(*) FROM sim_bets GROUP BY status').fetchall()
                    reg['sim_legacy'] = 0
                for status, count in sim_rows:
                    reg['sim_status'][status] = count
            finally:
                conn.close()
        except sqlite3.Error:
            pass
    return {'regression': reg, 'snapshots': snap, 'hhad': hhad, 'historical': hist}


def _engine_stamp():
    """预测相关引擎文件的最新修改时间, 用于标记过期预测。"""
    paths = [CODE_ROOT / 'v215_e2e.py', CODE_ROOT / 'msn_simulator.py']
    paths += list((CODE_ROOT / 'engine').glob('*.py'))
    stamp = 0
    changed = []
    for path in paths:
        if not path.is_file():
            continue
        ns = path.stat().st_mtime_ns
        if ns > stamp:
            stamp = ns
            changed = [path.name]
        elif ns == stamp:
            changed.append(path.name)
    txt = (datetime.fromtimestamp(stamp / 1e9).strftime('%Y-%m-%d %H:%M')
           if stamp else None)
    return stamp, txt


def overview(engine_version, jobs):
    counts = {
        'predictions': len(list(PRED_DIR.glob('pred_*.json'))),
        'pred_pdf': len(list((OUT_DIR / 'pred_pdf').glob('*.pdf')))
        if (OUT_DIR / 'pred_pdf').is_dir() else 0,
        'verify': len(list((OUT_DIR / 'verify').glob('*')))
        if (OUT_DIR / 'verify').is_dir() else 0,
        'bet_guide': len(list((OUT_DIR / 'bet_guide').glob('*.html')))
        if (OUT_DIR / 'bet_guide').is_dir() else 0,
        'v2': len(list((OUT_DIR / 'v2').glob('*.html')))
        if (OUT_DIR / 'v2').is_dir() else 0,
        'backups': len(list((PRED_DIR / 'backups').glob('regression_*.db')))
        if (PRED_DIR / 'backups').is_dir() else 0,
    }
    latest = {}
    for kind, (folder, _label) in OUTPUT_KINDS.items():
        files = list_outputs(kind)
        latest[kind] = files[:5]
    preds = list_predictions(8)
    engine_ns, engine_mtime = _engine_stamp()
    stale = []
    for item in preds:
        try:
            item['stale'] = (PRED_DIR / item['file']).stat().st_mtime_ns < engine_ns
        except OSError:
            item['stale'] = False
        if item['stale']:
            stale.append(item['file'])
    freshness = {
        'engine_mtime': engine_mtime,
        'stale_count': len(stale),
        'stale_files': stale[:5],
        'hint': (f'引擎于 {engine_mtime} 更新后未重跑: ' + '、'.join(stale[:3])
                 if stale else None),
    }
    return {
        'engine_version': engine_version,
        'workspace': str(ROOT),
        'python': sys.version.split()[0],
        'counts': counts,
        'latest': latest,
        'predictions': preds,
        'prediction_freshness': freshness,
        'db': db_overview(),
        'jobs': jobs,
        'server_time': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
    }


def backup_database():
    from verification.db_utils import backup_db
    path = backup_db('Web 控制台手动备份')
    if not path:
        return None
    return {'path': str(Path(path).relative_to(ROOT)), 'name': Path(path).name}


def engine_version():
    path = CODE_ROOT / 'v215_e2e.py'
    try:
        text = path.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return ''
    m = re.search(r"^ENGINE_VERSION\s*=\s*'([^']+)'", text, re.M)
    return m.group(1) if m else ''


def list_scheduler_runs(limit=30):
    """列出调度器/流水线的运行记录 (结构化 JSON + 日志路径)。"""
    runs_dir = OUT_DIR / 'scheduler' / 'runs'
    if not runs_dir.is_dir():
        return []
    items = []
    for path in sorted(runs_dir.glob('*.json'), key=lambda p: p.stat().st_mtime,
                       reverse=True):
        # 跳过 .scheduler.log 等非记录文件 (glob 已限定 .json)
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or 'run_id' not in data:
            continue
        log_path = path.with_suffix('.log')
        if not log_path.is_file():
            log_path = runs_dir / f'{path.stem}.scheduler.log'
        items.append({
            'run_id': data.get('run_id'),
            'stage': data.get('stage'),
            'status': data.get('status'),
            'started_at': data.get('started_at'),
            'finished_at': data.get('finished_at'),
            'steps': data.get('steps', []),
            'log': log_path.name if log_path.is_file() else None,
        })
        if len(items) >= limit:
            break
    return items
