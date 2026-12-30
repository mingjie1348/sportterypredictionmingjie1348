"""统一存储基础层 (layout / schema / store) 的契约测试。"""
from __future__ import annotations

import json
import sqlite3

import pytest

from storage import LAYOUT, PORTAL_SCHEMA_VERSION, PORTAL_TABLES, PortalStore, Store, get_store
from storage import schema
from storage.layout import (DATABASE_DOMAINS, PORTAL_SOURCE_FILENAMES,
                            SECONDARY_DB_FILENAMES, STATE_FILENAMES, get_layout)
from storage.migrations import Migration, MigrationError, migrate


# ---------------------------------------------------------------------------
# layout
# ---------------------------------------------------------------------------

def test_layout_is_single_source_of_truth(tmp_path):
    lay = get_layout(tmp_path)
    assert lay.root == tmp_path.resolve()
    assert lay.predictions == tmp_path / 'predictions'
    assert lay.primary_db == tmp_path / 'predictions' / 'portal.db'
    assert lay.regression_db == tmp_path / 'predictions' / 'regression.db'
    assert lay.baseline == tmp_path / 'baseline'


def test_layout_databases_include_primary_and_secondaries():
    dbs = LAYOUT.databases()
    assert dbs['portal'] == LAYOUT.primary_db
    assert set(dbs) == {'portal'} | set(SECONDARY_DB_FILENAMES)
    for key, name in SECONDARY_DB_FILENAMES.items():
        assert dbs[key].name == name


def test_layout_domains_and_sources_are_declared():
    assert set(DATABASE_DOMAINS) == set(SECONDARY_DB_FILENAMES.values())
    assert LAYOUT.database_domains() == DATABASE_DOMAINS
    sources = LAYOUT.portal_sources()
    assert set(sources) == set(PORTAL_SOURCE_FILENAMES)
    assert LAYOUT.state_files().keys() == set(STATE_FILENAMES)


def test_layout_rejects_unknown_keys():
    with pytest.raises(KeyError):
        LAYOUT.secondary_db('nope')
    with pytest.raises(KeyError):
        LAYOUT.portal_source('nope')
    with pytest.raises(KeyError):
        LAYOUT.state_file('nope')


def test_layout_resolve_and_is_within(tmp_path):
    lay = get_layout(tmp_path)
    assert lay.resolve('predictions/x.json') == (tmp_path / 'predictions' / 'x.json').resolve()
    assert lay.is_within(lay.predictions / 'a.db')
    assert not lay.is_within(tmp_path.parent / 'outside')


# ---------------------------------------------------------------------------
# schema
# ---------------------------------------------------------------------------

def test_portal_migrations_are_contiguous_and_checksummed():
    versions = [m.version for m in schema.PORTAL_MIGRATIONS]
    assert versions == list(range(1, len(versions) + 1))
    assert all(isinstance(m, type(schema.PORTAL_MIGRATIONS[0])) for m in schema.PORTAL_MIGRATIONS)
    assert all(m.checksum for m in schema.PORTAL_MIGRATIONS)
    assert schema.PORTAL_SCHEMA_VERSION == versions[-1] == PORTAL_SCHEMA_VERSION


def test_portal_tables_and_descriptions():
    assert list(PORTAL_TABLES) == list(schema.table_descriptions())
    assert all(isinstance(v, str) and v for v in PORTAL_TABLES.values())
    assert 'CREATE TABLE IF NOT EXISTS batches' in schema.PORTAL_SCHEMA
    assert 'CREATE INDEX' in schema.PORTAL_SCHEMA


def test_migrate_applies_portal_migrations_with_ledger(tmp_path):
    db = tmp_path / 'portal.db'
    conn = sqlite3.connect(str(db))
    done = migrate(conn, schema.PORTAL_MIGRATIONS, domain=schema.PORTAL_DOMAIN)
    assert done == list(range(1, schema.PORTAL_SCHEMA_VERSION + 1))
    rows = conn.execute(
        'SELECT domain,version,name,checksum FROM schema_migrations ORDER BY version').fetchall()
    assert [r[1] for r in rows] == list(range(1, schema.PORTAL_SCHEMA_VERSION + 1))
    assert all(r[0] == 'portal' for r in rows)
    assert conn.execute('PRAGMA user_version').fetchone()[0] == schema.PORTAL_SCHEMA_VERSION
    for t in PORTAL_TABLES:
        assert conn.execute(f'SELECT count(*) FROM {t}').fetchone()[0] == 0
    # 幂等: 二次应用无新增
    assert migrate(conn, schema.PORTAL_MIGRATIONS, domain=schema.PORTAL_DOMAIN) == []
    conn.close()


