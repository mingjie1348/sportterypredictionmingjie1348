# -*- coding: utf-8 -*-
"""星级评定一致性回归测试 (P0~P2 审计修正)"""
from domain.enums import ConfidenceLevel
from engine.confidence import compute_confidence, hit_rate_to_score
from engine.formatting import STAR_SCORE, format_stars, stars_to_score
from v215_e2e import compare_and_adjust_for_update, pre_swot_snapshot_view


def _ctx(**over):
    ctx = {
        'had_probs': [0.68, 0.20, 0.12],
        'hhad_final_probs': [0.55, 0.25, 0.20],
        'had_min_idx': 0, 'hhad_final_idx': 0,
        'dq': {'score': 90},
        '_xg_is_proxy': False,
        '_xg_data': {'cv_quality_avg': 0.0},
        '_xg_home': {}, '_xg_away': {},
        'scores': {'poisson_wdl': [60, 25, 15]},
        'model_agreement': 0.8,
        'hhad': {'h': 1.8, 'd': 3.4, 'a': 4.5},
        'had_dir': '胜', 'hhad_dir': '让胜',
        'odds': 1.45, 'hhad_odds_val': 1.9,
        'bookmaker_intent': None,
        'cup_leg_penalty_info': None,
        'sp': {'league': '英超'},
    }
    ctx.update(over)
    return ctx


def test_p0_1_heat_trap_reachable_and_logs_pre_deduction_star():
    """P0-1/2: ≥4★+低赔热量陷阱可达; 日志显示扣星前真实星级"""
    out = compute_confidence(_ctx())
    assert out['had_conf_score'] == 2.5
    notes = '\n'.join(out['notes'])
    assert '高置信★★★★★低赔热门1.45热度惩罚' in notes
    assert '热量陷阱' in notes


def test_p0_1_golden_window_cannot_pierce_heat_cap():
    """P0-1: 黄金窗口加码不突破热度封顶, 且不在无封顶时失效"""
    cap_ctx = _ctx(had_probs=[0.12, 0.20, 0.68], had_min_idx=2,
                   hhad_final_probs=[0.20, 0.25, 0.55], hhad_final_idx=2,
                   had_dir='负', hhad_dir='让负', hhad_odds_val=1.45)
    out = compute_confidence(cap_ctx)
    assert out['golden_hit'] is True
    assert out['had_conf_score'] == 2.5  # 5.0★ → 热度封顶 2.5★, +0.5 不突破

    # 无封顶时 (基础 3.0★, 赔率<1.5, 负) 加码仍生效
    no_cap = compute_confidence(_ctx(had_probs=[0.12, 0.20, 0.40], had_min_idx=2,
                                     hhad_final_probs=[0.20, 0.25, 0.40], hhad_final_idx=2,
                                     scores={'poisson_wdl': [60, 25, 15]},
                                     had_dir='负', hhad_dir='让负'))
    assert no_cap['golden_hit'] is True
    assert no_cap['had_conf_score'] == 3.5


def test_p0_3_update_mode_does_not_rewrite_star_rating():
    """P0-3: 更新模式只记录变化, 不再另起星级规则"""
    prev = {
        '周六001': {'HAD': {'dir': '胜', 'h': 1.80, 'conf': '★★★★'},
                    'HHAD': {'dir': '让胜', 'conf': '★★★'}},
    }
    new = {
        '周六001': {'HAD': {'dir': '负', 'h': 1.30, 'conf': '★★★★★'},
                    'HHAD': {'dir': '让负', 'conf': '★★★★'}},
    }
    out, log = compare_and_adjust_for_update(prev, new)
    assert out['周六001']['HAD']['conf'] == '★★★★★'
    assert out['周六001']['HHAD']['conf'] == '★★★★'
    txt = '\n'.join(log)
    assert 'HAD方向反转' in txt
    assert 'HAD.h: 1.8→1.3' in txt


