"""verification.db_utils — 回归库备份 (从 v215_verify.py 迁入, 行为不变)"""
import os

from storage.backup import backup_database
from verification.paths import DB_PATH, PREDICTIONS_DIR

# Ultra-Opt (数据正确性): 写库前自动备份 regression.db
# 目的: 误配赛果/手动比分/模型重训等写坏历史库时可在 predictions/backups/ 快速回滚
# 默认保留最近 10 份; SPORTTERY_DB_BACKUP=0 可关闭, SPORTTERY_DB_BACKUP_KEEP 可调份数
BACKUP_DIR = os.path.join(PREDICTIONS_DIR, 'backups')


def latest_verified_history_filter(alias='verify_history'):
    """仅保留每个验证日最新 verify_stats run 对应的逐场记录。"""
    latest_run = (
        f'SELECT latest_stats.run_id FROM verify_stats latest_stats '
        f'WHERE latest_stats.verify_date={alias}.verify_date '
        f'ORDER BY latest_stats.verified_at DESC, latest_stats.id DESC LIMIT 1'
    )
    has_stats = (
        f'EXISTS (SELECT 1 FROM verify_stats latest_stats '
        f'WHERE latest_stats.verify_date={alias}.verify_date)'
    )
    return (f'{alias}.verify_date IS NOT NULL AND '
            f'(NOT {has_stats} OR {alias}.run_id IS ({latest_run}))')


def backup_db(reason=''):
    """用 SQLite 在线备份 API 复制 regression.db (安全, 不阻塞/不损坏)

    Returns: 备份文件路径; 无库/失败/已关闭时返回 None (仅告警, 不中断验证流程)
    """
    if os.environ.get('SPORTTERY_DB_BACKUP', '1').strip().lower() in ('0', 'false', 'no', 'off'):
        return None
    if not os.path.exists(DB_PATH):
        return None
    try:
        try:
            keep = max(1, int(os.environ.get('SPORTTERY_DB_BACKUP_KEEP', '10')))
        except ValueError:
            keep = 10
        dst = backup_database(DB_PATH, BACKUP_DIR, prefix='regression', keep=keep)
        size_kb = os.path.getsize(dst) // 1024
        print(f"  [备份] regression.db → backups/{os.path.basename(dst)} ({size_kb}KB"
              f"{', 触发: ' + reason if reason else ''})")
        return str(dst)
    except Exception as e:
        print(f"  ⚠️ [备份] regression.db 备份失败(继续验证): {str(e)[:80]}")
        return None
