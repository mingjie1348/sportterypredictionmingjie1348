"""定期复查聚合脚本的纯函数回归 (不启动子进程)。"""
import json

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
    assert '[HHAD让平覆盖] n=28' in text
    assert '[校准·HAD]' in text and '[校准·HHAD]' in text


def test_summarize_failure_keeps_other_sections():
    lines = summarize(_steps(trap_stats={'ok': False, 'stderr_tail': 'boom'}))
    assert any('失败: boom' in ln for ln in lines)
    assert any('[HHAD降权]' in ln for ln in lines)


def test_shadow_ab_json_stdout_stays_pure_when_snapshot_missing(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(shadow_ab, 'SNAP_DB', str(tmp_path / 'missing_snapshots.db'))

    assert shadow_ab.main(['--json']) == 0
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert report['hhad_vs_nopull']['n'] == 0
    assert '跳过 HHAD A/B' in captured.err
