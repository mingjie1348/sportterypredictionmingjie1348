"""verification.stats_recompute — verify_stats 聚合列单一重算入口 (P1-1/P1-2)

口径（方案 A）:
  verify_stats 中「可由逐场明细决定」的列（计数 / 分母 / 命中 / 命中率 / 均值 /
  Brier / 混淆矩阵 F1 / 主推统计）一律由该 verify_date 下 verify_history 的
  全量明细重算 —— 跨 run 累加，不再取「本轮 verified_matches」的内存口径。
  同一 (verify_date, match_key) 只有一行（新 run 覆盖旧值），因此全量明细即该日期
  当前有效样本，也与 latest_verified_history_filter 的修复语义一致。

  诊断型字段（calibration JSON / sig / boot / ms / fc / xg 等运行期诊断）仍由当次
  验证流程写入；审计脚本只校验本模块负责的聚合列。

  无明细的孤儿 stats 行（历史遗留）标记 stats_only=1，不参与累计口径，审计单列告警。
"""
from __future__ import annotations

from verification.stats import calculate_brier_score, confusion_matrix_analysis

_STATS_ONLY_DDL = 'ALTER TABLE verify_stats ADD COLUMN stats_only INTEGER DEFAULT 0'

_AGG_COLUMNS = (
    'total', 'has_pred',
    'had_hits', 'had_denom', 'had_rate',
    'hhad_hits', 'hhad_denom', 'hhad_rate',
    'score_hits', 'score_rate',
    'avg_goals', 'over25', 'under25',
    'pred_den', 'unopened',
    'hf_hits', 'hf_rate', 'tg_hits', 'tg_rate',
    'avg_rps', 'avg_log_loss', 'avg_hhad_rps', 'avg_hhad_log_loss',
    'pb_hits', 'pb_rate', 'primary_bets', 'primary_hits', 'primary_rate',
    'brier_score', 'brier_multi', 'brier_binary', 'brier_bss',
    'brier_rel', 'brier_res', 'brier_unc', 'brier_hhad', 'brier_hhad_bss',
    'macro_f1', 'weighted_f1',
)


def ensure_stats_columns(conn):
    """确保 verify_stats.stats_only 列存在 (幂等)。"""
    cols = {r[1] for r in conn.execute('PRAGMA table_info(verify_stats)')}
    if 'stats_only' not in cols:
        conn.execute(_STATS_ONLY_DDL)
    return True


def _fetch_rows(conn, verify_date):
    cur = conn.execute('SELECT * FROM verify_history WHERE verify_date=?', (verify_date,))
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def _den_hits(rows, col):
    valid = [r for r in rows if r.get(col) is not None]
    hits = sum(1 for r in valid if r.get(col))
    return hits, len(valid)


def _rate(hits, denom):
    return hits / denom * 100 if denom else None


def _avg(rows, col, digits=4):
    vals = [r[col] for r in rows if r.get(col) is not None]
    if not vals:
        return None
    return round(sum(vals) / len(vals), digits)


def compute_stats_from_detail(rows):
    """从 verify_history 明细行计算 verify_stats 聚合列 (纯函数, 不写库)。"""
    has_pred = [r for r in rows if (r.get('pred_file') or '') not in ('', '无')]
    had_hits, had_denom = _den_hits(has_pred, 'had_hit')
    hhad_hits, hhad_denom = _den_hits(has_pred, 'hhad_hit')
    score_hits, score_denom = _den_hits(has_pred, 'score_hit')
    hf_hits, hf_denom = _den_hits(has_pred, 'hf_hit')
    tg_hits, tg_denom = _den_hits(has_pred, 'tg_hit')
    pb_hits, pb_denom = _den_hits(has_pred, 'pb_hit')
    prim_hits, prim_denom = _den_hits(has_pred, 'primary_hit')

    goals = [r['total_goals'] for r in has_pred
             if r.get('total_goals') is not None and r['total_goals'] >= 0]
    avg_goals = sum(goals) / len(goals) if goals else None
    over25 = sum(1 for g in goals if g >= 3)
    under25 = sum(1 for g in goals if g <= 2)

    try:
        brier = calculate_brier_score(has_pred) or {}
    except Exception:
        brier = {}
    try:
        cm = confusion_matrix_analysis(has_pred) or {}
    except Exception:
        cm = {}
    dec = brier.get('decomposition') or {}

    return {
        'total': len(rows),
        'has_pred': len(has_pred),
        'had_hits': had_hits, 'had_denom': had_denom,
        'had_rate': _rate(had_hits, had_denom),
        'hhad_hits': hhad_hits, 'hhad_denom': hhad_denom,
        'hhad_rate': _rate(hhad_hits, hhad_denom),
        'score_hits': score_hits, 'score_rate': _rate(score_hits, score_denom),
        'avg_goals': avg_goals, 'over25': over25, 'under25': under25,
        'pred_den': len(has_pred), 'unopened': max(len(has_pred) - had_denom, 0),
        'hf_hits': hf_hits, 'hf_rate': _rate(hf_hits, hf_denom),
        'tg_hits': tg_hits, 'tg_rate': _rate(tg_hits, tg_denom),
        'avg_rps': _avg(has_pred, 'rps_score'),
        'avg_log_loss': _avg(has_pred, 'log_loss'),
        'avg_hhad_rps': _avg(has_pred, 'hhad_rps_score'),
        'avg_hhad_log_loss': _avg(has_pred, 'hhad_log_loss'),
        'pb_hits': pb_hits, 'pb_rate': _rate(pb_hits, pb_denom),
        'primary_bets': prim_denom, 'primary_hits': prim_hits,
        'primary_rate': _rate(prim_hits, prim_denom),
        'brier_score': brier.get('brier'),
        'brier_multi': brier.get('brier_multi'),
        'brier_binary': brier.get('brier_binary'),
        'brier_bss': brier.get('bss_clim'),
        'brier_rel': dec.get('reliability'),
        'brier_res': dec.get('resolution'),
        'brier_unc': dec.get('uncertainty'),
        'brier_hhad': brier.get('hhad_brier'),
        'brier_hhad_bss': brier.get('hhad_bss'),
        'macro_f1': cm.get('macro_f1'),
        'weighted_f1': cm.get('weighted_f1'),
    }


