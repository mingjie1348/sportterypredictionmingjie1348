"""验证逻辑整改回归测试 (P0/P1/P2, 对应 verification_review_20261231 §4 场景)。"""
from __future__ import annotations

import sqlite3
from datetime import date, timedelta

import pytest

from data import pred_log
from data.sporttery import _parse_zqbfzb_match, parse_result
from engine.formatting import parse_pct_triple
from storage import sqlite as sqlite_store
from verification import core, stats
from verification import stats_recompute as sr
from verification.db_utils import latest_verified_history_filter
import scripts.settle_predictions as sp
import v215_verify


# ---------------------------------------------------------------- P0-1 _judge 白名单

@pytest.mark.parametrize('market', [
    'HAD', 'HAD_MODELDIR', 'HHAD', 'HHAD_NOPULL', 'TTG', 'CRS', 'HAFU'])
@pytest.mark.parametrize('pick', ['未开盘', '', None, '无预测', '待定', '数据未获取'])
def test_judge_rejects_placeholder_picks(market, pick):
    probs = {'_handicap': -1} if market.startswith('HHAD') else {}
    assert pred_log._judge(market, probs, pick, 2, 1, 1, 0) == (None, None)


def test_judge_whitelist_and_boundaries():
    # HAD
    assert pred_log._judge('HAD', {}, '胜', 2, 1) == ('胜', 1)
    assert pred_log._judge('HAD', {}, '平', 0, 0) == ('平', 1)
    assert pred_log._judge('HAD', {}, '负', 2, 1) == ('胜', 0)
    assert pred_log._judge('HAD', {}, '主胜', 2, 1) == (None, None)
    # HHAD: +1 受让盘
    assert pred_log._judge('HHAD', {'_handicap': 1}, '受让胜', 1, 0) == ('受让胜', 1)
    assert pred_log._judge('HHAD', {'_handicap': 1}, '让胜', 1, 0) == ('受让胜', 1)
    assert pred_log._judge('HHAD', {'_handicap': -1}, '让负', 0, 1) == ('让负', 1)
    assert pred_log._judge('HHAD', {}, '让胜', 1, 0) == (None, None)  # 无盘口
    # TTG
    assert pred_log._judge('TTG', {}, '3球', 2, 1) == ('3球', 1)
    assert pred_log._judge('TTG', {}, '2球/3球', 1, 1) == ('2球', 1)
    assert pred_log._judge('TTG', {}, '2球/3球', 3, 1) == ('4球', 0)
    assert pred_log._judge('TTG', {}, '6球', 3, 3) == ('6球', 1)
    assert pred_log._judge('TTG', {}, '7+球', 4, 3) == ('7+球', 1)
    assert pred_log._judge('TTG', {}, '7+球', 7, 3)[0] == '7+球'
    assert pred_log._judge('TTG', {}, '8球', 1, 0) == (None, None)
    # CRS
    assert pred_log._judge('CRS', {}, '2-1', 2, 1) == ('2-1', 1)
    assert pred_log._judge('CRS', {}, '2:1', 2, 1) == (None, None)
    assert pred_log._judge('CRS', {}, '2-1', 1, 2) == ('1-2', 0)
    # HAFU: 需半场
    assert pred_log._judge('HAFU', {}, '胜胜', 2, 1, 1, 0) == ('胜胜', 1)
    assert pred_log._judge('HAFU', {}, '平胜', 2, 1, 1, 1) == ('平胜', 1)
    assert pred_log._judge('HAFU', {}, '胜胜', 2, 1) == (None, None)
    assert pred_log._judge('HAFU', {}, '胜', 2, 1, 1, 0) == (None, None)
    assert pred_log._judge('HAFU', {}, '胜胜胜', 2, 1, 1, 0) == (None, None)
    # 未知市场
    assert pred_log._judge('FOO', {}, '胜', 2, 1) == (None, None)


# ---------------------------------------------------------------- P1-3 主推同源

def test_recompute_primary_hit_aligns_with_verify_prediction():
    for option, actual in (('HHAD受让胜', '让胜'), ('HHAD受让平', '让平'),
                           ('HHAD受让负', '让负')):
        pred = {'file': 'pred_test.json', 'meta': {},
                'prediction': {
                    'HAD': {}, 'HHAD': {},
                    'cross_market': {'primary_bet': {
                        'market': 'HHAD', 'option': option,
                    }},
                }}
        result = {
            'home': '主', 'away': '客', 'league': 'Test', 'goal_line': 1,
            'home_score': 1, 'away_score': 0, 'had_odds': None,
            'had_result': '胜', 'hhad_result': actual, 'total_goals': 1,
        }
        verified = core.verify_prediction(pred, result)
        assert verified['pb_hit'] is True
        row = {'primary_market': 'HHAD', 'pb_option': option,
               'actual_hhad': actual}
        assert stats.recompute_primary_hit(row) is verified['pb_hit']
    # 选项与市场不匹配 → None
    assert stats.recompute_primary_hit(
        {'primary_market': 'HAD', 'pb_option': 'HHAD让胜', 'actual_had': '胜'}) is None