def test_migrate_rejects_fingerprint_change(tmp_path):
    conn = sqlite3.connect(str(tmp_path / 'p.db'))
    migrate(conn, (schema.PORTAL_MIGRATIONS[0],), domain='portal', target=1)
    tampered = (Migration(version=1, name='portal_core',
                          statements=('CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)',)),)
    with pytest.raises(MigrationError):
        migrate(conn, tampered, domain='portal')
    conn.close()


# ---------------------------------------------------------------------------
# store 门面
# ---------------------------------------------------------------------------

def test_get_store_and_layers():
    s = get_store()
    assert isinstance(s, Store)
    assert isinstance(s.portal, PortalStore)
    assert s.portal.db_path == LAYOUT.primary_db
    layers = s.layers()
    assert layers['primary']['count'] == 1
    assert layers['secondary']['count'] == len(SECONDARY_DB_FILENAMES)
    assert layers['portal_sources']['count'] == len(PORTAL_SOURCE_FILENAMES)
    assert layers['prediction_files']['count'] == len(LAYOUT.prediction_files())
    assert layers['state_files']['count'] == len(STATE_FILENAMES)


def test_store_connection_and_atomic_json(tmp_path):
    lay = get_layout(tmp_path)
    s = Store(lay)
    with s.connection(':memory:') as conn:
        assert conn.execute('SELECT 1').fetchone()[0] == 1
    target = 'predictions/artifacts/check.json'
    s.write_json(target, {'a': 1}, ensure_ascii=False)
    assert s.read_json(target) == {'a': 1}
    assert json.loads((lay.predictions / 'artifacts' / 'check.json').read_text(encoding='utf-8')) == {'a': 1}


def test_portal_store_build_and_payload(tmp_path):
    """用独立空布局建库, 验证迁移台账与 payload 结构。"""
    lay = get_layout(tmp_path)
    lay.predictions.mkdir(parents=True, exist_ok=True)
    s = Store(lay)
    db = tmp_path / 'portal.db'
    stats = s.portal.build(db, export=False)
    assert set(stats) == {'batches', 'matches', 'v2', 'recheck', 'analytics'}
    conn = sqlite3.connect(str(db))
    assert conn.execute('PRAGMA user_version').fetchone()[0] == PORTAL_SCHEMA_VERSION
    assert conn.execute('SELECT count(*) FROM schema_migrations').fetchone()[0] == len(schema.PORTAL_MIGRATIONS)
    conn.close()
    p = s.portal.read_payload(db)
    assert p['db']['primary'] is True
    assert p['db']['domain'] == schema.PORTAL_DOMAIN
    assert p['db']['schema_version'] == str(PORTAL_SCHEMA_VERSION)
    assert p['db']['table_desc'] == schema.table_descriptions()
    assert set(p['db']['layers']) == set(s.layers())
    assert p['batches'] == [] and p['backtest']['available'] is False
    assert p['analytics'] is None          # 无分析快照时优雅降级
    assert s.portal.stats(db) == {t: 0 for t in PORTAL_TABLES}


def test_portal_store_ensure_creates_missing_db(tmp_path):
    lay = get_layout(tmp_path)
    lay.predictions.mkdir(parents=True, exist_ok=True)
    s = Store(lay)
    db = tmp_path / 'later.db'
    assert not db.is_file()
    s.portal.ensure(db)
    assert db.is_file()
    assert s.portal.ensure(db) is None