def test_p0_3_update_snapshot_view_excludes_retained_post_swot_rows():
    """P0-3: 更新模式快照仅含本次重算场次, 避免把旧 post_swot 标成 pre_swot"""
    pred = {'results': {'A': {'HAD': {'conf': '★★★'}},
                        'B': {'HAD': {'conf': '★★★★'}}},
            'saved_at': '2026-12-29 20:00:00', 'mode': 'update'}
    view = pre_swot_snapshot_view(pred, {'A'})
    assert set(view['results']) == {'A'}
    assert pred['results']['B']['HAD']['conf'] == '★★★★'
    assert pre_swot_snapshot_view(pred, None) is pred


def test_base_score_monotonic_within_hit_rate_to_score():
    """基础分档单调不降"""
    scores = [hit_rate_to_score(p) for p in [0.10, 0.25, 0.30, 0.35, 0.40, 0.55, 0.60, 0.70]]
    assert scores == sorted(scores)


def test_p0_4_enum_matches_star_vocabulary_including_half():
    """P0-4: ConfidenceLevel 与 STAR_SCORE 词表完全一致 (含 ½)"""
    assert {e.value for e in ConfidenceLevel} == set(STAR_SCORE)
    assert ConfidenceLevel.HALF.value == '½'
    assert stars_to_score('½') == 0.5
    assert format_stars(0.5) == '½'


def test_p1_7_portal_assets_expose_hhad_star_and_caliber(tmp_path):
    """P1-7: 门户展示 HHAD 星级、标准词表与口径说明 (site/ 为 CI 生成产物)"""
    from scripts.build_site import write_assets
    write_assets(tmp_path)
    js = (tmp_path / 'assets' / 'app.js').read_text(encoding='utf-8')
    assert "STAR_SCORE={'½':0.5" in js
    assert '星级缺失' in js
    assert 'hhadConf' in js
    assert 'post_swot' in js and 'pre_swot' in js
    assert 'ROI' not in js


def test_p1_5_swot_guardrails_and_conf_old_stability():
    """P1-5: SWOT 加星受顶档/热度护栏约束, conf_old 二次融合不覆盖"""
    import swot_fusion_v3 as swot

    had = {'conf': '★★★★', 'odds': 1.6}
    notes, applied = swot.apply_swot_conf_adjust(had, '+1★', {'data_quality': {'score': 90}})
    assert applied is True
    assert had['conf'] == '★★½'  # 4.0→5.0 触发低赔热量陷阱封顶 2.5
    assert had['conf_old'] == '★★★★'
    assert any('热量陷阱' in n for n in notes)

    # 二次融合不覆盖 conf_old
    swot.apply_swot_conf_adjust(had, '+0.5★', {'data_quality': {'score': 90}})
    assert had['conf_old'] == '★★★★'

    had2 = {'conf': '★★★★', 'odds': 2.30}
    swot.apply_swot_conf_adjust(had2, '+1★', {'data_quality': {'score': 60}})
    assert had2['conf'] == '★★★★'  # 顶档护栏 (dq<80) 封顶 4.0


def test_p3_swot_guard_cap_uses_pre_star_and_never_downgrades_on_upgrade():
    """P3: 封顶条件基于加星前分数, 消除「加星反降星」路径 (与 engine.confidence 对齐)"""
    import swot_fusion_v3 as swot

    # 3.5★ +0.5★ + 低赔1.35: 旧逻辑误判 4.0★ 触发热量陷阱→2.5★; 新逻辑按 3.5★ 判封顶 3.0★
    had = {'conf': '★★★½', 'odds': 1.35}
    notes, applied = swot.apply_swot_conf_adjust(had, '+0.5★')
    assert applied is True
    assert had['conf'] == '★★★'
    assert had['conf_old'] == '★★★½'
    assert notes == ['低赔热门热度封顶★★★']

    # 3.0★ +1★ + 赔率1.70: 加星前 <3.5★, 不应触发任何低赔封顶
    had = {'conf': '★★★', 'odds': 1.70}
    notes, applied = swot.apply_swot_conf_adjust(had, '+1★')
    assert applied is True
    assert had['conf'] == '★★★★'
    assert notes == []

    # 4.0★ +1★ + 低赔1.60: 加星前已 ≥4.0★, 热量陷阱仍生效
    had = {'conf': '★★★★', 'odds': 1.60}
    notes, applied = swot.apply_swot_conf_adjust(had, '+1★')
    assert applied is True
    assert had['conf'] == '★★½'
    assert notes == ['低赔热量陷阱封顶★★½']

    # 无调整不触发护栏, 也不写 conf_old
    had = {'conf': '★★★★', 'odds': 1.60}
    notes, applied = swot.apply_swot_conf_adjust(had, '无调整')
    assert (notes, applied) == ([], False)
    assert 'conf_old' not in had


