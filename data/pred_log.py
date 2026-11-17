"""data.pred_log — 多市场预测快照/结算数据层

把每次预测算出的 HAD / HHAD / TTG / CRS 四个市场的概率与主推落库到
predictions/pred_snapshots.db, 并在赛果出来后按各市场口径回算命中,
为正回测/模型评估沉淀样本 (解决历史评估样本只有百余场的问题)。

纯数据读写: 不参与任何模型/预测决策, 失败不得中断预测主流程。
数据库路径: 优先环境变量 SPORTTERY_WORKSPACE, 否则项目根目录。

HHAD 说明: 让球盘是判定"让胜/让平/让负"的必要信息, 表内无独立列,
落库时把盘口写进 probs JSON 的 `_handicap` 键 (结算时读取, 不参与概率)。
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
    market TEXT NOT NULL,          -- HAD / HHAD / TTG / CRS
    probs TEXT,                    -- 该市场完整概率 JSON
    pick TEXT,                     -- 主推项
    pick_p REAL,                   -- 主推概率
    pick_odds REAL,                -- 主推对应赔率 (可空)
    stars REAL,                    -- 该市场星级 (可空)
    engine_version TEXT,
    created_at TEXT,
    home_score INTEGER,            -- 结算: 主队比分
    away_score INTEGER,            -- 结算: 客队比分
    settled_at TEXT,               -- 结算时间
    hit INTEGER,                   -- 结算: 0/1 (不可判定为 NULL)
    actual TEXT,                   -- 结算: 实际结果标签
    UNIQUE(match_key, market)
)
"""

_COLS = ('match_key, match_date, league, home, away, market, probs, pick, '
         'pick_p, pick_odds, stars, engine_version, created_at')

_PLACEHOLDERS = ', '.join(['?'] * 13)

# 幂等写入: 同 (match_key, market) 覆盖概率字段, 已结算列一律不动
_UPSERT = (
    f"INSERT INTO pred_snapshots({_COLS}) VALUES({_PLACEHOLDERS}) "
    "ON CONFLICT(match_key, market) DO UPDATE SET "
    "match_date=excluded.match_date, league=excluded.league, home=excluded.home, "
    "away=excluded.away, probs=excluded.probs, pick=excluded.pick, "
    "pick_p=excluded.pick_p, pick_odds=excluded.pick_odds, stars=excluded.stars, "
    "engine_version=excluded.engine_version, created_at=excluded.created_at"
)

_HAD_DIRS = ('胜', '平', '负')
_HHAD_DIRS = ('让胜', '让平', '让负')

_SELECT_COLS = ('id, match_key, match_date, league, home, away, market, probs, '
                'pick, pick_p, pick_odds, stars, engine_version')


def db_path():
    """pred_snapshots.db 路径: SPORTTERY_WORKSPACE 优先, 否则项目根目录"""
    root = os.environ.get('SPORTTERY_WORKSPACE') or os.path.dirname(
        os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(root, 'predictions', 'pred_snapshots.db')


def connect(path=None):
    """打开快照库 (不存在则创建), 并保证表结构存在"""
    p = path or db_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    conn = sqlite3.connect(p)
    conn.execute(_SCHEMA)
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
    """从单场 result dict 提取四市场快照 (只取已验证字段, 不重算概率)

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

    return out


def record_snapshots(match_key, match_date, league, home, away, markets,
                     engine_version=None):
    """写入一场比赛的多市场快照 (幂等), 返回写入行数

    markets: {market: {'probs', 'pick', 'pick_p', 'pick_odds', 'stars', 'handicap'}}
    任何异常只打印一行警告, 绝不抛出。
    """
    if not match_key or not isinstance(markets, dict) or not markets:
        return 0
    now = time.strftime('%Y-%m-%d %H:%M:%S')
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
    """把一次预测产物中的四市场概率写入快照库, 返回写入行数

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
            n += record_snapshots(match_key, match_date, m.get('league'),
                                  home, away, markets, ver)
    except Exception as e:
        print(f"[快照] 记录失败(已忽略): {e}")
        return 0
    return n


def unsettled(limit=None):
    """待结算行: match_date 早于今天且尚未回填比分 (按日期/场次/市场排序)"""
    today = datetime.now().strftime('%Y-%m-%d')
    sql = (f"SELECT {_SELECT_COLS} FROM pred_snapshots "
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


def _judge(market, probs, pick, home_score, away_score):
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

    return None, None


def settle(match_key, home_score, away_score):
    """写入比分并回算 hit/actual, 只处理尚未结算的行 (幂等), 返回更新行数"""
    try:
        hs, as_ = int(home_score), int(away_score)
    except (TypeError, ValueError):
        return 0
    now = time.strftime('%Y-%m-%d %H:%M:%S')
    try:
        conn = connect()
        try:
            cur = conn.execute(
                "SELECT market, probs, pick FROM pred_snapshots "
                "WHERE match_key=? AND settled_at IS NULL", (str(match_key),))
            pending = cur.fetchall()
            if not pending:
                return 0
            updates = []
            for market, probs_json, pick in pending:
                actual, hit = _judge(market, _jload(probs_json), pick, hs, as_)
                updates.append((hs, as_, now, hit, actual, str(match_key), market))
            conn.executemany(
                "UPDATE pred_snapshots SET home_score=?, away_score=?, settled_at=?, "
                "hit=?, actual=? WHERE match_key=? AND market=? AND settled_at IS NULL",
                updates)
            conn.commit()
            return len(updates)
        finally:
            conn.close()
    except Exception as e:
        print(f"[快照] 结算失败(已忽略): {e}")
        return 0