def test_export_snapshots_merges_existing_rows_on_empty_ci_db(tmp_path):
    """云端空 regression.db 只产出当天验证时, 快照须与既有历史合并而非覆盖。"""
    lay = get_layout(tmp_path)
    lay.predictions.mkdir(parents=True, exist_ok=True)
    s = Store(lay)
    s.write_json('predictions/verify_details_snapshot.json', {'rows': [
        {'pf': 'pred_A.json', 'mk': '周一001', 'vd': '261201', 'md': '261201'},
        {'pf': 'pred_B.json', 'mk': '周二001', 'vd': '261202'},
    ]})
    s.write_json('predictions/verify_stats_snapshot.json', {'rows': [
        {'date': '261201', 'total': 2}, {'date': '261202', 'total': 3},
    ]})
    conn = sqlite3.connect(str(lay.regression_db))
    conn.execute('CREATE TABLE verify_history (pred_file TEXT, match_key TEXT, '
                 'verify_date TEXT, match_date TEXT, had_result TEXT, hhad_result TEXT, '
                 'home_score INTEGER, away_score INTEGER, had_hit INTEGER, hhad_hit INTEGER, '
                 'score_hit INTEGER, roi_return REAL, rps_score REAL, guide_hit INTEGER, '
                 'primary_hit INTEGER, goal_line TEXT, total_goals INTEGER)')
    conn.execute('CREATE TABLE verify_stats (verify_date TEXT, total INTEGER, '
                 'has_pred INTEGER, had_rate REAL, hhad_rate REAL, avg_roi REAL, '
                 'avg_rps REAL, guide_rate REAL, primary_rate REAL, brier_score REAL)')
    conn.execute("INSERT INTO verify_history VALUES ('pred_B.json','周二001','261223',"
                 "'261223','胜','让胜',2,1,1,1,0,1.5,0.2,1,1,'-1',3)")
    conn.execute("INSERT INTO verify_stats VALUES ('261223',1,1,1.0,1.0,1.5,0.2,1.0,1.0,0.1)")
    conn.commit()
    conn.close()
    s.portal.export_snapshots()
    vd = json.loads(lay.verify_details_snapshot.read_text(encoding='utf-8'))['rows']
    assert [(r['pf'], r['mk']) for r in vd] == [('pred_A.json', '周一001'),
                                                 ('pred_B.json', '周二001')]
    assert vd[1]['hadResult'] == '胜'      # 新结果覆盖同一场旧记录
    assert vd[0]['vd'] == '261201'         # 历史明细保留
    vs = json.loads(lay.verify_stats_snapshot.read_text(encoding='utf-8'))['rows']
    assert [r['date'] for r in vs] == ['261223', '261202', '261201']


def test_export_snapshots_merges_existing_rows_on_empty_ci_db(tmp_path):
    """云端空 regression.db 只产出当天验证时, 快照须与既有历史合并而非覆盖。"""
    lay = get_layout(tmp_path)
    lay.predictions.mkdir(parents=True, exist_ok=True)
    s = Store(lay)
    s.write_json('predictions/verify_details_snapshot.json', {'rows': [
        {'pf': 'pred_A.json', 'mk': '周一001', 'vd': '261201', 'md': '261201'},
        {'pf': 'pred_B.json', 'mk': '周二001', 'vd': '261202'},
    ]})
    s.write_json('predictions/verify_stats_snapshot.json', {'rows': [
        {'date': '261201', 'total': 2}, {'date': '261202', 'total': 3},
    ]})
    conn = sqlite3.connect(str(lay.regression_db))
    conn.execute('CREATE TABLE verify_history (pred_file TEXT, match_key TEXT, '
                 'verify_date TEXT, match_date TEXT, had_result TEXT, hhad_result TEXT, '
                 'home_score INTEGER, away_score INTEGER, had_hit INTEGER, hhad_hit INTEGER, '
                 'score_hit INTEGER, roi_return REAL, rps_score REAL, guide_hit INTEGER, '
                 'primary_hit INTEGER, goal_line TEXT, total_goals INTEGER)')
    conn.execute('CREATE TABLE verify_stats (verify_date TEXT, total INTEGER, '
                 'has_pred INTEGER, had_rate REAL, hhad_rate REAL, avg_roi REAL, '
                 'avg_rps REAL, guide_rate REAL, primary_rate REAL, brier_score REAL)')
    conn.execute("INSERT INTO verify_history VALUES ('pred_B.json','周二001','261223',"
                 "'261223','胜','让胜',2,1,1,1,0,1.5,0.2,1,1,'-1',3)")
    conn.execute("INSERT INTO verify_stats VALUES ('261223',1,1,1.0,1.0,1.5,0.2,1.0,1.0,0.1)")
    conn.commit()
    conn.close()
    s.portal.export_snapshots()
    vd = json.loads(lay.verify_details_snapshot.read_text(encoding='utf-8'))['rows']
    assert [(r['pf'], r['mk']) for r in vd] == [('pred_A.json', '周一001'),
                                                 ('pred_B.json', '周二001')]
    assert vd[1]['hadResult'] == '胜'      # 新结果覆盖同一场旧记录
    assert vd[0]['vd'] == '261201'         # 历史明细保留
    vs = json.loads(lay.verify_stats_snapshot.read_text(encoding='utf-8'))['rows']
    assert [r['date'] for r in vs] == ['261223', '261202', '261201']


