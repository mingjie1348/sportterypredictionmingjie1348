#!/usr/bin/env python3
"""模拟投注模块 (Ultra 6.0)

触发关键词: "模拟"
功能:
    1. 读取最新预测结果, 按「星级择优」选场 (口径见 engine/bet_decision)
    2. 自动构建注单: 官方单关 → 主串关(M串1) → 容错串关(M串N, 已剔除与主串重合的全中注)
    3. 资金未配置: stake/multiplier/potential_payout 以 NULL 落库, 不做金额兜底
    4. 验证赛果时按可用金额结算; 金额缺失的注单只记录命中, 金额留空

体彩串关规则:
    - M串1: M场比赛全部猜对才中奖
    - 奖金 = 2元 × 各场赔率连乘 × 倍数 (需配置资金后才有金额)

选场/方向/串数/容错规则全部来自 engine/bet_decision (与投注指南共用同一口径)。

用法:
    python3 v215_simulate.py                    # 自动选最新预测文件
    python3 v215_simulate.py 2026-07-25         # 指定日期
    python3 v215_simulate.py 周六               # 指定周几
"""

import os
import sys
import json
import sqlite3
import re
from datetime import datetime
from pathlib import Path

from engine.bet_decision import (
    build_all_bets, build_candidates,
)

# ===== 配置 =====
# Ultra-Opt: 通用路径 (旧版硬编码 '/workspace')
_WORKSPACE = os.environ.get('SPORTTERY_WORKSPACE') or os.path.dirname(os.path.abspath(__file__))
PRED_DIR = os.path.join(_WORKSPACE, 'predictions')
DB_PATH = os.path.join(PRED_DIR, 'regression.db')


def find_pred_files(date_arg=None, weekday=None):
    """查找预测文件, 优先最新"""
    files = sorted(Path(PRED_DIR).glob('pred_*.json'), reverse=True)
    if not files:
        return []

    # 解析日期为 YYYYMMDD 格式
    date_tag = None
    if date_arg:
        # "2026-07-25" → "20260725"
        m = re.match(r'(\d{4})-(\d{2})-(\d{2})', date_arg)
        if m:
            date_tag = m.group(1) + m.group(2) + m.group(3)
        else:
            # "7月25日" → "20260725" (补零+补年份)
            m2 = re.match(r'(\d{1,2})月(\d{1,2})日', date_arg)
            if m2:
                month, day = int(m2.group(1)), int(m2.group(2))
                year = datetime.now().year
                date_tag = f'{year}{month:02d}{day:02d}'

    if date_tag and weekday:
        # 精确匹配: 日期 + 周几
        matched = [f for f in files if date_tag in f.name and weekday in f.name]
        if matched:
            return matched
        # 回退: 仅日期
        matched = [f for f in files if date_tag in f.name]
        return matched if matched else files[:1]
    if date_tag:
        matched = [f for f in files if date_tag in f.name]
        return matched if matched else files[:1]
    if weekday:
        matched = [f for f in files if weekday in f.name]
        return matched if matched else files[:1]
    return files[:1]


def load_candidates(pred_file):
    """加载预测文件 → 星级候选场次 (选场/方向口径来自 engine.bet_decision)"""
    with open(pred_file, 'r', encoding='utf-8') as f:
        data = json.load(f)
    return build_candidates(data.get('results'), data.get('meta'))


