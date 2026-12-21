"""Lightweight schema migrations for the verification database domain."""
from storage.migrations import Migration


VERIFICATION_MIGRATIONS = (
    Migration(1, 'query_indexes', statements=(
        'CREATE INDEX IF NOT EXISTS idx_vh_match_date ON verify_history(match_date)',
        'CREATE INDEX IF NOT EXISTS idx_vh_run_verify ON verify_history(run_id, verify_date)',
        'CREATE INDEX IF NOT EXISTS idx_vh_league_date ON verify_history(league, match_date)',
        'CREATE INDEX IF NOT EXISTS idx_vs_run ON verify_stats(run_id)',
        'CREATE INDEX IF NOT EXISTS idx_vh_archive_run ON verify_history_archive(run_id)',
        'CREATE INDEX IF NOT EXISTS idx_vh_archive_date ON verify_history_archive(verify_date)',
        'CREATE INDEX IF NOT EXISTS idx_vs_archive_run ON verify_stats_archive(run_id)',
    )),
)
