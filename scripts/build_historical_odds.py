#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""build_historical_odds.py — 用体彩官方 API 重建 predictions/historical_odds.db

阶段 1（试点）示例:
  python scripts/build_historical_odds.py \
      --league-id 6 --league-abbr 巴甲 --start 2026-09-08 --end 2026-11-08 \
      --out C:/Users/1/AppData/Local/Temp/ho_pilot/historical_odds_pilot.db

阶段 2（全量，先写同目录临时库，校验通过后原子替换正式库）:
  python scripts/build_historical_odds.py \
      --start 2026-01-01 --end 2026-11-08 \
      --out predictions/historical_odds.db.tmp \
      --final predictions/historical_odds.db

可加 --with-team-xg，在临时库历史校验通过后构建 fd_shot；映射门禁通过后才替换正式库。

阶段 2b（在已落盘的正式库上生成滚动统计与 Elo）:
  python scripts/build_historical_odds.py \
      --derived-only predictions/historical_odds.db

====================================================================
口径（全部显式，不做隐性决定）
====================================================================
1) 表: historical_matches / odds_change_history / team_rolling_stats / team_elo_history。
   默认不建 xG 表；显式 --with-team-xg 时在临时库构建 team_xg，映射门禁失败则不替换正式库。
   understat_matches / understat_proxy 仍一律不建，继续走既有的实际进球代理
   (historical_matches.home_score/away_score)。
2) 缺失即 NULL: 任何取不到的字段写 NULL, 不用 0 / 均值 / 估算 / 固定值填充。
3) 未完赛或数据不全的场次整行不入库:
   - 要求 poolStatus == 'Payout' 且 sectionsNo999 能解析为 'a:b';
   - 任一条不满足 → 计入 skipped, 不写 historical_matches。
4) result: 优先取 winFlag('H'/'D'/'A'); winFlag 缺失但比分完整时, 由比分确定性推导
   (比分是精确事实, 不是估算), 推导条数计入 report。
5) sp_had_h/d/a 取 matchResult 的 h/d/a（体彩终赔）; 解析失败写 NULL。
6) odds_change_history 写入 bonus 接口 oddsHistory 的**全部条目**（seq = 数组下标,
   update_time = updateDate + ' ' + updateTime）; had/hhad 拆 h/d/a, crs/ttg/hafu 存整段 JSON。
7) season 列写 NULL（体彩 API 无赛季字段; 该列无读取方, 不用自然年冒充赛季）。

滚动统计 / Elo 口径（用户 2026-11-08 确认的默认值，此处逐条固定）:
  A. 滚动窗口: 最近 6 场(主口径) + 最近 10 场(对照列 *_10)。窗口按**同一联赛内**的
     该队比赛计数; 因此只有在"该场之前已完赛"的比赛进入窗口。
  B. 主客场: 分开统计(最近 6 场主场 / 最近 6 场客场, 同一联赛) + 合并口径(overall)。
  C. 球队键: 优先 home_team_id / away_team_id; 缺失时退化为队名('名字符串'), 不编造 ID。
  D. Elo: 全赛事统一评分(跨联赛/杯赛也计入), 初值 1500, K=20; 另存 K=30 敏感性列;
     主场优势固定 +65 Elo 点; 每场赛前算期望、赛后更新。
  E. 时点: 每行存 elo_pre(赛前) 与 elo_post(赛后); elo_rating 列 = 赛前值,
     供 engine/lambda_model.py 既有的 `WHERE match_date < ?` 读取。
     注意: 该读取方式取到的是"上一场比赛的赛前值"(落后一场), 这是"读取方用赛前值"
     的直接后果, 已在阶段 2 报告中写明。
  F. 联赛内滚动排除"非联赛赛事": 联赛名含 杯/欧冠/欧罗巴/欧协/亚冠/解放者/南美/
     超级杯/预选/资格/世预/欧国联/友谊/国际 的比赛不计入滚动窗口(但计入 Elo),
     并在 team_elo_history.is_cross_league 标 1。
  G. 接口没有的角球/控球/射门等字段: 一律 NULL(本库不产生这些列)。

请求策略（防封禁）:
  - 磁盘缓存: 每个请求按 (url+params) sha1 落到 cache 目录, 重跑直接命中;
  - 超时 20s, 重试 3 次, 退避 1.5*(i+1) 秒;
  - 全局限流: 相邻请求最小间隔 --interval(默认0.35s), 并发上限 --workers(默认2);
  - 403/429/567 (WAF/限流) → 记 waf_hits, 冷却 60s 后重试一次, 仍失败则记失败;
    waf_hits 超过 --max-waf(默认10) 直接中止, 不替换正式库。
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from storage import sqlite as sqlite_store  # noqa: E402
from storage.json_store import atomic_replace, atomic_write_json  # noqa: E402
from storage.migrations import Migration, migrate  # noqa: E402

RESULT_URL = "https://webapi.sporttery.cn/gateway/uniform/football/getUniformMatchResultV1.qry"
BONUS_URL = "https://webapi.sporttery.cn/gateway/uniform/football/getFixedBonusV1.qry"
HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)',
    'Referer': 'https://www.lottery.gov.cn/jc/zqsgkj/',
    'Accept': 'application/json',
}

POOLS = (('HAD', 'hadList'), ('HHAD', 'hhadList'), ('CRS', 'crsList'),
         ('TTG', 'ttgList'), ('HAFU', 'hafuList'))

# ---------------------------------------------------------------- 派生表口径常量
ROLL_MAIN = 6                 # 主口径窗口: 最近 6 场
ROLL_ALT = 10                 # 对照窗口: 最近 10 场
ELO_BASE = 1500.0             # Elo 初值
ELO_K = 30                    # 主 K 因子 (P-E1: 20→30, 时间切分样本外验证更优)
ELO_K_ALT = 20                # K 敏感性对照列 (与主列互换)
ELO_HOME_ADV = 65.0           # 主场优势(Elo 点)
ELO_GD_WEIGHTED = True        # P-E1: 净胜球加权, 区分 1-0 与 5-0 的信息量
# 非联赛赛事识别关键字（这些比赛不计入联赛内滚动, 但计入 Elo）
CUP_KEYWORDS = ('杯', '欧冠', '欧罗巴', '欧协', '亚冠', '亚足联', '解放者', '南美',
                '超级杯', '预选', '资格', '世预', '欧国联', '友谊', '国际')


# ---------------------------------------------------------------- 限流 + 缓存
class RateLimiter:
    def __init__(self, interval):
        self.interval = interval
        self.lock = threading.Lock()
        self.last = 0.0

    def wait(self):
        with self.lock:
            elapsed = time.time() - self.last
            if elapsed < self.interval:
                time.sleep(self.interval - elapsed)
            self.last = time.time()