def init_sim_db():
    """初始化模拟投注表"""
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS sim_bets (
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
    conn.commit()
    conn.close()


def save_bet(parlay, pred_file, pred_meta):
    """保存模拟投注到数据库"""
    conn = sqlite3.connect(DB_PATH)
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

    c.execute('''INSERT INTO sim_bets
        (bet_id, created_at, pred_file, bet_date, bet_type, legs, stake, multiplier,
         total_odds, potential_payout, matches_json, status, actual_payout, profit)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', NULL, NULL)''',
        (bet_id, now, pred_file, bet_date, parlay['bet_type'], parlay['legs'],
         parlay['stake'], parlay['multiplier'], parlay['total_odds'],
         parlay['potential_payout'], matches_json))

    conn.commit()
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
    _stake_txt = (f'{_stake:g}元 ({_mult}倍/注)'
                  if _stake is not None and _mult is not None else '—（资金未配置）')
    _pot_txt = f'{_pot:.2f}元' if _pot is not None else '—（资金未配置）'
    print(f'  类型: {parlay["bet_type"]} ({n_bets}注)  |  投注: {_stake_txt}')
    print(f'  总赔率: {parlay["total_odds"]}  |  潜在奖金(全中): {_pot_txt}')
    if parlay.get('p_win') is not None:
        _ev = parlay.get('ev')
        _roi = parlay.get('roi')
        _ev_txt = f'{_ev:+.1f}元' if _ev is not None else '—'
        _roi_txt = f'{_roi:+.1f}%' if _roi is not None else '—'
        print(f'  风险画像(模型自评): ρ={parlay["rho"]:.3f} | '
              f'任一子注中奖={parlay["p_win"]:.1f}% | '
              f'EV={_ev_txt} | ROI={_roi_txt}')
    print('-' * 60)
    for i, m in enumerate(parlay['matches'], 1):
        print(f'  第{i}场 {m["key"]} {m["home"]} vs {m["away"]}')
        print(f'       {m["market"]} {m["option"]} @{m["odds"]} {m["conf"]}')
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
             else '  若全中: —（资金未配置，无法计算）')
    print(_last)
    print('=' * 60)


def show_pending_bets():
    """显示所有待结算的模拟投注"""
    conn = sqlite3.connect(DB_PATH)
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
    """显示历史模拟投注统计"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT bet_id, bet_type, stake, total_odds, potential_payout, status, actual_payout, profit FROM sim_bets ORDER BY created_at DESC")
    rows = c.fetchall()
    conn.close()

    if not rows:
        print("  无历史模拟投注记录")
        return

    _stakes = [r[2] for r in rows]
    total_stake = sum(_stakes) if all(s is not None for s in _stakes) else None
    _payouts = [r[6] for r in rows if r[6] is not None]
    total_payout = sum(_payouts) if _payouts else None
    total_profit = (total_payout - total_stake
                    if total_payout is not None and total_stake is not None else None)
    won = sum(1 for r in rows if r[5] == 'won')
    lost = sum(1 for r in rows if r[5] == 'lost')
    partial = sum(1 for r in rows if r[5] == 'partial')
    pending = sum(1 for r in rows if r[5] == 'pending')

    _pt = f" | 保本{partial}" if partial else ""
    print(f"\n{'='*60}")
    print(f"  模拟投注历史统计")
    print(f"{'='*60}")
    print(f"  总注数: {len(rows)} (中奖{won} | 未中{lost}{_pt} | 待结算{pending})")
    print(f"  总投入: {f'{total_stake}元' if total_stake is not None else '—（含资金未配置注单）'}")
    print(f"  总回收: {f'{total_payout:.2f}元' if total_payout is not None else '—'}")
    if total_profit is None:
        print("  总盈亏: —")
        print("  ROI: N/A（资金未配置）")
    else:
        print(f"  总盈亏: {total_profit:+.2f}元")
        print(f"  ROI: {total_profit/total_stake*100:+.1f}%" if total_stake > 0 else "  ROI: N/A")
    print(f"{'='*60}")


def run_simulation(date_arg=None, weekday=None):
    """执行模拟投注流程: 星级选场 → 单关/主串/容错串 → 落库"""
    init_sim_db()

    # 1. 查找预测文件
    files = find_pred_files(date_arg, weekday)
    if not files:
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

    print(f"  📂 加载预测: {os.path.basename(pred_file)}")
    print(f"  📊 可投注场次: {len(candidates)}场")
    for c in candidates:
        sg = ' [单关]' if c.get('betting_single') else ''
        print(f"    {c['key']} {c['home']} vs {c['away']} → {c['option']}@{c['odds']} {c['conf']}{sg}")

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


if __name__ == '__main__':
    if len(sys.argv) > 1:
        arg = sys.argv[1]
        if '周' in arg:
            run_simulation(weekday=arg)
        elif '月' in arg or '-' in arg:
            run_simulation(date_arg=arg)
        else:
            run_simulation(weekday=arg)
    else:
        run_simulation()
