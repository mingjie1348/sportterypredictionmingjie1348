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
HAFU 说明: 判定需要半场比分, 由 settle(..., half_home, half_away) 传入;
半场比分缺失时 hit/actual 保持 NULL (不估算)。
历史库关联: history_match_id = historical_matches.id, 关联键为
(match_date, sp_match_num==match_key); 赛前预测时该场尚未入库则为 NULL,
结算/回补时补齐。
"""
import json
import os
import sqlite3
import time
from datetime import datetime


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

# 存量库新增列 (幂等 ALTER, 不重建表)
_MIGRATIONS = (
    ('history_match_id', 'INTEGER'),
    ('star_inputs', 'TEXT'),
)

# 旧库唯一键为 (match_key, market), 同一编号跨周会互相覆盖 (周一001 每周重现),
# 无法按日期回溯; 迁移为 (match_date, match_key, market)。
_CREATE_REBUILD = _SCHEMA.replace('pred_snapshots', 'pred_snapshots_rebuild')

_COLS = ('match_key, match_date, league, home, away, market, probs, pick, '
         'pick_p, pick_odds, stars, engine_version, created_at, '
         'history_match_id, star_inputs')

_PLACEHOLDERS = ', '.join(['?'] * 15)

# 幂等写入: 同 (比赛日, 场次, 市场) 覆盖概率字段, 已结算列一律不动
_UPSERT = (
    f"INSERT INTO pred_snapshots({_COLS}) VALUES({_PLACEHOLDERS}) "
    "ON CONFLICT(match_date, match_key, market) DO UPDATE SET "
    "league=excluded.league, home=excluded.home, "
    "away=excluded.away, probs=excluded.probs, pick=excluded.pick, "
    "pick_p=excluded.pick_p, pick_odds=excluded.pick_odds, stars=excluded.stars, "
    "engine_version=excluded.engine_version, created_at=excluded.created_at, "
    "history_match_id=COALESCE(excluded.history_match_id, pred_snapshots.history_match_id), "
    "star_inputs=excluded.star_inputs"
)

_HAD_DIRS = ('胜', '平', '负')
_HHAD_DIRS = ('让胜', '让平', '让负')


def db_path():
    """pred_snapshots.db 路径: SPORTTERY_WORKSPACE 优先, 否则项目根目录"""
    root = os.environ.get('SPORTTERY_WORKSPACE') or os.path.dirname(
        os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(root, 'predictions', 'pred_snapshots.db')


def history_db_path():
    """历史赔率库路径 (与快照库同目录), 只读关联用"""
    return os.path.join(os.path.dirname(db_path()), 'historical_odds.db')


def _migrate(conn):
    """存量库补齐新增列 (幂等)"""
    cols = {row[1] for row in conn.execute('PRAGMA table_info(pred_snapshots)')}
    for name, typ in _MIGRATIONS:
        if name not in cols:
            conn.execute(f'ALTER TABLE pred_snapshots ADD COLUMN {name} {typ}')


def _unique_cols(conn):
    """表级唯一约束的列 (无则返回空元组)"""
    for row in conn.execute('PRAGMA index_list(pred_snapshots)'):
        name, unique = row[1], row[2]
        if not unique:
            continue
        return tuple(r[2] for r in conn.execute(f'PRAGMA index_info("{name}")'))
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
    if not conn.in_transaction:
        conn.execute('BEGIN')
    try:
        conn.execute(_CREATE_REBUILD)
        conn.execute(f'INSERT INTO pred_snapshots_rebuild({cols_sql}) '
                     f'SELECT {cols_sql} FROM pred_snapshots')
        conn.execute('DROP TABLE pred_snapshots')
        conn.execute('ALTER TABLE pred_snapshots_rebuild RENAME TO pred_snapshots')
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def connect(path=None):
    """打开快照库 (不存在则创建), 并保证表结构存在"""
    p = path or db_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    conn = sqlite3.connect(p)
    conn.execute(_SCHEMA)
    _migrate(conn)
    _rebuild_for_date_key(conn)
    conn.commit()
    return conn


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
    """'★★★½' -> 3.5; 缺失/占位符返回 None"""
    if not conf:
        return None
    s = str(conf)
    if '★' not in s:
        return None
    return s.count('★') + (0.5 if '½' in s else 0.0)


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
    probs = (ps.get('had') or {}).get('final') or _pct_vec(had.get('p'))
    if probs and len(probs) == 3:
        d = dict(zip(_HAD_DIRS, probs))
        pick = had.get('dir')
        out['HAD'] = {
            'probs': d, 'pick': pick, 'pick_p': d.get(pick),
            'pick_odds': _fnum(had.get('odds')), 'stars': _stars(had.get('conf')),
        }

    # HHAD: 最终融合概率 + 让球盘 (结算必需)
    probs = (ps.get('hhad') or {}).get('final_probs') or _pct_vec(hhad.get('p'))
    if probs and len(probs) == 3:
        d = dict(zip(_HHAD_DIRS, probs))
        pick = hhad.get('dir')
        key = _hhad_key(pick)
        out['HHAD'] = {
            'probs': d, 'pick': pick, 'pick_p': d.get(key),
            'pick_odds': _fnum(hhad.get('odds')), 'stars': _stars(hhad.get('conf')),
            'handicap': _fnum(hhad.get('handicap')),
        }

    # TTG: compute_total_goals 的完整档位概率
    probs = (plays.get('total_goals') or {}).get('probs')
    if isinstance(probs, dict) and probs:
        pick = _ttg_pick((result.get('total_goals') or {}).get('main'))
        out['TTG'] = {
            'probs': probs, 'pick': pick, 'pick_p': _fnum(probs.get(pick)),
            'pick_odds': _pool_odds(pools, 'ttg', pick), 'stars': None,
        }

    # CRS: compute_scores 的 all_probs 概率最高的前 20 个比分
    probs = (plays.get('score') or {}).get('probs')
    if isinstance(probs, dict) and probs:
        items = sorted(probs.items(), key=lambda kv: kv[1], reverse=True)[:20]
        pick, pick_p = items[0][0], items[0][1]
        out['CRS'] = {
            'probs': dict(items), 'pick': pick, 'pick_p': _fnum(pick_p),
            'pick_odds': _pool_odds(pools, 'crs', pick), 'stars': None,
        }

    # HAFU: compute_half_full 的九格联合概率 (键如 胜胜/平负)
    probs = (plays.get('half_full') or {}).get('probs')
    if isinstance(probs, dict) and probs:
        pick = _ttg_pick((result.get('half_full') or {}).get('main'))
        out['HAFU'] = {
            'probs': probs, 'pick': pick, 'pick_p': _fnum(probs.get(pick)),
            'pick_odds': _pool_odds(pools, 'hafu', pick), 'stars': None,
        }

    return out


def _dir_idx(dirs, d):
    """方向标签 -> 下标; 无法识别返回 None (不做猜测)"""
    if d is None:
        return None
    try:
        return dirs.index(str(d).strip())
    except ValueError:
        return None


def build_star_inputs(result, league=None, meta=None):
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

    return {
        'prob_state_version': ps.get('version'),
        'league': league,
        'betting_single': (bool(_bs) if _bs is not None else None),
        # --- HAD 星级 (决策方向可能与 argmax 不同, 必须落 idx) ---
        'had_probs': had_probs,
        'had_dir': had.get('dir'),
        'had_pick_idx': _dir_idx(_HAD_DIRS, had.get('dir')),
        'had_odds': odds,
        'had_conf_score': _stars(had.get('conf')),
        'had_hit_rate_pct': _fnum(had.get('conf_hit_rate')),
        'had_market_probs': ph.get('market_anchor'),
        'had_model_pre_anchor': ph.get('model_pre_anchor'),
        'had_lambda_model': _fnum(ph.get('anchor_lambda_model')),
        'had_market_implied_p': (1.0 / odds) if (odds and odds > 1.0) else None,
        'poisson_wdl': _pct_vec(scores.get('wdl')),
        # --- HHAD 星级 ---
        'hhad_probs': hhad_probs,
        'hhad_pmax': max(hhad_probs) if hhad_probs else None,
        'hhad_dir': hhad.get('dir'),
        'hhad_pick_idx': _dir_idx(_HHAD_DIRS, _hhad_key(hhad.get('dir'))),
        'hhad_odds': _fnum(hhad.get('odds')),
        'hhad_conf_score': _stars(hhad.get('conf')),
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
        conn = sqlite3.connect(f'file:{p.replace(chr(92), "/")}?mode=ro', uri=True)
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
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        print(f"[快照] 历史关联失败(已忽略): {e}")
        return 0
    return n


def record_snapshots(match_key, match_date, league, home, away, markets,
                     engine_version=None, history_match_id=None,
                     star_inputs=None):
    """写入一场比赛的多市场快照 (幂等), 返回写入行数

    markets: {market: {'probs', 'pick', 'pick_p', 'pick_odds', 'stars', 'handicap'}}
    history_match_id: historical_matches.id, 未关联为 None
    star_inputs: build_star_inputs 的结果, 逐市场行冗余存储 (每行自洽可查)
    任何异常只打印一行警告, 绝不抛出。
    """
    if not match_key or not isinstance(markets, dict) or not markets:
        return 0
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
        if market == 'HHAD' and isinstance(probs, dict):
            handicap = _fnum(m.get('handicap'))
            if handicap is not None:
                probs = dict(probs)
                probs['_handicap'] = handicap
        rows.append((
            str(match_key), str(match_date) if match_date else None,
            league, home, away, market, _jprob(probs), pick,
            _fnum(m.get('pick_p')), _fnum(m.get('pick_odds')),
            _fnum(m.get('stars')), engine_version, now,
            history_match_id, star_json,
        ))
    if not rows:
        return 0
    try:
        conn = connect()
        try:
            conn.executemany(_UPSERT, rows)
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        print(f"[快照] 写入失败(已忽略): {e}")
        return 0
    return len(rows)


def log_pred_snapshots(pred_data):
    """把一次预测产物中的五市场概率写入快照库, 返回写入行数

    与 data.hhad_log.log_pred_snapshots 同风格: 缺 meta 的场次跳过,
    任何异常只打印警告, 绝不抛出 (保存预测文件不能因数据层失败而中断)。
    """
    n = 0
    try:
        if not isinstance(pred_data, dict):
            return 0
        results = pred_data.get('results') or {}
        meta = pred_data.get('meta') or {}
        ver = pred_data.get('engine_version')
        for match_key, res in results.items():
            if not isinstance(res, dict):
                continue
            m = meta.get(match_key) or {}
            home, away = m.get('home'), m.get('away')
            match_date = m.get('match_date')
            if not (home and away and match_date):
                continue
            markets = build_markets(res)
            if not markets:
                continue
            n += record_snapshots(
                match_key, match_date, m.get('league'), home, away, markets, ver,
                history_match_id=resolve_history_match_id(match_date, match_key),
                star_inputs=build_star_inputs(res, m.get('league'), m))
    except Exception as e:
        print(f"[快照] 记录失败(已忽略): {e}")
        return 0
    return n


def unsettled(limit=None):
    """待结算行: match_date 早于今天且尚未回填比分 (按日期/场次/市场排序)"""
    today = datetime.now().strftime('%Y-%m-%d')
    sql = ("SELECT * FROM pred_snapshots "
           "WHERE home_score IS NULL AND match_date IS NOT NULL AND match_date < ? "
           "ORDER BY match_date, match_key, market")
    params = [today]
    if limit:
        sql += " LIMIT ?"
        params.append(int(limit))
    rows = []
    try:
        conn = sqlite3.connect(f'file:{db_path()}?mode=ro', uri=True)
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


def _judge(market, probs, pick, home_score, away_score,
           half_home=None, half_away=None):
    """按市场口径判定 (actual, hit); 不可判定返回 (None, None)"""
    if market == 'HAD':
        if not pick:
            return None, None
        actual = ('胜' if home_score > away_score
                  else '平' if home_score == away_score else '负')
        return actual, int(str(pick) == actual)

    if market == 'HHAD':
        key = _hhad_key(pick)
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

    if market == 'TTG':
        if not pick:
            return None, None
        total = home_score + away_score
        actual = f"{total}球" if total < 7 else "7+球"
        picks = [x.strip() for x in str(pick).split('/') if x.strip()]
        return actual, int(actual in picks)

    if market == 'CRS':
        if not pick:
            return None, None
        actual = f"{home_score}-{away_score}"
        return actual, int(str(pick) == actual)

    # HAFU: 需要半场比分; 半场缺失则不判定 (hit/actual 保持 NULL)
    if market == 'HAFU':
        if not pick or half_home is None or half_away is None:
            return None, None
        ht = ('胜' if half_home > half_away
              else '平' if half_home == half_away else '负')
        ft = ('胜' if home_score > away_score
              else '平' if home_score == away_score else '负')
        actual = f"{ht}{ft}"
        return actual, int(str(pick) == actual)

    return None, None


def settle(match_key, home_score, away_score, half_home=None, half_away=None,
           match_date=None):
    """写入比分并回算 hit/actual, 只处理尚未结算的行 (幂等), 返回更新行数

    match_date: 比赛日; 同编号跨周重现已保留多行, 传入日期可精确定位 (缺省则按编号全量)。
    half_home/half_away 仅半全场 (HAFU) 判定需要; 缺失时该市场 hit/actual 为 NULL。
    结算同时补齐历史库关联 (history_match_id), 该场入库后即可回连。
    """
    try:
        hs, as_ = int(home_score), int(away_score)
    except (TypeError, ValueError):
        return 0
    hh = ha = None
    if half_home is not None and half_away is not None:
        try:
            hh, ha = int(half_home), int(half_away)
        except (TypeError, ValueError):
            hh = ha = None
    now = time.strftime('%Y-%m-%d %H:%M:%S')
    try:
        conn = connect()
        try:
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
            conn.executemany(
                "UPDATE pred_snapshots SET home_score=?, away_score=?, settled_at=?, "
                "hit=?, actual=? WHERE match_key=? AND market=? AND match_date IS ? "
                "AND settled_at IS NULL",
                updates)
            for md in {row[7] for row in updates}:
                hid = resolve_history_match_id(md, match_key)
                if hid is not None:
                    conn.execute(
                        "UPDATE pred_snapshots SET history_match_id=? "
                        "WHERE match_key=? AND match_date IS ? AND history_match_id IS NULL",
                        (hid, str(match_key), md))
            conn.commit()
            return len(updates)
        finally:
            conn.close()
    except Exception as e:
        print(f"[快照] 结算失败(已忽略): {e}")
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
      probs{market: dict} / pick / pick_p / pick_odds / stars / hit / actual /
      home_score / away_score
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
        conn = sqlite3.connect(f'file:{p.replace(chr(92), "/")}?mode=ro', uri=True)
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
                'stars': {}, 'hit': {}, 'actual': {},
                'home_score': None, 'away_score': None,
            }
        mkt = r.get('market')
        rec['probs'][mkt] = _jobj_load(r.get('probs'))
        rec['pick'][mkt] = r.get('pick')
        rec['pick_p'][mkt] = r.get('pick_p')
        rec['pick_odds'][mkt] = r.get('pick_odds')
        rec['stars'][mkt] = r.get('stars')
        rec['hit'][mkt] = r.get('hit')
        rec['actual'][mkt] = r.get('actual')
        if r.get('home_score') is not None:
            rec['home_score'] = r.get('home_score')
            rec['away_score'] = r.get('away_score')
    return [out[k] for k in sorted(out, key=lambda x: (x[0] or '', x[1] or ''))]
