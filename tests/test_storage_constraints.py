"""P1-3: 外键/唯一约束审计与 verify_history 重复行安全清理回归测试。"""
from __future__ import annotations

import sqlite3

from storage.constraints import (
    audit_constraints, audit_database, cleanup_verify_history_duplicates,
    verify_history_duplicates,
)


def _seed_regression(path, rows, *, unique=True, nullable_unique=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(path))
    if nullable_unique:
        constraint = ', UNIQUE(verify_date, match_key, had_result)'
    elif unique:
        constraint = ', UNIQUE(verify_date, match_key)'
    else:
        constraint = ''
    c.execute('CREATE TABLE verify_history('
              'id INTEGER PRIMARY KEY AUTOINCREMENT, verify_date TEXT, match_key TEXT, '
              'match_date TEXT, home TEXT, away TEXT, had_result TEXT%s)' % constraint)
    c.executemany('INSERT INTO verify_history'
                  '(verify_date, match_key, match_date, home, away, had_result) '
                  'VALUES (?,?,?,?,?,?)', rows)
    c.commit()
    c.close()


def test_unique_and_foreign_key_audit(tmp_path):
    db = tmp_path / 'predictions' / 'regression.db'
    _seed_regression(db, [
        ('2026-01-05', '周一001', '2026-01-05', 'A', 'B', None),
        ('2026-01-05', '周一001', '2026-01-05', 'A', 'B', None),
    ], nullable_unique=True)
    rep = audit_database(db)
    assert len(rep['unique_violations']) == 1
    assert rep['unique_violations'][0]['table'] == 'verify_history'
    assert rep['ok'] is False


def test_verify_history_dedup_plan_and_apply(tmp_path):
    db = tmp_path / 'predictions' / 'regression.db'
    _seed_regression(db, [
        ('2026-01-05', '周一001', '2026-01-05', 'A', 'B', '胜'),
        ('2026-01-06', '周一001', '2026-01-05', 'A', 'B', '胜'),
        ('2026-01-05', '周一002', '2026-01-05', 'C', 'D', '负'),
    ])
    plan = cleanup_verify_history_duplicates(tmp_path)
    assert plan['applied'] is False
    assert plan['delete_count'] == 1
    assert plan['delete_ids'] == [2]

    done = cleanup_verify_history_duplicates(tmp_path, apply=True, backup=True)
    assert done['applied'] is True
    assert done['remaining_groups'] == 0
    assert verify_history_duplicates(db) == []
    c = sqlite3.connect(str(db))
    assert c.execute('SELECT COUNT(*) FROM verify_history').fetchone()[0] == 2
    c.close()
    assert audit_constraints(tmp_path)['ok'] is True
