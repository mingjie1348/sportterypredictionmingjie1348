#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""api.football-data.org v4 客户端 (免费档)

用途: 作为 qiumiwu 前瞻抓取失败时的备用赛程/赛果源, 只提供
      比赛列表(含比分) → 反推休息天数/近14天密度, 供 compute_schedule_density 同款因子使用。
      不参与数据源优先级链 (Sporttery > nowscore > 500.com > leisu), 仅在主源缺失时兜底。

免费档限制: 10 次/分钟; 13 项赛事 (PL/ELC/BL1/SA/PD/FL1/DED/PPL/BSA/CL/CLI/EC/WC);
            /matches 单次日期跨度上限 10 天。
Key: 环境变量 FOOTBALL_DATA_TOKEN (或 FOOTBALL_DATA_API_KEY), 不落盘。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import time
import unicodedata
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import requests
from storage.sqlite import connect as _db_connect

logger = logging.getLogger("football_data")

BASE_URL = "https://api.football-data.org/v4"
TOKEN_ENVS = ("FOOTBALL_DATA_TOKEN", "FOOTBALL_DATA_API_KEY")
CACHE_DIR = Path(__file__).parent / "football_data_cache"
CALENDAR_FILE = CACHE_DIR / "calendar.json"

MIN_INTERVAL = 6.5      # 10 次/分钟 → 6.5s 间隔
MAX_RANGE_DAYS = 10     # /matches 单次跨度上限
CALENDAR_MAX_AGE = 6 * 3600

COMPETITIONS = {
    "PL": "英超", "ELC": "英冠", "BL1": "德甲", "SA": "意甲",
    "PD": "西甲", "FL1": "法甲", "DED": "荷甲", "PPL": "葡超",
    "BSA": "巴甲", "CL": "欧冠", "CLI": "解放者杯", "EC": "欧洲杯", "WC": "世界杯",
}

SESSION = requests.Session()
_last_request_ts = 0.0


def _token() -> str:
    for name in TOKEN_ENVS:
        v = os.environ.get(name, "").strip()
        if v:
            return v
    raise RuntimeError(f"缺少 API Key: 请设置环境变量 {TOKEN_ENVS[0]}")


def _cache_path(url: str, params: dict) -> Path:
    raw = url + json.dumps(params, sort_keys=True, ensure_ascii=False)
    return CACHE_DIR / (hashlib.md5(raw.encode("utf-8")).hexdigest() + ".json")


