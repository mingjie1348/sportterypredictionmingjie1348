"""Lightweight schema migrations for the verification database domain."""
from storage.migrations import Migration
from storage.schema import _drop_columns_if_exists


_RETIRE_COLUMNS = {
    'verify_history': ('roi_return', 'guide_level', 'guide_market', 'guide_bet', 'guide_hit'),
    'verify_stats': ('avg_roi', 'roi_cum_net', 'roi_cum_roi', 'roi_max_dd',
                     'roi_ci_low', 'roi_ci_high', 'roi_json', 'pd_guide_rate',
                     'guide_bets', 'guide_hits', 'guide_rate'),
    'verify_history_archive': ('roi_return', 'guide_level', 'guide_market',
                               'guide_bet', 'guide_hit'),
    'verify_stats_archive': ('avg_roi', 'roi_cum_net', 'roi_cum_roi', 'roi_max_dd',
                             'roi_ci_low', 'roi_ci_high', 'roi_json', 'pd_guide_rate',
                             'guide_bets', 'guide_hits', 'guide_rate'),
}


def _retire_roi_kelly_four_tier(conn):
    _drop_columns_if_exists(conn, _RETIRE_COLUMNS)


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
    Migration(2, 'retire_roi_kelly_four_tier',
              apply=_retire_roi_kelly_four_tier,
              fingerprint='verification.retire_roi_kelly_four_tier.v2'),
)
