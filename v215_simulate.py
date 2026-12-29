#!/usr/bin/env python3
"""模拟投注模块 (Ultra 6.0)

触发关键词: "模拟"
功能:
    1. 读取最新预测结果, 按「星级择优」选场 (口径见 engine/bet_decision)
    2. 自动构建注单: 官方单关 → 主串关(M串1) → 容错串关(M串N, 已剔除与主串重合的全中注)
    3. 默认每注 100 元: multiplier=50, 多注票按注数累计 stake, 并计算潜在奖金
    4. 验证赛果时按票面金额结算; 历史金额缺失的注单只记录命中, 金额留空

体彩串关规则:
    - M串1: M场比赛全部猜对才中奖
    - 奖金 = 2元 × 各场赔率连乘 × 倍数

选场/方向/串数/容错规则全部来自 engine/bet_decision (与投注指南共用同一口径)。

用法:
    python3 v215_simulate.py                    # 自动选最新预测文件
    python3 v215_simulate.py pred_20260725_周六.json  # 指定预测文件
    python3 v215_simulate.py 2026-07-25         # 指定日期
    python3 v215_simulate.py 周六               # 指定周几
    python3 v215_simulate.py --stake 50         # 自定义每注金额 (须为 2 元的整数倍)
"""

import argparse
import os
import sys
import json
import sqlite3
import re
from datetime import datetime
from itertools import combinations
from math import isfinite
from pathlib import Path

from engine.bet_decision import (
    PARLAY_FOLDS, build_all_bets, build_candidates,
)
from presentation.formatters import format_leg_confidence
from storage import sqlite as sqlite_store
from storage.migrations import Migration, migrate

# ===== 配置 =====
# Ultra-Opt: 通用路径 (旧版硬编码 '/workspace')
_WORKSPACE = os.environ.get('SPORTTERY_WORKSPACE') or os.path.dirname(os.path.abspath(__file__))
PRED_DIR = os.path.join(_WORKSPACE, 'predictions')
DB_PATH = os.path.join(PRED_DIR, 'regression.db')
DEFAULT_STAKE_PER_BET = 100.0
# 模拟层金额配置启用点 (created_at 字典序紧随最后一批无金额历史注单)
MONEY_CONFIG_CUTOVER = '20261125_141835'


def _normalize_stake(value):
    try:
        amount = float(value)
    except (TypeError, ValueError):
        raise ValueError('每注金额必须是数字') from None
    if not isfinite(amount) or amount < 2 or amount % 2:
        raise ValueError('每注金额必须是 2 元或以上的 2 元整数倍')
    return int(amount) if amount.is_integer() else amount