def _get(url: str, params: Optional[dict] = None, ttl: int = 86400) -> Optional[dict]:
    """带磁盘缓存 + 限流的 GET; 失败返回 None (调用方降级)"""
    params = params or {}
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cp = _cache_path(url, params)
    if cp.exists():
        try:
            cached = json.loads(cp.read_text(encoding="utf-8"))
            if time.time() - cached.get("ts", 0) < ttl:
                return cached.get("data")
        except (json.JSONDecodeError, UnicodeDecodeError, OSError):
            pass

    global _last_request_ts
    wait = MIN_INTERVAL - (time.time() - _last_request_ts)
    if wait > 0:
        time.sleep(wait)
    _last_request_ts = time.time()

    try:
        r = SESSION.get(url, params=params, timeout=25,
                        headers={"X-Auth-Token": _token(), "Accept": "application/json"})
        if r.status_code == 429:
            logger.warning("football-data: 429 限流, 60s 后重试")
            time.sleep(60)
            _last_request_ts = time.time()
            r = SESSION.get(url, params=params, timeout=25,
                            headers={"X-Auth-Token": _token()})
        if r.status_code != 200:
            logger.warning(f"football-data: HTTP {r.status_code} {url} {params}")
            return None
        data = r.json()
    except Exception as e:
        logger.warning(f"football-data: {e}")
        return None

    try:
        cp.write_text(json.dumps({"ts": time.time(), "params": params, "data": data},
                                 ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    return data


_CN_TZ = timezone(timedelta(hours=8))   # 北京时区无夏令时; 不用 ZoneInfo(Windows 缺 tzdata)


def _normalize_match(m: dict) -> Optional[dict]:
    """API match → {date, status, competition, home, away, gf_h, gf_a}

    date 统一转北京时间日期: utcDate 直接取日期会让晚场(巴甲 22:00~01:00 UTC、
    欧洲 20:00 UTC)比 sporttery 场次日期早一天, 休息天数随之偏差。
    历史库 12 场巴甲对照: 能匹配的 10 场日期 10/10 等于北京日期、0 场等于 UTC 日期。
    """
    utc = m.get("utcDate") or ""
    try:
        dt = datetime.fromisoformat(utc.replace("Z", "+00:00")).astimezone(_CN_TZ)
        d = dt.date().isoformat()
    except ValueError:
        return None
    score = (m.get("score") or {}).get("fullTime") or {}
    comp = (m.get("competition") or {}).get("code") or ""
    home = (m.get("homeTeam") or {}).get("name") or ""
    away = (m.get("awayTeam") or {}).get("name") or ""
    if not home or not away:
        return None
    return {
        "date": d,
        "status": m.get("status") or "",
        "competition": comp,
        "home": home,
        "away": away,
        "gf_h": score.get("home"),
        "gf_a": score.get("away"),
    }


def matches_range(date_from: str, date_to: str) -> list[dict]:
    """取 [date_from, date_to] 内所有赛事比赛 (自动按 10 天切片)"""
    d0 = date.fromisoformat(date_from)
    d1 = date.fromisoformat(date_to)
    out = []
    cur = d0
    while cur <= d1:
        end = min(cur + timedelta(days=MAX_RANGE_DAYS - 1), d1)
        # 历史窗口可长缓存, 含今天/未来则短期
        ttl = 7 * 86400 if end < date.today() else 3600
        data = _get(f"{BASE_URL}/matches", {
            "dateFrom": cur.isoformat(), "dateTo": end.isoformat()}, ttl=ttl)
        if data:
            for m in data.get("matches") or []:
                nm = _normalize_match(m)
                if nm:
                    out.append(nm)
        cur = end + timedelta(days=1)
    return out


def sync_calendar(days_back: int = 45, days_ahead: int = 7,
                  force: bool = False) -> list[dict]:
    """刷新并返回比赛日历 (跨全部免费赛事, 一次覆盖所有球队查询)"""
    today = date.today()
    if not force and CALENDAR_FILE.exists():
        try:
            cached = json.loads(CALENDAR_FILE.read_text(encoding="utf-8"))
            if time.time() - cached.get("ts", 0) < CALENDAR_MAX_AGE:
                return cached.get("matches") or []
        except (json.JSONDecodeError, UnicodeDecodeError, OSError):
            pass

    matches = matches_range((today - timedelta(days=days_back)).isoformat(),
                            (today + timedelta(days=days_ahead)).isoformat())
    if not matches:
        return []
    dedup = {}
    for m in matches:
        dedup[(m["date"], m["home"], m["away"])] = m
    matches = sorted(dedup.values(), key=lambda x: x["date"])
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        CALENDAR_FILE.write_text(json.dumps(
            {"ts": time.time(), "matches": matches}, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    logger.info(f"football-data: 日历刷新 {len(matches)} 场")
    return matches


def load_calendar() -> list[dict]:
    """读日历; 过期或缺失则同步 (失败返回空列表)"""
    return sync_calendar()


def _raw_key(s: str) -> str:
    """只做大小写/重音/标点归一, 保留全部词 (含 FC/AFC/CA 等), 用于精确名匹配"""
    s = unicodedata.normalize("NFD", str(s))
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", " ", s.lower()).strip()


def _norm_name(s: str) -> str:
    """队名归一: 去重音/标点/俱乐部类型词 (FC/AFC/CF/1./1909 等)"""
    s = unicodedata.normalize("NFD", str(s))
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    s = re.sub(r"[^0-9A-Za-z ]+", " ", s).lower()
    return " ".join(t for t in s.split() if t not in _STOP_TOKENS)


_STOP_TOKENS = {
    "afc", "fc", "cf", "cfc", "ac", "acf", "af", "as", "ss", "ssc", "us", "sc", "bc",
    "sk", "fk", "cd", "ud", "ca", "rc", "rcd", "fr", "ec", "sad", "bsc", "sv", "vfb",
    "vfl", "tsg", "spvgg", "fbc", "fbpa", "aj", "osc", "club", "clube", "calcio",
    "de", "do", "da", "1", "04", "05", "07", "09", "1900", "1901", "1907", "1909",
    "1913", "1963", "1846", "1899", "1998", "1999",
}

_GENERIC_TOKENS = {
    "hotspur", "hove", "albion", "wanderers", "rovers", "united", "city", "town",
    "athletic", "sporting", "county", "argyle", "orient", "end", "park", "dons",
    "alexandra", "north", "south", "east", "west", "star", "union",
}

_alias_index: Optional[dict] = None
_raw_index: Optional[dict] = None
_canon_set: Optional[set] = None
_team_freq: Optional[dict] = None
_league_teams: Optional[dict] = None
_resolve_cache: dict = {}


def _load_index():
    """构建 归一别名 → {标准名}, 及联赛/频次消歧信息 (首次调用时读 DB)"""
    global _alias_index, _raw_index, _canon_set, _team_freq, _league_teams
    if _alias_index is not None:
        return
    _alias_index, _raw_index, _canon_set = {}, {}, set()
    _team_freq, _league_teams = None, None
    db_path = Path(__file__).parent / "predictions" / "team_names_db.json"
    try:
        teams = json.loads(db_path.read_text(encoding="utf-8")).get("teams", {})
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        teams = {}
    _canon_set = set(teams)
    for canon, info in teams.items():
        for a in [canon] + list(info.get("aliases") or []):
            k = _norm_name(a)
            if k:
                _alias_index.setdefault(k, set()).add(canon)
            rk = _raw_key(a)
            if rk:
                _raw_index.setdefault(rk, set()).add(canon)

    # 频次/联赛: 用历史库消歧同名球队 (如 Arsenal = 阿森纳 vs 萨兰迪)
    freq = {}
    league_teams = {}
    try:
        con = _db_connect(Path(__file__).parent / "predictions" / "historical_odds.db", read_only=True)
        for lg, h, a in con.execute("SELECT league, home_team, away_team FROM historical_matches"):
            for t in (h, a):
                freq[t] = freq.get(t, 0) + 1
            league_teams.setdefault(lg, set()).update([h, a])
        con.close()
    except sqlite3.Error:
        pass
    _team_freq, _league_teams = freq, league_teams


def _pick(cands: set, league: str) -> Optional[str]:
    """多候选消歧: 先按联赛, 再按历史出场频次"""
    if len(cands) == 1:
        return next(iter(cands))
    in_lg = [c for c in cands if c in (_league_teams or {}).get(league, ())]
    if len(in_lg) == 1:
        return in_lg[0]
    freq = _team_freq or {}
    scored = sorted(((freq.get(c, 0), c) for c in cands), reverse=True)
    if scored and scored[0][0] > 0 and (len(scored) == 1 or scored[0][0] > scored[1][0]):
        return scored[0][1]
    return None


def resolve_team(name: str, league: str = "") -> Optional[str]:
    """带缓存的队名解析 (日历 400+ 场 × 68 场次会重复查询同一队)"""
    ck = (str(name), league)
    if ck in _resolve_cache:
        return _resolve_cache[ck]
    v = _resolve_team_impl(name, league)
    _resolve_cache[ck] = v
    return v


def _resolve_team_impl(name: str, league: str = "") -> Optional[str]:
    """football-data 队名 → 本系统标准名; 无法唯一确定时返回 None (宁缺勿错)

    只做两种匹配, 精度优先 (错配会直接污染休息天数 → λ):
      1. 归一后精确 (去 FC/AFC/CF/重音/年份等)
      2. 只在多余词是通用修饰词时放宽: Tottenham Hotspur → Tottenham,
         Brighton & Hove Albion → Brighton; Racing Club de Lens 这类不匹配。
    league 为本系统中文联赛名, 用于同名球队消歧 (Arsenal = 阿森纳 vs 萨兰迪)。
    """
    if not name:
        return None
    _load_index()
    name = str(name).strip()
    if name in _canon_set:      # e2e 传入的本系统标准名 (多为中文)
        return name
    # 原名精确 (保留 FC/CA 等词): 避免 "SC Internacional" 被误消歧到 "国际"
    raw = _raw_index.get(_raw_key(name))
    if raw:
        got = _pick(set(raw), league)
        if got:
            return got
    key = _norm_name(name)
    if not key:
        return None
    cands = _alias_index.get(key)
    if cands:
        return _pick(set(cands), league)

    kt = set(key.split())
    best, best_len = set(), 0
    for ak, canons in _alias_index.items():
        if len(ak) < 4:
            continue
        at = set(ak.split())
        if at < kt and (kt - at) <= _GENERIC_TOKENS and len(ak) > best_len:
            best, best_len = set(canons), len(ak)
    if best:
        return _pick(best, league)
    return None


def _team_key(name: str, league: str = "") -> str:
    """统一队名: 优先映射到标准名, 否则原名 (仅用于同一日历内的自比对)"""
    return resolve_team(name, league) or str(name).strip()


def team_games(team: str, calendar: list[dict], league: str = "") -> list[dict]:
    """该队在日历内的已完场比赛 (含对手/比分, 统一到该队视角)"""
    key = _team_key(team, league)
    out = []
    for m in calendar:
        if m["status"] != "FINISHED":
            continue
        if m["gf_h"] is None or m["gf_a"] is None:
            continue
        lg = COMPETITIONS.get(m["competition"], "")
        if _team_key(m["home"], lg) == key:
            out.append({"date": m["date"], "opponent": m["away"], "gf": m["gf_h"],
                        "ga": m["gf_a"], "competition": m["competition"], "venue": "H"})
        elif _team_key(m["away"], lg) == key:
            out.append({"date": m["date"], "opponent": m["home"], "gf": m["gf_a"],
                        "ga": m["gf_h"], "competition": m["competition"], "venue": "A"})
    return sorted(out, key=lambda x: x["date"])


def _def_factor(rest: Optional[int]) -> float:
    """与 qiumiwu_fetch.compute_schedule_density 同一系数 (短休抑制本方失球)"""
    if rest is None:
        return 1.0
    if rest <= 3:
        return 0.955
    if rest <= 5:
        return 0.920
    return 1.0


def backup_schedule(home: str, away: str, match_date: str,
                    calendar: Optional[list[dict]] = None,
                    league: str = "") -> Optional[dict]:
    """备用赛程 → 与 compute_schedule_density 同结构 (含 source 标记)

    qiumiwu 前瞻缺失时调用。间隔 >30 天视为数据缺口 (杯赛/未覆盖赛事)。
    league 为本系统中文联赛名, 仅用于同名球队消歧。
    """
    try:
        cur = date.fromisoformat(str(match_date)[:10])
    except ValueError:
        return None
    cal = calendar if calendar is not None else load_calendar()
    if not cal:
        return None

    def side_metrics(team):
        games = [g for g in team_games(team, cal, league)
                 if date.fromisoformat(g["date"]) < cur]
        if not games:
            return None, None, []
        rest = (cur - date.fromisoformat(games[-1]["date"])).days
        if rest > 30:
            return None, None, []
        dens = sum(1 for g in games if (cur - date.fromisoformat(g["date"])).days <= 14)
        return rest, dens, games

    h_rest, h_dens, h_games = side_metrics(home)
    a_rest, a_dens, a_games = side_metrics(away)
    if h_rest is None and a_rest is None:
        return None

    out = {
        "source": "football-data.org",
        "home_rest": h_rest, "away_rest": a_rest,
        "home_density": h_dens, "away_density": a_dens,
        "home_def_factor": _def_factor(h_rest),
        "away_def_factor": _def_factor(a_rest),
        "home_recent": [f"{g['date']} {g['venue']}{g['gf']}-{g['ga']} {g['opponent']}"
                        for g in h_games[-5:]],
        "away_recent": [f"{g['date']} {g['venue']}{g['gf']}-{g['ga']} {g['opponent']}"
                        for g in a_games[-5:]],
    }
    parts = []
    if out["home_def_factor"] < 1.0:
        parts.append(f"主短休{h_rest}天→客λ×{out['home_def_factor']:.3f}")
    if out["away_def_factor"] < 1.0:
        parts.append(f"客短休{a_rest}天→主λ×{out['away_def_factor']:.3f}")

    def fmt(v):
        return "-" if v is None else str(v)

    out["note"] = (f"赛程密度(备用源): 主休{fmt(h_rest)}天/近14天{fmt(h_dens)}场, "
                   f"客休{fmt(a_rest)}天/近14天{fmt(a_dens)}场"
                   + ("; " + ", ".join(parts) if parts else " (未触发短休修正)"))
    return out


def backup_schedule_batch(infos: list[dict]) -> list[Optional[dict]]:
    """批量: 日历只同步一次; infos 需含 home/away/match_date"""
    cal = load_calendar()
    if not cal:
        return [None] * len(infos)
    return [backup_schedule(i.get("home", ""), i.get("away", ""),
                            i.get("match_date", ""), calendar=cal,
                            league=i.get("league", "")) for i in infos]
