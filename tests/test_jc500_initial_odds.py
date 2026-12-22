"""data.jc500 初赔信号解析测试 (离线, 不打网络)。"""
import pytest

from data import jc500


LIVE_PAYLOAD = [
    [[0.93, "一球/球半", 0.85], [0.96, "一球/球半", 0.82]],
    [[1.33, 4.55, 6.4], [1.35, 4.6, 5.9]],
    [[0.86, "2.5/3", 0.86], [0.93, "3", 0.79]],
]

LIVE_PAYLOAD_SECOND = [
    [[0.9, "受半球", 0.95], [1.03, "受半球", 0.83]],
    [[1.4, 4.5, 7.5], [1.45, 4.75, 6.25]],
    [[0.85, "3", 1.0], [0.95, "3/3.5", 0.9]],
]


def test_parse_live_odds_payload_initial_is_first():
    p = jc500._parse_live_odds_payload(LIVE_PAYLOAD)
    # 500 约定: 每组 [初盘, 即时]
    assert p['ouzhi']['initial'] == (1.33, 4.55, 6.4)
    assert p['ouzhi']['instant'] == (1.35, 4.6, 5.9)
    # 亚盘: 主让为负
    assert p['yazhi']['initial']['handicap'] == pytest.approx(-1.25)
    assert p['yazhi']['initial']['over'] == pytest.approx(0.93)
    # 大小球: '2.5/3' → 2.75, 符号与既有 init_daxiao 一致
    assert p['daxiao']['initial']['handicap'] == pytest.approx(-2.75)
    assert p['daxiao']['instant']['handicap'] == pytest.approx(-3.0)


def test_parse_live_odds_payload_receiving_handicap_positive():
    p = jc500._parse_live_odds_payload(LIVE_PAYLOAD_SECOND)
    assert p['yazhi']['initial']['handicap'] == pytest.approx(0.5)
    assert p['daxiao']['initial']['handicap'] == pytest.approx(-3.0)
    assert p['daxiao']['instant']['handicap'] == pytest.approx(-3.25)


def test_parse_live_odds_payload_rejects_invalid():
    assert jc500._parse_live_odds_payload(None) is None
    assert jc500._parse_live_odds_payload([]) is None
    assert jc500._parse_live_odds_payload([[[0.9, '一球', 0.9]], [[0.9, 2.0, 3.0], [1.1, 2.0, 3.0]], []]) is None


def test_fetch_initial_odds_aggregates_companies(monkeypatch):
    calls = []

    def fake_get_json(url, params=None, timeout=15, retries=2):
        calls.append(params)
        if params['cid'] == 3:
            return LIVE_PAYLOAD, None
        return LIVE_PAYLOAD_SECOND, None

    monkeypatch.setattr(jc500, '_get_json', fake_get_json)
    io, iy, idx = jc500.fetch_initial_odds(1438251)
    assert [c['cid'] for c in calls] == [3, 5]
    assert io['num_valid'] == 2
    assert io['avg_initial'][0] == pytest.approx((1.33 + 1.4) / 2)
    assert io['avg_instant'][1] == pytest.approx((4.6 + 4.75) / 2)
    assert io['change_w'] == pytest.approx(round(io['avg_instant'][0] - io['avg_initial'][0], 3))
    assert iy['num_valid'] == 2
    assert 'handicap_mode' in iy['initial']
    assert idx['initial']['goal_line_mode'] == pytest.approx(-2.75)


def test_fetch_initial_odds_all_failed(monkeypatch):
    monkeypatch.setattr(jc500, '_get_json', lambda *a, **k: (None, 'HTTP 500'))
    assert jc500.fetch_initial_odds(1) == (None, None, None)


def test_fetch_sp_history_initial_is_last(monkeypatch):
    sample = {
        'list': [
            {'win': '1.32', 'draw': '4.10', 'lost': '7.25', 'time': '2026-12-22 21:22'},
            {'win': '1.28', 'draw': '4.45', 'lost': '7.50', 'time': '2026-12-22 13:09'},
            {'win': '1.27', 'draw': '4.50', 'lost': '7.70', 'time': '2026-12-22 09:17'},
        ],
        'code': '100',
    }

    def fake_get_json(url, params=None, timeout=15, retries=2):
        assert url == jc500.SP_HIST_URL
        assert params['zxid'] == '2043645'
        if params['playid'] == jc500.SP_PLAYID_HAD:
            return sample, None
        return {'list': []}, None

    monkeypatch.setattr(jc500, '_get_json', fake_get_json)
    hist = jc500.fetch_sp_history('2043645')
    assert hist['had']['initial'] == {'h': 1.27, 'd': 4.5, 'a': 7.7}
    assert hist['had']['latest'] == {'h': 1.32, 'd': 4.1, 'a': 7.25}
    assert hist['had']['steps'] == 3
    assert 'hhad' not in hist


def test_enrich_initial_signals_fills_missing_only():
    matches = {
        '周二001': {
            'zxid': '2043645', 'fixture_id': '1438251',
            'HHAD': {'goalLine': -1.0}, 'HAD': {'h': 1.32, 'd': 4.1, 'a': 7.25},
        }
    }

    def fake_sp(zxid, timeout=15):
        return {
            'had': {'initial': {'h': 1.27, 'd': 4.5, 'a': 7.7}},
            'hhad': {'initial': {'h': 1.98, 'd': 3.45, 'a': 2.9}},
        }

    def fake_fetch_odds(fid, timeout=15):
        return {'avg_instant': (1.35, 4.6, 5.9), 'avg_initial': (1.33, 4.55, 6.4),
                'change_w': 0.02, 'change_d': 0.05, 'change_l': -0.5, 'num_valid': 2}, None, None

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(jc500, 'fetch_sp_history', fake_sp)
    monkeypatch.setattr(jc500, 'fetch_initial_odds', fake_fetch_odds)
    try:
        out = jc500.enrich_initial_signals(matches)
        m = matches['周二001']
        assert out == {'sp': 1, 'odds': 1}
        assert m['sporttery_bonus']['had_init'] == {'h': 1.27, 'd': 4.5, 'a': 7.7}
        assert m['sporttery_bonus']['hhad_init']['goalLine'] == -1.0
        assert m['init_ouzhi']['num_valid'] == 2
        # 已有 init_* 不覆盖
        m['init_yazhi'] = {'sentinel': True}
        jc500.enrich_initial_signals(matches)
        assert matches['周二001']['init_yazhi'] == {'sentinel': True}
    finally:
        monkeypatch.undo()