def _stake_arg(value):
    try:
        return _normalize_stake(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def _potential_payout(bet, multiplier):
    matches = bet.get('matches') or []
    if bet.get('bet_type') == '单关':
        folds = [1]
    else:
        folds = PARLAY_FOLDS.get(len(matches), {}).get(bet.get('bet_type'))
    if not folds or not matches:
        return None
    payout = 0.0
    for size in folds:
        for combo in combinations(matches, size):
            odds = 1.0
            for leg in combo:
                try:
                    value = float(leg['odds'])
                except (KeyError, TypeError, ValueError):
                    return None
                if not isfinite(value) or value <= 1.0:
                    return None
                odds *= value
            payout += 2 * odds * multiplier
    return round(min(payout, 5_000_000), 2)


def apply_simulation_amount(bets, stake_per_bet=DEFAULT_STAKE_PER_BET):
    """按每注金额补齐票面总额、倍数与潜在奖金, 返回原注单列表。"""
    amount = _normalize_stake(stake_per_bet)
    multiplier = int(amount / 2)
    for bet in bets:
        n_bets = int(bet.get('n_bets') or 1)
        bet['stake'] = round(amount * n_bets, 2)
        bet['multiplier'] = multiplier
        bet['potential_payout'] = _potential_payout(bet, multiplier)
    return bets


def find_pred_files(date_arg=None, weekday=None, pred_file=None):
    """查找预测文件; 指定日期/周几/文件时绝不回退到其他批次。"""
    if pred_file:
        path = Path(pred_file).expanduser()
        if not path.is_absolute() and not path.exists():
            path = Path(PRED_DIR) / path
        return [path] if path.is_file() else []

    files = sorted(Path(PRED_DIR).glob('pred_*.json'), reverse=True)
    if not files:
        return []

    date_tag = None
    if date_arg:
        value = str(date_arg).strip()
        m = re.fullmatch(r'(\d{4})-(\d{2})-(\d{2})', value)
        m2 = re.fullmatch(r'(\d{1,2})月(\d{1,2})日', value)
        try:
            if m:
                dt = datetime.strptime(m.group(0), '%Y-%m-%d')
            elif m2:
                dt = datetime(datetime.now().year, int(m2.group(1)), int(m2.group(2)))
            else:
                return []
        except ValueError:
            return []
        date_tag = dt.strftime('%Y%m%d')

    if date_tag and weekday:
        return [f for f in files if date_tag in f.name and weekday in f.name]
    if date_tag:
        return [f for f in files if date_tag in f.name]
    if weekday:
        return [f for f in files if weekday in f.name]
    return files[:1]


def load_candidates(pred_file):
    """加载预测文件 → 星级候选场次 (选场/方向口径来自 engine.bet_decision)"""
    with open(pred_file, 'r', encoding='utf-8') as f:
        data = json.load(f)
    return build_candidates(data.get('results'), data.get('meta'))


def _create_sim_schema(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS sim_bets (
        bet_id TEXT PRIMARY KEY,
        created_at TEXT,
        pred_file TEXT,
        bet_date TEXT,
        bet_type TEXT,
        legs INTEGER,
        stake REAL,
        multiplier INTEGER,
        total_odds REAL,
        potential_payout REAL,
        matches_json TEXT,
        status TEXT DEFAULT 'pending',
        actual_payout REAL DEFAULT 0,
        profit REAL DEFAULT 0,
        verified_at TEXT
    )''')


def _mark_legacy_money(conn):
    columns = {row[1] for row in conn.execute('PRAGMA table_info(sim_bets)')}
    if 'legacy' not in columns:
        conn.execute('ALTER TABLE sim_bets ADD COLUMN legacy INTEGER DEFAULT 0')
    conn.execute('''UPDATE sim_bets SET legacy=1
                 WHERE COALESCE(legacy,0)=0
                   AND (stake IS NOT NULL OR multiplier IS NOT NULL
                        OR potential_payout IS NOT NULL)''')


def _mark_unconfigured_legacy(conn):
    """金额配置启用前创建的无金额历史注单归入 legacy 口径（不伪造金额）"""
    conn.execute('''UPDATE sim_bets SET legacy=1
                 WHERE COALESCE(legacy,0)=0
                   AND (stake IS NULL OR multiplier IS NULL OR potential_payout IS NULL)
                   AND created_at IS NOT NULL AND created_at < ?''',
                 (MONEY_CONFIG_CUTOVER,))


_SIM_MIGRATIONS = (
    Migration(1, 'legacy_money_marker', apply=_mark_legacy_money,
              fingerprint='sim_bets.legacy_money_marker.v1'),
    Migration(2, 'query_indexes', statements=(
        'CREATE INDEX IF NOT EXISTS idx_sim_status_created ON sim_bets(status, created_at)',
        'CREATE INDEX IF NOT EXISTS idx_sim_legacy_status ON sim_bets(legacy, status)',
    )),
    Migration(3, 'configured_money_cutover', apply=_mark_legacy_money,
              fingerprint='sim_bets.configured_money_cutover.v1'),
    Migration(4, 'unconfigured_legacy_money', apply=_mark_unconfigured_legacy,
              fingerprint='sim_bets.unconfigured_legacy_money.v1'),
)


def init_sim_db():
    """初始化模拟投注表"""
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite_store.connect(DB_PATH)
    try:
        with sqlite_store.transaction(conn, immediate=True):
            _create_sim_schema(conn)
            migrate(conn, _SIM_MIGRATIONS, domain='sim_bets')
    finally:
        conn.close()


def save_bet(parlay, pred_file, pred_meta):
    """保存模拟投注到数据库"""
    conn = sqlite_store.connect(DB_PATH)
    c = conn.cursor()
    # L5: 加微秒时间戳, 避免同秒内多次投注产生相同 bet_id 碰撞
    now = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
    import random as _rnd
    bet_id = f'SIM_{now}_{_rnd.randint(100, 999)}'

    # 从pred文件名提取日期
    fname = os.path.basename(pred_file)
    date_match = re.search(r'pred_(\d{8})', fname)
    bet_date = date_match.group(1) if date_match else now[:8]

    matches_json = json.dumps(parlay['matches'], ensure_ascii=False)

    try:
        with sqlite_store.transaction(conn, immediate=True):
            c.execute('''INSERT INTO sim_bets
                (bet_id, created_at, pred_file, bet_date, bet_type, legs, stake, multiplier,
                 total_odds, potential_payout, matches_json, status, actual_payout, profit)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', NULL, NULL)''',
                (bet_id, now, pred_file, bet_date, parlay['bet_type'], parlay['legs'],
                 parlay['stake'], parlay['multiplier'], parlay['total_odds'],
                 parlay['potential_payout'], matches_json))
    finally:
        conn.close()
    return bet_id


def print_bet_card(bet_id, parlay, pred_file):
    """打印投注卡"""
    print('=' * 60)
    print(f'  【模拟投注】{bet_id}')
    print(f'  来源: {os.path.basename(pred_file)}')
    n_bets = parlay.get('n_bets', 1)
    _stake = parlay.get('stake')
    _mult = parlay.get('multiplier')
    _pot = parlay.get('potential_payout')
    _per_bet = (_stake / n_bets if _stake is not None and n_bets else None)
    _stake_txt = (f'票面{_stake:g}元 (每注{_per_bet:g}元, {_mult}倍/注)'
                  if _stake is not None and _mult is not None else '—（历史金额未配置）')
    _pot_txt = f'{_pot:.2f}元' if _pot is not None else '—'
    print(f'  类型: {parlay["bet_type"]} ({n_bets}注)  |  投注: {_stake_txt}')
    print(f'  总赔率: {parlay["total_odds"]}  |  潜在奖金(全中): {_pot_txt}')
    if parlay.get('p_win') is not None:
        _ev = parlay.get('ev')
        _roi = parlay.get('roi')
        _ev_txt = f'{_ev:+.2f}单位' if _ev is not None else '—'
        _roi_txt = f'{_roi:+.1f}%' if _roi is not None else '—'
        print(f'  风险画像(模型自评): ρ={parlay["rho"]:.3f} | '
              f'任一子注中奖={parlay["p_win"]:.1f}% | '
              f'EV={_ev_txt} | ROI={_roi_txt}')
    print('-' * 60)
    for i, m in enumerate(parlay['matches'], 1):
        print(f'  第{i}场 {m["key"]} {m["home"]} vs {m["away"]}')
        confidence = format_leg_confidence(m.get('market'), m.get('conf'), m.get('prob'))
        print(f'       {m["market"]} {m["option"]} @{m["odds"]} {confidence}')
    print('-' * 60)
    bt = parlay['bet_type']
    if bt == '单关':
        print('  中奖条件: 该场猜对 (官方单关场次)')
    elif bt.endswith('串1'):
        print(f'  中奖条件: {parlay["legs"]}场全部猜对')
    else:
        print(f'  中奖条件: 容错串关, 错1场仍有奖金 (详见{bt}规则)')
    _last = (f'  若全中: {_pot:.2f}元 (净赚{_pot - _stake:.2f}元)'
             if _pot is not None and _stake is not None
             else '  若全中: —（历史金额未配置，无法计算）')
    print(_last)
    print('=' * 60)


def show_pending_bets():
    """显示所有待结算的模拟投注"""
    conn = sqlite_store.connect(DB_PATH, read_only=True)
    c = conn.cursor()
    c.execute("SELECT * FROM sim_bets WHERE status='pending' ORDER BY created_at DESC")
    rows = c.fetchall()
    conn.close()

    if not rows:
        print("  无待结算的模拟投注")
        return

    print(f"\n{'='*60}")
    print(f"  待结算模拟投注 ({len(rows)}注)")
    print(f"{'='*60}")
    for row in rows:
        bet_id = row[0]
        bet_type = row[4]
        stake = row[6]
        total_odds = row[8]
        potential = row[9]
        matches_json = row[10]
        matches = json.loads(matches_json)
        print(f"\n  {bet_id} | {bet_type} | "
              f"{f'{stake}元' if stake is not None else '—（资金未配置）'} | 总赔率{total_odds}")
        for i, m in enumerate(matches, 1):
            print(f"    {i}. {m['key']} {m['home']} vs {m['away']} → {m['option']}@{m['odds']}")
        print(f"    潜在奖金: {f'{potential}元' if potential is not None else '—'}")
    print(f"{'='*60}")


def show_history():
    """显示历史模拟投注统计 (排除历史遗留金额行)"""
    conn = sqlite_store.connect(DB_PATH, read_only=True)
    c = conn.cursor()
    try:
        c.execute("SELECT bet_id, bet_type, stake, total_odds, potential_payout, status, actual_payout, profit FROM sim_bets WHERE COALESCE(legacy,0)=0 ORDER BY created_at DESC")
        rows = c.fetchall()
        legacy_n = c.execute(
            "SELECT COUNT(*) FROM sim_bets WHERE legacy=1").fetchone()[0]
    except sqlite3.OperationalError:
        c.execute("SELECT bet_id, bet_type, stake, total_odds, potential_payout, status, actual_payout, profit FROM sim_bets ORDER BY created_at DESC")
        rows = c.fetchall()
        legacy_n = 0
    conn.close()

    if not rows:
        print("  无历史模拟投注记录")
        if legacy_n:
            print(f"  （另有历史遗留金额行 {legacy_n} 注，口径已废弃，不计入统计）")
        return

    settled_rows = [r for r in rows if r[5] in ('won', 'lost', 'partial')]
    pending_rows = [r for r in rows if r[5] == 'pending']
    _stakes = [r[2] for r in settled_rows]
    total_stake = sum(_stakes) if _stakes and all(s is not None for s in _stakes) else None
    _payouts = [r[6] for r in settled_rows]
    total_payout = (sum(_payouts)
                    if _payouts and all(value is not None for value in _payouts)
                    else None)
    pending_stake = (sum(r[2] for r in pending_rows)
                     if pending_rows and all(r[2] is not None for r in pending_rows)
                     else None)
    _profits = [r[7] for r in settled_rows]
    total_profit = (total_payout - total_stake
                    if total_payout is not None and total_stake is not None
                    and all(value is not None for value in _profits) else None)
    won = sum(1 for r in rows if r[5] == 'won')
    lost = sum(1 for r in rows if r[5] == 'lost')
    partial = sum(1 for r in rows if r[5] == 'partial')
    pending = sum(1 for r in rows if r[5] == 'pending')

    _pt = f" | 保本{partial}" if partial else ""
    print(f"\n{'='*60}")
    print(f"  模拟投注历史统计")
    print(f"{'='*60}")
    print(f"  总注数: {len(rows)} (中奖{won} | 未中{lost}{_pt} | 待结算{pending})")
    print(f"  已结算投入: {f'{total_stake}元' if total_stake is not None else '—（含资金未配置注单）'}")
    print(f"  总回收: {f'{total_payout:.2f}元' if total_payout is not None else '—'}")
    if pending:
        pending_text = f'{pending_stake}元' if pending_stake is not None else '—（资金未配置）'
        print(f"  待结算投入: {pending_text}（不计入已结算 ROI）")
    if not settled_rows:
        print("  总盈亏: —")
        print("  ROI: N/A（暂无已结算注单）")
    elif total_profit is None:
        print("  总盈亏: —")
        print("  ROI: N/A（资金未配置）")
    else:
        print(f"  总盈亏: {total_profit:+.2f}元")
        print(f"  ROI: {total_profit/total_stake*100:+.1f}%" if total_stake > 0 else "  ROI: N/A")
    if legacy_n:
        print(f"  历史遗留: {legacy_n} 注（旧金额口径，已排除在统计外）")
    print(f"{'='*60}")


def run_simulation(date_arg=None, weekday=None, stake_per_bet=DEFAULT_STAKE_PER_BET,
                   pred_file=None):
    """执行模拟投注流程: 星级选场 → 单关/主串/容错串 → 按每注金额落库"""
    stake_per_bet = _normalize_stake(stake_per_bet)

    # 1. 查找预测文件
    files = find_pred_files(date_arg, weekday, pred_file=pred_file)
    if not files:
        if pred_file:
            print(f"  ⚠️ 预测文件不存在: {pred_file}")
        elif date_arg or weekday:
            print("  ⚠️ 未找到指定日期/周几的预测文件 (未回退到其他批次)")
        else:
            print("  ⚠️ 未找到预测文件")
        return

    # 2. 加载预测, 提取候选场次
    # M15修复: 最新文件 results 可能为空(无候选场次), 依次回退到更早的预测文件
    pred_file = None
    candidates = []
    pred_meta = {}
    for f in files:
        try:
            cands = load_candidates(str(f))
        except Exception as e:
            print(f"  ⚠️ 加载失败(跳过): {os.path.basename(f)} - {e}")
            continue
        if cands:
            pred_file = str(f)
            candidates = cands
            break
        print(f"  ⚠️ {os.path.basename(f)} 无候选场次, 回退检查更早的预测文件...")

    if pred_file is None or not candidates:
        print("  ⚠️ 所有预测文件均无可投注场次 (需 ★★+)")
        return

    init_sim_db()
    print(f"  📂 加载预测: {os.path.basename(pred_file)}")
    print(f"  📊 可投注场次: {len(candidates)}场")
    for c in candidates:
        sg = ' [单关]' if c.get('betting_single') else ''
        confidence = format_leg_confidence(c.get('market'), c.get('conf'))
        print(f"    {c['key']} {c['home']} vs {c['away']} → {c['option']}@{c['odds']} {confidence}{sg}")

    # 3. 注单编排 (单关 → 主串 → 容错串), 与投注指南同一来源
    # P-45: 重读 pred 文件取 results/meta, 供高赔玩法 4串5 (总进球/半全场/比分)
    try:
        with open(pred_file, encoding='utf-8') as _f:
            _pred_data = json.load(_f)
        bets = build_all_bets(candidates, _pred_data.get('results'), _pred_data.get('meta'))
    except Exception:
        bets = build_all_bets(candidates)
    if not bets:
        print("  ⚠️ 本批次无法构建注单")
        return

    bets = apply_simulation_amount(bets, stake_per_bet)
    print(f"  [金额] 每注: {stake_per_bet:g}元 ({int(stake_per_bet / 2)}倍/注)")
    _stakes = [bet.get('stake') for bet in bets]
    total = sum(_stakes) if all(s is not None for s in _stakes) else None
    for bet in bets:
        kind = bet.get('kind')
        if kind == 'single':
            print(f"\n  🎯 官方单关: {bet['matches'][0]['key']} "
                  f"{bet['matches'][0]['option']}@{bet['matches'][0]['odds']}")
        elif kind == 'main':
            print(f"\n  🎯 串关决策: {bet['bet_type']} (最高{bet['legs']}场)")
        elif kind == 'coverage':
            orig = bet.get('orig_bet_type', '')
            if bet.get('merged_main'):
                _mlegs = bet['legs']
                print(f"\n  🎯🛡️ 主串+容错合并: {bet['bet_type']} ({bet['n_bets']}注, "
                      f"{_mlegs}注{_mlegs - 1}串1容1错 + 1注{bet.get('merged_main_type', f'{_mlegs}串1')}全中注)")
            else:
                print(f"\n  🛡️ 容错串关: {bet['bet_type']} ({bet['n_bets']}注, 容1错"
                      f"{f', 已由 {orig} 剔除与主串重合的全中注' if orig else ''})")
        elif kind == 'special':
            # P-45: 高赔玩法 4串5 (总进球/半全场/比分)
            print(f"\n  🎲 高赔串·{bet.get('special_market', '')}: {bet['bet_type']} "
                  f"({bet['n_bets']}注, 容1错, 全中赔率{bet['total_odds']})")
        bet_id = save_bet(bet, pred_file, pred_meta)
        print(f"  💾 已保存: {bet_id}")
        print_bet_card(bet_id, bet, pred_file)

    if total is None:
        print("\n  💰 本批次金额: —（资金未配置；注单结构不受影响）")
    else:
        print(f"\n  💰 本批次合计投注: {total:.2f}元")


def main(argv=None):
    parser = argparse.ArgumentParser(description='模拟投注 (默认每注 100 元)')
    parser.add_argument('target', nargs='?', help='预测 JSON 路径、日期或周几; 留空使用最新预测')
    parser.add_argument('--stake', type=_stake_arg, default=DEFAULT_STAKE_PER_BET,
                        help='每注金额, 须为 2 元或以上的 2 元整数倍 (默认: 100)')
    args = parser.parse_args(argv)
    target = args.target
    if target and target.lower().endswith('.json'):
        run_simulation(pred_file=target, stake_per_bet=args.stake)
    elif target and '周' in target:
        run_simulation(weekday=target, stake_per_bet=args.stake)
    elif target and ('月' in target or '-' in target):
        run_simulation(date_arg=target, stake_per_bet=args.stake)
    elif target:
        run_simulation(weekday=target, stake_per_bet=args.stake)
    else:
        run_simulation(stake_per_bet=args.stake)
    return 0


if __name__ == '__main__':
    sys.exit(main())
