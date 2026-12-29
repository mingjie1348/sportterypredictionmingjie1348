"""verification.settlement — 模拟投注结算与累计统计 (从 v215_verify.py 迁入)

M串N 容错结算; 仅记录命中状态与总赔率, 不做金额/盈亏计算。
"""
import os
import re
import sqlite3
import time

from engine.bet_decision import PARLAY_FOLDS as _PARLAY_FOLDS
from storage import sqlite as sqlite_store
from verification.db_utils import backup_db
from verification.directions import cmp_dir as _cmp_dir
from verification.paths import DB_PATH


def _iso_date(value):
    value = str(value or '')
    if re.fullmatch(r'\d{8}', value):
        return f'{value[:4]}-{value[4:6]}-{value[6:]}'
    return value


def _pred_name(value):
    return str(value or '').replace('\\', '/').rsplit('/', 1)[-1]


def _remember_result(mapping, identity, result):
    if identity not in mapping:
        mapping[identity] = result
    elif mapping[identity] != result:
        mapping[identity] = None


def _verified_lookup(match, bet_date, pred_file, dated_map, file_map, key_map):
    if pred_file:
        result = file_map.get((pred_file, match['key']))
        if result is not None:
            return result
    match_date = str(match.get('match_date') or bet_date or '')
    if match_date:
        result = dated_map.get((match_date, match['key']))
        if result is not None:
            return result
    return key_map.get(match['key'])


def _actual_for_market(result, market):
    if market == 'HHAD':
        return result.get('actual_hhad', '')
    if market == '总进球':
        return result.get('actual_tg', '')
    if market == '半全场':
        return result.get('actual_hf', '')
    if market == '比分':
        return result.get('actual_score', '')
    return result.get('actual_had', '')


def settle_sim_bets(verified_matches):
    """结算模拟投注 — 验证赛果时仅判定命中状态

    逻辑:
        1. 从sim_bets表读取pending状态的投注
        2. 对每注的每场比赛, 检查赛果是否命中
        3. M串1: 全部命中才中奖; M串N: 按命中组合数判定 won/partial/lost
        4. 更新status/verified_at (不计算金额与盈亏)
    """
    if not os.path.exists(DB_PATH):
        print("  无待结算的模拟投注")
        return

    with sqlite_store.connection(DB_PATH, read_only=True) as conn:
        try:
            pending_bets = conn.execute(
                "SELECT bet_id, bet_type, total_odds, matches_json, bet_date, pred_file "
                "FROM sim_bets WHERE status='pending'"
            ).fetchall()
        except sqlite3.OperationalError:
            pending_bets = []

    if not pending_bets:
        print("  无待结算的模拟投注")
        return

    backup_db('模拟投注结算')
    conn = sqlite_store.connect(DB_PATH)
    try:
        with sqlite_store.transaction(conn, immediate=True):
            settled_count, still_pending = _settle_pending(
                conn, pending_bets, verified_matches)
    finally:
        conn.close()

    if settled_count > 0:
        print(f"\n  本次结算: {settled_count}注")
    if still_pending > 0:
        print(f"  仍待结算: {still_pending}注 (赛果未出)")
    show_sim_stats()