def recompute_verify_stats(conn, verify_date, *, write=True):
    """按 verify_date 从全量明细重算 verify_stats 聚合列。

    返回 (computed, changed_columns): 计算出的 {列: 值} 与相对现值发生变化的列名列表;
    该日期无任何明细时返回 (None, [])。write=False 时只计算不写库 (审计/预览)。
    """
    rows = _fetch_rows(conn, verify_date)
    if not rows:
        return None, []
    computed = compute_stats_from_detail(rows)
    has_flag = 'stats_only' in {r[1] for r in conn.execute('PRAGMA table_info(verify_stats)')}
    sel = ('SELECT ' + ', '.join(_AGG_COLUMNS)
           + (', stats_only' if has_flag else '') + ' FROM verify_stats WHERE verify_date=?')
    cur = conn.execute(sel, (verify_date,))
    row = cur.fetchone()
    changed = []
    if row is not None:
        cols = [d[0] for d in cur.description]
        current = dict(zip(cols, row))
        for col, val in computed.items():
            old = current.get(col)
            if _differs(old, val):
                changed.append(col)
        if current.get('stats_only'):
            changed.append('stats_only')
    if write and row is not None:
        ensure_stats_columns(conn)
        sets = ', '.join(f'{col}=?' for col in _AGG_COLUMNS)
        conn.execute(
            f'UPDATE verify_stats SET {sets}, stats_only=0 WHERE verify_date=?',
            tuple(computed[c] for c in _AGG_COLUMNS) + (verify_date,))
    return computed, changed


def _differs(a, b, tol=1e-6):
    if a is None and b is None:
        return False
    if a is None or b is None:
        return True
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(float(a) - float(b)) > tol
    return str(a) != str(b)


def recompute_all(conn, *, write=True, verbose=False):
    """重算所有有明细的 verify_date; 并把无明细的 stats 行标记 stats_only=1。"""
    dates = [r[0] for r in conn.execute(
        'SELECT DISTINCT verify_date FROM verify_history WHERE verify_date IS NOT NULL '
        'ORDER BY verify_date')]
    result = {'dates': 0, 'changed_dates': [], 'stats_only_dates': [], 'orphan_detail_dates': []}
    for d in dates:
        computed, changed = recompute_verify_stats(conn, d, write=write)
        result['dates'] += 1
        if changed:
            result['changed_dates'].append({'verify_date': d, 'columns': changed})
            if verbose:
                print(f'  {d}: {len(changed)} 列重算 ({", ".join(changed[:8])}'
                      + ('…' if len(changed) > 8 else '') + ')')
    if write:
        ensure_stats_columns(conn)
        cur = conn.execute(
            'UPDATE verify_stats SET stats_only=1 '
            'WHERE verify_date NOT IN (SELECT DISTINCT verify_date FROM verify_history '
            'WHERE verify_date IS NOT NULL)')
        result['marked_stats_only'] = cur.rowcount
        conn.execute(
            'UPDATE verify_stats SET stats_only=0 '
            'WHERE verify_date IN (SELECT DISTINCT verify_date FROM verify_history '
            'WHERE verify_date IS NOT NULL)')
    result['stats_only_dates'] = [r[0] for r in conn.execute(
        'SELECT verify_date FROM verify_stats WHERE COALESCE(stats_only,0)=1 ORDER BY 1')] \
        if 'stats_only' in {r[1] for r in conn.execute('PRAGMA table_info(verify_stats)')} else []
    result['orphan_detail_dates'] = [r[0] for r in conn.execute(
        'SELECT DISTINCT verify_date FROM verify_history WHERE verify_date IS NOT NULL '
        'AND verify_date NOT IN (SELECT verify_date FROM verify_stats) ORDER BY 1')]
    return result


__all__ = ['compute_stats_from_detail', 'ensure_stats_columns',
           'recompute_verify_stats', 'recompute_all', '_AGG_COLUMNS']