def test_portal_build_ingests_initial_odds_and_intent(tmp_path):
    """v4: 预测文件里的初赔信号/庄家意图/数据源应入库并可在页面 payload 读取。"""
    lay = get_layout(tmp_path)
    lay.predictions.mkdir(parents=True, exist_ok=True)
    s = Store(lay)
    s.write_json('predictions/pred_20261223_周二.json', {
        'saved_at': '2026-12-22 15:28:15',
        'meta': {'周二001': {'home': '布拉加', 'away': '维塞乌', 'league': '葡超',
                             'match_date': '2026-12-23'}},
        'results': {'周二001': {
            'HAD': {'dir': '胜', 'odds': 1.32, 'p': '70%/21%/8%', 'conf': '★★★'},
            'HHAD': {'dir': '让平', 'handicap': -1.0, 'p': '32%/33%/35%'},
            'initial': {'ouzhi_init': '1.36/4.53/6.95', 'ouzhi_now': '1.40/4.70/6.15',
                        'ouzhi_n': 2, 'yazhi_init': '-1.25', 'yazhi_now': '-1.25',
                        'dx_init': '-2.75', 'dx_now': '-3.00'},
            'bookmaker_intent': {'tier': 'fade', 'tier_label': '弃赛',
                                 'model_move_rel_pct': -3.9, 'note': '资金相背'},
            'market_gl_source': '500.com初赔(2家)',
        }},
    })
    st = s.portal.build(export=False)
    assert st['matches'] == 1
    p = s.portal.read_payload()
    m = p['batches'][0]['matches'][0]
    assert m['initial']['ouzhi_init'] == '1.36/4.53/6.95'
    assert m['initial']['dx_now'] == '-3.00'
    assert m['intent']['tier'] == 'fade' and m['intent']['tier_label'] == '弃赛'
    assert m['marketGlSource'] == '500.com初赔(2家)'


def test_portal_build_ingests_initial_odds_and_intent(tmp_path):
    """v4: 预测文件里的初赔信号/庄家意图/数据源应入库并可在页面 payload 读取。"""
    lay = get_layout(tmp_path)
    lay.predictions.mkdir(parents=True, exist_ok=True)
    s = Store(lay)
    s.write_json('predictions/pred_20261223_周二.json', {
        'saved_at': '2026-12-22 15:28:15',
        'meta': {'周二001': {'home': '布拉加', 'away': '维塞乌', 'league': '葡超',
                             'match_date': '2026-12-23'}},
        'results': {'周二001': {
            'HAD': {'dir': '胜', 'odds': 1.32, 'p': '70%/21%/8%', 'conf': '★★★'},
            'HHAD': {'dir': '让平', 'handicap': -1.0, 'p': '32%/33%/35%'},
            'initial': {'ouzhi_init': '1.36/4.53/6.95', 'ouzhi_now': '1.40/4.70/6.15',
                        'ouzhi_n': 2, 'yazhi_init': '-1.25', 'yazhi_now': '-1.25',
                        'dx_init': '-2.75', 'dx_now': '-3.00'},
            'bookmaker_intent': {'tier': 'fade', 'tier_label': '弃赛',
                                 'model_move_rel_pct': -3.9, 'note': '资金相背'},
            'market_gl_source': '500.com初赔(2家)',
        }},
    })
    st = s.portal.build(export=False)
    assert st['matches'] == 1
    p = s.portal.read_payload()
    m = p['batches'][0]['matches'][0]
    assert m['initial']['ouzhi_init'] == '1.36/4.53/6.95'
    assert m['initial']['dx_now'] == '-3.00'
    assert m['intent']['tier'] == 'fade' and m['intent']['tier_label'] == '弃赛'
    assert m['marketGlSource'] == '500.com初赔(2家)'