class Stats:
    def __init__(self):
        self.lock = threading.Lock()
        self.requests = 0
        self.cache_hits = 0
        self.failures = []
        self.waf_hits = 0
        self.latency = []

    def add(self, **kw):
        with self.lock:
            for k, v in kw.items():
                if k == 'request':
                    self.requests += 1
                elif k == 'cache_hit':
                    self.cache_hits += 1
                elif k == 'failure':
                    self.failures.append(v)
                elif k == 'waf':
                    self.waf_hits += 1
                elif k == 'latency':
                    self.latency.append(v)


def cached_get(url, params, cache_dir, limiter, stats, retries=3):
    """带磁盘缓存/限流/重试的 GET; 返回 (json|None, cached:bool)"""
    key = hashlib.sha1((url + '?' + json.dumps(params, sort_keys=True)).encode()).hexdigest()
    path = os.path.join(cache_dir, key + '.json')
    if os.path.exists(path):
        try:
            with open(path, 'r', encoding='utf-8') as f:
                stats.add(cache_hit=1)
                return json.load(f), True
        except Exception:
            pass

    last_status = None
    for i in range(retries):
        limiter.wait()
        t0 = time.time()
        try:
            r = requests.get(url, params=params, headers=HEADERS, timeout=20)
            dt = time.time() - t0
            stats.add(request=1, latency=dt)
            last_status = r.status_code
            if r.status_code == 200:
                j = r.json()
                atomic_write_json(path, j, ensure_ascii=False, indent=None)
                return j, False
            if r.status_code in (403, 429, 567):
                stats.add(waf=1, failure=f"HTTP {r.status_code} {url} {params}")
                time.sleep(60)
                continue
        except Exception as e:
            stats.add(request=1, latency=time.time() - t0,
                      failure=f"EXC {type(e).__name__}:{e} {url} {params}")
        time.sleep(1.5 * (i + 1))
    stats.add(failure=f"GIVEUP status={last_status} {url} {params}")
    return None, False


# ---------------------------------------------------------------- 数据解析
_SCORE_RE = re.compile(r'^\s*(\d+)\s*:\s*(\d+)\s*$')


def parse_score(s):
    if not s:
        return None
    m = _SCORE_RE.match(str(s))
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def to_float(x):
    try:
        v = float(x)
        return v if v > 1.0 else None
    except (TypeError, ValueError):
        return None


def date_slices(start, end, days=90):
    """按 <=days 天切片(接口单次窗口上限 90 天)"""
    s = datetime.strptime(start, '%Y-%m-%d')
    e = datetime.strptime(end, '%Y-%m-%d')
    out = []
    while s <= e:
        seg_end = min(s + timedelta(days=days - 1), e)
        out.append((s.strftime('%Y-%m-%d'), seg_end.strftime('%Y-%m-%d')))
        s = seg_end + timedelta(days=1)
    return out


def scan_detail(league_id, start, end, cache_dir, limiter, stats, page_size=100):
    """扫描一个日期区间, 返回 (detail: matchId→matchResult, pages)"""
    detail = {}
    page = 1
    pages = 1
    while True:
        params = {
            'matchBeginDate': start, 'matchEndDate': end,
            'leagueId': '' if not league_id else str(league_id),
            'pageSize': str(page_size), 'pageNo': str(page), 'isFix': '0',
            'matchPage': '1', 'pcOrWap': '1',
        }
        j, _cached = cached_get(RESULT_URL, params, cache_dir, limiter, stats)
        if not j:
            break
        v = j.get('value') or {}
        rows = v.get('matchResult') or []
        for m in rows:
            mid = m.get('matchId')
            if mid is not None and mid not in detail:
                detail[mid] = m
        try:
            pages = int(v.get('pages') or v.get('totalPage') or 1)
        except (TypeError, ValueError):
            pages = 1
        if page >= pages or not rows:
            break
        page += 1
    return detail, pages


def fetch_bonus(mid, cache_dir, limiter, stats):
    params = {'clientCode': '3001', 'matchId': str(mid)}
    j, _cached = cached_get(BONUS_URL, params, cache_dir, limiter, stats, retries=2)
    if not j:
        return mid, None
    oh = (j.get('value') or {}).get('oddsHistory') or {}
    entries = {}
    for pool, key in POOLS:
        arr = oh.get(key) or []
        if arr:
            entries[pool] = arr
    if not entries:
        return mid, None
    return mid, entries


# ---------------------------------------------------------------- 建库
DDL = """
CREATE TABLE IF NOT EXISTS historical_matches(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    match_date TEXT NOT NULL,
    league TEXT NOT NULL,
    season TEXT,                        -- 体彩 API 无赛季字段 → NULL（无读取方）
    home_team TEXT NOT NULL,
    away_team TEXT NOT NULL,
    home_team_id INTEGER,
    away_team_id INTEGER,
    home_score INTEGER,
    away_score INTEGER,
    half_home_score INTEGER,
    half_away_score INTEGER,
    result TEXT,                        -- 'H'/'D'/'A'
    sp_had_h REAL, sp_had_d REAL, sp_had_a REAL,
    sp_goal_line TEXT,
    sp_match_num TEXT,
    sporttery_match_id INTEGER UNIQUE,
    league_id INTEGER,
    source TEXT,
    is_result INTEGER,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS odds_change_history(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    match_db_id INTEGER NOT NULL,
    sporttery_match_id INTEGER,
    match_date TEXT,
    league TEXT,
    home_team TEXT,
    away_team TEXT,
    odds_type TEXT NOT NULL,            -- 'had'/'hhad'/'crs'/'ttg'/'hafu'
    update_time TEXT,                   -- 'YYYY-MM-DD HH:MM:SS'
    seq INTEGER NOT NULL,
    h REAL, d REAL, a REAL,
    goal_line TEXT,
    crs_data TEXT, ttg_data TEXT, hafu_data TEXT,
    created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_och_match ON odds_change_history(match_db_id, odds_type, seq);
CREATE INDEX IF NOT EXISTS ix_hm_date ON historical_matches(match_date);
"""