# ---------------------------------------------------------------- P2 边界/解析

def _pred(hf_main='', top3=''):
    return {'file': 'pred_test.json', 'meta': {},
            'prediction': {
                'HAD': {'dir': '胜', 'p': '50%/30%/20%', 'conf': '★★★★'},
                'HHAD': {'dir': '让胜'},
                'score': {'top3': top3},
                'half_full': {'main': hf_main},
                'total_goals': {'main': '3球'},
            }}


def _result(**kw):
    base = {'home': '主', 'away': '客', 'league': 'Test', 'goal_line': -1,
            'home_score': 2, 'away_score': 1, 'had_odds': None,
            'had_result': '胜', 'hhad_result': '让胜', 'total_goals': 3,
            'half_home': 1, 'half_away': 0}
    base.update(kw)
    return base


@pytest.mark.parametrize('hf_main,expected_combo,expected_hit', [
    ('平胜(35.2%)', '平胜', False),
    (' 胜胜(35%)', '胜胜', True),
    ('主推:胜胜', '胜胜', True),
    ('主推：平负(25%)', '平负', False),
    ('未开盘', '', None),
])
def test_verify_prediction_half_full_parsing(hf_main, expected_combo, expected_hit):
    out = core.verify_prediction(_pred(hf_main=hf_main), _result())
    assert out['pred_hf_combo'] == expected_combo
    assert out['hf_hit'] is expected_hit


@pytest.mark.parametrize('top3', [
    '2-1:18.5%/1-0:12.0%/1-1:10.0%',
    '2-1(18%)/1-0(12%)',
    '2-1：18%/1-0：12%',
    '2-1 18%',
])
def test_verify_prediction_top3_variants(top3):
    out = core.verify_prediction(_pred(top3=top3), _result())
    assert out['score_hit'] is True


def test_verify_prediction_missing_half_and_negative_total_goals():
    out = core.verify_prediction(
        _pred(hf_main='胜胜'), _result(total_goals=-1, half_home=None, half_away=None))
    assert out['hf_hit'] is None
    assert out['tg_hit'] is None
    assert out['actual_tg'] == ''
    # 半场 0:0 与缺失不同: 0:0 + 全场 2:1 → 平胜
    out2 = core.verify_prediction(
        _pred(hf_main='平胜'), _result(half_home=0, half_away=0))
    assert out2['hf_hit'] is True
    assert out2['actual_hf'] == '平胜'


def test_verify_prediction_missing_score_not_judged():
    out = core.verify_prediction(
        _pred(top3='2-1(18%)'),
        _result(home_score=None, away_score=None, total_goals=-1,
                half_home=None, half_away=None))
    assert out['actual_score'] == '数据未获取'
    assert out['score_hit'] is None
    assert out['tg_hit'] is None
    assert out['hf_hit'] is None


def test_probability_sum_105_rejected_by_rps_and_brier():
    rows = [
        {'pred_had_p': '50%/30%/25%', 'pred_had_dir': '胜', 'had_hit': True,
         'actual_had': '胜'},
        {'pred_had_p': '50%/30%/20%', 'pred_had_dir': '胜', 'had_hit': True,
         'actual_had': '胜'},
    ]
    assert parse_pct_triple('50%/30%/25%') is None
    rps = core.calculate_rps(rows)
    assert rps['n_samples'] == 1
    brier = stats.calculate_brier_score(rows)
    assert brier['n'] == 1


# ---------------------------------------------------------------- P2 异常输入

def test_parse_result_500com_missing_keys_no_keyerror():
    out = parse_result({'source': '500.com', 'home_score': 1, 'away_score': 0})
    assert out['had_result'] == '数据未获取'
    assert out['hhad_result'] == '数据未获取'
    assert out['home'] == '' and out['league'] == ''
    assert out['total_goals'] == 1


def test_parse_zqbfzb_match_invalid_score_no_exception():
    out = _parse_zqbfzb_match('周六001', {
        'sectionsNo999': 'a:b', 'sectionsNo1': '0:0',
        'homeTeamAllName': '主', 'awayTeamAllName': '客',
        'matchDate': '2026-11-28', 'matchId': 1,
    })
    assert out['winFlag'] == ''
    assert out['sectionsNo999'] == 'a:b'


