"""verification.db_utils — 回归库备份 (从 v215_verify.py 迁入, 行为不变)"""
import os

from storage.backup import backup_database
from verification.paths import DB_PATH, PREDICTIONS_DIR

# Ultra-Opt (数据正确性): 写库前自动备份 regression.db
# 目的: 误配赛果/手动比分/模型重训等写坏历史库时可在 predictions/backups/ 快速回滚
# 默认保留最近 10 份; SPORTTERY_DB_BACKUP=0 可关闭, SPORTTERY_DB_BACKUP_KEEP 可调份数
BACKUP_DIR = os.path.join(PREDICTIONS_DIR, 'backups')


def latest_verified_history_filter(alias='verify_history'):
    """逐场最新记录过滤 (P1-1 重定义): verify_history 全量行即最新有效样本。

    口径: verify_stats 聚合列已改为由该日期全量明细重算 (verification.stats_recompute),
    且 verify_history 以 (verify_date, match_key) 唯一 (新 run 覆盖旧行), 不再按
    verify_stats.run_id 过滤 —— 旧实现在「某日期被只含部分场次的新 run 覆盖」时,
    会把旧 run 的其余场次整批滤掉 (如 2026-11-08 30 场只剩 5 场)。
    仅排除 verify_date 为空的遗留行, 函数签名与调用方保持不变。
    """
    return f'{alias}.verify_date IS NOT NULL'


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