def test_read_payload_falls_back_to_same_match_verification(tmp_path):
    """重复预测批次未单独入库验证时, 按同场次编号+日期复用已验证详情。"""
    lay = get_layout(tmp_path)
    lay.predictions.mkdir(parents=True, exist_ok=True)
    s = Store(lay)
    s.write_json('predictions/pred_20261113_周五.json', {
        'saved_at': '2026-11-13 18:00:00',
        'meta': {'周五002': {'home': '甲队', 'away': '乙队', 'league': '测试联',
                             'match_date': '2026-11-14'}},
        'results': {'周五002': {
            'HAD': {'dir': '胜', 'odds': 1.8, 'p': '50%/25%/25%', 'conf': '★★'},
        }},
    })
    s.write_json('predictions/verify_details_snapshot.json', {'rows': [
        {'pf': 'pred_20261114_周五.json', 'mk': '周五002', 'vd': '2026-11-13',
         'md': '2026-11-14', 'hadResult': '胜', 'hhadResult': '让胜',
         'hs': 2, 'as': 1, 'hadHit': 1, 'hhadHit': 1, 'scoreHit': 0,
         'roi': 0.5, 'rps': 0.2, 'guideHit': 1, 'primaryHit': 1,
         'goalLine': '-1', 'tg': 3},
    ]})
    s.write_json('predictions/verify_stats_snapshot.json', {'rows': []})
    s.portal.build(export=False)
    p = s.portal.read_payload()
    m = p['batches'][0]['matches'][0]
    assert m['verify'] is not None
    assert m['verify']['hs'] == 2 and m['verify']['hadHit'] == 1
    assert m['verify']['hadResult'] == '胜'


def test_portal_hafu_prediction_and_verification_in_payload(tmp_path):
    """v7: 半全场预测主推/Top3 与半场比分/半全场赛果/命中应进入页面 payload。"""
    lay = get_layout(tmp_path)
    lay.predictions.mkdir(parents=True, exist_ok=True)
    s = Store(lay)
    s.write_json('predictions/pred_20261223_周二.json', {
        'saved_at': '2026-12-22 15:28:15',
        'meta': {'周二001': {'home': '甲队', 'away': '乙队', 'league': '测试联',
                             'match_date': '2026-12-23'}},
        'results': {'周二001': {
            'HAD': {'dir': '胜', 'odds': 1.60, 'p': '60%/23%/17%', 'conf': '★★★'},
            'score': {'top3': '1-1:11.2 2-1:15.4 0-1:10.7'},
            'half_full': {'main': '胜胜(42.8%)', 'top3': '胜胜:42.8 平胜:19.4 平平:14.1',
                          'recalibrated': False, 'market_used': True,
                          'transition_used': False, 'ht_ratio_source': 'team'},
        }},
    })
    s.write_json('predictions/verify_details_snapshot.json', {'rows': [
        {'pf': 'pred_20261223_周二.json', 'mk': '周二001', 'vd': '2026-12-23',
         'md': '2026-12-23', 'hadResult': '胜', 'hhadResult': '让胜',
         'hs': 3, 'as': 1, 'hadHit': 1, 'hhadHit': 1, 'scoreHit': 0,
         'rps': 0.2, 'primaryHit': 1, 'goalLine': '-1', 'tg': 4,
         'hh': 2, 'ah': 0, 'predHf': '胜胜', 'actualHf': '胜胜', 'hfHit': 1},
    ]})
    s.write_json('predictions/verify_stats_snapshot.json', {'rows': []})
    s.portal.build(export=False)
    p = s.portal.read_payload()
    assert p['db']['schema_version'] == str(schema.PORTAL_SCHEMA_VERSION)
    m = p['batches'][0]['matches'][0]
    assert m['scoreMain'] == '2-1' and m['scoreProb'] == 15.4
    assert 'top3' not in m
    assert m['hfMain'] == '胜胜(42.8%)'
    assert m['hfTop3'] == '胜胜:42.8 平胜:19.4 平平:14.1'
    assert m['hfMarketUsed'] is True and m['hfTransitionUsed'] is False
    assert m['hfHtRatioSource'] == 'team'
    v = m['verify']
    assert v['hh'] == 2 and v['ah'] == 0
    assert v['hfPred'] == '胜胜' and v['hfActual'] == '胜胜' and v['hfHit'] == 1
    assert p['batches'][0]['backtest']['hfRate'] == 100.0