# ---------------------------------------------------------------- P2 calibrate_confidence 子集分母

def test_calibrate_confidence_uses_probability_subset_as_denominator():
    rows = [
        {'pred_had_conf': '★★★★', 'pred_had_p': '70%/20%/10%',
         'pred_had_dir': '胜', 'had_hit': True, 'actual_had': '胜'},
        {'pred_had_conf': '★★★★', 'pred_had_p': None,
         'pred_had_dir': '胜', 'had_hit': False, 'actual_had': '胜'},
        {'pred_had_conf': '★★★★', 'pred_had_p': None,
         'pred_had_dir': '胜', 'had_hit': False, 'actual_had': '胜'},
    ]
    out = core.calibrate_confidence(rows)
    tier = next(r for r in out['calibration'] if r['total'] == 3)
    assert tier['rate'] == pytest.approx(33.3, abs=0.1)
    assert tier['n_with_prob'] == 1
    assert tier['rate_with_prob'] == 100.0
    assert tier['mean_pred'] == pytest.approx(0.7)
    assert tier['gap'] == pytest.approx(0.3)


# ---------------------------------------------------------------- P0-1 / P0-2 settle

def _snapshot_db(tmp_path, monkeypatch):
    path = tmp_path / 'pred_snapshots.db'
    monkeypatch.setattr(pred_log, 'db_path', lambda: str(path))
    monkeypatch.setattr(pred_log, 'history_db_path',
                        lambda: str(tmp_path / 'missing_history.db'))
    monkeypatch.setattr(pred_log, 'resolve_history_match_id', lambda *_a: None)
    conn = pred_log.connect(str(path))
    conn.close()
    return path


def _insert_pending(path, match_key, match_date, rows):
    conn = sqlite_store.connect(path)
    for market, pick, probs in rows:
        conn.execute(
            'INSERT INTO pred_snapshots(match_key, match_date, market, probs, pick) '
            'VALUES(?,?,?,?,?)', (match_key, match_date, market, probs, pick))
    conn.commit()
    conn.close()


def test_settle_expected_mismatch_rolls_back(tmp_path, monkeypatch):
    path = _snapshot_db(tmp_path, monkeypatch)
    monkeypatch.setattr(pred_log, 'connect',
                        lambda *_a, **_k: sqlite_store.connect(path))
    _insert_pending(path, '周六001', '2026-11-01', [
        ('HAD', '胜', '50%/30%/20%'), ('HHAD', '让胜', '{"_handicap": -1}'),
    ])
    with pytest.raises(ValueError):
        pred_log.settle('周六001', 3, 1, match_date='2026-11-01',
                        expected=3, strict=True)
    conn = sqlite_store.connect(path, read_only=True)
    row = conn.execute(
        "SELECT COUNT(*) FROM pred_snapshots WHERE settled_at IS NULL "
        "AND home_score IS NULL AND hit IS NULL").fetchone()
    conn.close()
    assert row[0] == 2

    n = pred_log.settle('周六001', 3, 1, match_date='2026-11-01',
                        expected=2, strict=True)
    assert n == 2
    conn = sqlite_store.connect(path, read_only=True)
    rows = conn.execute(
        'SELECT market, hit, actual, home_score, away_score FROM pred_snapshots '
        'ORDER BY market').fetchall()
    conn.close()
    assert rows == [('HAD', 1, '胜', 3, 1), ('HHAD', 1, '让胜', 3, 1)]


def test_settle_void_marks_only_pending_rows(tmp_path, monkeypatch):
    path = _snapshot_db(tmp_path, monkeypatch)
    monkeypatch.setattr(pred_log, 'connect',
                        lambda *_a, **_k: sqlite_store.connect(path))
    _insert_pending(path, '周五004', '2026-11-28', [
        ('HAD', '胜', '50%/30%/20%'), ('HHAD', '让胜', '50%/30%/20%'),
    ])
    assert pred_log.settle_void('周五004', '2026-11-28') == 2
    assert pred_log.settle_void('周五004', '2026-11-28') == 0
    conn = sqlite_store.connect(path, read_only=True)
    rows = conn.execute(
        'SELECT settled_at IS NOT NULL, hit, actual FROM pred_snapshots').fetchall()
    conn.close()
    assert rows == [(1, None, '无效场次'), (1, None, '无效场次')]
    # 无效场次标记后不应再出现在 unsettled 待结算列表
    assert pred_log.unsettled(include_today=True) == []