DERIVED_DDL = """
CREATE TABLE IF NOT EXISTS team_rolling_stats(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    team_name TEXT NOT NULL,
    team_id INTEGER,
    match_date TEXT NOT NULL,           -- 该行对应比赛日期; 统计只用该场之前的比赛
    sporttery_match_id INTEGER,
    league TEXT,
    is_home INTEGER,                    -- 1=该场为主场
    -- 合并口径 (同一联赛, 最近 6 场)
    games_total INTEGER,
    avg_gf_overall REAL, avg_ga_overall REAL,
    form_wr REAL, form_string TEXT,     -- form_string 由旧到新, 如 'WWDLW'
    -- 对照窗口 (同一联赛, 最近 10 场)
    games_total_10 INTEGER,
    avg_gf_overall_10 REAL, avg_ga_overall_10 REAL,
    form_wr_10 REAL, form_string_10 TEXT,
    -- 主客场分开 (同一联赛, 最近 6 场主场 / 最近 6 场客场)
    games_home INTEGER, avg_gf_home REAL, avg_ga_home REAL, form_wr_home REAL,
    games_away INTEGER, avg_gf_away REAL, avg_ga_away REAL, form_wr_away REAL,
    -- 赛后窗口 (包含该场赛果之后的最近 N 场; 读取方取上一场的 *_post 即本场赛前状态)
    games_total_post INTEGER,
    avg_gf_overall_post REAL, avg_ga_overall_post REAL,
    form_wr_post REAL, form_string_post TEXT,
    games_total_10_post INTEGER,
    avg_gf_overall_10_post REAL, avg_ga_overall_10_post REAL,
    form_wr_10_post REAL, form_string_10_post TEXT,
    games_home_post INTEGER, avg_gf_home_post REAL, avg_ga_home_post REAL, form_wr_home_post REAL,
    games_away_post INTEGER, avg_gf_away_post REAL, avg_ga_away_post REAL, form_wr_away_post REAL,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS team_elo_history(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    team_name TEXT NOT NULL,
    team_id INTEGER,
    match_date TEXT NOT NULL,
    sporttery_match_id INTEGER,
    league TEXT,
    is_home INTEGER,
    opponent TEXT,
    elo_pre REAL,                       -- 赛前 Elo (初值 1500, K=20, 主场+65)
    elo_post REAL,                      -- 赛后 Elo
    elo_rating REAL,                    -- = elo_pre, 供 engine/lambda_model.py 读取
    elo_pre_k30 REAL,                   -- K=30 敏感性
    elo_post_k30 REAL,
    goals_for INTEGER, goals_against INTEGER,
    is_cross_league INTEGER,            -- 1=非联赛赛事(计入 Elo, 不计入滚动)
    created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_trs_team_date ON team_rolling_stats(team_name, match_date);
CREATE INDEX IF NOT EXISTS ix_trs_tid ON team_rolling_stats(team_id, match_date);
CREATE INDEX IF NOT EXISTS ix_teh_team_date ON team_elo_history(team_name, match_date);
"""


def _sql_statements(script):
    statements = []
    buffer = ''
    for line in script.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            statements.append(buffer.strip())
            buffer = ''
    if buffer.strip():
        raise ValueError('历史库 DDL 含未完成语句')
    return tuple(statements)


# 赛后窗口列: 用于给已存在的老库做 ALTER TABLE 增量补列(等价于上面的 DDL 新列)
POST_COLUMNS = [
    ('games_total_post', 'INTEGER'),
    ('avg_gf_overall_post', 'REAL'), ('avg_ga_overall_post', 'REAL'),
    ('form_wr_post', 'REAL'), ('form_string_post', 'TEXT'),
    ('games_total_10_post', 'INTEGER'),
    ('avg_gf_overall_10_post', 'REAL'), ('avg_ga_overall_10_post', 'REAL'),
    ('form_wr_10_post', 'REAL'), ('form_string_10_post', 'TEXT'),
    ('games_home_post', 'INTEGER'), ('avg_gf_home_post', 'REAL'),
    ('avg_ga_home_post', 'REAL'), ('form_wr_home_post', 'REAL'),
    ('games_away_post', 'INTEGER'), ('avg_gf_away_post', 'REAL'),
    ('avg_ga_away_post', 'REAL'), ('form_wr_away_post', 'REAL'),
]


def ensure_post_columns(conn):
    """老库升级: 只追加缺列, 不删不改旧列"""
    have = {r[1] for r in conn.execute("PRAGMA table_info(team_rolling_stats)")}
    added = []
    for name, typ in POST_COLUMNS:
        if name not in have:
            conn.execute("ALTER TABLE team_rolling_stats ADD COLUMN %s %s" % (name, typ))
            added.append(name)
    return added


def _migrate_post_columns(conn):
    ensure_post_columns(conn)


_BASE_MIGRATIONS = (
    Migration(1, 'base_schema', statements=_sql_statements(DDL)),
    Migration(2, 'query_indexes', statements=(
        'CREATE INDEX IF NOT EXISTS idx_hm_date_num '
        'ON historical_matches(match_date, sp_match_num)',
        'CREATE INDEX IF NOT EXISTS idx_hm_league_date '
        'ON historical_matches(league, match_date)',
        'CREATE INDEX IF NOT EXISTS idx_hm_home_date '
        'ON historical_matches(home_team, match_date)',
        'CREATE INDEX IF NOT EXISTS idx_hm_away_date '
        'ON historical_matches(away_team, match_date)',
        'CREATE INDEX IF NOT EXISTS idx_och_match_time '
        'ON odds_change_history(match_db_id, odds_type, update_time DESC, id DESC)',
    )),
)

_DERIVED_MIGRATIONS = (
    Migration(1, 'derived_schema', statements=_sql_statements(DERIVED_DDL)),
    Migration(2, 'post_match_columns', apply=_migrate_post_columns,
              fingerprint='historical_derived.post_match_columns.v1'),
    Migration(3, 'query_indexes', statements=(
        'CREATE INDEX IF NOT EXISTS idx_trs_league_date '
        'ON team_rolling_stats(league, match_date, team_name)',
        'CREATE INDEX IF NOT EXISTS idx_teh_league_date '
        'ON team_elo_history(league, match_date, team_name)',
    )),
)


def open_db(path, derived=False):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite_store.connect(path)
    try:
        with sqlite_store.transaction(conn, immediate=True):
            migrate(conn, _BASE_MIGRATIONS, domain='historical_base')
            if derived:
                migrate(conn, _DERIVED_MIGRATIONS, domain='historical_derived')
        return conn
    except Exception:
        conn.close()
        raise


def build_hm_rows(matches, league_abbr, now):
    """matches: dict mid→matchResult dict"""
    hm_rows = []
    skipped = {'no_score': 0, 'not_payout': 0, 'bad_result': 0, 'bad_league': 0}
    derived_result = 0
    for mid, m in matches.items():
        sc = parse_score(m.get('sectionsNo999'))
        hs = parse_score(m.get('sectionsNo1'))
        if m.get('poolStatus') != 'Payout':
            skipped['not_payout'] += 1
            continue
        if sc is None:
            skipped['no_score'] += 1
            continue
        lg = m.get('leagueNameAbbr') or league_abbr
        if not lg or not (m.get('allHomeTeam') or m.get('homeTeam')):
            skipped['bad_league'] += 1
            continue
        h, d, a = to_float(m.get('h')), to_float(m.get('d')), to_float(m.get('a'))
        wf = (m.get('winFlag') or '').strip()
        if wf not in ('H', 'D', 'A'):
            if wf:
                skipped['bad_result'] += 1
                result = None
            else:
                result = 'H' if sc[0] > sc[1] else ('A' if sc[0] < sc[1] else 'D')
                derived_result += 1
        else:
            result = wf

        hm_rows.append((
            m.get('matchDate'), lg, None,
            m.get('allHomeTeam') or m.get('homeTeam'),
            m.get('allAwayTeam') or m.get('awayTeam'),
            m.get('homeTeamId'), m.get('awayTeamId'),
            sc[0], sc[1],
            hs[0] if hs else None, hs[1] if hs else None,
            result, h, d, a,
            (m.get('goalLine') or None), m.get('matchNumStr'),
            mid, m.get('leagueId'), 'sporttery_api', 1, now,
        ))
    return hm_rows, skipped, derived_result