def test_build_site_responsive_assets(tmp_path):
    """站点应输出手机端自适应样式与逐场卡片化明细, 且保留桌面 17 列表格。"""
    from scripts.build_site import render_index, write_assets

    write_assets(tmp_path)
    css = (tmp_path / 'assets' / 'style.css').read_text(encoding='utf-8')
    js = (tmp_path / 'assets' / 'app.js').read_text(encoding='utf-8')
    assert css.count('{') == css.count('}')
    for token in ('max-width:760px', 'max-width:680px',
                  '.match-body', '.m-head', 'attr(data-label)',
                  'minmax(0,1fr)', 'font-size:16px', 'touch-action:manipulation',
                  'env(safe-area-inset-bottom'):
        assert token in css, token
    for token in ('<tbody class="match-body">', 'class="m-head"',
                  'data-label="', "'it-strong'", "'it-fade'",
                  '半全场', 'hf-row', 'c-hafu', 'hfPred', 'hfResult', '半全场命中率',
                  'tgResult', 'tgBucket', 'c-tg', 'c-tg-v', '总进球命中率', '17 列',
                  'scorePred', 'scorePill', 'scoreProb', '推荐比分', 'c-smain'):
        assert token in js, token
    assert 'm.top3' not in js
    for token in ('.c-hafu', '.c-tg-v', '.hf-row', '.c-smain', '.score-prob',
                  'repeat(6', 'repeat(7'):
        assert token in css, token

    payload = {
        'siteName': '测试中心', 'generatedAt': '2026-12-23 00:00 UTC',
        'batches': [], 'backtest': {'available': False},
        'analytics': {'available': False},
        'db': {'name': 'portal.db', 'schema_version': 4, 'tables': {}},
    }
    render_index(tmp_path, payload)
    doc = (tmp_path / 'index.html').read_text(encoding='utf-8')
    assert 'name="viewport" content="width=device-width,initial-scale=1"' in doc
    assert 'assets/style.css' in doc and 'assets/app.js' in doc


def test_p01_connection_modes_and_immutable(tmp_path):
    """P0-1: 活跃库 WAL/NORMAL/busy_timeout, 只读 mode=ro, 归档 immutable=1。"""
    import sqlite3
    from storage.sqlite import connect, is_frozen_archive, read_only_uri

    active = tmp_path / 'active.db'
    c = connect(active)
    assert c.execute('PRAGMA journal_mode').fetchone()[0].lower() == 'wal'
    assert c.execute('PRAGMA synchronous').fetchone()[0] == 1
    assert c.execute('PRAGMA busy_timeout').fetchone()[0] > 0
    c.execute('CREATE TABLE t (id INTEGER)')
    c.execute('INSERT INTO t VALUES (1)')
    c.commit()
    c.close()

    ro = connect(active, read_only=True)
    assert ro.execute('SELECT id FROM t').fetchall() == [(1,)]
    ro.close()

    assert 'immutable=1' not in read_only_uri(active)
    assert 'immutable=1' in read_only_uri(active, immutable=True)
    with pytest.raises(ValueError):
        connect(active, immutable=True)

    frozen = tmp_path / 'baseline' / '20261105' / 'regression.db'
    frozen.parent.mkdir(parents=True)
    sqlite3.connect(frozen).close()
    assert is_frozen_archive(frozen, root=tmp_path)
    arc = connect(frozen, read_only=True,
                  immutable=is_frozen_archive(frozen, root=tmp_path))
    with pytest.raises(sqlite3.OperationalError):
        arc.execute('CREATE TABLE nope (x INTEGER)')
    arc.close()


