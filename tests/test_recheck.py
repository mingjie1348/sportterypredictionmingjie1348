"""定期复查聚合脚本的纯函数回归 (不启动子进程)。"""
import json
import sqlite3

from scripts import shadow_ab
from scripts.recheck import summarize


def _steps(**overrides):
    steps = {
        'trap_stats': {'ok': True, 'data': [
            {'label': 'all', 'n': 100, 'range': ['2026-01-01', '2026-02-01'],
             'verdict': ['深盘 n=10<100: 样本不足, 不替换文案']},
        ]},
        'shadow_ab': {'ok': True, 'data': {
            'hhad_vs_nopull': {'n': 16, 'a_hits': 7, 'b_hits': 8,
                               'mcnemar_p': 1.0},
            'hhad_nopull_verdict': '样本不足 n=16<50: 只记录, 不上线',
            'hhad_vs_argmax': {'n': 28, 'a_hits': 11, 'b_hits': 13,
                               'mcnemar_p': 0.5},
        }},
        'selection': {'ok': True, 'data': {
            'B': {'name': '历史命中率', 'n': 96, 'a_hits': 60, 'b_hits': 57,
                  'mcnemar_p': 0.63, 'verdict': '不显著: 维持现行星级'},
            'C': {'name': '概率', 'n': 96, 'a_hits': 60, 'b_hits': 56,
                  'mcnemar_p': 0.39, 'verdict': '不显著: 维持现行星级'},
        }},
        'calibration': {'ok': True, 'data': [
            {'market': 'had', 'verdict': '保持原概率'},
            {'market': 'hhad', 'verdict': '保持原概率'},
        ]},
    }
    steps.update(overrides)
    return steps


def test_summarize_ok_contains_all_sections():
    lines = summarize(_steps())
    text = '\n'.join(lines)
    assert '[陷阱实测] n=100' in text
    assert '[HHAD降权] n=16' in text
    assert '[选场口径·历史命中率]' in text and '[选场口径·概率]' in text
    assert '[校准·HAD]' in text and '[校准·HHAD]' in text


def test_summarize_failure_keeps_other_sections():
    lines = summarize(_steps(trap_stats={'ok': False, 'stderr_tail': 'boom'}))
    assert any('失败: boom' in ln for ln in lines)
    assert any('[HHAD降权]' in ln for ln in lines)


def test_summarize_includes_primary_and_selection_roi():
    selection = {'ok': True, 'data': {
        'stored_primary': {'n': 10, 'hit_rate': 0.6, 'roi': -0.1,
                           'roi_ci': [-0.2, 0.0], 'saved_pb_hit_mismatches': 1},
        'B': {'name': '历史命中率', 'n': 10, 'a_hits': 6, 'b_hits': 5,
              'mcnemar_p': 1.0, 'verdict': '维持现行星级',
              'roi': {'n': 10, 'a_roi': -0.1, 'b_roi': -0.2,
                      'delta_roi': -0.1, 'roi_ci': [-0.3, 0.1]},
              'roi_verdict': 'ROI 差异未形成显著增益'},
        'rankings': {'历史命中率': {'roi_verdict': 'ROI 样本不足'}},
    }}
    text = '\n'.join(summarize(_steps(selection=selection)))
    assert '[已保存主推回报]' in text and 'ROI=-10.0%' in text
    assert 'ROI A=-10.0% B=-20.0% Δ=-10.0%' in text
    assert '[日度ROI·历史命中率] ROI 样本不足' in text


def test_shadow_ab_json_stdout_stays_pure_when_snapshot_missing(tmp_path, monkeypatch, capsys):
    db = tmp_path / 'regression.db'
    conn = sqlite3.connect(db)
    conn.execute(
        'CREATE TABLE verify_history (verify_date TEXT, match_key TEXT, '
        'guide_hit INTEGER, primary_hit INTEGER, guide_level TEXT, '
        'primary_market TEXT, primary_bet TEXT, pb_option TEXT, '
        'actual_had TEXT, actual_hhad TEXT, run_id TEXT)')
    conn.execute('''CREATE TABLE verify_stats (
        id INTEGER PRIMARY KEY, verify_date TEXT, run_id TEXT, verified_at TEXT)''')
    conn.close()
    monkeypatch.setattr(shadow_ab, 'REG_DB', str(db))
    monkeypatch.setattr(shadow_ab, 'SNAP_DB', str(tmp_path / 'missing_snapshots.db'))

    assert shadow_ab.main(['--json']) == 0
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert report['guide_vs_primary']['n'] == 0
    assert '跳过 HHAD A/B' in captured.err