def _pending_row(match_key, md, market='HAD'):
    return {'match_key': match_key, 'match_date': md, 'home': '主', 'away': '客',
            'market': market}


@pytest.fixture
def sp_env(monkeypatch):
    monkeypatch.setattr(sp, '_load_historical_scores', lambda _dates: {})
    monkeypatch.setattr(sp, '_undecidable', lambda *_a: [])
    monkeypatch.setattr(sp, 'link_history', lambda: 0)
    monkeypatch.setattr(sp, 'fetch_match_results', lambda _rng: {})
    return monkeypatch


def test_settle_pending_days0_unlimited_and_backlog(sp_env):
    old_md = (date.today() - timedelta(days=30)).strftime('%Y-%m-%d')
    rows = [_pending_row('周日001', old_md, 'HAD'),
            _pending_row('周日001', old_md, 'HHAD')]
    sp_env.setattr(sp, 'unsettled', lambda **_k: list(rows))

    # days=14: 超窗 → backlog, 不结算
    called = []
    sp_env.setattr(sp, 'settle', lambda *a, **k: called.append((a, k)) or 2)
    s14 = sp.settle_pending(days=14, verbose=False)
    assert s14['out_of_window_rows'] == 2
    assert s14['backlog']['rows'] == 2 and s14['backlog']['matches'] == 1
    assert s14['backlog']['oldest'] == old_md
    assert s14['settled_rows'] == 0 and called == []

    # days=0: 不限窗口, 正常结算
    sp_env.setattr(sp, 'fetch_match_results', lambda rng: {
        '周日001': {'matchDate': old_md, 'sectionsNo999': '2:1',
                    'sectionsNo1': '1:0', 'matchResultStatus': '1'}})
    s0 = sp.settle_pending(days=0, verbose=False)
    assert s0['unlimited'] is True
    assert s0['settled_matches'] == 1 and s0['settled_rows'] == 2
    assert len(called) == 1
    assert called[0][0][:3] == ('周日001', 2, 1)
    kw = called[0][1]
    assert kw['expected'] == 2 and kw['match_date'] == old_md


def test_settle_pending_rejects_invalid_date_and_missing_result_date(sp_env):
    rows = [_pending_row('周六001', 'not-a-date'),
            _pending_row('周六002', '2026-11-28')]
    sp_env.setattr(sp, 'unsettled', lambda **_k: list(rows))
    sp_env.setattr(sp, 'fetch_match_results', lambda rng: {
        '周六002': {'matchDate': '', 'sectionsNo999': '2:1'}})
    called = []
    sp_env.setattr(sp, 'settle', lambda *a, **k: called.append(1) or 1)
    s = sp.settle_pending(days=0, verbose=False)
    assert s['invalid_match_date_rows'] == 1
    assert s['settled_rows'] == 0 and called == []
    assert s['skipped_matches'] == 1
    assert s['skip_reasons'] == {'赛果缺少比赛日(拒绝匹配)': 1}


# ---------------------------------------------------------------- P1-1 stats 重算

def _stats_db(tmp_path):
    path = tmp_path / 'regression.db'
    conn = sqlite3.connect(path)
    conn.execute('CREATE TABLE verify_history ('
                 'verify_date TEXT, match_key TEXT, pred_file TEXT, '
                 'had_hit INTEGER, hhad_hit INTEGER, score_hit INTEGER, '
                 'hf_hit INTEGER, tg_hit INTEGER, pb_hit INTEGER, '
                 'primary_hit INTEGER, total_goals INTEGER, '
                 'rps_score REAL, log_loss REAL, hhad_rps_score REAL, '
                 'hhad_log_loss REAL, pred_had_p TEXT, pred_had_dir TEXT, '
                 'actual_had TEXT, pred_hhad_p TEXT, actual_hhad TEXT)')
    conn.execute(
        'CREATE TABLE verify_stats (verify_date TEXT, '
        + ', '.join(f'{c} REAL' for c in sr._AGG_COLUMNS)
        + ', stats_only INTEGER DEFAULT 0)')
    return path, conn


def _detail_row(md, i, **kw):
    row = {'verify_date': md, 'match_key': f'K{i}', 'pred_file': 'p.json',
           'had_hit': 1 if i % 2 else 0, 'hhad_hit': 0, 'score_hit': 0,
           'hf_hit': 1 if i < 9 else 0, 'tg_hit': 0, 'pb_hit': 1,
           'primary_hit': 1, 'total_goals': i % 4, 'rps_score': 0.2,
           'log_loss': round(0.8 + i * 0.01, 4), 'hhad_rps_score': 0.3,
           'hhad_log_loss': 1.0, 'pred_had_p': '50%/30%/20%',
           'pred_had_dir': '胜', 'actual_had': '胜',
           'pred_hhad_p': '40%/30%/30%', 'actual_hhad': '让胜'}
    row.update(kw)
    return row