def test_ou_field_validation_helpers():
    """总进球/盘口入库校验: 八档白名单 / 期望范围 / 初赔盘口异常剔除。"""
    from storage import store

    assert store._valid_tg_main('3球(23.5%)') == '3球(23.5%)'
    assert store._valid_tg_main('7+球(4.1%)') == '7+球(4.1%)'
    assert store._valid_tg_main(' 0球(2.0%) ') == '0球(2.0%)'
    for bad in ('', None, '大', '8球(1.0%)', '3', '<script>', '大球(50%)'):
        assert store._valid_tg_main(bad) == ''

    assert store._valid_ou('大') == '大'
    assert store._valid_ou(' 小 ') == '小'
    assert store._valid_ou('') == ''
    assert store._valid_ou(None) == ''
    assert store._valid_ou('大球') == ''
    assert store._valid_ou('<script>') == ''

    assert store._valid_total_expected(2.75) == 2.8
    assert store._valid_total_expected(0) is None
    assert store._valid_total_expected(99) is None
    assert store._valid_total_expected('bad') is None

    initial = {'dx_init': '-2.75', 'dx_now': '3.25', 'ouzhi_init': '2.10',
               'bad': 'x'}
    clean = store._sanitize_initial(initial)
    assert clean['dx_init'] == '-2.75' and clean['dx_now'] == '3.25'
    assert clean['ouzhi_init'] == '2.10'

    for bad in (0, 0.1, 30, 'abc', float('inf'), None):
        out = store._sanitize_initial({'dx_init': bad, 'dx_now': 2.5})
        assert 'dx_init' not in out and out['dx_now'] == 2.5
    assert store._sanitize_initial('not-a-dict') is None


def test_build_site_tg_selector_and_validation(tmp_path):
    """页面总进球选择项需有 0~7+ 白名单、必填规则、错误提示与提交前/交互校验。"""
    from scripts.build_site import render_index, write_assets

    write_assets(tmp_path)
    js = (tmp_path / 'assets' / 'app.js').read_text(encoding='utf-8')
    css = (tmp_path / 'assets' / 'style.css').read_text(encoding='utf-8')
    assert css.count('{') == css.count('}')
    for token in ("TG_BUCKETS=['0','1','2','3','4','5','6','7+']",
                  'TG_REQUIRED', 'function validateTgValue',
                  'function checkTg', 'function showTgError', 'function filterTg',
                  'function tgResult', 'function tgBucket',
                  "['input','change']", 'aria-invalid', 'if(!checkTg())return false',
                  'function validTg', 'Math.abs(n)<0.25||Math.abs(n)>15',
                  "return el?tgBucket(el.value):''", 'tgBucket(m.tgMain)===tg',
                  '总进球 \'+esc(validTg(m.tgMain))', '总进球取值不合法'):
        assert token in js, token

    payload = {
        'siteName': '测试中心', 'generatedAt': '2026-12-23 00:00 UTC',
        'batches': [], 'backtest': {'available': False},
        'analytics': {'available': False},
        'db': {'name': 'portal.db', 'schema_version': 8, 'tables': {}},
    }
    render_index(tmp_path, payload)
    doc = (tmp_path / 'index.html').read_text(encoding='utf-8')
    assert '<select id="tg" aria-label="总进球筛选" aria-describedby="tg-error">' in doc
    assert '<option value="">全部总进球</option>' in doc
    for b in ('0', '1', '2', '3', '4', '5', '6', '7+'):
        assert '<option value="%s球">%s球</option>' % (b, b) in doc
    assert 'id="tg-error" role="alert" aria-live="assertive" hidden' in doc
    assert '.form-error[hidden]{display:none}' in css


def test_score_top1_extraction_and_display(tmp_path):
    """比分仅展示推荐概率最高的 1 组及对应概率, 不输出其他比分选项。"""
    from storage import store
    from scripts.build_site import write_assets

    assert store._top1_score('1-1:11.2 1-2:11.1 0-1:10.7') == ('1-1', 11.2)
    assert store._top1_score('1-1:9.0 2-1:15.4 0-0:8.1') == ('2-1', 15.4)
    assert store._top1_score('2-0:12.36 1-0:12.34') == ('2-0', 12.4)
    for bad in ('', None, 'abc', '1-1:0', '1-1:-3', '1-1:101', '1-1:xx'):
        assert store._top1_score(bad) == (None, None)

    write_assets(tmp_path)
    js = (tmp_path / 'assets' / 'app.js').read_text(encoding='utf-8')
    css = (tmp_path / 'assets' / 'style.css').read_text(encoding='utf-8')
    for token in ('function scoreProb', 'function scorePred', 'function scorePill',
                  "'推荐比分'", "td(8,scorePred(m),'推荐比分')",
                  'scorePill(m)+', 'score-main', 'score-prob',
                  '推荐概率最高的 1 组及对应概率'):
        assert token in js, token
    assert 'm.top3' not in js
    assert '.score-prob' in css and '.c-smain' in css
