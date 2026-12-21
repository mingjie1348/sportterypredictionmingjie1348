"""Kelly 影子口径回归: 使用已保存主推, 不可判定不补未中。"""
import sqlite3

from scripts import shadow_kelly


def test_load_rows_uses_saved_primary_option_and_skips_missing_hit(tmp_path, monkeypatch):
    db = tmp_path / 'regression.db'
    conn = sqlite3.connect(db)
    conn.execute('''CREATE TABLE verify_history (
        match_date TEXT, match_key TEXT, pred_had_dir TEXT, pred_had_odds REAL,
        pred_had_probs TEXT, pred_hhad_p TEXT, had_hit INTEGER,
        primary_market TEXT, pb_option TEXT, pb_odds REAL, primary_hit INTEGER,
        actual_had TEXT, actual_hhad TEXT, verify_date TEXT, run_id TEXT)''')
    conn.execute('''CREATE TABLE verify_stats (
        id INTEGER PRIMARY KEY, verify_date TEXT, run_id TEXT, verified_at TEXT)''')
    conn.executemany('INSERT INTO verify_history VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', [
        ('2026-11-25', 'A', '胜', 1.8, '50%/30%/20%', '60%/25%/15%', None,
         'HHAD', 'HHAD受让平', 2.5, 0, None, '让平', '2026-11-25', None),
        ('2026-11-25', 'B', '胜', 1.8, '50%/30%/20%', None, None,
         None, None, None, None, None, None, '2026-11-25', None),
        ('2026-11-25', 'C', '胜', 1.8, '50%/30%/20%', None, 1,
         'HAD', 'HAD胜', 2.5, 1, None, None, '2026-11-25', None),
        ('2026-11-25', 'D', '胜', 1.8, '50%/30%/20%', None, 1,
         'HAD', 'HAD胜', float('inf'), 1, '胜', None, '2026-11-25', None),
        ('2026-11-25', 'E', '胜', 1.8, '50%/60%/90%', None, 1,
         'HAD', 'HAD胜', 2.5, 1, '胜', None, '2026-11-25', None),
    ])
    conn.commit()
    conn.close()
    monkeypatch.setattr(shadow_kelly, 'DB', str(db))

    rows = shadow_kelly.load_rows()
    assert len(rows) == 1
    assert rows[0]['market'] == 'HHAD'
    assert rows[0]['dir'] == '让平'
    assert rows[0]['p'] == 0.25
    assert rows[0]['odds'] == 2.5
    assert rows[0]['hit'] is True


def test_evaluate_keeps_empty_metrics_none():
    result = shadow_kelly.evaluate([], 0.5, 'kelly')
    assert result['n'] == 0
    assert result['hit_rate'] is None
    assert result['return'] is None
    assert result['roi'] is None
    assert result['mdd'] is None


def test_main_handles_alpha_with_no_stakes(tmp_path, monkeypatch, capsys):
    rows = [{'date': '2026-11-25', 'key': 'A', 'market': 'HAD', 'dir': '胜',
             'p': 0.5, 'odds': 2.0, 'hit': True}]
    monkeypatch.setattr(shadow_kelly, 'load_rows', lambda: rows)
    monkeypatch.setattr('sys.argv', ['shadow_kelly.py', '1.0'])
    monkeypatch.setenv('TEMP', str(tmp_path))
    shadow_kelly.main()
    line = next(line for line in capsys.readouterr().out.splitlines()
                if line.startswith('1/4Kelly'))
    assert line.split()[:3] == ['1/4Kelly', '1.00', '0']