def test_recompute_verify_stats_from_full_detail_and_idempotent(tmp_path):
    path, conn = _stats_db(tmp_path)
    md = '2026-11-08'
    rows = [_detail_row(md, i) for i in range(30)]
    cols = list(rows[0])
    conn.executemany(
        f"INSERT INTO verify_history({','.join(cols)}) VALUES({','.join(['?']*len(cols))})",
        [tuple(r[c] for c in cols) for r in rows])
    # 模拟被「只含 5 场的新 run」覆盖的旧 stats
    conn.execute('INSERT INTO verify_stats(verify_date, total, hf_hits, '
                 'avg_log_loss, stats_only) VALUES(?,?,?,?,?)',
                 (md, 5, 0, 1.2402, 0))
    conn.commit()

    computed, changed = sr.recompute_verify_stats(conn, md, write=True)
    conn.commit()
    assert computed['total'] == 30
    assert computed['has_pred'] == 30
    assert computed['hf_hits'] == 9
    assert computed['avg_log_loss'] == pytest.approx(
        round(sum(r['log_loss'] for r in rows) / 30, 4))
    assert 'total' in changed and 'hf_hits' in changed

    stored = conn.execute(
        'SELECT total, hf_hits, avg_log_loss, stats_only FROM verify_stats '
        'WHERE verify_date=?', (md,)).fetchone()
    assert stored[:3] == (30, 9, computed['avg_log_loss'])
    assert stored[3] == 0

    # 幂等: 二次重算无列变化
    _, changed2 = sr.recompute_verify_stats(conn, md, write=True)
    assert changed2 == []
    conn.close()


def test_recompute_verify_stats_counts_no_pred_rows_and_skips_negative_goals(tmp_path):
    path, conn = _stats_db(tmp_path)
    md = '2026-11-09'
    rows = [
        _detail_row(md, 0, had_hit=1, total_goals=3),
        _detail_row(md, 1, had_hit=0, total_goals=2),
        _detail_row(md, 2, had_hit=None, total_goals=-1),
        _detail_row(md, 3, pred_file='无', had_hit=1, total_goals=0),
    ]
    cols = list(rows[0])
    conn.executemany(
        f"INSERT INTO verify_history({','.join(cols)}) VALUES({','.join(['?']*len(cols))})",
        [tuple(r[c] for c in cols) for r in rows])
    conn.execute('INSERT INTO verify_stats(verify_date, total) VALUES(?,?)', (md, 0))
    conn.commit()

    computed, _ = sr.recompute_verify_stats(conn, md, write=True)
    assert computed['total'] == 4
    assert computed['has_pred'] == 3
    assert computed['avg_goals'] == pytest.approx(2.5)
    assert computed['had_denom'] == 2 and computed['had_hits'] == 1
    conn.close()


def test_latest_verified_history_filter_keeps_all_detail_rows():
    conn = sqlite3.connect(':memory:')
    conn.execute('CREATE TABLE verify_history (verify_date TEXT, run_id TEXT)')
    conn.executemany('INSERT INTO verify_history VALUES(?,?)', [
        ('2026-11-27', 'R1'), ('2026-11-27', 'R2'), (None, 'R1')])
    n = conn.execute(
        'SELECT COUNT(*) FROM verify_history WHERE '
        + latest_verified_history_filter()).fetchone()[0]
    assert n == 2
    conn.close()


def test_get_historical_stats_total_matches_equals_detail(tmp_path, monkeypatch):
    path = tmp_path / 'regression.db'
    monkeypatch.setattr(v215_verify, 'DB_PATH', str(path))
    v215_verify.init_db()
    conn = sqlite_store.connect(path)
    conn.executemany(
        "INSERT INTO verify_history(verify_date, match_key, run_id, pred_file, "
        "pred_had_dir, had_hit) VALUES(?,?,?,?,?,?)", [
            ('2026-11-27', 'OLD', 'R1', 'pred.json', '胜', 1),
            ('2026-11-27', 'NEW', 'R2', 'pred.json', '胜', 0),
            ('2026-11-27', 'NOP', 'R2', '无', '', None),
        ])
    conn.commit()
    conn.close()
    st = v215_verify.get_historical_stats()
    assert st['total_matches'] == 3
    assert st['total_pred'] == 2
    assert (st['total_had'], st['total_had_denom']) == (1, 2)
