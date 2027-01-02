"""data.pred_log — 多市场预测快照/结算数据层

把每次预测算出的 HAD / HHAD / TTG / CRS / HAFU 五个市场的模型概率与主推
落库到 predictions/pred_snapshots.db, 并在赛果出来后按各市场口径回算命中,
为正回测/模型评估沉淀样本 (解决历史评估样本只有百余场的问题)。

此前离线评估没有逐场生产概率, 只能用市场 shin 去水概率代替模型概率;
本层落盘的 probs 一律取自预测链自身结果 (prob_state / 展示字段), 不重算,
供评估直接使用。star_inputs 记录复算星级与选场所需的全部输入 (缺失为 None)。

纯数据读写: 不参与任何模型/预测决策, 失败不得中断预测主流程。
数据库路径: 优先环境变量 SPORTTERY_WORKSPACE, 否则项目根目录。

HHAD 说明: 让球盘是判定"让胜/让平/让负"的必要信息, 表内无独立列,
落库时把盘口写进 probs JSON 的 `_handicap` 键 (结算时读取, 不参与概率)。
HHAD_NOPULL 说明: HHAD "可靠性降权"的开关式 A/B 对照行 —— 同一场同一盘口下
未做降权的模型概率, 与 HHAD 行并行落库, 结算口径完全相同, 供日后直接比较命中率。
*_OLDGRID 说明: λ 方向冲突重建网格的 A/B 对照行 (HHAD/TTG/CRS/HAFU_OLDGRID) ——
下游沿用重建前网格/λ 的结果, 只有冲突实际触发的场次才有, 结算口径与生产行一致。
HHAD_ARGMAX 说明: 让平覆盖规则的 A/B 对照行 —— 同一分布/盘口下旧纯 argmax 主推,
与 HHAD 并行结算, 用于比较"覆盖规则 vs 纯 argmax"的命中率。
HAD_MODELDIR 说明: 纯模型 pre-anchor argmax 主推 (赔率为 NULL), 与生产"跟锚"主推
并行结算; 仅开盘场次记录, 不改生产方向。
shadow_grid_runs 说明: 同一批冲突的中间产物归档 —— 冲突前完整比分矩阵、旧/新 λ、
新旧四玩法完整分布; 唯一键 (match_date, match_key, run_key[内容哈希]), 重复跑同一
输入不重复写入, 输入变化则新增行保留历史。可事后直接做配对检验, 无需等下次运行。
HAFU 说明: 判定需要半场比分, 由 settle(..., half_home, half_away) 传入;
半场比分缺失时 hit/actual 保持 NULL (不估算)。

星级口径 (stars_caliber): stars 列与 star_inputs 中的逐市场 conf_score 都记录
"写库时点"的星级, 并分别用 had_stars_caliber / hhad_stars_caliber 标注。
生产写库 (log_pred_snapshots) 位于 v215_e2e Phase 5 SWOT 融合之前, 因此
落库星级是 SWOT 前口径 'pre_swot'; SWOT 融合只改预测文件里的 HAD.conf, 不改库。
若归档的是已融合的预测文件, HAD 为 'post_swot', HHAD 始终为 'pre_swot'。
历史行: 由 log_pred_snapshots 写入 (所有版本均先于 Phase 5) → pre_swot;
engine_version 含 BACKFILL 的行来源无法证明确切时点 → unknown。
stars 为 NULL 的行不声明口径 (stars_caliber 保持 NULL), 避免"无星级"被误读。

概率口径 (probs_caliber): probs 列与 stars 独立判定来源, 同一行两者可能不同时点。
  - prob_state (模型最终概率) / plays / shadow → 恒为 'pre_swot' (SWOT 不改写);
  - HAD/HHAD 展示字段回退 (HAD.p/HHAD.p) → 跟随写库时点, 生产为 'pre_swot',
    归档已融合文件时应由调用方显式传 'post_swot';
  - 无法判定来源 → 'unknown'; probs 为 NULL → NULL。
历史行回填与 stars_caliber 同证据: 非 BACKFILL 行 pre_swot, BACKFILL 行 unknown。
消费方需按 (stars_caliber, probs_caliber) 双口径校验, 不存在"行内口径必然一致"的假设。

历史库关联: history_match_id = historical_matches.id, 关联键为
(match_date, sp_match_num==match_key); 赛前预测时该场尚未入库则为 NULL,
结算/回补时补齐。
"""
import hashlib
import json
import os
import time
from datetime import datetime

from domain.directions import HAD_DIRS as _HAD_DIRS
from domain.directions import HHAD_DIRS as _HHAD_DIRS
from engine.formatting import stars_to_score
from storage import sqlite as sqlite_store
from storage.migrations import Migration, migrate
from storage.sqlite import transaction
from storage.constraints import quote_ident


