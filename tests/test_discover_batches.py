# -*- coding: utf-8 -*-
"""批次发现与流水线多批次预测的回归测试。

背景: 场次编号(周几+序号)每周复用, 旧版 _predicted_dates 只按编号交集判断
"已预测", 导致本周六/周日批次被一周前的历史预测文件误判为已预测,
流水线 pending 为空, 新预测不再产出。
"""
import json

from scripts import discover_batches as db
from scripts import pipeline


def _pred(dirpath, name, meta, saved_at='2026-12-20 10:00:00'):
    (dirpath / name).write_text(
        json.dumps({'saved_at': saved_at, 'meta': meta}, ensure_ascii=False),
        encoding='utf-8')


def test_old_week_same_weekday_keys_not_treated_as_predicted(tmp_path, monkeypatch):
    monkeypatch.setattr(db, 'PRED_DIR', tmp_path)
    _pred(tmp_path, 'pred_20261128_周六.json', {
        '周六001': {'match_date': '2026-11-28'},
        '周六002': {'match_date': '2026-11-28'},
    }, '2026-11-28 13:27:53')
    grouped = {'261226': {'keys': ['周六001', '周六002', '周六005'],
                          'weekdays': {'周六'}}}
    assert db._predicted_dates(grouped) == {}


def test_batch_with_matching_match_date_counts_as_predicted(tmp_path, monkeypatch):
    monkeypatch.setattr(db, 'PRED_DIR', tmp_path)
    _pred(tmp_path, 'pred_20261226_周六.json', {
        '周六001': {'match_date': '2026-12-26'},
        '周六002': {'match_date': '2026-12-27'},
    })
    grouped = {'261226': {'keys': ['周六001', '周六002'],
                          'weekdays': {'周六'}}}
    assert db._predicted_dates(grouped) == {'261226': 'pred_20261226_周六.json'}


def test_multiday_file_matched_by_entry_match_date(tmp_path, monkeypatch):
    monkeypatch.setattr(db, 'PRED_DIR', tmp_path)
    # 文件编号日期 20261220, 但包含 12-27 周日场次 → 可认领 261227 批次
    _pred(tmp_path, 'pred_20261220_周一_周六_周日.json', {
        '周日001': {'match_date': '2026-12-27'},
        '周日002': {'match_date': '2026-12-27'},
    })
    grouped = {
        '261227': {'keys': ['周日001', '周日002'], 'weekdays': {'周日'}},
        '261220': {'keys': ['周日001', '周日002'], 'weekdays': {'周日'}},
    }
    assert db._predicted_dates(grouped) == {
        '261227': 'pred_20261220_周一_周六_周日.json'}


def test_batch_allowed_dates_cover_kickoff_after_midnight():
    assert db._batch_allowed_dates('261226') == {'2026-12-26', '2026-12-27'}
    assert db._batch_allowed_dates('bad') == set()


def test_pending_batches_sorted_and_all_predicted(tmp_path, monkeypatch):
    discover_file = tmp_path / 'discovered_batches.json'
    discover_file.write_text(json.dumps({
        'pending': ['261227', '261226'],
    }, ensure_ascii=False), encoding='utf-8')
    monkeypatch.setattr(pipeline, 'DISCOVER_FILE', discover_file)
    assert pipeline._pending_batches() == ['261226', '261227']

    from scripts import commands as actions
    monkeypatch.setattr(actions, 'build_command',
                        lambda action, params: (['predict.py', params['input']], None))
    cmds = pipeline._predict_commands({'batches': ['261226', '261227']}, False)
    assert [tag for tag, _ in cmds] == ['261226', '261227']
    assert [cmd[-1] for _, cmd in cmds] == ['261226', '261227']