def test_p1_6_health_checks_star_caliber_and_value_domain(tmp_path):
    """P1-6: 健康检查识别非法星级口径与越界值域"""
    import sqlite3
    from storage.health import inspect_database

    db = tmp_path / 'pred_snapshots.db'
    conn = sqlite3.connect(str(db))
    conn.executescript(
        'CREATE TABLE star_snapshots(run_id TEXT, match_key TEXT, stars REAL, stars_caliber TEXT);'
        'CREATE TABLE snapshot_runs(run_id TEXT, stars_caliber TEXT);'
        'CREATE TABLE pred_snapshots(match_key TEXT, stars REAL, stars_caliber TEXT);')
    conn.execute("INSERT INTO snapshot_runs VALUES('r','unknown')")
    conn.execute("INSERT INTO star_snapshots VALUES('r','A',4.5,'bad_caliber')")
    conn.execute("INSERT INTO star_snapshots VALUES('r','B',9.0,'pre_swot')")
    conn.execute("INSERT INTO pred_snapshots VALUES('A',3.0,'pre_swot')")
    conn.commit()
    conn.close()
    item = inspect_database(db, 'pred_snapshots')
    names = {c['name']: c['count'] for c in item['orphan_checks']}
    assert names['star_snapshots_invalid_caliber'] == 1
    assert names['star_snapshots_invalid_stars'] == 1
    assert names['snapshot_runs_missing_caliber'] == 0
    assert any('star_snapshots_invalid_caliber=1' in w for w in item['warnings'])


def test_p1_8_unified_star_tiers_include_half_star():
    """P1-8: 评估分档统一且 ½ 归入低档/★ 档"""
    from engine.thresholds import (star_tier_band, star_tier_calibration,
                                   star_tier_stratified)
    from verification.core import calibrate_confidence

    assert star_tier_calibration(0.5) == '低(<2.5)'
    assert star_tier_calibration(4.0) == '高(4.0+)'
    assert star_tier_band(3.5) == '3-4★'
    assert star_tier_stratified(0.5) == '★'
    out = calibrate_confidence([{'pred_had_conf': '½', 'had_hit': 0}])
    assert out['calibration'][0]['level'] == '★½~★★'
    assert out['calibration'][0]['total'] == 1


def test_p1_9_star_distribution_monitor_detects_high_star_cliff(tmp_path, monkeypatch):
    """P1-9: 高星断崖监控 (只读, 不影响权重乘数)"""
    import sqlite3
    import gen_drift_state as gd

    db = tmp_path / 'regression.db'
    conn = sqlite3.connect(str(db))
    conn.execute('CREATE TABLE verify_history(verify_date TEXT, pred_had_conf TEXT, had_hit REAL)')
    rows = [('2026-11-01', '★★★★', 1)] * 5 + [('2026-11-02', '★★★', 1)] * 25
    rows += [('2026-12-01', '★★★', 1)] * 25
    conn.executemany('INSERT INTO verify_history VALUES(?,?,?)', rows)
    conn.commit()
    conn.close()
    monkeypatch.setattr(gd, 'DB', str(db))
    mon = gd.star_distribution_monitor()
    assert mon['caliber'] == 'post_swot'
    assert mon['high_star_cliff'] is True
    assert mon['high_star_drop_pp'] == 16.7
    assert mon['by_month']['2026-12']['high_ge_4'] == 0