def build_och_rows(match_items, entries_map, id_map, league_abbr, now_ts):
    """match_items: [(mid, matchResult)]; 返回已带 match_db_id 的待插入行"""
    rows = []
    for mid, m in match_items:
        hid = id_map.get(mid)
        if hid is None:
            continue
        lg = m.get('leagueNameAbbr') or league_abbr
        home = m.get('allHomeTeam') or m.get('homeTeam')
        away = m.get('allAwayTeam') or m.get('awayTeam')
        md = m.get('matchDate')
        for pool, arr in (entries_map.get(mid) or {}).items():
            for seq, e in enumerate(arr):
                ut = ((e.get('updateDate') or '') + ' ' + (e.get('updateTime') or '')).strip() or None
                gl = e.get('goalLine') or None
                if pool in ('HAD', 'HHAD'):
                    rows.append((hid, mid, md, lg, home, away, pool.lower(), ut, seq,
                                 to_float(e.get('h')), to_float(e.get('d')), to_float(e.get('a')),
                                 gl, None, None, None, now_ts))
                else:
                    blob = json.dumps(e, ensure_ascii=False)
                    rows.append((hid, mid, md, lg, home, away, pool.lower(), ut, seq,
                                 None, None, None, gl,
                                 blob if pool == 'CRS' else None,
                                 blob if pool == 'TTG' else None,
                                 blob if pool == 'HAFU' else None, now_ts))
    return rows


OCH_SQL = """INSERT INTO odds_change_history
    (match_db_id,sporttery_match_id,match_date,league,home_team,away_team,
     odds_type,update_time,seq,h,d,a,goal_line,crs_data,ttg_data,hafu_data,created_at)
    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"""

HM_SQL = """INSERT INTO historical_matches
    (match_date,league,season,home_team,away_team,home_team_id,away_team_id,
     home_score,away_score,half_home_score,half_away_score,result,
     sp_had_h,sp_had_d,sp_had_a,sp_goal_line,sp_match_num,sporttery_match_id,
     league_id,source,is_result,created_at)
    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
    ON CONFLICT(sporttery_match_id) DO NOTHING"""


# ---------------------------------------------------------------- 回读校验
def verify(conn):
    out = {}
    out['rows_historical_matches'] = conn.execute("SELECT COUNT(*) FROM historical_matches").fetchone()[0]
    out['rows_odds_change_history'] = conn.execute("SELECT COUNT(*) FROM odds_change_history").fetchone()[0]
    out['league_dist'] = dict(conn.execute(
        "SELECT league, COUNT(*) FROM historical_matches GROUP BY league").fetchall())
    out['date_span'] = conn.execute(
        "SELECT MIN(match_date), MAX(match_date) FROM historical_matches").fetchone()
    out['result_dist'] = dict(conn.execute(
        "SELECT result, COUNT(*) FROM historical_matches GROUP BY result").fetchall())
    out['null_rates'] = {}
    n = out['rows_historical_matches']
    for col in ('sp_had_h', 'sp_had_d', 'sp_had_a', 'sp_goal_line',
                'half_home_score', 'half_away_score', 'result'):
        nn = conn.execute("SELECT SUM(%s IS NOT NULL) FROM historical_matches" % col).fetchone()[0]
        out['null_rates'][col] = {'non_null': nn, 'total': n}
    out['odds_type_dist'] = {
        t: {'rows': c, 'matches': d} for t, c, d in conn.execute(
            "SELECT odds_type, COUNT(*), COUNT(DISTINCT sporttery_match_id) "
            "FROM odds_change_history GROUP BY odds_type"
        )}
    out['snapshots_per_match'] = {}
    for t, mn, mx, avg in conn.execute(
            "SELECT odds_type, MIN(c), MAX(c), ROUND(AVG(c),2) FROM "
            "(SELECT odds_type, sporttery_match_id, COUNT(*) c FROM odds_change_history "
            "GROUP BY odds_type, sporttery_match_id) GROUP BY odds_type"):
        out['snapshots_per_match'][t] = {'min': mn, 'max': mx, 'avg': avg}
    out['update_time_span'] = conn.execute(
        "SELECT MIN(update_time), MAX(update_time), COUNT(DISTINCT update_time) FROM odds_change_history").fetchone()
    out['distinct_matches_in_och'] = conn.execute(
        "SELECT COUNT(DISTINCT sporttery_match_id) FROM odds_change_history").fetchone()[0]
    out['seq_continuity_bad'] = conn.execute(
        "SELECT COUNT(*) FROM (SELECT match_db_id, odds_type, COUNT(*) c, MIN(seq) mn, MAX(seq) mx "
        "FROM odds_change_history GROUP BY match_db_id, odds_type) "
        "WHERE mn != 0 OR mx != c - 1").fetchone()[0]

    # 终赔一致性: matchResult h/d/a vs hadList 末条
    checked = agree = 0
    for hid, mid, h, d, a in conn.execute(
            "SELECT id, sporttery_match_id, sp_had_h, sp_had_d, sp_had_a FROM historical_matches "
            "WHERE sp_had_h IS NOT NULL"):
        row = conn.execute(
            "SELECT h, d, a FROM odds_change_history WHERE match_db_id=? AND odds_type='had' "
            "ORDER BY seq DESC LIMIT 1", (hid,)).fetchone()
        if not row:
            continue
        checked += 1
        if row[0] is not None and abs(row[0] - h) < 0.011 and abs(row[1] - d) < 0.011 and abs(row[2] - a) < 0.011:
            agree += 1
    out['terminal_odds_check'] = {'checked': checked, 'agree': agree}

    # 比分与 winFlag 一致性 (容错: 允许 result 由比分推导)
    bad = 0
    for hs, as_, res in conn.execute("SELECT home_score, away_score, result FROM historical_matches"):
        if res not in ('H', 'D', 'A'):
            continue
        want = 'H' if hs > as_ else ('A' if hs < as_ else 'D')
        if want != res:
            bad += 1
    out['result_vs_score_conflict'] = bad
    return out


# ---------------------------------------------------------------- 派生表
def is_cup_league(name):
    n = name or ''
    return any(k in n for k in CUP_KEYWORDS)


def _snapshot(dq, window):
    d = list(dq)[-window:]
    n = len(d)
    if n == 0:
        return {'games': 0, 'gf': None, 'ga': None, 'wr': None, 'form': None}
    return {
        'games': n,
        'gf': round(sum(x[1] for x in d) / n, 4),
        'ga': round(sum(x[2] for x in d) / n, 4),
        'wr': round(sum(1 for x in d if x[3] == 'W') / n, 4),
        'form': ''.join(x[3] for x in d),
    }


