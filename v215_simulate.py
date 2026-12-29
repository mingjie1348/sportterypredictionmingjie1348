#!/usr/bin/env python3
"""模拟投注模块 (Ultra 6.0)

触发关键词: "模拟"
功能:
    1. 读取最新预测结果, 按「星级择优」选场 (口径见 engine.bet_decision)
    2. 自动构建注单: 官方单关 → 主串关(M串1) → 容错串关(M串N, 已剔除与主串重合的全中注)
    3. 仅记录注单结构、总赔率与命中状态, 不做任何金额/盈亏计算 (sim_bets migration 5)

体彩串关规则:
    - M串1: M场比赛全部猜对才中奖
    - 容错串关按命中组合数判定 won / partial / lost

选场/方向/串数/容错规则全部来自 engine/bet_decision (与投注指南共用同一口径)。

用法:
    python3 v215_simulate.py                    # 自动选最新预测文件
    python3 v215_simulate.py pred_20260725_周六.json  # 指定预测文件
    python3 v215_simulate.py 2026-07-25         # 指定日期
    python3 v215_simulate.py 周六               # 指定周几
"""

import argparse
import os
import sys
import json
import sqlite3
import re
from datetime import datetime
from pathlib import Path

from engine.bet_decision import build_all_bets, build_candidates
from presentation.formatters import format_leg_confidence
from storage import sqlite as sqlite_store
from storage.migrations import Migration, migrate

# ===== 配置 =====
# Ultra-Opt: 通用路径 (旧版硬编码 '/workspace')
_WORKSPACE = os.environ.get('SPORTTERY_WORKSPACE') or os.path.dirname(os.path.abspath(__file__))
PRED_DIR = os.path.join(_WORKSPACE, 'predictions')
DB_PATH = os.path.join(PRED_DIR, 'regression.db')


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
    """历史基表 (含金额列), 由 migration 5 统一重建为无金额结构"""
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
                 ('20261125_141835',))


def _drop_money_columns(conn):
    """重建 sim_bets 去除金额列与 legacy 标记, 保留全部注单的命中/赔率/结算状态。"""
    cols = {row[1] for row in conn.execute('PRAGMA table_info(sim_bets)')}
    money_cols = {'stake', 'multiplier', 'potential_payout',
                  'actual_payout', 'profit', 'legacy'}
    if not (cols & money_cols):
        return
    conn.execute('ALTER TABLE sim_bets RENAME TO sim_bets_money_legacy')
    conn.execute('''CREATE TABLE sim_bets (
        bet_id TEXT PRIMARY KEY,
        created_at TEXT,
        pred_file TEXT,
        bet_date TEXT,
        bet_type TEXT,
        legs INTEGER,
        total_odds REAL,
        matches_json TEXT,
        status TEXT DEFAULT 'pending',
        verified_at TEXT
    )''')
    conn.execute('''INSERT INTO sim_bets
        (bet_id, created_at, pred_file, bet_date, bet_type, legs,
         total_odds, matches_json, status, verified_at)
        SELECT bet_id, created_at, pred_file, bet_date, bet_type, legs,
               total_odds, matches_json, status, verified_at
        FROM sim_bets_money_legacy''')
    conn.execute('DROP TABLE sim_bets_money_legacy')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_sim_status_created ON sim_bets(status, created_at)')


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
    Migration(5, 'drop_money_columns', apply=_drop_money_columns,
              fingerprint='sim_bets.drop_money_columns.v1'),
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
                (bet_id, created_at, pred_file, bet_date, bet_type, legs,
                 total_odds, matches_json, status, verified_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', NULL)''',
                (bet_id, now, pred_file, bet_date, parlay['bet_type'], parlay['legs'],
                 parlay['total_odds'], matches_json))
    finally:
        conn.close()
    return bet_id


def print_bet_card(bet_id, parlay, pred_file):
    """打印投注卡"""
    print('=' * 60)
    print(f'  【模拟投注】{bet_id}')
    print(f'  来源: {os.path.basename(pred_file)}')
    n_bets = parlay.get('n_bets', 1)
    print(f'  类型: {parlay["bet_type"]} ({n_bets}注)  |  总赔率: {parlay["total_odds"]}')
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
        print(f'  中奖条件: 容错串关, 错1场仍有命中组合 (详见{bt}规则)')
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
        total_odds = row[6]
        matches_json = row[7]
        matches = json.loads(matches_json)
        print(f"\n  {bet_id} | {bet_type} | 总赔率{total_odds}")
        for i, m in enumerate(matches, 1):
            print(f"    {i}. {m['key']} {m['home']} vs {m['away']} → {m['option']}@{m['odds']}")
    print(f"{'='*60}")


def show_history():
    """显示历史模拟投注统计 (命中与赔率, 不含金额)"""
    conn = sqlite_store.connect(DB_PATH, read_only=True)
    c = conn.cursor()
    try:
        c.execute("SELECT bet_type, total_odds, status FROM sim_bets ORDER BY created_at DESC")
        rows = c.fetchall()
    except sqlite3.OperationalError:
        conn.close()
        print("  无历史模拟投注记录")
        return
    conn.close()

    if not rows:
        print("  无历史模拟投注记录")
        return

    settled_rows = [r for r in rows if r[2] in ('won', 'lost', 'partial')]
    pending = sum(1 for r in rows if r[2] == 'pending')
    won = sum(1 for r in rows if r[2] == 'won')
    lost = sum(1 for r in rows if r[2] == 'lost')
    partial = sum(1 for r in rows if r[2] == 'partial')
    _pt = f" | 保本{partial}" if partial else ""
    odds_values = [r[1] for r in settled_rows if r[1] is not None]
    avg_odds = (sum(odds_values) / len(odds_values)) if odds_values else None

    print(f"\n{'='*60}")
    print(f"  模拟投注历史统计")
    print(f"{'='*60}")
    print(f"  总注数: {len(rows)} (中奖{won} | 未中{lost}{_pt} | 待结算{pending})")
    print(f"  已结算平均总赔率: {f'{avg_odds:.2f}' if avg_odds is not None else '—'}")
    print(f"{'='*60}")


def run_simulation(date_arg=None, weekday=None, pred_file=None):
    """执行模拟投注流程: 星级选场 → 单关/主串/容错串 → 无金额落库"""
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

    print(f"\n  📊 本批次生成 {len(bets)} 类注单 (仅记录结构与赔率, 不含金额)")


def main(argv=None):
    parser = argparse.ArgumentParser(description='模拟投注 (仅记录命中与赔率, 不含金额)')
    parser.add_argument('target', nargs='?', help='预测 JSON 路径、日期或周几; 留空使用最新预测')
    args = parser.parse_args(argv)
    target = args.target
    if target and target.lower().endswith('.json'):
        run_simulation(pred_file=target)
    elif target and '周' in target:
        run_simulation(weekday=target)
    elif target and ('月' in target or '-' in target):
        run_simulation(date_arg=target)
    elif target:
        run_simulation(weekday=target)
    else:
        run_simulation()
    return 0


if __name__ == '__main__':
    sys.exit(main())