def _settle_pending(conn, pending_bets, verified_matches):
    import json as _json

    c = conn.cursor()
    verified_map = {}
    dated_map = {}
    file_map = {}
    for v in verified_matches:
        key = v.get('key', '')
        result = {
            'actual_had': v.get('actual_had', ''),   # 胜/平/负
            'actual_hhad': v.get('actual_hhad', ''),  # 让胜/让平/让负
            'actual_score': v.get('actual_score', ''),
            'actual_hf': v.get('actual_hf', ''),     # P-45: 半全场 (胜胜/平负...)
            'actual_tg': v.get('actual_tg', ''),     # P-45: 总进球 (0/1/.../7+)
        }
        _remember_result(verified_map, key, result)
        date = _iso_date(v.get('verify_date') or v.get('match_date'))
        if date:
            _remember_result(dated_map, (date, key), result)
        pred_file = _pred_name(v.get('pred_file'))
        if pred_file and pred_file not in ('有', '无'):
            _remember_result(file_map, (pred_file, key), result)

    settled_count = 0
    still_pending = 0

    for bet in pending_bets:
        (bet_id, bet_type, total_odds, matches_json, bet_date, pred_file) = bet
        bet_date = _iso_date(bet_date)
        pred_file = _pred_name(pred_file)

        # L3: matches_json解析防护 — 解析失败保留pending并跳过该注
        try:
            matches = _json.loads(matches_json)
        except Exception as _je:
            print(f"  ⚠️ {bet_id} matches_json解析失败, 保留待结算: {_je}")
            still_pending += 1
            continue

        # 检查每场比赛是否都有赛果
        all_resolved = True
        hits = []  # 每场命中标记

        for m in matches:
            key = m['key']
            v = _verified_lookup(m, bet_date, pred_file, dated_map, file_map, verified_map)
            # S6: '数据未获取'占位值truthy, 不能仅靠not判断 — 显式识别占位值
            if not v or v.get('actual_had') in ('', '数据未获取', None):
                # 该场比赛还没有赛果(或赛果为占位值)
                all_resolved = False
                break

            # 判断命中: 投注方向 vs 实际结果
            bet_dir = m['bet_dir']  # 胜/平/负 或 让胜/让平/让负
            market = m['market']

            if market == 'HHAD':
                actual = v.get('actual_hhad', '')
                # S6: HHAD玩法需检查actual_hhad是否缺失
                if actual in ('', '数据未获取', None):
                    all_resolved = False
                    break
            elif market == '总进球':
                # P-45: bet_dir='3球' → 归一 '3'; actual_tg='3'/'7+'
                actual = v.get('actual_tg', '')
                if actual in ('', '数据未获取', None):
                    all_resolved = False
                    break
            elif market == '半全场':
                # P-45: bet_dir='负负' vs actual_hf='负负'
                actual = v.get('actual_hf', '')
                if actual in ('', '数据未获取', None):
                    all_resolved = False
                    break
            elif market == '比分':
                # P-45: bet_dir='1-2' vs actual_score='1-2'
                actual = v.get('actual_score', '')
                if actual in ('', '数据未获取', None):
                    all_resolved = False
                    break
            else:
                actual = v.get('actual_had', '')

            if market in ('总进球', '半全场', '比分'):
                # P-45: 新玩法直接精确比对 (总进球归一 '球' 后缀)
                _bd = str(bet_dir).replace('球', '') if market == '总进球' else str(bet_dir)
                _cmp = (_bd == str(actual))
            else:
                _cmp = _cmp_dir(bet_dir, actual)
            if _cmp is None:
                # 方向标签无法归一 → 不可判定, 保持待结算 (不写成未中, 也不猜)
                all_resolved = False
                break
            hits.append(_cmp)

        if not all_resolved:
            still_pending += 1
            continue

        all_hit = all(hits)
        now = time.strftime('%Y-%m-%d %H:%M:%S')
        _mp = re.match(r'^(\d+)串(\d+)$', bet_type or '')
        n_hit = sum(hits)

        if _mp and _mp.group(2) != '1':
            _M = int(_mp.group(1))
            _folds = _PARLAY_FOLDS.get(_M, {}).get(bet_type, [_M])
            status = ('won' if n_hit == len(hits)
                      else ('partial' if n_hit >= min(_folds) else 'lost'))
        else:
            status = 'won' if all_hit else 'lost'

        icon = '✅' if status == 'won' else ('🔶' if status == 'partial' else '❌')
        print(f"  {icon} {bet_id} {bet_type} 命中{n_hit}/{len(hits)}场 总赔率{total_odds}")
        for m, ok in zip(matches, hits):
            v = _verified_lookup(m, bet_date, pred_file, dated_map, file_map, verified_map) or {}
            market = m['market']
            actual = _actual_for_market(v, market)
            print(f"     {m['key']} {m['home']} vs {m['away']} → {m['option']}@{m['odds']} "
                  f"{'✓' if ok else '✗'} (实际{actual})")

        c.execute('''UPDATE sim_bets SET status=?, verified_at=?
                     WHERE bet_id=?''',
                  (status, now, bet_id))
        settled_count += 1

    return settled_count, still_pending


def show_sim_stats():
    """显示模拟投注累计统计 (命中与总赔率, 不含金额)"""
    if not os.path.exists(DB_PATH):
        return
    conn = sqlite_store.connect(DB_PATH, read_only=True)
    c = conn.cursor()
    try:
        c.execute("SELECT status, COUNT(*), AVG(total_odds) FROM sim_bets GROUP BY status")
        rows = c.fetchall()
    except sqlite3.OperationalError:
        # 修复: sim_bets 表不存在(全新环境)时不应崩溃, 静默跳过
        conn.close()
        return
    conn.close()

    if not rows:
        return

    stats = {row[0]: (row[1], row[2]) for row in rows}
    won = stats.get('won', (0, None))[0]
    lost = stats.get('lost', (0, None))[0]
    partial = stats.get('partial', (0, None))[0]
    pending = stats.get('pending', (0, None))[0]
    odds_values = [row[2] for row in rows
                   if row[0] in ('won', 'lost', 'partial') and row[2] is not None]
    avg_odds = (sum(odds_values) / len(odds_values)) if odds_values else None
    _pt = f"/{partial}保本" if partial else ""
    _odds_txt = f" | 已结算平均总赔率{avg_odds:.2f}" if avg_odds is not None else ""
    print(f"\n  📊 模拟投注累计: {won}中/{lost}未中{_pt}/{pending}待结{_odds_txt}")


__all__ = [
    'settle_sim_bets',
    'show_sim_stats',
]