# 星级口径词表 (与 data.snapshot_archive / 各消费方的 --caliber 保持一致)
STARS_CALIBER_PRE_SWOT = 'pre_swot'      # SWOT 融合前 (生产落库时点)
STARS_CALIBER_POST_SWOT = 'post_swot'    # SWOT 融合后 (已融合的预测文件)
STARS_CALIBER_UNKNOWN = 'unknown'        # 历史行, 无法证明星级来源时点
STARS_CALIBERS = (STARS_CALIBER_PRE_SWOT, STARS_CALIBER_POST_SWOT,
                  STARS_CALIBER_UNKNOWN)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS pred_snapshots(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    match_key TEXT NOT NULL,       -- 如 周二003
    match_date TEXT,               -- YYYY-MM-DD (实际比赛日)
    league TEXT,
    home TEXT,
    away TEXT,
    market TEXT NOT NULL,          -- HAD / HHAD / TTG / CRS / HAFU
    probs TEXT,                    -- 该市场完整概率 JSON
    pick TEXT,                     -- 主推项
    pick_p REAL,                   -- 主推概率
    pick_odds REAL,                -- 主推对应赔率 (可空)
    stars REAL,                    -- 该市场星级 (可空)
    stars_caliber TEXT,            -- 星级口径: pre_swot/post_swot/unknown (无星级为 NULL)
    probs_caliber TEXT,            -- 概率口径: pre_swot/post_swot/unknown (无概率为 NULL)
    engine_version TEXT,
    created_at TEXT,
    history_match_id INTEGER,      -- historical_matches.id (未入库为 NULL)
    star_inputs TEXT,              -- 复算星级/选场的输入 JSON
    home_score INTEGER,            -- 结算: 主队比分
    away_score INTEGER,            -- 结算: 客队比分
    settled_at TEXT,               -- 结算时间
    hit INTEGER,                   -- 结算: 0/1 (不可判定为 NULL)
    actual TEXT,                   -- 结算: 实际结果标签
    UNIQUE(match_date, match_key, market)
)
"""

# λ 冲突 A/B 归档表: 冲突前旧网格/旧 λ + 新旧四玩法完整分布
#   与 pred_snapshots 分行存储 —— pred_snapshots 只有各市场主推概率, 且 CRS 只留
#   top20; 这里保留全比分矩阵与新旧完整分布, 供事后配对检验/复核, 无需等下次运行。
#   唯一键 (match_date, match_key, run_key): run_key = 旧网格+旧λ 的内容哈希,
#   同一输入重复跑 → 同 key, DO NOTHING 不重复不覆盖; 模型/数据变化 → 新 key 新增行。
_SHADOW_SCHEMA = """
CREATE TABLE IF NOT EXISTS shadow_grid_runs(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    match_date TEXT NOT NULL,      -- YYYY-MM-DD (实际比赛日)
    match_key TEXT NOT NULL,       -- 如 周四004
    league TEXT,
    home TEXT,
    away TEXT,
    run_key TEXT NOT NULL,         -- 旧网格+旧λ 的 sha1 (内容寻址)
    conflict_reason TEXT,          -- λ 重分配说明
    old_lambda TEXT,               -- JSON {"lam_h":..,"lam_a":..}
    prod_lambda TEXT,              -- JSON 重建后生产 λ
    old_grid TEXT,                 -- JSON 冲突前完整比分矩阵
    old_probs TEXT,                -- JSON 旧四玩法完整分布 + WDL 汇总
    prod_probs TEXT,               -- JSON 生产四玩法完整分布
    old_hhad_pick TEXT,
    prod_hhad_pick TEXT,
    engine_version TEXT,
    created_at TEXT,
    UNIQUE(match_date, match_key, run_key)
)
"""

_SHADOW_COLS = ('match_date, match_key, league, home, away, run_key, conflict_reason, '
                'old_lambda, prod_lambda, old_grid, old_probs, prod_probs, '
                'old_hhad_pick, prod_hhad_pick, engine_version, created_at')

_SHADOW_INSERT = (
    f"INSERT INTO shadow_grid_runs({_SHADOW_COLS}) "
    f"VALUES({', '.join(['?'] * 16)}) "
    "ON CONFLICT(match_date, match_key, run_key) DO NOTHING"
)

# 存量库新增列 (幂等 ALTER, 不重建表)
_MIGRATIONS = (
    ('history_match_id', 'INTEGER'),
    ('star_inputs', 'TEXT'),
    ('stars_caliber', 'TEXT'),
    ('probs_caliber', 'TEXT'),
)

# 旧库唯一键为 (match_key, market), 同一编号跨周会互相覆盖 (周一001 每周重现),
# 无法按日期回溯; 迁移为 (match_date, match_key, market)。
_CREATE_REBUILD = _SCHEMA.replace('pred_snapshots', 'pred_snapshots_rebuild')

_COLS = ('match_key, match_date, league, home, away, market, probs, pick, '
         'pick_p, pick_odds, stars, stars_caliber, probs_caliber, engine_version, '
         'created_at, history_match_id, star_inputs')

_PLACEHOLDERS = ', '.join(['?'] * 17)

# 幂等写入: 同 (比赛日, 场次, 市场) 覆盖概率字段, 已结算列一律不动
_UPSERT = (
    f"INSERT INTO pred_snapshots({_COLS}) VALUES({_PLACEHOLDERS}) "
    "ON CONFLICT(match_date, match_key, market) DO UPDATE SET "
    "league=excluded.league, home=excluded.home, "
    "away=excluded.away, probs=excluded.probs, pick=excluded.pick, "
    "pick_p=excluded.pick_p, pick_odds=excluded.pick_odds, stars=excluded.stars, "
    "stars_caliber=excluded.stars_caliber, probs_caliber=excluded.probs_caliber, "
    "engine_version=excluded.engine_version, created_at=excluded.created_at, "
    "history_match_id=COALESCE(excluded.history_match_id, pred_snapshots.history_match_id), "
    "star_inputs=excluded.star_inputs"
)

def db_path():
    """pred_snapshots.db 路径: SPORTTERY_WORKSPACE 优先, 否则项目根目录"""
    root = os.environ.get('SPORTTERY_WORKSPACE') or os.path.dirname(
        os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(root, 'predictions', 'pred_snapshots.db')


def history_db_path():
    """历史赔率库路径 (与快照库同目录), 只读关联用"""
    return os.path.join(os.path.dirname(db_path()), 'historical_odds.db')


def _migrate(conn):
    """存量库补齐新增列 (幂等); 口径列按实际来源回填历史行 (幂等)

    历史回填只做有证据的判定, 不猜:
      - 生产写库函数 log_pred_snapshots 从引入起就在 v215_e2e Phase 5 SWOT
        融合之前调用 (git: c383bfc/b20a9e3/8f1548d/aa5178c 均如此), 因此
        非 BACKFILL 行按 'pre_swot' 标注 (星级与概率同一时点, 均在 SWOT 前);
      - engine_version 含 'BACKFILL' 的行由库外/临时脚本回填, 写入时点不可证明,
        标 'unknown' (不假定为 pre/post);
      - 对应值为 NULL 的行 (该市场本无星级/无概率) 保持 NULL, 不赋予口径。
    回填只命中 caliber IS NULL, 新写入行不受影响; 即使列已存在但未回填也会补齐。
    """
    cols = {row[1] for row in conn.execute('PRAGMA table_info(pred_snapshots)')}
    for name, typ in _MIGRATIONS:
        if name not in cols:
            conn.execute(f'ALTER TABLE pred_snapshots ADD COLUMN {quote_ident(name)} {typ}')
    for name, value_col in (('stars_caliber', 'stars'), ('probs_caliber', 'probs')):
        conn.execute(
            f"UPDATE pred_snapshots SET {name}=? "
            f"WHERE {value_col} IS NOT NULL AND {name} IS NULL "
            "AND (engine_version IS NULL OR engine_version NOT LIKE '%BACKFILL%')",
            (STARS_CALIBER_PRE_SWOT,))
        conn.execute(
            f"UPDATE pred_snapshots SET {name}=? "
            f"WHERE {value_col} IS NOT NULL AND {name} IS NULL",
            (STARS_CALIBER_UNKNOWN,))


def _unique_cols(conn):
    """表级唯一约束的列 (无则返回空元组)"""
    for row in conn.execute('PRAGMA index_list(pred_snapshots)'):
        name, unique = row[1], row[2]
        if not unique:
            continue
        return tuple(r[2] for r in conn.execute(f'PRAGMA index_info({quote_ident(name)})'))
    return ()


def _rebuild_for_date_key(conn):
    """旧唯一键 (match_key, market) → (match_date, match_key, market), 保留全部行

    同编号跨周 (周一001 每周重现) 在旧键下会互相覆盖, 无法按日期回溯;
    重建后按比赛日区分。事务内完成, 失败整体回滚。
    """
    if _unique_cols(conn) != ('match_key', 'market'):
        return
    names = [row[1] for row in conn.execute('PRAGMA table_info(pred_snapshots)')]
    cols_sql = ', '.join(f'"{c}"' for c in names)
    conn.execute(_CREATE_REBUILD)
    conn.execute(f'INSERT INTO pred_snapshots_rebuild({cols_sql}) '
                 f'SELECT {cols_sql} FROM pred_snapshots')
    conn.execute('DROP TABLE pred_snapshots')
    conn.execute('ALTER TABLE pred_snapshots_rebuild RENAME TO pred_snapshots')


_SCHEMA_MIGRATIONS = (
    Migration(1, 'legacy_columns_and_caliber', apply=_migrate,
              fingerprint='pred_snapshots.legacy_columns.caliber_backfill.v1'),
    Migration(2, 'date_scoped_unique_key', apply=_rebuild_for_date_key,
              fingerprint='pred_snapshots.date_scoped_unique_key.v1'),
    Migration(3, 'query_indexes', statements=(
        'CREATE INDEX IF NOT EXISTS idx_pred_date_unsettled '
        'ON pred_snapshots(match_date, home_score, settled_at, market)',
        'CREATE INDEX IF NOT EXISTS idx_pred_market_hit_date '
        'ON pred_snapshots(market, hit, match_date)',
        'CREATE INDEX IF NOT EXISTS idx_pred_history_unlinked '
        'ON pred_snapshots(match_date) WHERE history_match_id IS NULL',
        'CREATE INDEX IF NOT EXISTS idx_pred_key_date_settled '
        'ON pred_snapshots(match_key, match_date, settled_at)',
        'CREATE INDEX IF NOT EXISTS idx_shadow_grid_match '
        'ON shadow_grid_runs(match_date, match_key)',
    )),
)


def connect(path=None):
    """打开快照库 (不存在则创建), 并原子应用版本化表结构迁移"""
    p = path or db_path()
    conn = sqlite_store.connect(p)
    try:
        with transaction(conn, immediate=True):
            conn.execute(_SCHEMA)
            conn.execute(_SHADOW_SCHEMA)
            migrate(conn, _SCHEMA_MIGRATIONS, domain='pred_snapshots')
        return conn
    except Exception:
        conn.close()
        raise


def _fnum(x):
    """安全转 float, 失败返回 None"""
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _jprob(obj):
    """概率 dict/list -> 6 位小数 JSON 字符串; 缺失或非法返回 None"""
    if not obj:
        return None
    try:
        if isinstance(obj, dict):
            out = {}
            for k, v in obj.items():
                if isinstance(v, (int, float)):
                    out[str(k)] = round(float(v), 6)
                elif isinstance(v, str):
                    out[str(k)] = v
            return json.dumps(out, ensure_ascii=False) if out else None
        if isinstance(obj, (list, tuple)):
            vals = [round(float(x), 6) for x in obj]
            return json.dumps(vals) if vals else None
    except (TypeError, ValueError):
        return None
    return None


def _jload(text):
    """probs JSON -> dict/list; 非法返回 {}"""
    try:
        obj = json.loads(text) if text else {}
    except (TypeError, ValueError):
        return {}
    return obj if isinstance(obj, (dict, list)) else {}


def _stars(conf):
    """'★★★½' -> 3.5; 缺失、占位符或非法文本返回 None。"""
    return stars_to_score(conf)


def _pct_vec(text):
    """'46%/27%/26%' -> [0.46, 0.27, 0.26]; 失败返回 None"""
    if not text:
        return None
    nums = []
    for part in str(text).split('/'):
        part = part.strip().rstrip('%')
        try:
            nums.append(float(part) / 100.0)
        except ValueError:
            return None
    return nums if len(nums) == 3 else None


def _hhad_key(pick):
    """'受让胜'/'让胜' -> '让胜' (probs 键统一用让X)"""
    if not pick:
        return None
    s = str(pick)
    if s.startswith('受让'):
        s = '让' + s[2:]
    return s if s in _HHAD_DIRS else None


def _ttg_pick(main):
    """'2球(25.8%)' -> '2球'; '2球/3球(...)' 保留双选首项 '2球'"""
    if not main:
        return None
    s = str(main).split('(')[0].strip()
    return s or None


def _pool_odds(pools, name, option):
    """从 result['sporttery_pools'][name] 取 option 对应赔率"""
    for item in (pools or {}).get(name) or []:
        if isinstance(item, dict) and item.get('option') == option:
            return _fnum(item.get('odds'))
    return None


def build_markets(result):
    """从单场 result dict 提取五市场快照 (只取已验证字段, 不重算概率)

    返回 {market: {'probs', 'pick', 'pick_p', 'pick_odds', 'stars', 'handicap'}};
    缺概率的市场直接不返回 (逐市场可选, 不中断其它市场)。
    """
    if not isinstance(result, dict):
        return {}
    ps = result.get('prob_state') or {}
    plays = ps.get('plays') or {}
    had = result.get('HAD') or {}
    hhad = result.get('HHAD') or {}
    pools = result.get('sporttery_pools') or {}
    out = {}

    # HAD: 最终融合概率 (prob_state.had.final 为未取整口径, 缺失时回退展示字符串)
    # probs_source: prob_state=模型最终概率 (SWOT 不改); display=展示字段回退,
    #   其口径取决于调用时点 (生产落库在 SWOT 前; 归档已融合文件在 SWOT 后)。
    _had_final = (ps.get('had') or {}).get('final')
    probs = _had_final or _pct_vec(had.get('p'))
    if probs and len(probs) == 3:
        d = dict(zip(_HAD_DIRS, probs))
        pick = had.get('dir')
        out['HAD'] = {
            'probs': d, 'pick': pick, 'pick_p': d.get(pick),
            'pick_odds': _fnum(had.get('odds')), 'stars': _stars(had.get('conf')),
            'probs_source': 'prob_state' if _had_final else 'display',
        }

    # HAD_MODELDIR: 纯模型 pre-anchor argmax (与生产"跟锚"主推并行对照)
    #   仅开盘场次记录; 赔率缺失保持 None, 结算按 HAD 口径 (只看 pick)。
    pre = (ps.get('had') or {}).get('model_pre_anchor')
    if had.get('had_open') and isinstance(pre, (list, tuple)) and len(pre) == 3:
        d = dict(zip(_HAD_DIRS, [round(float(x), 6) for x in pre]))
        pick = max(_HAD_DIRS, key=lambda k: d[k])
        out['HAD_MODELDIR'] = {
            'probs': d, 'pick': pick, 'pick_p': d.get(pick),
            'pick_odds': None, 'stars': None, 'probs_source': 'prob_state',
        }

    # HHAD: 最终融合概率 + 让球盘 (结算必需)
    _hhad_final = (ps.get('hhad') or {}).get('final_probs')
    probs = _hhad_final or _pct_vec(hhad.get('p'))
    if probs and len(probs) == 3:
        d = dict(zip(_HHAD_DIRS, probs))
        pick = hhad.get('dir')
        key = _hhad_key(pick)
        out['HHAD'] = {
            'probs': d, 'pick': pick, 'pick_p': d.get(key),
            'pick_odds': _fnum(hhad.get('odds')), 'stars': _stars(hhad.get('conf')),
            'handicap': _fnum(hhad.get('handicap')),
            'probs_source': 'prob_state' if _hhad_final else 'display',
        }

    # HHAD_ARGMAX: 让平覆盖规则的 A/B 对照 —— 旧纯 argmax 主推 (同一分布/盘口)
    #   覆盖规则触发时 pick 与 HHAD 不同; 未触发时两行一致 (保留完整对照序列)。
    argmax_dir = hhad.get('argmax_dir')
    if probs and len(probs) == 3 and argmax_dir:
        d = dict(zip(_HHAD_DIRS, probs))
        key = _hhad_key(argmax_dir)
        out['HHAD_ARGMAX'] = {
            'probs': d, 'pick': argmax_dir, 'pick_p': d.get(key),
            # 影子参照: 无独立赔率, 缺失即 None (不估算)
            'pick_odds': None, 'stars': None,
            'handicap': _fnum(hhad.get('handicap')),
            'probs_source': 'prob_state',
        }

    # HHAD_NOPULL: A/B 对照 —— 未做"可靠性降权"的同口径概率
    #   与 HHAD 行共用盘口与判定口径, 日后可直接比较两行命中率 (无需重算)
    phh = ps.get('hhad') or {}
    probs = phh.get('final_probs_no_pull')
    if probs and len(probs) == 3:
        d = dict(zip(_HHAD_DIRS, probs))
        key = phh.get('final_argmax_dir_no_pull') or max(d, key=d.get)
        pick = key
        hcap = _fnum(hhad.get('handicap'))
        if pick and hcap is not None and hcap > 0:
            pick = '受让' + pick[1:]
        out['HHAD_NOPULL'] = {
            'probs': d, 'pick': pick, 'pick_p': d.get(key),
            # 影子无独立参照赔率, 缺失即 None (不估算)
            'pick_odds': None, 'stars': None, 'handicap': hcap,
            'probs_source': 'prob_state',
        }

    # TTG: compute_total_goals 的完整档位概率
    probs = (plays.get('total_goals') or {}).get('probs')
    if isinstance(probs, dict) and probs:
        pick = _ttg_pick((result.get('total_goals') or {}).get('main'))
        out['TTG'] = {
            'probs': probs, 'pick': pick, 'pick_p': _fnum(probs.get(pick)),
            'pick_odds': _pool_odds(pools, 'ttg', pick), 'stars': None,
            'probs_source': 'play',
        }

    # CRS: compute_scores 的 all_probs 概率最高的前 20 个比分
    probs = (plays.get('score') or {}).get('probs')
    if isinstance(probs, dict) and probs:
        items = sorted(probs.items(), key=lambda kv: kv[1], reverse=True)[:20]
        pick, pick_p = items[0][0], items[0][1]
        out['CRS'] = {
            'probs': dict(items), 'pick': pick, 'pick_p': _fnum(pick_p),
            'pick_odds': _pool_odds(pools, 'crs', pick), 'stars': None,
            'probs_source': 'play',
        }

    # HAFU: compute_half_full 的九格联合概率 (键如 胜胜/平负)
    probs = (plays.get('half_full') or {}).get('probs')
    if isinstance(probs, dict) and probs:
        pick = _ttg_pick((result.get('half_full') or {}).get('main'))
        out['HAFU'] = {
            'probs': probs, 'pick': pick, 'pick_p': _fnum(probs.get(pick)),
            'pick_odds': _pool_odds(pools, 'hafu', pick), 'stars': None,
            'probs_source': 'play',
        }

    # *_OLDGRID: λ 方向冲突重建网格的 A/B 对照 —— 下游沿用重建前网格/λ 的结果
    #   与生产行同场同盘口, 结算口径一致; 仅冲突实际触发的场次存在 (无冲突不写)
    shadow = result.get('shadow') or {}
    if isinstance(shadow, dict) and shadow:
        probs = shadow.get('hhad_final_probs')
        if probs and len(probs) == 3:
            d = dict(zip(_HHAD_DIRS, probs))
            pick = shadow.get('hhad_dir')
            key = _hhad_key(pick)
            out['HHAD_OLDGRID'] = {
                'probs': d, 'pick': pick, 'pick_p': d.get(key),
                # 影子无独立参照赔率, 缺失即 None (不估算)
                'pick_odds': None, 'stars': None,
                'handicap': _fnum(shadow.get('hhad_handicap')),
                'probs_source': 'shadow',
            }
        tg = shadow.get('total_goals') or {}
        if isinstance(tg.get('probs'), dict) and tg['probs']:
            pick = _ttg_pick(tg.get('main'))
            out['TTG_OLDGRID'] = {
                'probs': tg['probs'], 'pick': pick,
                'pick_p': _fnum(tg['probs'].get(pick)),
                'pick_odds': None, 'stars': None,
                'probs_source': 'shadow',
            }
        sp_probs = shadow.get('score_probs')
        if isinstance(sp_probs, dict) and sp_probs:
            items = sorted(sp_probs.items(), key=lambda kv: kv[1], reverse=True)[:20]
            out['CRS_OLDGRID'] = {
                'probs': dict(items), 'pick': items[0][0],
                'pick_p': _fnum(items[0][1]), 'pick_odds': None, 'stars': None,
                'probs_source': 'shadow',
            }
        hf = shadow.get('half_full') or {}
        if isinstance(hf.get('probs'), dict) and hf['probs']:
            pick = _ttg_pick(hf.get('main'))
            out['HAFU_OLDGRID'] = {
                'probs': hf['probs'], 'pick': pick,
                'pick_p': _fnum(hf['probs'].get(pick)),
                'pick_odds': None, 'stars': None,
                'probs_source': 'shadow',
            }

    return out


def _round_dict(obj, nd=6):
    """dict 数值 -> 保留 nd 位; 非数值项跳过; 空返回 None"""
    if not isinstance(obj, dict):
        return None
    out = {}
    for k, v in obj.items():
        try:
            out[str(k)] = round(float(v), nd)
        except (TypeError, ValueError):
            continue
    return out or None


def _json_or_none(obj):
    """对象 -> JSON 字符串; 空对象/非法返回 None"""
    if not obj:
        return None
    try:
        return json.dumps(obj, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return None


def _shadow_run_key(shadow):
    """旧网格+旧λ 的内容哈希 (同一输入重跑得到同一 key, 不同输入保留新行)"""
    payload = json.dumps({
        'lam_h': shadow.get('lam_h'), 'lam_a': shadow.get('lam_a'),
        'grid': _round_dict(shadow.get('grid'), 9) or {},
    }, sort_keys=True, ensure_ascii=False)
    return hashlib.sha1(payload.encode('utf-8')).hexdigest()


def _shadow_distributions(shadow, result):
    """组装 (旧四玩法完整分布, 生产四玩法完整分布)

    旧: HHAD 三向 / TTG 全档 / CRS 全比分矩阵 / HAFU 九格 + WDL 汇总;
    生产: 同口径取自 prob_state (CRS 为全比分, 非展示用 top20)。缺失市场不写 (None)。
    """
    ps = (result or {}).get('prob_state') or {}
    plays = ps.get('plays') or {}
    old, prod = {}, {}

    hhad_old = shadow.get('hhad_final_probs')
    if isinstance(hhad_old, (list, tuple)) and len(hhad_old) == 3:
        old['HHAD'] = dict(zip(_HHAD_DIRS, [round(float(x), 6) for x in hhad_old]))
    tg = (shadow.get('total_goals') or {}).get('probs')
    if isinstance(tg, dict) and tg:
        old['TTG'] = _round_dict(tg)
    grid = _round_dict(shadow.get('grid'))
    if grid:
        old['CRS'] = grid
    hf = (shadow.get('half_full') or {}).get('probs')
    if isinstance(hf, dict) and hf:
        old['HAFU'] = _round_dict(hf)
    for name in ('poisson_wdl', 'hhad_wdl'):
        vec = shadow.get(name)
        if isinstance(vec, (list, tuple)) and len(vec) == 3:
            old[name] = [round(float(x), 4) for x in vec]

    hhad_p = (ps.get('hhad') or {}).get('final_probs')
    if isinstance(hhad_p, (list, tuple)) and len(hhad_p) == 3:
        prod['HHAD'] = dict(zip(_HHAD_DIRS, [round(float(x), 6) for x in hhad_p]))
    for market, key in (('TTG', 'total_goals'), ('CRS', 'score'), ('HAFU', 'half_full')):
        p = (plays.get(key) or {}).get('probs')
        if isinstance(p, dict) and p:
            prod[market] = _round_dict(p)
    return old or None, prod or None


def record_shadow_grid(match_key, match_date, league, home, away, result,
                       engine_version=None):
    """归档 λ 方向冲突的中间产物 (旧网格/旧λ/新旧四玩法完整分布)

    仅在冲突重建实际发生 (result['shadow'] 非空) 时写入; 唯一键
    (match_date, match_key, run_key), 重复跑同一输入不重复写入。
    任何异常只打印警告, 绝不抛出 (不得影响预测主流程)。
    """
    shadow = (result or {}).get('shadow')
    if not isinstance(shadow, dict) or not shadow:
        return 0
    if not match_key or not match_date:
        return 0
    try:
        old_probs, prod_probs = _shadow_distributions(shadow, result)
        if not old_probs:
            return 0
        lam_cal = (result or {}).get('lam_calibration') or {}
        row = (
            str(match_date), str(match_key), league, home, away,
            _shadow_run_key(shadow),
            lam_cal.get('reason'),
            _json_or_none({'lam_h': shadow.get('lam_h'), 'lam_a': shadow.get('lam_a')}),
            _json_or_none({'lam_h': shadow.get('lam_h_prod'),
                           'lam_a': shadow.get('lam_a_prod')}),
            _json_or_none(_round_dict(shadow.get('grid'), 6)),
            _json_or_none(old_probs), _json_or_none(prod_probs),
            shadow.get('hhad_dir'), ((result or {}).get('HHAD') or {}).get('dir'),
            engine_version, time.strftime('%Y-%m-%d %H:%M:%S'),
        )
        conn = connect()
        try:
            with transaction(conn, immediate=True):
                cur = conn.execute(_SHADOW_INSERT, row)
            return 1 if cur.rowcount > 0 else 0
        finally:
            conn.close()
    except Exception as e:
        print(f"[快照] λ冲突归档失败: {e}")
        return 0


def _dir_idx(dirs, d):
    """方向标签 -> 下标; 无法识别返回 None (不做猜测)"""
    if d is None:
        return None
    try:
        return dirs.index(str(d).strip())
    except ValueError:
        return None


def build_star_inputs(result, league=None, meta=None,
                      stars_caliber=STARS_CALIBER_PRE_SWOT):
    """提取"复算星级与选场"所需的输入 (只读取, 不重算; 缺失一律 None)

    覆盖 compute_confidence 的全部调节项来源: 决策方向与概率→基础星级、
    平局风险、数据质量、xG 代理/质量/超额、HAD-Poisson 一致性、HHAD 一致性、
    难度、赔率陷阱、庄家意图、杯赛封顶、历史反馈、ECE(依赖外部校准器)、
    顶档护栏 (赔率/市场隐含概率/数据质量), 以及选场所需的 primary_bet 与
    betting_single。这些字段与 build_markets 的 probs 同源, 保证落库口径自洽。
    """
    if not isinstance(result, dict):
        return None
    ps = result.get('prob_state') or {}
    ph = ps.get('had') or {}
    phh = ps.get('hhad') or {}
    plays = ps.get('plays') or {}
    had = result.get('HAD') or {}
    hhad = result.get('HHAD') or {}
    dq = result.get('data_quality') or {}
    xg = result.get('xg_data') or {}
    xg_h = xg.get('home') or {}
    xg_a = xg.get('away') or {}
    bk = result.get('bookmaker_intent') or {}
    cup = result.get('cup_leg_penalty') or {}
    cm = result.get('cross_market') or {}
    md = result.get('market_divergence') or {}
    fb = result.get('historical_feedback')
    scores = result.get('score') or {}

    had_probs = ph.get('final') or _pct_vec(had.get('p'))
    hhad_probs = phh.get('final_probs') or _pct_vec(hhad.get('p'))
    odds = _fnum(had.get('odds'))
    _pxy = [v for v in (xg_h.get('is_proxy'), xg_a.get('is_proxy')) if v is not None]
    _bs = (meta or {}).get('betting_single')
    had_conf_score = _stars(had.get('conf'))
    hhad_conf_score = _stars(hhad.get('conf'))

    return {
        'prob_state_version': ps.get('version'),
        'league': league,
        'betting_single': (bool(_bs) if _bs is not None else None),
        # --- HAD 星级 (决策方向可能与 argmax 不同, 必须落 idx) ---
        'had_probs': had_probs,
        'had_dir': had.get('dir'),
        'had_pick_idx': _dir_idx(_HAD_DIRS, had.get('dir')),
        # 未开盘时展示 dir='未开盘', 但生产星级仍用内部决策方向 → 单独落盘
        'had_decided_dir': ph.get('decided_dir'),
        'had_odds': odds,
        'had_conf_score': had_conf_score,
        'had_stars_caliber': stars_caliber if had_conf_score is not None else None,
        'had_hit_rate_pct': _fnum(had.get('conf_hit_rate')),
        'had_market_probs': ph.get('market_anchor'),
        'had_model_pre_anchor': ph.get('model_pre_anchor'),
        'had_draw_calib_in': ph.get('draw_calib_in'),
        'had_draw_calib_out': ph.get('draw_calib_out'),
        'had_lambda_model': _fnum(ph.get('anchor_lambda_model')),
        # A/B 影子: λ 三态 + 盘口线 (只写, 不参与生产决策)
        'had_lambda_pre_ttg': (plays.get('lambda_stages') or {}).get('pre_ttg'),
        'had_lambda_post_ttg': (plays.get('lambda_stages') or {}).get('post_ttg'),
        'had_lambda_after_bias': (plays.get('lambda_stages') or {}).get('after_bias'),
        'market_goal_line': (plays.get('lambda_stages') or {}).get('market_goal_line'),
        'had_market_implied_p': (1.0 / odds) if (odds and odds > 1.0) else None,
        'poisson_wdl': _pct_vec(scores.get('wdl')),
        # --- HHAD 星级 ---
        'hhad_probs': hhad_probs,
        'hhad_pmax': max(hhad_probs) if hhad_probs else None,
        'hhad_dir': hhad.get('dir'),
        'hhad_pick_idx': _dir_idx(_HHAD_DIRS, _hhad_key(hhad.get('dir'))),
        'hhad_odds': _fnum(hhad.get('odds')),
        'hhad_conf_score': hhad_conf_score,
        'hhad_stars_caliber': (STARS_CALIBER_PRE_SWOT
                               if hhad_conf_score is not None else None),
        'hhad_hit_rate_pct': _fnum(hhad.get('conf_hit_rate')),
        'hhad_handicap': _fnum(hhad.get('handicap')),
        # --- 匹配级调节项 ---
        'dq_score': _fnum(dq.get('score')),
        'difficulty': _fnum(result.get('difficulty')),
        'model_agreement': _fnum(result.get('model_agreement')),
        'js_agreement': _fnum(result.get('js_agreement')),
        'market_divergence_pp': _fnum(md.get('max_diff_pp')),
        'historical_feedback': fb if isinstance(fb, dict) else None,
        'xg_is_proxy': (any(bool(v) for v in _pxy) if _pxy else None),
        'xg_cv_quality_avg': _fnum(xg.get('cv_quality_avg')) if xg else None,
        'xg_overperformance_home': _fnum(xg_h.get('overperformance')) if xg_h else None,
        'xg_overperformance_away': _fnum(xg_a.get('overperformance')) if xg_a else None,
        'bookmaker_tier': bk.get('tier'),
        'bookmaker_tier_label': bk.get('tier_label'),
        'bookmaker_note': bk.get('note'),
        'bookmaker_conf_delta': _fnum(bk.get('conf_delta')),
        'cup_leg_applied': (bool(cup.get('applied')) if cup else None),
        'cup_leg_conf_cap': _fnum(cup.get('conf_cap')) if cup else None,
        # --- 选场 ---
        'primary_bet': cm.get('primary_bet'),
        'hhad_primary_bet': cm.get('hhad_primary_bet'),
    }


def resolve_history_match_id(match_date, match_key):
    """按 (比赛日, 场次编号) 关联 historical_matches.id

    sp_match_num (如 周一003) 与预测 match_key 同口径, 历史库全表非空且无重复。
    赛前预测时该场尚未进入历史库 → 返回 None (缺失即 NULL, 不做推断)。
    """
    if not match_date or not match_key:
        return None
    p = history_db_path()
    if not os.path.exists(p):
        return None
    try:
        conn = sqlite_store.connect(p, read_only=True)
        try:
            row = conn.execute(
                "SELECT id FROM historical_matches "
                "WHERE match_date=? AND sp_match_num=? LIMIT 1",
                (str(match_date), str(match_key))).fetchone()
        finally:
            conn.close()
    except Exception:
        return None
    return int(row[0]) if row else None


def link_history():
    """为历史库关联为空 (NULL) 的快照行补齐 history_match_id, 返回补齐场次数

    幂等: 只处理 history_match_id IS NULL 的行; 结算后可重复调用。
    """
    n = 0
    try:
        conn = connect()
        try:
            with transaction(conn, immediate=True):
                rows = conn.execute(
                    "SELECT DISTINCT match_key, match_date FROM pred_snapshots "
                    "WHERE history_match_id IS NULL AND match_date IS NOT NULL").fetchall()
                for mk, md in rows:
                    hid = resolve_history_match_id(md, mk)
                    if hid is None:
                        continue
                    conn.execute(
                        "UPDATE pred_snapshots SET history_match_id=? "
                        "WHERE match_key=? AND match_date=? AND history_match_id IS NULL",
                        (hid, mk, md))
                    n += 1
        finally:
            conn.close()
    except Exception as e:
        print(f"[快照] 历史关联失败(已忽略): {e}")
        return 0
    return n


def _build_rows(match_key, match_date, league, home, away, markets,
                engine_version=None, history_match_id=None, star_inputs=None,
                stars_caliber=STARS_CALIBER_PRE_SWOT,
                probs_caliber=STARS_CALIBER_PRE_SWOT):
    """把一场比赛的各市场快照组装为待写入行 (纯组装, 不碰数据库)

    缺失概率/主推的市场直接跳过 (逐市场可选); 任何字段缺失保持 None。
    stars_caliber 显式声明本批星级取自哪个阶段; 该市场无星级时写 NULL,
    不把"无星级"误标成某个口径。

    probs_caliber 按每行实际来源逐个判定:
      - prob_state (模型最终概率/影子概率) 与 play/shadow → pre_swot,
        这些字段不被 SWOT 融合改写;
      - HAD/HHAD 展示字段回退 (display) → 跟随调用方声明的 probs_caliber
        (生产落库在 SWOT 前=pre_swot; 归档已融合文件应显式传 post_swot);
      - 来源未知 → unknown; probs 为 NULL → NULL。
    """
    if not match_key or not isinstance(markets, dict) or not markets:
        return []
    now = time.strftime('%Y-%m-%d %H:%M:%S')
    try:
        star_json = (json.dumps(star_inputs, ensure_ascii=False)
                     if isinstance(star_inputs, dict) else None)
    except (TypeError, ValueError):
        star_json = None
    rows = []
    for market, m in markets.items():
        if not isinstance(m, dict):
            continue
        probs = m.get('probs')
        pick = m.get('pick')
        if not probs and not pick:
            continue
        market = str(market).upper()
        if market in ('HHAD', 'HHAD_NOPULL', 'HHAD_OLDGRID', 'HHAD_ARGMAX') and isinstance(probs, dict):
            handicap = _fnum(m.get('handicap'))
            if handicap is not None:
                probs = dict(probs)
                probs['_handicap'] = handicap
        stars = _fnum(m.get('stars'))
        p_cal = _probs_caliber(m.get('probs_source'), probs_caliber)
        probs_json = _jprob(probs)
        rows.append((
            str(match_key), str(match_date) if match_date else None,
            league, home, away, market, probs_json, pick,
            _fnum(m.get('pick_p')), _fnum(m.get('pick_odds')),
            stars, (stars_caliber if stars is not None else None),
            (p_cal if probs_json is not None else None),
            engine_version, now, history_match_id, star_json,
        ))
    return rows


def _probs_caliber(source, display_caliber):
    """probs 来源 → 口径: 模型/玩法/影子字段永为 pre_swot; 展示回退跟随调用方"""
    if source in ('prob_state', 'play', 'shadow'):
        return STARS_CALIBER_PRE_SWOT
    if source == 'display':
        return display_caliber
    return STARS_CALIBER_UNKNOWN


def log_pred_snapshots(pred_data, stars_caliber=STARS_CALIBER_PRE_SWOT,
                       probs_caliber=STARS_CALIBER_PRE_SWOT):
    """把一次预测产物中的五市场概率写入快照库 (整批一个事务)

    stars_caliber: 本批星级口径。生产链路在 Phase 5 SWOT 融合前调用, 默认
    'pre_swot'; 若调用方拿到的是已融合文件 (HAD.conf 已写回), 必须显式传
    'post_swot', 不允许沿用默认值混读。stars 为 NULL 的市场仍写 NULL。

    probs_caliber: 展示字段回退 (HAD/HHAD.p) 的概率口径, 语义同上;
    prob_state / plays / shadow 来源恒为 pre_swot, 完全不受此参数影响。

    返回 dict:
      written       成功写入行数
      total_matches 参与批次的场次数
      ok_matches    成功场次数
      failed        [{'match_key', 'error'}] 失败场次明细
      batch_ok      True=全部成功且有写入; 部分失败/全失败均为 False
    调用方据此区分"全失败"(written=0 且 failed 含全部场次) 与"部分成功"。
    单场解析/写库异常只回滚该场 (SAVEPOINT), 其余场次继续, 最后统一 commit;
    整批提交失败则整体回滚并把 written/ok_matches 归零。
    任何异常只打印警告, 绝不抛出 (保存预测文件不能因数据层失败而中断)。
    """
    stats = {'written': 0, 'total_matches': 0, 'ok_matches': 0,
             'failed': [], 'batch_ok': False}
    if not isinstance(pred_data, dict):
        return stats
    results = pred_data.get('results') or {}
    meta = pred_data.get('meta') or {}
    ver = pred_data.get('engine_version')

    tasks = []
    for match_key, res in results.items():
        stats['total_matches'] += 1
        if not isinstance(res, dict):
            stats['failed'].append({'match_key': match_key, 'error': 'result_not_dict'})
            continue
        m = meta.get(match_key) or {}
        home, away = m.get('home'), m.get('away')
        match_date = m.get('match_date')
        if not (home and away and match_date):
            stats['failed'].append({'match_key': match_key,
                                    'error': 'meta_missing(home/away/match_date)'})
            continue
        try:
            markets = build_markets(res)
        except Exception as e:
            stats['failed'].append({'match_key': match_key, 'error': f'build_markets: {e}'})
            continue
        tasks.append((match_key, match_date, m, res, markets))

    if not tasks:
        stats['batch_ok'] = not stats['failed']
        return stats

    try:
        conn = connect()
    except Exception as e:
        print(f"[快照] 连接失败(已忽略): {e}")
        stats['failed'].append({'match_key': '<db>', 'error': f'connect: {e}'})
        return stats

    try:
        with transaction(conn, immediate=True):
            for match_key, match_date, m, res, markets in tasks:
                try:
                    with transaction(conn):
                        rows = _build_rows(
                            match_key, match_date, m.get('league'), m.get('home'), m.get('away'),
                            markets, ver,
                            history_match_id=resolve_history_match_id(match_date, match_key),
                            star_inputs=build_star_inputs(res, m.get('league'), m),
                            stars_caliber=stars_caliber,
                            probs_caliber=probs_caliber)
                        if rows:
                            conn.executemany(_UPSERT, rows)
                    stats['written'] += len(rows)
                    stats['ok_matches'] += 1
                except Exception as e:
                    stats['failed'].append({'match_key': match_key, 'error': str(e)})
                    print(f"[快照] {match_key} 写入失败(该场回滚, 其余继续): {e}")
    except Exception as e:
        print(f"[快照] 整批提交失败(已回滚): {e}")
        stats['written'] = 0
        stats['ok_matches'] = 0
        stats['failed'].append({'match_key': '<batch>', 'error': f'commit: {e}'})
    finally:
        conn.close()

    # λ 冲突 A/B 归档: 独立连接, 在主事务提交后执行 (无冲突不写)
    for match_key, match_date, m, res, _ in tasks:
        try:
            record_shadow_grid(match_key, match_date, m.get('league'),
                               m.get('home'), m.get('away'), res, ver)
        except Exception as e:
            print(f"[快照] {match_key} λ冲突归档失败(已忽略): {e}")

    stats['batch_ok'] = (not stats['failed']) and stats['written'] > 0
    return stats


def unsettled(limit=None, include_today=False):
    """待结算行: 尚未回填比分 (按日期/场次/市场排序)

    include_today=False (默认): 只取 match_date 早于今天的行;
    include_today=True: 连同今天的行一起返回 —— 验证流程刚结束时当天赛果已出,
    需要当场结算 (未出赛果的场次由调用方显式跳过并说明原因)。
    """
    today = datetime.now().strftime('%Y-%m-%d')
    sql = ("SELECT * FROM pred_snapshots "
           "WHERE home_score IS NULL AND settled_at IS NULL "
           "AND match_date IS NOT NULL "
           f"AND match_date {'<=' if include_today else '<'} ? "
           "ORDER BY match_date, match_key, market")
    params = [today]
    if limit:
        sql += " LIMIT ?"
        params.append(int(limit))
    rows = []
    try:
        conn = sqlite_store.connect(db_path(), read_only=True)
        try:
            cur = conn.execute(sql, params)
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        finally:
            conn.close()
    except Exception as e:
        print(f"[快照] 待结算查询失败(已忽略): {e}")
        return []
    return rows


_INVALID_PICKS = frozenset({
    '', '未开盘', '未开', '无预测', '无', '待定', '数据未获取', 'none', 'null', 'nan',
})


def _clean_pick(pick):
    """归一化主推文本; 占位/缺失值返回 '' (不可判定, 不判未命中)。"""
    if pick is None or isinstance(pick, bool):
        return ''
    s = str(pick).strip().replace(' ', '')
    return '' if s.lower() in _INVALID_PICKS else s


def _is_score_token(token):
    parts = str(token).split('-')
    return len(parts) == 2 and all(p.isdigit() for p in parts)


def _ttg_tokens(pick):
    """'2球/3球' -> ['2球', '3球']; 只接受 0..6 球 或 7+球, 非法 token 丢弃。"""
    out = []
    for part in str(pick).split('/'):
        p = part.strip()
        if not p:
            continue
        if p.endswith('球'):
            p = p[:-1]
        if p == '7+':
            out.append('7+球')
        elif p.isdigit() and 0 <= int(p) <= 6:
            out.append(f'{int(p)}球')
    return out


def _judge(market, probs, pick, home_score, away_score,
           half_home=None, half_away=None):
    """按市场口径判定 (actual, hit); 不可判定返回 (None, None)

    白名单校验: '未开盘'/'无预测' 等占位与非法标签一律 (None, None),
    禁止按 'pick != actual' 误判为未命中 (hit=0)。
    """
    p = _clean_pick(pick)
    if market in ('HAD', 'HAD_MODELDIR'):
        if p not in _HAD_DIRS:
            return None, None
        actual = ('胜' if home_score > away_score
                  else '平' if home_score == away_score else '负')
        return actual, int(p == actual)

    if market in ('HHAD', 'HHAD_NOPULL', 'HHAD_OLDGRID', 'HHAD_ARGMAX'):
        key = _hhad_key(p)
        handicap = _fnum((probs or {}).get('_handicap')) if isinstance(probs, dict) else None
        if key is None or handicap is None:
            return None, None
        adjusted = home_score + handicap
        if adjusted > away_score + 1e-9:
            actual = '让胜'
        elif abs(adjusted - away_score) <= 1e-9:
            actual = '让平'
        else:
            actual = '让负'
        if handicap > 0:
            actual = '受让' + actual[1:]
        return actual, int(key == _hhad_key(actual))

    if market in ('TTG', 'TTG_OLDGRID'):
        picks = _ttg_tokens(p)
        if not picks:
            return None, None
        total = home_score + away_score
        actual = f"{total}球" if total < 7 else "7+球"
        return actual, int(actual in picks)

    if market in ('CRS', 'CRS_OLDGRID'):
        if not _is_score_token(p):
            return None, None
        actual = f"{home_score}-{away_score}"
        return actual, int(p == actual)

    # HAFU: 需要半场比分; 半场缺失则不判定 (hit/actual 保持 NULL)
    if market in ('HAFU', 'HAFU_OLDGRID'):
        if len(p) != 2 or any(ch not in _HAD_DIRS for ch in p):
            return None, None
        if half_home is None or half_away is None:
            return None, None
        ht = ('胜' if half_home > half_away
              else '平' if half_home == half_away else '负')
        ft = ('胜' if home_score > away_score
              else '平' if home_score == away_score else '负')
        actual = f"{ht}{ft}"
        return actual, int(p == actual)

    return None, None


def settle(match_key, home_score, away_score, half_home=None, half_away=None,
           match_date=None, expected=None, strict=False):
    """写入比分并回算 hit/actual, 只处理尚未结算的行 (幂等), 返回更新行数

    match_date: 比赛日; 同编号跨周重现已保留多行, 传入日期可精确定位 (缺省则按编号全量)。
    half_home/half_away 仅半全场 (HAFU) 判定需要; 缺失时该市场 hit/actual 为 NULL。
    结算同时补齐历史库关联 (history_match_id), 该场入库后即可回连。
    expected: 期望更新的行数; 传入且实际不符时回滚本次事务 (不留下半结算状态)。
    strict: 异常不吞, 向上抛出 (调用方据此区分「0 行」与「异常原因」)。
    """
    try:
        hs, as_ = int(home_score), int(away_score)
    except (TypeError, ValueError):
        if strict:
            raise ValueError(f'比分非法: home={home_score!r} away={away_score!r}')
        return 0
    hh = ha = None
    if half_home is not None and half_away is not None:
        try:
            hh, ha = int(half_home), int(half_away)
        except (TypeError, ValueError):
            hh = ha = None
    now = time.strftime('%Y-%m-%d %H:%M:%S')
    changed = 0
    try:
        conn = connect()
        try:
            with transaction(conn, immediate=True):
                sql = ("SELECT market, probs, pick, match_date FROM pred_snapshots "
                       "WHERE match_key=? AND settled_at IS NULL")
                params = [str(match_key)]
                if match_date:
                    sql += " AND match_date=?"
                    params.append(str(match_date))
                pending = conn.execute(sql, params).fetchall()
                if not pending:
                    return 0
                updates = []
                for market, probs_json, pick, mdate in pending:
                    actual, hit = _judge(market, _jload(probs_json), pick, hs, as_, hh, ha)
                    updates.append((hs, as_, now, hit, actual, str(match_key), market, mdate))
                cur = conn.executemany(
                    "UPDATE pred_snapshots SET home_score=?, away_score=?, settled_at=?, "
                    "hit=?, actual=? WHERE match_key=? AND market=? AND match_date IS ? "
                    "AND settled_at IS NULL",
                    updates)
                changed = cur.rowcount if cur.rowcount is not None else len(updates)
                if expected is not None and changed != expected:
                    raise ValueError(
                        f'更新行数不符: 预期 {expected}, 实际 {changed} (已回滚)')
                for md in {row[7] for row in updates}:
                    hid = resolve_history_match_id(md, match_key)
                    if hid is not None:
                        conn.execute(
                            "UPDATE pred_snapshots SET history_match_id=? "
                            "WHERE match_key=? AND match_date IS ? AND history_match_id IS NULL",
                            (hid, str(match_key), md))
            return len(updates)
        finally:
            conn.close()
    except Exception as e:
        print(f"[快照] 结算失败(已忽略): {e}")
        if strict:
            raise
        return 0


def settle_void(match_key, match_date=None, reason='无效场次'):
    """把赛果无效 (取消/延期/无效场次) 的待结算行标记为已处理。

    只写 settled_at 与 actual=原因, hit 保持 NULL (不可判定, 不计入命中率分母),
    避免无效场次永久滞留在 unsettled 积压里。幂等: 只更新尚未结算的行。
    """
    now = time.strftime('%Y-%m-%d %H:%M:%S')
    try:
        conn = connect()
        try:
            with transaction(conn, immediate=True):
                sql = ("UPDATE pred_snapshots SET settled_at=?, actual=?, hit=NULL "
                       "WHERE match_key=? AND settled_at IS NULL")
                params = [now, str(reason), str(match_key)]
                if match_date:
                    sql += " AND match_date=?"
                    params.append(str(match_date))
                cur = conn.execute(sql, params)
                return cur.rowcount or 0
        finally:
            conn.close()
    except Exception as e:
        print(f"[快照] 无效场次标记失败(已忽略): {e}")
        return 0


def _jobj_load(text):
    """JSON -> dict/list; 缺失或非法返回 None (区别于 _jload 的空 dict)"""
    try:
        obj = json.loads(text) if text else None
    except (TypeError, ValueError):
        return None
    return obj if isinstance(obj, (dict, list)) else None


def load_model_probs(start=None, end=None, markets=None, path=None):
    """读取落盘模型概率, 按 (比赛日, 场次) 汇总为一场一条, 供离线评估直接使用

    返回按 (match_date, match_key) 排序的列表, 每项:
      match_key / match_date / league / home / away / engine_version /
      history_match_id / star_inputs /
      probs{market: dict} / pick / pick_p / pick_odds / stars / stars_caliber /
      probs_caliber / hit / actual / home_score / away_score
    stars_caliber{market}: 该市场星级口径 (pre_swot/post_swot/unknown),
    无星级的市场为 None —— 消费方必须按口径取用, 不得跨口径混算。
    probs_caliber{market}: 该市场概率口径, 与 stars_caliber 独立判定;
    同一行 probs 与 stars 可能不同时点 (如 probs 已有 prob_state 而 stars 缺失),
    无概率的市场为 None。
    start/end: match_date 闭区间 (YYYY-MM-DD); markets: 市场白名单 (如 ['HAD']).
    只读; 库不存在返回 []。缺失字段保持 None。
    """
    p = path or db_path()
    if not os.path.exists(p):
        return []
    where, params = [], []
    if start:
        where.append('match_date >= ?')
        params.append(str(start))
    if end:
        where.append('match_date <= ?')
        params.append(str(end))
    mkts = [str(m).upper() for m in (markets or []) if m]
    if mkts:
        where.append('market IN (%s)' % ', '.join(['?'] * len(mkts)))
        params.extend(mkts)
    sql = ("SELECT * FROM pred_snapshots"
           + ((' WHERE ' + ' AND '.join(where)) if where else '')
           + " ORDER BY match_date, match_key, market")
    try:
        conn = sqlite_store.connect(p, read_only=True)
        try:
            cur = conn.execute(sql, params)
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        finally:
            conn.close()
    except Exception as e:
        print(f"[快照] 模型概率读取失败(已忽略): {e}")
        return []
    out = {}
    for r in rows:
        k = (r.get('match_date'), r.get('match_key'))
        rec = out.get(k)
        if rec is None:
            rec = out[k] = {
                'match_key': r.get('match_key'), 'match_date': r.get('match_date'),
                'league': r.get('league'), 'home': r.get('home'), 'away': r.get('away'),
                'engine_version': r.get('engine_version'),
                'history_match_id': r.get('history_match_id'),
                'star_inputs': _jobj_load(r.get('star_inputs')),
                'probs': {}, 'pick': {}, 'pick_p': {}, 'pick_odds': {},
                'stars': {}, 'stars_caliber': {}, 'probs_caliber': {},
                'hit': {}, 'actual': {},
                'home_score': None, 'away_score': None,
            }
        mkt = r.get('market')
        rec['probs'][mkt] = _jobj_load(r.get('probs'))
        rec['pick'][mkt] = r.get('pick')
        rec['pick_p'][mkt] = r.get('pick_p')
        rec['pick_odds'][mkt] = r.get('pick_odds')
        rec['stars'][mkt] = r.get('stars')
        rec['stars_caliber'][mkt] = r.get('stars_caliber')
        rec['probs_caliber'][mkt] = r.get('probs_caliber')
        rec['hit'][mkt] = r.get('hit')
        rec['actual'][mkt] = r.get('actual')
        if r.get('home_score') is not None:
            rec['home_score'] = r.get('home_score')
            rec['away_score'] = r.get('away_score')
    return [out[k] for k in sorted(out, key=lambda x: (x[0] or '', x[1] or ''))]
