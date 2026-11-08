"""engine.data_extract — 盘口数据提取与市场盘口推断

从 v215_e2e.py `predict_match` 开头迁入，行为完全一致。
包含: 从 sp 提取 HAD/HHAD/ouzhi/shuju/初赔数据、市场盘口推断
(初赔AJAX优先 → daxiao → 历史库场均推断)。
"""


def extract_market_data(sp, *, get_adv_db_fn=None):
    """从 sp 提取盘口数据并推断市场盘口。

    返回 dict 含: had, hhad, ouzhi, shuju, init_ouzhi, init_yazhi, init_daxiao,
                  league, market_goal_line, market_gl_source, initial_goal_line,
                  v611_notes, v611_flags
    """
    had = sp['HAD']
    hhad = sp['HHAD']
    # Ultra 13.10 (P0-1): v611_notes/flags 提前到函数开头初始化
    v611_notes = []
    v611_flags = {}
    ouzhi = sp.get('ouzhi') or {}
    shuju = sp.get('shuju') or {}
    daxiao = sp.get('daxiao') or {}

    # ===== 初赔数据 (Phase 3b AJAX端点) =====
    init_ouzhi = sp.get('init_ouzhi')
    init_yazhi = sp.get('init_yazhi')
    init_daxiao = sp.get('init_daxiao')

    # ===== 市场盘口（goal line）— 优先使用初赔AJAX数据 =====
    league = sp.get('league', '')
    if init_daxiao and init_daxiao.get('instant', {}).get('goal_line_mode') is not None:
        market_goal_line = abs(init_daxiao['instant']['goal_line_mode'])
        market_gl_source = f"500.com初赔({init_daxiao.get('num_valid', 0)}家)"
        initial_goal_line = abs(init_daxiao['initial']['goal_line_mode']) if init_daxiao.get('initial') else market_goal_line
    else:
        # 盘口缺失 → None (禁止用 2.5 等固定值伪造市场盘口)
        market_goal_line = daxiao.get('goal_line')
        market_gl_source = daxiao.get('source') or '缺失'
        initial_goal_line = daxiao.get('initial_goal_line')
        if initial_goal_line is None and market_goal_line is not None:
            initial_goal_line = market_goal_line

    # 无外部盘口数据时, 从历史库推断市场盘口 (推断失败则保持 None, 该维度不参与计算)
    if market_goal_line is None and had and had.get('h'):
        _conn = get_adv_db_fn() if get_adv_db_fn else None
        if _conn:
            _c = _conn.cursor()
            try:
                _c.execute('''SELECT AVG(total_goals) FROM (
                                  SELECT (home_score + away_score) as total_goals 
                                  FROM historical_matches 
                                  WHERE league = ? AND home_score IS NOT NULL AND home_score >= 0
                                  AND away_score IS NOT NULL AND away_score >= 0
                                  AND match_date < ? 
                                  ORDER BY match_date DESC LIMIT 10
                              )''',
                           (league, sp.get('match_date', '9999')))
                _row = _c.fetchone()
                if _row and _row[0] and _row[0] > 0:
                    market_goal_line = round(_row[0] * 2) / 2
                    market_goal_line = max(1.5, min(4.5, market_goal_line))
                    market_gl_source = f'历史库推断({league}场均{_row[0]:.1f})'
                    if initial_goal_line is None:
                        initial_goal_line = market_goal_line
                    print(f"  [盘口推断] {league} 最近10场场均{_row[0]:.1f}球 → 盘口{market_goal_line}")
                else:
                    print(f"  [盘口推断] {league} 历史库无足够数据, 盘口保持未知(大小球维度不参与计算)")
            except Exception as e:
                print(f"  [盘口推断] 历史库查询失败, 盘口保持未知: {e}")
        else:
            print(f"  [盘口推断] 历史库不可用, {league} 盘口保持未知(大小球维度不参与计算)")

    return {
        'had': had, 'hhad': hhad, 'ouzhi': ouzhi, 'shuju': shuju,
        'init_ouzhi': init_ouzhi, 'init_yazhi': init_yazhi, 'init_daxiao': init_daxiao,
        'league': league,
        'market_goal_line': market_goal_line, 'market_gl_source': market_gl_source,
        'initial_goal_line': initial_goal_line,
        'v611_notes': v611_notes, 'v611_flags': v611_flags,
    }
