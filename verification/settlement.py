"""verification.settlement — 模拟投注结算与累计统计 (从 v215_verify.py 迁入)

M串N 容错结算; 新模拟投注默认每注100元, 历史金额缺失时仍只记命中并留 NULL。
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
    """结算模拟投注 — 验证赛果时自动计算盈亏

    逻辑:
        1. 从sim_bets表读取pending状态的投注
        2. 对每注的每场比赛, 检查赛果是否命中
        3. M串1: 全部命中才中奖, 奖金 = 2元 × 各场赔率连乘 × 倍数
        4. 更新status/actual_payout/profit
    """
    if not os.path.exists(DB_PATH):
        print("  无待结算的模拟投注")
        return

    with sqlite_store.connection(DB_PATH, read_only=True) as conn:
        try:
            pending_bets = conn.execute(
                "SELECT bet_id, bet_type, stake, multiplier, total_odds, "
                "potential_payout, matches_json, bet_date, pred_file "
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
        (bet_id, bet_type, stake, multiplier, total_odds, potential_payout,
         matches_json, bet_date, pred_file) = bet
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

        # 资金未配置: 只记录命中与状态, 金额字段留 NULL (不按 0 或 20 元兜底)
        if stake is None or multiplier is None:
            n_hit = sum(hits)
            if _mp and _mp.group(2) != '1':
                _M = int(_mp.group(1))
                _folds = _PARLAY_FOLDS.get(_M, {}).get(bet_type, [_M])
                status = ('won' if n_hit == len(hits)
                          else ('partial' if n_hit >= min(_folds) else 'lost'))
            else:
                status = 'won' if all_hit else 'lost'
            icon = '✅' if status == 'won' else ('🔶' if status == 'partial' else '❌')
            print(f"  {icon} {bet_id} {bet_type} 命中{n_hit}/{len(hits)}场 "
                  f"金额未配置（资金未配置，不做金额结算）")
            c.execute('''UPDATE sim_bets SET status=?, actual_payout=?, profit=?, verified_at=?
                         WHERE bet_id=?''',
                      (status, None, None, now, bet_id))
            settled_count += 1
            continue

        # M串N 容错串关结算 (借鉴 SportteryAPI parlay.ts):
        # 奖金 = Σ 命中组合 (2元×Π赔率×倍数), 单票封顶500万
        if _mp and _mp.group(2) != '1':
            from itertools import combinations as _comb
            _M = int(_mp.group(1))
            _folds = _PARLAY_FOLDS.get(_M, {}).get(bet_type, [_M])
            hit_legs = [m for m, ok in zip(matches, hits) if ok]
            payout = 0.0
            for size in _folds:
                for combo in _comb(hit_legs, size):
                    co = 1.0
                    for leg in combo:
                        co *= leg['odds']
                    payout += 2 * co * multiplier
            actual_payout = round(min(payout, 5_000_000), 2)
            profit = round(actual_payout - stake, 2)
            status = 'won' if profit > 0 else ('partial' if actual_payout > 0 else 'lost')
            n_hit = sum(hits)
            icon = '✅' if status == 'won' else ('🔶' if status == 'partial' else '❌')
            print(f"  {icon} {bet_id} {bet_type} 命中{n_hit}/{len(hits)}场 奖金{actual_payout}元 盈亏{profit:+.2f}元")
            for m, ok in zip(matches, hits):
                v = _verified_lookup(m, bet_date, pred_file, dated_map, file_map, verified_map) or {}
                market = m['market']
                actual = _actual_for_market(v, market)
                print(f"     {m['key']} {m['home']} vs {m['away']} → {m['option']}@{m['odds']} {'✓' if ok else '✗'} (实际{actual})")
        elif all_hit:
            # 中奖! 奖金 = 2元 × 总赔率 × 倍数
            actual_payout = round(2 * total_odds * multiplier, 2)
            profit = round(actual_payout - stake, 2)
            status = 'won'
            print(f"  ✅ {bet_id} {bet_type} 中奖! 奖金{actual_payout}元 净赚{profit}元")
            for m in matches:
                v = _verified_lookup(m, bet_date, pred_file, dated_map, file_map, verified_map) or {}
                print(f"     {m['key']} {m['home']} vs {m['away']} → {m['option']}@{m['odds']} ✓ ({v.get('actual_score','')})")
        else:
            # 未中奖
            actual_payout = 0
            profit = round(-stake, 2)
            status = 'lost'
            print(f"  ❌ {bet_id} {bet_type} 未中奖 亏损{abs(profit)}元")
            for m, ok in zip(matches, hits):
                v = _verified_lookup(m, bet_date, pred_file, dated_map, file_map, verified_map) or {}
                market = m['market']
                actual = _actual_for_market(v, market)
                print(f"     {m['key']} {m['home']} vs {m['away']} → {m['option']}@{m['odds']} {'✓' if ok else '✗'} (实际{actual})")

        c.execute('''UPDATE sim_bets SET status=?, actual_payout=?, profit=?, verified_at=?
                     WHERE bet_id=?''',
                  (status, actual_payout, profit, now, bet_id))
        settled_count += 1

    return settled_count, still_pending


def show_sim_stats():
    """显示模拟投注累计统计"""
    if not os.path.exists(DB_PATH):
        return
    conn = sqlite_store.connect(DB_PATH, read_only=True)
    c = conn.cursor()
    try:
        # 历史遗留金额行 (legacy=1) 不参与累计统计
        c.execute("SELECT status, COUNT(*), SUM(stake), SUM(actual_payout), SUM(profit) "
                  "FROM sim_bets WHERE COALESCE(legacy,0)=0 GROUP BY status")
        rows = c.fetchall()
        try:
            legacy_n = c.execute(
                "SELECT COUNT(*) FROM sim_bets WHERE legacy=1").fetchone()[0]
        except sqlite3.OperationalError:
            legacy_n = 0
    except sqlite3.OperationalError:
        # 修复: sim_bets 表不存在(全新环境)时不应崩溃, 静默跳过
        conn.close()
        return
    conn.close()

    if not rows:
        if legacy_n:
            print(f"\n  📊 模拟投注累计: 无当前口径注单"
                  f"（另有历史遗留金额行 {legacy_n} 注，已排除）")
        return

    settled_rows = [row for row in rows if row[0] in ('won', 'lost', 'partial')]
    pending_rows = [row for row in rows if row[0] == 'pending']
    _has_missing = any(
        value is None for row in settled_rows for value in row[2:]
    )
    settled_stake = sum(row[2] for row in settled_rows) if not _has_missing else None
    settled_payout = sum(row[3] for row in settled_rows) if not _has_missing else None
    pending_stake = (sum(row[2] for row in pending_rows)
                     if all(row[2] is not None for row in pending_rows) else None)
    won = lost = pending = partial = 0

    for status, count, _stake, _payout, _profit in rows:
        if status == 'won':
            won = count
        elif status == 'lost':
            lost = count
        elif status == 'partial':
            partial = count
        elif status == 'pending':
            pending = count

    _pt = f"/{partial}保本" if partial else ""
    _legacy_note = (f"\n  （另有历史遗留金额行 {legacy_n} 注，旧口径已排除在统计外）"
                    if legacy_n else "")
    if not settled_rows:
        pending_text = (f'{pending_stake:g}元' if pending_stake is not None
                        else '—（资金未配置）')
        pending_note = f" | 待结算投入{pending_text}" if pending_rows else ''
        print(f"\n  📊 模拟投注累计: {won}中/{lost}未中{_pt}/{pending}待结 | "
              f"暂无已结算注单，已结算投入— 回收— 盈亏—{pending_note}{_legacy_note}")
        return
    if _has_missing:
        print(f"\n  📊 模拟投注累计: {won}中/{lost}未中{_pt}/{pending}待结 | "
              f"投入— 回收— 盈亏—（含资金未配置注单）{_legacy_note}")
        return

    net_profit = settled_payout - settled_stake
    print(f"\n  📊 模拟投注累计: {won}中/{lost}未中{_pt}/{pending}待结 | "
          f"已结算投入{settled_stake:g}元 回收{settled_payout:.0f}元 盈亏{net_profit:+.0f}元", end='')
    if settled_stake > 0:
        print(f" ROI={net_profit/settled_stake*100:+.1f}%", end='')
    if pending:
        pending_text = (f'{pending_stake:g}元' if pending_stake is not None
                        else '—（资金未配置）')
        print(f" | 待结算投入{pending_text}", end='')
    print(_legacy_note if _legacy_note else '')


__all__ = [
    'settle_sim_bets',
    'show_sim_stats',
]