def _expected_home(elo_h, elo_a, home_adv):
    return 1.0 / (1.0 + 10 ** ((elo_a - (elo_h + home_adv)) / 400.0))


def _gd_factor(goal_diff):
    """净胜球加权系数 (FIFA/WorldFootballElo 口径)

    1 球以内 ×1.0, 2 球 ×1.5, >=3 球 ×(11+gd)/8 (上限约 2.4)。
    让 5-0 的 Elo 更新量显著大于 1-0, 避免大胜信息被浪费。
    """
    if not ELO_GD_WEIGHTED:
        return 1.0
    gd = abs(int(goal_diff or 0))
    if gd <= 1:
        return 1.0
    if gd == 2:
        return 1.5
    return (11.0 + gd) / 8.0


def build_derived(conn, now=None):
    """只从真实赛果滚动生成 team_rolling_stats / team_elo_history"""
    now = now or datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    rows = conn.execute("""
        SELECT sporttery_match_id, match_date, league, home_team, away_team,
               home_team_id, away_team_id, home_score, away_score, result
        FROM historical_matches
        WHERE home_score IS NOT NULL AND away_score IS NOT NULL
          AND result IN ('H','D','A')
        ORDER BY match_date ASC, sporttery_match_id ASC
    """).fetchall()

    roll = {}     # (team_key, league) -> deque[(is_home, gf, ga, 'W'/'D'/'L')]
    roll_h = {}   # (team_key, league) -> deque 主场专用
    roll_a = {}   # (team_key, league) -> deque 客场专用
    elo = {}
    elo30 = {}
    trs_rows = []
    teh_rows = []
    excluded_leagues = {}
    teams = set()

    def tkey(tid, name):
        return ('id', tid) if tid is not None else ('name', name)

    for mid, md, lg, home, away, hid, aid, hs, as_, res in rows:
        cross = 1 if is_cup_league(lg) else 0
        if cross:
            excluded_leagues[lg] = excluded_leagues.get(lg, 0) + 1
        hk, ak = tkey(hid, home), tkey(aid, away)
        teams.add(hk)
        teams.add(ak)

        # ---- 滚动快照（同一联赛）: 先算赛前, 再把本场结果入窗口算赛后 ----
        if not cross:
            for is_home, key, name, tid, gf, ga, res_p in (
                    (1, hk, home, hid, hs, as_, 'W' if res == 'H' else ('D' if res == 'D' else 'L')),
                    (0, ak, away, aid, as_, hs, 'W' if res == 'A' else ('D' if res == 'D' else 'L'))):
                pre_o = _snapshot(roll.get((key, lg), ()), ROLL_MAIN)
                pre_10 = _snapshot(roll.get((key, lg), ()), ROLL_ALT)
                pre_h = _snapshot(roll_h.get((key, lg), ()), ROLL_MAIN)
                pre_a = _snapshot(roll_a.get((key, lg), ()), ROLL_MAIN)

                roll.setdefault((key, lg), deque(maxlen=ROLL_ALT)).append((is_home, gf, ga, res_p))
                if is_home:
                    roll_h.setdefault((key, lg), deque(maxlen=ROLL_MAIN)).append((1, gf, ga, res_p))
                else:
                    roll_a.setdefault((key, lg), deque(maxlen=ROLL_MAIN)).append((0, gf, ga, res_p))

                post_o = _snapshot(roll[(key, lg)], ROLL_MAIN)
                post_10 = _snapshot(roll[(key, lg)], ROLL_ALT)
                post_h = _snapshot(roll_h.get((key, lg), ()), ROLL_MAIN)
                post_a = _snapshot(roll_a.get((key, lg), ()), ROLL_MAIN)

                trs_rows.append((
                    name, tid, md, mid, lg, is_home,
                    pre_o['games'], pre_o['gf'], pre_o['ga'], pre_o['wr'], pre_o['form'],
                    pre_10['games'], pre_10['gf'], pre_10['ga'], pre_10['wr'], pre_10['form'],
                    pre_h['games'], pre_h['gf'], pre_h['ga'], pre_h['wr'],
                    pre_a['games'], pre_a['gf'], pre_a['ga'], pre_a['wr'],
                    post_o['games'], post_o['gf'], post_o['ga'], post_o['wr'], post_o['form'],
                    post_10['games'], post_10['gf'], post_10['ga'], post_10['wr'], post_10['form'],
                    post_h['games'], post_h['gf'], post_h['ga'], post_h['wr'],
                    post_a['games'], post_a['gf'], post_a['ga'], post_a['wr'],
                    now,
                ))

        # ---- Elo（全赛事，赛前记录 / 赛后更新）----
        e_h, e_a = elo.get(hk, ELO_BASE), elo.get(ak, ELO_BASE)
        k3_h, k3_a = elo30.get(hk, ELO_BASE), elo30.get(ak, ELO_BASE)
        s_home = 1.0 if res == 'H' else (0.5 if res == 'D' else 0.0)
        gd_w = _gd_factor(hs - as_)   # P-E1: 净胜球加权
        ex_h = _expected_home(e_h, e_a, ELO_HOME_ADV)
        ex30_h = _expected_home(k3_h, k3_a, ELO_HOME_ADV)
        post_h = e_h + ELO_K * gd_w * (s_home - ex_h)
        post_a = e_a + ELO_K * gd_w * ((1 - s_home) - (1 - ex_h))
        post30_h = k3_h + ELO_K_ALT * gd_w * (s_home - ex30_h)
        post30_a = k3_a + ELO_K_ALT * gd_w * ((1 - s_home) - (1 - ex30_h))
        teh_rows.append((home, hid, md, mid, lg, 1, away, round(e_h, 4), round(post_h, 4),
                         round(e_h, 4), round(k3_h, 4), round(post30_h, 4), hs, as_, cross, now))
        teh_rows.append((away, aid, md, mid, lg, 0, home, round(e_a, 4), round(post_a, 4),
                         round(e_a, 4), round(k3_a, 4), round(post30_a, 4), as_, hs, cross, now))
        elo[hk], elo[ak] = post_h, post_a
        elo30[hk], elo30[ak] = post30_h, post30_a

    conn.execute("DELETE FROM team_rolling_stats")
    conn.execute("DELETE FROM team_elo_history")
    TRS_COLS = (
        'team_name,team_id,match_date,sporttery_match_id,league,is_home,'
        'games_total,avg_gf_overall,avg_ga_overall,form_wr,form_string,'
        'games_total_10,avg_gf_overall_10,avg_ga_overall_10,form_wr_10,form_string_10,'
        'games_home,avg_gf_home,avg_ga_home,form_wr_home,'
        'games_away,avg_gf_away,avg_ga_away,form_wr_away,'
        'games_total_post,avg_gf_overall_post,avg_ga_overall_post,form_wr_post,form_string_post,'
        'games_total_10_post,avg_gf_overall_10_post,avg_ga_overall_10_post,form_wr_10_post,form_string_10_post,'
        'games_home_post,avg_gf_home_post,avg_ga_home_post,form_wr_home_post,'
        'games_away_post,avg_gf_away_post,avg_ga_away_post,form_wr_away_post,created_at')
    _n_col = len(TRS_COLS.split(','))
    assert _n_col == len(trs_rows[0]), f'列数{_n_col} != 元组长度{len(trs_rows[0])}'
    conn.executemany(
        "INSERT INTO team_rolling_stats (%s) VALUES (%s)" %
        (TRS_COLS, ','.join(['?'] * _n_col)), trs_rows)
    conn.executemany("""INSERT INTO team_elo_history
        (team_name,team_id,match_date,sporttery_match_id,league,is_home,opponent,
         elo_pre,elo_post,elo_rating,elo_pre_k30,elo_post_k30,
         goals_for,goals_against,is_cross_league,created_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", teh_rows)
    return {
        'rows_team_rolling_stats': len(trs_rows),
        'rows_team_elo_history': len(teh_rows),
        'teams_total': len(teams),
        'excluded_non_league': excluded_leagues,
    }


def verify_derived(conn):
    out = {}
    out['rows_team_rolling_stats'] = conn.execute("SELECT COUNT(*) FROM team_rolling_stats").fetchone()[0]
    out['rows_team_elo_history'] = conn.execute("SELECT COUNT(*) FROM team_elo_history").fetchone()[0]
    out['teams_rolling'] = conn.execute("SELECT COUNT(DISTINCT team_name) FROM team_rolling_stats").fetchone()[0]
    out['teams_elo'] = conn.execute("SELECT COUNT(DISTINCT team_name) FROM team_elo_history").fetchone()[0]

    # 样本不足: 每队在其联赛内的最大窗口场次
    out['teams_max_games_lt6'] = conn.execute("""
        SELECT COUNT(*) FROM (SELECT team_name, MAX(games_total) g FROM team_rolling_stats
        GROUP BY team_name) WHERE g < 6""").fetchone()[0]
    out['teams_max_games_lt1'] = conn.execute("""
        SELECT COUNT(*) FROM (SELECT team_name, MAX(games_total) g FROM team_rolling_stats
        GROUP BY team_name) WHERE g < 1""").fetchone()[0]
    out['window_gt6_violations'] = conn.execute(
        "SELECT COUNT(*) FROM team_rolling_stats WHERE games_total > 6 OR games_total_10 > 10").fetchone()[0]
    out['form_wr_out_of_range'] = conn.execute(
        "SELECT COUNT(*) FROM team_rolling_stats WHERE form_wr IS NOT NULL "
        "AND (form_wr < 0 OR form_wr > 1)").fetchone()[0]
    out['null_avg_when_no_games'] = conn.execute(
        "SELECT COUNT(*) FROM team_rolling_stats WHERE games_total = 0 "
        "AND avg_gf_overall IS NOT NULL").fetchone()[0]
    # ---- 赛后窗口列校验 ----
    out['window_post_violations'] = conn.execute(
        "SELECT COUNT(*) FROM team_rolling_stats WHERE games_total_post > 6 OR games_total_10_post > 10").fetchone()[0]
    out['form_wr_post_out_of_range'] = conn.execute(
        "SELECT COUNT(*) FROM team_rolling_stats WHERE form_wr_post IS NOT NULL "
        "AND (form_wr_post < 0 OR form_wr_post > 1)").fetchone()[0]
    out['post_avg_when_no_games'] = conn.execute(
        "SELECT COUNT(*) FROM team_rolling_stats WHERE games_total_post = 0 "
        "AND avg_gf_overall_post IS NOT NULL").fetchone()[0]
    out['post_games_zero_rows'] = conn.execute(
        "SELECT COUNT(*) FROM team_rolling_stats WHERE games_total_post = 0").fetchone()[0]
    out['post_null_rows'] = conn.execute(
        "SELECT COUNT(*) FROM team_rolling_stats WHERE avg_gf_overall_post IS NULL").fetchone()[0]
    # 链式一致性: 同一球队同一联赛, 上一场 post == 下一场 pre
    out['rolling_chain_bad'] = conn.execute("""
        SELECT COUNT(*) FROM (
          SELECT games_total, avg_gf_overall, form_string,
                 lag(games_total_post) OVER (PARTITION BY team_name, league ORDER BY match_date, sporttery_match_id) pg,
                 lag(avg_gf_overall_post) OVER (PARTITION BY team_name, league ORDER BY match_date, sporttery_match_id) pgf,
                 lag(form_string_post) OVER (PARTITION BY team_name, league ORDER BY match_date, sporttery_match_id) pfs
          FROM team_rolling_stats)
        WHERE pg IS NOT NULL AND (games_total != pg OR abs(avg_gf_overall - pgf) > 0.001)""").fetchone()[0]
    out['elo_range'] = conn.execute(
        "SELECT MIN(elo_pre), MAX(elo_pre), MIN(elo_post), MAX(elo_post) FROM team_elo_history").fetchone()
    out['elo_first_appearance_bad'] = conn.execute("""
        SELECT COUNT(*) FROM (SELECT team_name, MIN(id) i FROM team_elo_history GROUP BY team_name) a
        JOIN team_elo_history e ON e.id = a.i WHERE e.elo_pre != 1500.0""").fetchone()[0]

    # Elo 链式一致性: 同一球队按序, 上一场 post == 下一场 pre
    out['elo_chain_bad'] = conn.execute("""
        SELECT COUNT(*) FROM (
          SELECT elo_pre, lag(elo_post) OVER (PARTITION BY team_name ORDER BY match_date, sporttery_match_id) prev_post
          FROM team_elo_history) WHERE prev_post IS NOT NULL AND abs(elo_pre - prev_post) > 0.01""").fetchone()[0]
    out['elo_rating_eq_pre'] = conn.execute(
        "SELECT COUNT(*) FROM team_elo_history WHERE elo_rating != elo_pre").fetchone()[0]

    # 读取方冒烟: engine/lambda_model.py 的两条真实查询（已改为取 *_post）
    probe = conn.execute("""
        SELECT team_name, match_date, avg_gf_overall_post, avg_ga_overall_post,
               games_total_post, form_wr_post, form_string_post
        FROM team_rolling_stats WHERE avg_gf_overall_post IS NOT NULL
        ORDER BY id DESC LIMIT 3""").fetchall()
    out['reader_sample_rolling'] = probe
    probe2 = conn.execute("""
        SELECT team_name, match_date, elo_rating FROM team_elo_history
        ORDER BY id DESC LIMIT 3""").fetchall()
    out['reader_sample_elo'] = probe2

    # 抽查: 某队某场 rolling 与从 historical_matches 独立重算是否一致
    out['spotcheck'] = _spotcheck(conn)
    return out


def _spotcheck(conn):
    row = conn.execute("""
        SELECT team_name, league, match_date, sporttery_match_id, games_total, avg_gf_overall, avg_ga_overall, form_string
        FROM team_rolling_stats WHERE games_total = 6 ORDER BY id DESC LIMIT 1""").fetchone()
    if not row:
        return None
    name, lg, md, mid, n, gf, ga, form = row
    prior = conn.execute("""
        SELECT home_team, away_team, home_score, away_score, match_date, sporttery_match_id
        FROM historical_matches
        WHERE league = ? AND (home_team = ? OR away_team = ?)
          AND (match_date < ? OR (match_date = ? AND sporttery_match_id < ?))
          AND home_score IS NOT NULL AND result IN ('H','D','A')
        ORDER BY match_date DESC, sporttery_match_id DESC LIMIT 6""", (lg, name, name, md, md, mid)).fetchall()
    if len(prior) != 6:
        return {'team': name, 'note': 'prior mismatch', 'prior': len(prior)}
    gfor = sum(r[2] if r[0] == name else r[3] for r in prior) / 6
    gagainst = sum(r[3] if r[0] == name else r[2] for r in prior) / 6
    ok = abs(gfor - gf) < 0.001 and abs(gagainst - ga) < 0.001
    return {'team': name, 'league': lg, 'date': md, 'games': n,
            'stored_gf': gf, 'recomputed_gf': round(gfor, 4),
            'stored_ga': ga, 'recomputed_ga': round(gagainst, 4), 'match': ok, 'form': form}


# ---------------------------------------------------------------- 主流程
def build_team_xg_stage(args, db_path):
    cmd = [sys.executable, os.path.join(ROOT, 'scripts', 'build_team_xg.py'),
           '--db', db_path, '--no-backup']
    if args.team_xg_cache:
        cmd.extend(['--cache', args.team_xg_cache])
    if args.team_xg_seasons:
        cmd.extend(['--seasons', *args.team_xg_seasons])
    if args.team_xg_codes:
        cmd.extend(['--codes', *args.team_xg_codes])
    if args.team_xg_allow_incomplete:
        cmd.append('--allow-incomplete-mapping')
    print(f'      执行 team_xg: {subprocess.list2cmdline(cmd)}')
    return subprocess.run(cmd, cwd=ROOT, check=False).returncode


def prepare_tmp(path):
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    for suf in ('', '-journal', '-wal', '-shm'):
        p = path + suf
        if os.path.exists(p):
            os.remove(p)


def run_collect(args, cache_dir, limiter, stats):
    """阶段 A: 采集 → 写临时库 → 校验 → 可选 xG 门禁 → 原子替换"""
    t_start = time.time()
    slices = date_slices(args.start, args.end, args.slice_days)
    print(f"[1/4] 扫描 matchResult: leagueId={args.league_id or '全部'} "
          f"窗口 {args.start}~{args.end} 共 {len(slices)} 片")
    detail = {}
    for i, (s, e) in enumerate(slices, 1):
        t0 = time.time()
        d, pages = scan_detail(args.league_id, s, e, cache_dir, limiter, stats)
        detail.update(d)
        print(f"      片{i}/{len(slices)} {s}~{e}: 页={pages} 本片={len(d)} 累计={len(detail)} "
              f"用时={time.time()-t0:.1f}s")

    if args.max_matches:
        keys = sorted(detail.keys())[:args.max_matches]
        detail = {k: detail[k] for k in keys}
        print(f"      --max-matches 生效, 仅处理 {len(detail)} 场")

    print(f"[2/4] 建临时库并写入赛果: {args.out}")
    if args.extend:
        if not os.path.exists(args.final):
            print(f"      ! --extend 需要已存在的正式库: {args.final}")
            return 1
        prepare_tmp(args.out)
        shutil.copy2(args.final, args.out)     # 增量: 复制正式库, 不清库不删旧行
        print(f"      已复制 {args.final} -> {args.out}")
    else:
        prepare_tmp(args.out)
    conn = open_db(args.out)
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    hm_rows, skipped, derived = build_hm_rows(detail, args.league_abbr, now)
    inserted = 0
    with sqlite_store.transaction(conn, immediate=True):
        for r in hm_rows:
            cur = conn.execute(HM_SQL, r)      # ON CONFLICT(sporttery_match_id) DO NOTHING
            inserted += cur.rowcount
    id_map = {mid: hid for hid, mid in conn.execute(
        "SELECT id, sporttery_match_id FROM historical_matches")}
    total_hm = conn.execute("SELECT COUNT(*) FROM historical_matches").fetchone()[0]
    print(f"      historical_matches 新增={inserted} 总数={total_hm} 跳过={skipped} 比分推导={derived}")

    print(f"[3/4] 抓 bonus 赔率历史: workers={args.workers} "
          f"interval={args.interval}s batch={args.batch}")
    if not args.extend:
        with sqlite_store.transaction(conn, immediate=True):
            conn.execute("DELETE FROM odds_change_history")
        todo_mids = [mid for mid in detail if mid in id_map]
    else:
        have_rows = {r[0] for r in conn.execute(
            "SELECT DISTINCT sporttery_match_id FROM odds_change_history")}
        todo_mids = [mid for mid in detail if mid in id_map and mid not in have_rows]
    print(f"      待抓赔率 {len(todo_mids)} 场 (已有 {total_hm - len(todo_mids)} 场跳过)")
    items = sorted(((mid, detail[mid]) for mid in todo_mids),
                   key=lambda x: (x[1].get('matchDate') or '', x[0]))
    no_bonus = []
    aborted = False
    t0 = time.time()
    total_och = 0
    for bi in range(0, len(items), args.batch):
        chunk = items[bi:bi + args.batch]
        entries = {}
        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            for mid, ent in ex.map(lambda x: fetch_bonus(x, cache_dir, limiter, stats),
                                   [m for m, _ in chunk]):
                if ent:
                    entries[mid] = ent
        for mid, _m in chunk:
            if mid not in entries:
                no_bonus.append(mid)
        rows = build_och_rows(chunk, entries, id_map, args.league_abbr, now)
        with sqlite_store.transaction(conn, immediate=True):
            conn.executemany(OCH_SQL, rows)
        total_och += len(rows)
        done = min(bi + args.batch, len(items))
        el = time.time() - t0
        rate = done / el if el > 0 else 0
        eta = (len(items) - done) / rate / 60 if rate > 0 else 0
        print(f"      {done}/{len(items)} ({done*100.0/len(items):.0f}%) "
              f"赔率行={total_och} 失败={len(stats.failures)} waf={stats.waf_hits} "
              f"已用={el/60:.1f}min ETA={eta:.1f}min")
        if stats.waf_hits > args.max_waf:
            aborted = True
            print(f"      ! WAF 命中 {stats.waf_hits} 次, 超过 --max-waf={args.max_waf}, 中止采集")
            break

    # 清理无主赔率行: 早期版本对未入 historical_matches 的场次写入了 match_db_id=0,
    # 这些行无法归属任何比赛, 且会让 seq 连续性校验(mn!=0)恒失败, 阻塞增量替换。
    # v215_e2e._persist_ou_snapshot 按设计写入 match_db_id=0 的 ou 临场盘口
    # (按 date/home/away 关联), 必须保留, 不得随无主行一并删除。
    with sqlite_store.transaction(conn, immediate=True):
        _orphan = conn.execute(
            "DELETE FROM odds_change_history WHERE match_db_id=0 AND odds_type!='ou'").rowcount
    if _orphan:
        print(f"      已清理无主赔率行 match_db_id=0 (ou 除外): {_orphan}")

    print("[4/4] 回读校验")
    rep = verify(conn)
    print("      " + json.dumps({k: rep[k] for k in (
        'rows_historical_matches', 'rows_odds_change_history', 'date_span', 'result_dist',
        'seq_continuity_bad', 'terminal_odds_check', 'result_vs_score_conflict')},
        ensure_ascii=False))

    ok = (not aborted) and rep['rows_historical_matches'] > 0 and \
         rep['result_vs_score_conflict'] == 0 and rep['seq_continuity_bad'] == 0 and \
         (rep['terminal_odds_check']['agree'] >= rep['terminal_odds_check']['checked'] * 0.98)
    if args.extend and ok:
        # 派生表已基于旧覆盖范围算过, 新数据会改变所有场次的窗口与 Elo 链;
        # 与其留下"看似可用但已过期"的派生表, 直接清掉, 由 --derived-only 全量重算。
        with sqlite_store.transaction(conn, immediate=True):
            for table in ('team_rolling_stats', 'team_elo_history'):
                if conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (table,)).fetchone():
                    conn.execute(f'DELETE FROM {table}')
        print("      已清除派生数据(待全量重算)")
    conn.close()

    team_xg_result = {'requested': bool(args.with_team_xg)}
    if ok and args.with_team_xg:
        rc = build_team_xg_stage(args, args.out)
        team_xg_result.update({'returncode': rc, 'db': args.out})
        if rc != 0:
            ok = False
            print('!! team_xg 构建或映射门禁失败，保留临时库，不替换正式库')

    report = {
        'mode': 'full' if args.final else 'adhoc',
        'window': [args.start, args.end],
        'slices': slices,
        'league_id': args.league_id or None,
        'out': args.out,
        'final': args.final,
        'requests': stats.requests,
        'cache_hits': stats.cache_hits,
        'waf_hits': stats.waf_hits,
        'failures': stats.failures[:50],
        'failure_count': len(stats.failures),
        'latency_avg_s': round(sum(stats.latency) / len(stats.latency), 2) if stats.latency else None,
        'elapsed_s': round(time.time() - t_start, 1),
        'matches_seen': len(detail),
        'skipped': skipped,
        'derived_result': derived,
        'matches_without_bonus': len(no_bonus),
        'rows_hm': inserted,
        'total_hm': total_hm,
        'odds_pending_fetched': len(todo_mids),
        'rows_och': total_och,
        'verify': rep,
        'replaced': False,
        'extend': bool(args.extend),
        'team_xg': team_xg_result,
    }
    rep_path = os.path.join(os.path.dirname(os.path.abspath(args.out)), 'build_report.json')
    if ok and args.final:
        atomic_replace(args.out, args.final)
        report['replaced'] = True
        rep_path = os.path.join(os.path.dirname(os.path.abspath(args.final)), 'build_report.json')
    elif not ok:
        print("\n!! 校验未通过, 保留临时库, 不替换正式库")
    atomic_write_json(rep_path, report, ensure_ascii=False, indent=2)
    print("\n== 报告 ==")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print(f"\n报告写入: {rep_path}")
    return 0 if ok else 2


def run_derived(args):
    """阶段 B: 在已落盘库上生成 team_rolling_stats / team_elo_history"""
    t0 = time.time()
    print(f"[derived] 打开 {args.derived_only}")
    conn = open_db(args.derived_only, derived=True)
    try:
        with sqlite_store.transaction(conn, immediate=True):
            info = build_derived(conn)
        print("      " + json.dumps(info, ensure_ascii=False))
        rep = verify_derived(conn)
    finally:
        conn.close()
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    rep_path = os.path.join(os.path.dirname(os.path.abspath(args.derived_only)), 'derived_report.json')
    atomic_write_json(
        rep_path, {'info': info, 'verify': rep, 'elapsed_s': round(time.time() - t0, 1)},
        ensure_ascii=False, indent=2, default=str)
    print(f"耗时 {time.time()-t0:.1f}s  报告写入: {rep_path}")
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--league-id', type=int, default=0, help='0=全部联赛')
    ap.add_argument('--league-abbr', default='')
    ap.add_argument('--start', default='')
    ap.add_argument('--end', default='')
    ap.add_argument('--out', default='', help='临时库路径（全量=同目录 .tmp）')
    ap.add_argument('--final', default='', help='校验通过后原子替换到此路径')
    ap.add_argument('--cache-dir', default=None)
    ap.add_argument('--workers', type=int, default=2)
    ap.add_argument('--interval', type=float, default=0.35)
    ap.add_argument('--slice-days', type=int, default=90)
    ap.add_argument('--batch', type=int, default=150)
    ap.add_argument('--max-waf', type=int, default=10)
    ap.add_argument('--max-matches', type=int, default=0, help='0=不限制')
    ap.add_argument('--derived-only', default='', help='在已有库上生成派生表')
    ap.add_argument('--extend', action='store_true',
                    help='增量扩展: 复制 --final 到 --out 后追加新场次, 不清库')
    ap.add_argument('--with-team-xg', action='store_true',
                    help='历史校验通过后在临时库构建 fd_shot，映射门禁通过后才替换正式库')
    ap.add_argument('--team-xg-cache', default='', help='football-data CSV 缓存目录')
    ap.add_argument('--team-xg-seasons', nargs='*', default=[])
    ap.add_argument('--team-xg-codes', nargs='*', default=[])
    ap.add_argument('--team-xg-allow-incomplete', action='store_true',
                    help='显式允许 team_xg 部分映射覆盖')
    args = ap.parse_args()

    if args.derived_only:
        return run_derived(args)
    if args.with_team_xg and not args.final:
        ap.error('--with-team-xg 必须配合 --final，避免误写临时库')

    if not (args.start and args.end and args.out):
        ap.print_help()
        return 1
    cache_dir = args.cache_dir or os.path.join(
        os.path.dirname(os.path.abspath(args.out)), '.api_cache')
    os.makedirs(cache_dir, exist_ok=True)
    return run_collect(args, cache_dir, RateLimiter(args.interval), Stats())


if __name__ == '__main__':
    sys.exit(main())
