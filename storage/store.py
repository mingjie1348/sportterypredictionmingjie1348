"""storage.store — 统一访问门面 (Store / PortalStore)。

重新设计存储基础的核心: 把此前分散在 scripts/portal_db.py、build_site.py、
webapp/store.py、config/settings.py 与各 data.* 模块里的数据访问, 收敛到一套
门面 API。所有底层能力复用既有原语, 不重复实现:
  - 连接/事务        : storage.sqlite (WAL / SAVEPOINT / 只读 URI)
  - 原子 JSON 读写   : storage.json_store
  - 迁移/校验和台账  : storage.migrations
  - 路径与分层       : storage.layout
  - 主库表结构       : storage.schema

分层:
  Store        统一门面 (连接、原子 JSON、布局盘点、分层统计)
  PortalStore  portal.db 仓储 (正式主库: 快照导出 / 建库灌数 / 读 payload)

设计约束: 纯标准库, 无第三方依赖; 不修改任何既有原语模块的公开签名。

验证表职责 (A5): regression.db 为唯一权威; portal.db 不保留副本表,
门户读模型直接消费权威导出的 verify_details_snapshot.json /
verify_stats_snapshot.json (见 storage.schema.VERIFICATION_TABLE_ROLES)。
"""
from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import uuid
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from storage import migrations, schema
from storage import sqlite as sqlite_store
from storage.json_store import atomic_write_json, read_json
from storage.layout import (SECONDARY_DB_FILENAMES, PORTAL_SOURCE_FILENAMES,
                            STATE_FILENAMES, get_layout)

PRED_FILE_RE = re.compile(r'^pred_([0-9A-Za-z_\u4e00-\u9fa5]+)\.json$')
_RECHECK_LABELS = {'trap_stats': '陷阱实测', 'shadow_ab': '影子评估',
                   'selection': '选场口径', 'calibration': '概率校准'}


def _parse_day(value):
    """解析 YYYY-MM-DD / YYMMDD / YYYYMMDD 为 date, 失败返回 None。"""
    if not value:
        return None
    s = str(value).strip()[:10]
    for fmt in ('%Y-%m-%d', '%y%m%d', '%Y%m%d'):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _fallback_verify_row(rows, match_date):
    """重复预测批次复用同日同场验证详情: 匹配场次编号且日期相差不超过 1 天。

    背景: 历史上有多个 pred_*.json 对同一场次各存过一份预测 (如批量重跑),
    verify_history 按 (verify_date, match_key) 唯一只保留一条, 导致另一批次的
    卡片显示未验证。这里按比赛日期(开盘日/实际日相差 ≤1 天)兜底复用。
    """
    target = _parse_day(match_date)
    if not target or not rows:
        return None
    best, best_diff = None, 2
    for r in rows:
        d = _parse_day(r.get('verify_date'))
        if d is None:
            continue
        diff = abs((d - target).days)
        if diff <= 1 and diff < best_diff:
            best, best_diff = r, diff
    return best


# ---------------------------------------------------------------------------
# 值规范化 (原 portal_db.py 的纯函数, 收敛到门面内)
# ---------------------------------------------------------------------------

def _text(value, limit=200):
    if value is None:
        return ''
    return str(value).strip()[:limit]


def _num(value, digits=4):
    if value is None or isinstance(value, bool):
        return None
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return None


# 总进球 / 大小球字段校验口径 (与页面 select 白名单、展示校验保持一致)
TG_BUCKETS = frozenset(('0', '1', '2', '3', '4', '5', '6', '7+'))
OU_ALLOWED = frozenset(('大', '小'))
TOTAL_EXPECTED_RANGE = (0.0, 15.0)
GOAL_LINE_RANGE = (0.25, 15.0)


def _valid_tg_main(value):
    """总进球主推仅允许 0..7+ 八档文本 (如 '3球(23.5%)'); 非法归一为空。"""
    s = _text(value, 32)
    m = re.match(r'^(\d+\+?)球', s)
    return s if m and m.group(1) in TG_BUCKETS else ''


def _tg_main_prob(value):
    """解析总进球主推文本 '3球(24.1%)' -> ('3球', 24.1); 无概率时返回 ('3球', None)。"""
    s = _text(value, 32)
    m = re.match(r'^(\d+\+?)球(?:\((\d+(?:\.\d+)?)%\))?', s)
    if not m or m.group(1) not in TG_BUCKETS:
        return '', None
    prob = _num(m.group(2), 1) if m.group(2) is not None else None
    if prob is not None and not (0.0 <= prob <= 100.0):
        prob = None
    return m.group(1) + '球', prob


def _tg_top3(value):
    """总进球 Top3 概率文本 (如 '3球:24.1% 2球:23.3% 4球:17.0%'), 非法归一为空。"""
    s = _text(value, 120)
    if not s:
        return ''
    parts = []
    for seg in s.split():
        m = re.match(r'^(\d+\+?)球:(\d+(?:\.\d+)?)%$', seg)
        if not m or m.group(1) not in TG_BUCKETS:
            return ''
        p = float(m.group(2))
        if not (0.0 <= p <= 100.0):
            return ''
        parts.append('%s球:%.1f%%' % (m.group(1), p))
    return ' '.join(parts[:3]) if parts else ''


def _tg_probs_map(res, main_bucket='', main_prob=None):
    """提取 0~7+ 八档概率百分数字典; 缺失或分布不完整时返回 None。"""
    candidates = (
        (((res.get('prob_state') or {}).get('plays') or {}).get('total_goals') or {}),
        (res.get('total_goals') or {}),
        ((res.get('shadow') or {}).get('total_goals') or {}),
    )
    raw = None
    for src in candidates:
        if isinstance(src, dict) and isinstance(src.get('probs'), dict):
            raw = src['probs']
            break
    if not raw:
        return None
    out = {}
    for k, v in raw.items():
        m = re.match(r'^(\d+\+?)球$', str(k).strip())
        if not m or m.group(1) not in TG_BUCKETS:
            continue
        try:
            p = float(v)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(p) or p < 0 or p > 1:
            continue
        out[m.group(1) + '球'] = round(p * 100, 1)
    if len(out) < 8 or not (98.0 <= sum(out.values()) <= 102.0):
        return None
    # 主推档位与主推文本同源, 对齐到同一个显示概率, 保证主列与明细一一对应
    if main_bucket in out and main_prob is not None:
        out[main_bucket] = round(main_prob, 1)
    return out


def _valid_ou(value):
    """大小球倾向仅允许 大/小; 空值或非法值归一为 '未预测' (空串), 不入库。"""
    s = _text(value, 16)
    return s if s in OU_ALLOWED else ''


def _valid_total_expected(value):
    """总进球期望需为有限数值且落在合理区间, 否则返回 None。"""
    n = _num(value, 1)
    if n is None or not math.isfinite(n):
        return None
    lo, hi = TOTAL_EXPECTED_RANGE
    return n if lo < n <= hi else None


def _sanitize_initial(initial):
    """清洗初赔 JSON: 剔除非法/越界大小球盘口, 防止异常值被保存。"""
    if not isinstance(initial, dict):
        return None
    clean = dict(initial)
    lo, hi = GOAL_LINE_RANGE
    for key in ('dx_init', 'dx_now'):
        if key not in clean:
            continue
        raw = clean[key]
        try:
            n = float(raw)
        except (TypeError, ValueError):
            clean.pop(key, None)
            continue
        if not math.isfinite(n) or not (lo <= abs(n) <= hi):
            clean.pop(key, None)
    return clean


def _top3(value):
    if isinstance(value, (list, tuple)):
        return [str(x).split(':')[0] for x in value[:3]]
    s = _text(value, 120)
    if not s:
        return []
    return [seg.split(':')[0] for seg in s.split() if seg][:3]


def _top1_score(value):
    """从 score.top3 ('1-1:11.2 1-2:11.1 0-1:10.7') 提取推荐概率最高的 1 组比分及概率。

    概率为百分比数值 (0, 100], 保留 1 位小数; 无合法项时返回 (None, None)。
    """
    s = _text(value, 120)
    if not s:
        return None, None
    best = None
    for seg in s.split():
        m = re.fullmatch(r'(\d+-\d+):(\d+(?:\.\d+)?)', seg)
        if not m:
            continue
        score, prob = m.group(1), float(m.group(2))
        if not math.isfinite(prob) or not (0 < prob <= 100):
            continue
        if best is None or prob > best[1]:
            best = (score, prob)
    if best is None:
        return None, None
    return best[0], round(best[1], 1)


def _score_top3(value):
    """比分 Top3 排名与概率 ('1-1:11.2 1-0:10.8 2-1:8.8'), 与 hf_top3 同格式; 非法归一为空。"""
    s = _text(value, 120)
    if not s:
        return ''
    parts = []
    for seg in s.split():
        m = re.fullmatch(r'(\d+-\d+):(\d+(?:\.\d+)?)', seg)
        if not m:
            return ''
        p = float(m.group(2))
        if not math.isfinite(p) or not (0 < p <= 100):
            return ''
        parts.append('%s:%.1f' % (m.group(1), p))
    return ' '.join(parts[:3]) if parts else ''


def _json_or_none(value):
    if not value:
        return None
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return None


def _json_or_none(value):
    if not value:
        return None
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return None


def _load_json(path):
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


def _snapshot_rows(path):
    data = _load_json(path)
    if not isinstance(data, dict):
        return []
    return [r for r in (data.get('rows') or []) if isinstance(r, dict)]


# 快照 JSON (权威 regression.db 导出) 缩写字段 → 门户读模型列名
_VERIFY_DETAIL_FIELD_MAP = {
    'pf': 'pred_file', 'mk': 'match_key', 'vd': 'verify_date', 'md': 'match_date',
    'hadResult': 'had_result', 'hhadResult': 'hhad_result',
    'hs': 'home_score', 'as': 'away_score',
    'hadHit': 'had_hit', 'hhadHit': 'hhad_hit', 'scoreHit': 'score_hit',
    'rps': 'rps', 'primaryHit': 'primary_hit',
    'goalLine': 'goal_line', 'tg': 'total_goals',
    'predTg': 'pred_tg', 'actualTg': 'actual_tg', 'tgHit': 'tg_hit',
    'hh': 'half_home', 'ah': 'half_away',
    'predHf': 'pred_hf', 'actualHf': 'actual_hf', 'hfHit': 'hf_hit',
}
_VERIFY_STATS_FIELD_MAP = {
    'date': 'verify_date', 'total': 'total', 'has_pred': 'has_pred',
    'had_rate': 'had_rate', 'hhad_rate': 'hhad_rate',
    'score_rate': 'score_rate', 'hf_rate': 'hf_rate', 'tg_rate': 'tg_rate',
    'rps': 'rps', 'primary_rate': 'primary_rate', 'brier': 'brier',
}


def _snapshot_verify_rows(path, field_map):
    """把权威导出的验证快照映射到门户读模型 dict 列表。"""
    return [{col: r.get(key) for key, col in field_map.items()}
            for r in _snapshot_rows(path)]


# ---------------------------------------------------------------------------
# Store — 统一访问门面
# ---------------------------------------------------------------------------

class Store:
    """项目统一存储门面; 所有路径与连接经此进入。"""

    def __init__(self, layout=None):
        self.layout = layout or get_layout()

    # --- 路径解析 ---
    def _db_path(self, target):
        if target == ':memory:':
            return ':memory:'
        if isinstance(target, Path):
            return target
        if isinstance(target, str) and target in self.layout.databases():
            return self.layout.databases()[target]
        return Path(target).expanduser().resolve()

    # --- 连接 (复用 storage.sqlite) ---
    def connect(self, target, *, read_only: bool = False, **kwargs):
        return sqlite_store.connect(self._db_path(target), read_only=read_only, **kwargs)

    def connection(self, target, **kwargs):
        return sqlite_store.connection(self._db_path(target), **kwargs)

    # --- 原子 JSON (复用 storage.json_store) ---
    def read_json(self, rel):
        return read_json(self.layout.resolve(rel) if not Path(rel).is_absolute() else rel)

    def write_json(self, rel, payload, **kwargs):
        path = self.layout.resolve(rel) if not Path(rel).is_absolute() else Path(rel)
        return atomic_write_json(path, payload, **kwargs)

    # --- 布局盘点 ---
    def databases(self):
        return self.layout.databases()

    def portal_sources(self):
        return self.layout.portal_sources()

    def prediction_files(self):
        return self.layout.prediction_files()

    def layers(self) -> OrderedDict:
        """存储分层统计 (供门户展示统一存储基础)。"""
        return OrderedDict([
            ('primary', {'label': schema.STORAGE_LAYERS['primary'], 'count': 1}),
            ('secondary', {'label': schema.STORAGE_LAYERS['secondary'],
                           'count': len(SECONDARY_DB_FILENAMES)}),
            ('portal_sources', {'label': schema.STORAGE_LAYERS['portal_sources'],
                                'count': len(PORTAL_SOURCE_FILENAMES)}),
            ('prediction_files', {'label': schema.STORAGE_LAYERS['prediction_files'],
                                  'count': len(self.layout.prediction_files())}),
            ('state_files', {'label': schema.STORAGE_LAYERS['state_files'],
                             'count': len(STATE_FILENAMES)}),
        ])

    # --- 子仓储 ---
    @property
    def portal(self) -> 'PortalStore':
        return PortalStore(self)


# ---------------------------------------------------------------------------
# PortalStore — portal.db 正式主库仓储
# ---------------------------------------------------------------------------

class PortalStore:
    """统一主库的建库、灌数与只读查询。"""

    def __init__(self, store: Store):
        self.store = store
        self.layout = store.layout

    @property
    def db_path(self) -> Path:
        return self.layout.primary_db

    # --- 快照导出 (本地有 regression.db 时) ---
    def _snapshot_digest(self):
        """回归库指纹, 用于避免同一进程内重复导出快照。"""
        reg = self.layout.regression_db
        if not reg.is_file():
            return None
        st = reg.stat()
        return (str(reg), st.st_mtime_ns, st.st_size)

    def export_snapshots(self):
        """从业务库导出逐场/统计快照; CI 无库时保持不变。"""
        reg = self.layout.regression_db
        if not reg.is_file():
            self._last_export_digest = None
            return
        try:
            with self.store.connection('regression', read_only=True,
                                       row_factory=sqlite3.Row) as conn:
                vh_cols = {r[1] for r in conn.execute('PRAGMA table_info(verify_history)')}
                hafu_cols = {c: c in vh_cols for c in
                             ('half_home', 'half_away', 'pred_hf_combo', 'actual_hf', 'hf_hit')}
                tg_cols = {c: c in vh_cols for c in
                           ('pred_tg_main', 'actual_tg', 'tg_hit')}
                extra_select = ', '.join(
                    c for c, ok in list(hafu_cols.items()) + list(tg_cols.items()) if ok)
                vd = []
                for r in conn.execute(
                        'SELECT pred_file, match_key, verify_date, match_date, '
                        'had_result, hhad_result, home_score, away_score, had_hit, '
                        'hhad_hit, score_hit, rps_score, '
                        'primary_hit, goal_line, total_goals'
                        + (', ' + extra_select if extra_select else '') +
                        ' FROM verify_history '
                        "WHERE pred_file IS NOT NULL AND pred_file != '无'"):
                    vd.append({
                        'pf': _text(r['pred_file'], 80), 'mk': _text(r['match_key'], 24),
                        'vd': _text(r['verify_date'], 16), 'md': _text(r['match_date'], 16),
                        'hadResult': _text(r['had_result'], 8),
                        'hhadResult': _text(r['hhad_result'], 12),
                        'hs': _num(r['home_score'], 0), 'as': _num(r['away_score'], 0),
                        'hadHit': _num(r['had_hit'], 0), 'hhadHit': _num(r['hhad_hit'], 0),
                        'scoreHit': _num(r['score_hit'], 0),
                        'rps': _num(r['rps_score'], 4),
                        'primaryHit': _num(r['primary_hit'], 0),
                        'goalLine': _text(r['goal_line'], 12), 'tg': _num(r['total_goals'], 0),
                        'predTg': (_text(r['pred_tg_main'], 16)
                                   if tg_cols['pred_tg_main'] else ''),
                        'actualTg': (_text(r['actual_tg'], 8)
                                     if tg_cols['actual_tg'] else ''),
                        'tgHit': (_num(r['tg_hit'], 0)
                                  if tg_cols['tg_hit'] else None),
                        'hh': _num(r['half_home'], 0) if hafu_cols['half_home'] else None,
                        'ah': _num(r['half_away'], 0) if hafu_cols['half_away'] else None,
                        'predHf': (_text(r['pred_hf_combo'], 8)
                                   if hafu_cols['pred_hf_combo'] else ''),
                        'actualHf': (_text(r['actual_hf'], 8)
                                     if hafu_cols['actual_hf'] else ''),
                        'hfHit': _num(r['hf_hit'], 0) if hafu_cols['hf_hit'] else None,
                    })
                if vd:
                    # 云端 CI 无历史 regression.db, 每次只产出当天验证结果; 与既有
                    # 快照按 (pred_file, match_key) 合并, 避免覆盖历史回测数据。
                    merged = {}
                    for r in _snapshot_rows(self.layout.verify_details_snapshot):
                        if r.get('pf') and r.get('mk'):
                            r.pop('roi', None)
                            r.pop('guideHit', None)
                            merged[(r['pf'], r['mk'])] = r
                    for r in vd:
                        merged[(r['pf'], r['mk'])] = r
                    atomic_write_json(self.layout.verify_details_snapshot, {
                        'generated_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                        'source': 'regression.db.verify_history', 'rows': list(merged.values()),
                    }, ensure_ascii=False)

                vs_cols = {r[1] for r in conn.execute('PRAGMA table_info(verify_stats)')}
                play_cols = [c for c in ('score_rate', 'hf_rate', 'tg_rate') if c in vs_cols]
                vs = []
                for r in conn.execute(
                        'SELECT verify_date, total, has_pred, had_rate, hhad_rate'
                        + (', ' + ', '.join(play_cols) if play_cols else '') +
                        ', avg_rps, primary_rate, brier_score '
                        'FROM verify_stats WHERE has_pred > 0 '
                        'ORDER BY verify_date DESC LIMIT 40'):
                    row = {
                        'date': _text(r['verify_date'], 16), 'total': int(r['total'] or 0),
                        'has_pred': int(r['has_pred'] or 0),
                        'had_rate': _num(r['had_rate'], 1), 'hhad_rate': _num(r['hhad_rate'], 1),
                        'rps': _num(r['avg_rps'], 4),
                        'primary_rate': _num(r['primary_rate'], 1),
                        'brier': _num(r['brier_score'], 4),
                    }
                    for c in play_cols:
                        row[c] = _num(r[c], 1)
                    vs.append(row)
                if vs:
                    # 同上: 统计快照按 verify_date 合并, 保留云端未覆盖的历史日期。
                    merged_stats = {}
                    for r in _snapshot_rows(self.layout.verify_stats_snapshot):
                        if r.get('date'):
                            r.pop('roi', None)
                            r.pop('guide_rate', None)
                            merged_stats[r['date']] = r
                    for r in vs:
                        merged_stats[r['date']] = r
                    vs = sorted(merged_stats.values(),
                                key=lambda r: str(r.get('date') or ''), reverse=True)[:40]
                    atomic_write_json(self.layout.verify_stats_snapshot, {
                        'generated_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                        'source': 'regression.db.verify_stats', 'rows': vs,
                    }, ensure_ascii=False)
        except sqlite3.Error:
            pass

    # --- 灌数 (逐表) ---
    def _ingest_batches(self, conn):
        batch_rows, match_rows = [], []
        for path in self.layout.prediction_files():
            m = PRED_FILE_RE.match(path.name)
            if not m:
                continue
            data = _load_json(path)
            if not isinstance(data, dict):
                continue
            meta = data.get('meta') or {}
            results = data.get('results') or {}
            if not isinstance(meta, dict) or not isinstance(results, dict):
                continue
            leagues, singles, dates = set(), 0, set()
            n_for_batch = 0
            for key, info in meta.items():
                if not isinstance(info, dict):
                    continue
                res = results.get(key) or {}
                had = res.get('HAD') or {}
                hhad = res.get('HHAD') or {}
                score = res.get('score') or {}
                goals = res.get('goals') or {}
                dq = res.get('data_quality') or {}
                if info.get('betting_single'):
                    singles += 1
                league = _text(info.get('league'), 40)
                if league:
                    leagues.add(league)
                mdate = _text(info.get('match_date'), 20)
                if mdate:
                    dates.add(mdate)
                n_for_batch += 1
                initial = _sanitize_initial(res.get('initial'))
                intent = (res.get('bookmaker_intent')
                          if isinstance(res.get('bookmaker_intent'), dict) else None)
                hf = res.get('half_full') if isinstance(res.get('half_full'), dict) else {}
                tg = res.get('total_goals') if isinstance(res.get('total_goals'), dict) else {}
                tg_main_raw = _valid_tg_main(tg.get('main'))
                tg_bucket, tg_prob = _tg_main_prob(tg_main_raw)
                tg_top3 = _tg_top3(tg.get('top3'))
                tg_probs = _tg_probs_map(res, tg_bucket, tg_prob)
                score_main, score_prob = _top1_score(score.get('top3'))
                score_top3 = _score_top3(score.get('top3'))
                match_rows.append((
                    m.group(1), _text(key, 24), league, _text(info.get('home'), 40),
                    _text(info.get('away'), 40), _text(info.get('match_time'), 12), mdate,
                    _text(had.get('dir'), 8),
                    had.get('odds') if isinstance(had.get('odds'), (int, float)) else None,
                    _text(had.get('p'), 24), _text(had.get('conf'), 12),
                    _text(hhad.get('dir'), 12), _num(hhad.get('handicap'), 1),
                    _text(hhad.get('p'), 24), _text(hhad.get('conf'), 12),
                    json.dumps(_top3(score.get('top3')), ensure_ascii=False),
                    _text(score.get('wdl'), 24), _text(score.get('main_dir'), 8),
                    _valid_total_expected(goals.get('total_expected')), _valid_ou(goals.get('over_under')),
                    _num(res.get('model_agreement'), 3), _num(res.get('difficulty'), 1),
                    _text(dq.get('quality'), 8),
                    json.dumps(initial, ensure_ascii=False) if initial else None,
                    json.dumps(intent, ensure_ascii=False) if intent else None,
                    _text(res.get('market_gl_source'), 48),
                    _text(hf.get('main'), 40), _text(hf.get('top3'), 120),
                    1 if hf.get('market_used') else 0,
                    1 if hf.get('transition_used') else 0,
                    _text(hf.get('ht_ratio_source'), 24),
                    1 if hf.get('recalibrated') else 0,
                    tg_main_raw,
                    score_main, score_prob,
                    tg_prob, tg_top3,
                    json.dumps(tg_probs, ensure_ascii=False) if tg_probs else None,
                    score_top3,
                ))
            mdates = sorted(dates)
            batch_rows.append((
                m.group(1), path.name, _text(data.get('saved_at'), 32),
                mdates[0] if mdates else '', json.dumps(mdates, ensure_ascii=False),
                n_for_batch, len(leagues), singles,
            ))
        conn.executemany(
            'INSERT OR REPLACE INTO batches(id,file,saved_at,match_date,dates,'
            'n_matches,n_leagues,n_singles) VALUES(?,?,?,?,?,?,?,?)', batch_rows)
        conn.executemany(
            'INSERT OR REPLACE INTO matches(batch_id,no,league,home,away,match_time,'
            'match_date,had_dir,had_odds,had_p,conf,hhad_dir,hhad_handicap,hhad_p,hhad_conf,'
            'top3,wdl,main_dir,total_expected,ou,agreement,difficulty,dq,'
            'initial,intent,market_gl_source,'
            'hf_main,hf_top3,hf_market_used,hf_transition_used,hf_ht_ratio_source,'
            'hf_recalibrated,tg_main,score_main,score_prob,tg_prob,tg_top3,tg_probs,score_top3) VALUES(' +
            ','.join(['?'] * 39) + ')', match_rows)
        return len(batch_rows), len(match_rows)

    def _ingest_v2(self, conn):
        data = _load_json(self.layout.v2_backtest)
        rows = []
        if isinstance(data, dict):
            for res in (data.get('results') or [])[:6]:
                if not isinstance(res, dict):
                    continue
                score_map = {}
                for name, payload in (res.get('scores') or {}).items():
                    if isinstance(payload, dict):
                        score_map[name] = {
                            'logloss': _num(payload.get('logloss')),
                            'rps': _num(payload.get('rps')),
                            'accuracy': _num(payload.get('accuracy')),
                        }
                rows.append((_text(res.get('market'), 8), int(res.get('n') or 0),
                             _text(res.get('verdict'), 200),
                             1 if res.get('historical_gate_passed') else 0,
                             json.dumps(score_map, ensure_ascii=False)))
        conn.executemany(
            'INSERT OR REPLACE INTO v2_backtest(market,n,verdict,gate_passed,scores) '
            'VALUES(?,?,?,?,?)', rows)
        return len(rows)

    def _ingest_analytics(self, conn):
        """灌入 DuckDB 可选分析层产出的聚合快照 (单行 JSON)。"""
        data = _load_json(self.layout.predictions / 'analytics_snapshot.json')
        if not isinstance(data, dict):
            return 0
        conn.execute(
            'INSERT OR REPLACE INTO analytics(key,payload,generated_at) VALUES(?,?,?)',
            ('snapshot', json.dumps(data, ensure_ascii=False),
             _text(data.get('generated_at'), 32)))
        return 1

    def _ingest_recheck(self, conn):
        data = _load_json(self.layout.recheck_report)
        rows, generated = [], ''
        if isinstance(data, dict):
            generated = _text(data.get('generated_at'), 24)
            for key, payload in (data.get('steps') or {}).items():
                if isinstance(payload, dict):
                    rows.append((_RECHECK_LABELS.get(key, key),
                                 1 if payload.get('ok') else 0,
                                 _num(payload.get('elapsed_s'))))
        conn.executemany('INSERT OR REPLACE INTO recheck(label,ok,elapsed_s) VALUES(?,?,?)', rows)
        if generated:
            conn.execute('INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)',
                         ('recheck_generated', generated))
        return len(rows)

        self._last_export_digest = self._snapshot_digest()

    # --- 建库 (走统一迁移框架) ---
    @staticmethod
    def _replace_database(target: Path, tmp: Path):
        """原子替换目标库并清理旧 WAL/SHM 残留, 保持 WAL 模式契约。"""
        for suffix in ('-wal', '-shm'):
            sidecar = Path(str(target) + suffix)
            if sidecar.exists():
                try:
                    probe = sqlite3.connect(str(target), timeout=1)
                    try:
                        probe.execute('PRAGMA wal_checkpoint(TRUNCATE)')
                    finally:
                        probe.close()
                except sqlite3.Error:
                    pass
                sidecar.unlink(missing_ok=True)
        os.replace(tmp, target)
        conn = sqlite3.connect(str(target))
        try:
            conn.execute('PRAGMA journal_mode=WAL')
        finally:
            conn.close()

    def build(self, db_path=None, export=True):
        """从结构化源 (重) 建统一主库, 返回统计 dict。

        先写同目录临时库并在关闭前 checkpoint, 再原子替换目标库;
        即使灌数中途失败, 既有 portal.db 也保持完整可用。
        """
        db_path = Path(db_path) if db_path else self.db_path
        if export:
            self.export_snapshots()
        db_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = db_path.with_name(f'{db_path.name}.tmp.{uuid.uuid4().hex[:8]}')
        for suffix in ('', '-wal', '-shm'):
            Path(str(tmp) + suffix).unlink(missing_ok=True)
        try:
            conn = self.store.connect(tmp)
            try:
                # 与业务库一致: 事务化 + 校验和台账 + user_version
                migrations.migrate(conn, schema.PORTAL_MIGRATIONS, domain=schema.PORTAL_DOMAIN)
                self._ingest_batches(conn)
                stats = {
                    'batches': conn.execute('SELECT count(*) FROM batches').fetchone()[0],
                    'matches': conn.execute('SELECT count(*) FROM matches').fetchone()[0],
                    'v2': self._ingest_v2(conn),
                    'recheck': self._ingest_recheck(conn),
                    'analytics': self._ingest_analytics(conn),
                }
                conn.execute('INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)',
                             ('built_at', datetime.now(timezone.utc).isoformat(timespec='seconds')))
                conn.execute('INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)',
                             ('schema_version', str(schema.PORTAL_SCHEMA_VERSION)))
                conn.commit()
                conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            finally:
                conn.close()
            self._replace_database(db_path, tmp)
        finally:
            for suffix in ('', '-wal', '-shm'):
                Path(str(tmp) + suffix).unlink(missing_ok=True)
        return stats

    def ensure(self, db_path=None):
        """确保主库存在; 不存在则现场建库。"""
        db_path = Path(db_path) if db_path else self.db_path
        if not db_path.is_file():
            return self.build(db_path)
        return None

    def stats(self, db_path=None):
        db_path = Path(db_path) if db_path else self.db_path
        self.ensure(db_path)
        with self.store.connect(db_path, read_only=True) as conn:
            return {t: conn.execute(f'SELECT count(*) FROM {t}').fetchone()[0]
                    for t in schema.PORTAL_TABLES}

    # --- 读库 → 页面 payload (前端结构兼容既有 app.js) ---
    def read_payload(self, db_path=None):
        """从统一主库读出构建页面所需的全部数据。"""
        db_path = Path(db_path) if db_path else self.db_path
        self.ensure(db_path)
        if self._snapshot_digest() != getattr(self, '_last_export_digest', object()):
            self.export_snapshots()
        vd = {}
        vd_by_key = {}
        for r in _snapshot_verify_rows(self.layout.verify_details_snapshot,
                                       _VERIFY_DETAIL_FIELD_MAP):
            if not (r.get('pred_file') and r.get('match_key')):
                continue
            vd.setdefault(r['pred_file'], {})[r['match_key']] = r
            vd_by_key.setdefault(r['match_key'], []).append(r)
        conn = self.store.connect(db_path, read_only=True, row_factory=sqlite3.Row)
        try:

            batches = []
            for b in conn.execute(
                    'SELECT * FROM batches ORDER BY match_date DESC, saved_at DESC, id DESC'):
                ms = []
                for m in conn.execute('SELECT * FROM matches WHERE batch_id=? ORDER BY no',
                                      (b['id'],)):
                    v = vd.get(b['file'], {}).get(m['no'])
                    if not v:
                        v = _fallback_verify_row(vd_by_key.get(m['no']), m['match_date'])
                    verify = None
                    if v:
                        verify = {
                            'hadResult': v['had_result'], 'hhadResult': v['hhad_result'],
                            'hs': v['home_score'], 'as': v['away_score'],
                            'hadHit': v['had_hit'], 'hhadHit': v['hhad_hit'],
                            'scoreHit': v['score_hit'], 'rps': v['rps'],
                            'primaryHit': v['primary_hit'],
                            'goalLine': v['goal_line'], 'tg': v['total_goals'],
                            'predTg': v.get('pred_tg') or '',
                            'actualTg': v.get('actual_tg') or '',
                            'tgHit': v.get('tg_hit'),
                            'vd': v['verify_date'],
                            'hh': v.get('half_home'), 'ah': v.get('half_away'),
                            'hfPred': v.get('pred_hf') or '',
                            'hfActual': v.get('actual_hf') or '',
                            'hfHit': v.get('hf_hit'),
                        }
                    cols = m.keys()
                    ms.append({
                        'no': m['no'], 'league': m['league'], 'home': m['home'],
                        'away': m['away'], 'time': m['match_time'], 'date': m['match_date'],
                        'hadDir': m['had_dir'], 'hadOdds': m['had_odds'],
                        'hadP': m['had_p'], 'conf': m['conf'],
                        'hhadDir': m['hhad_dir'], 'hhadHandicap': m['hhad_handicap'],
                        'hhadP': m['hhad_p'],
                        'hhadConf': (m['hhad_conf'] if 'hhad_conf' in cols else None),
                        'scoreMain': (m['score_main'] if 'score_main' in cols else None),
                        'scoreProb': (m['score_prob'] if 'score_prob' in cols else None),
                        'scoreTop3': (m['score_top3'] if 'score_top3' in cols else None),
                        'tgProb': (m['tg_prob'] if 'tg_prob' in cols else None),
                        'tgTop3': (m['tg_top3'] if 'tg_top3' in cols else None),
                        'tgProbs': _json_or_none(m['tg_probs'] if 'tg_probs' in cols else None),
                        'wdl': m['wdl'],
                        'mainDir': m['main_dir'], 'totalExpected': m['total_expected'],
                        'ou': m['ou'],
                        'tgMain': (m['tg_main'] if 'tg_main' in cols else None),
                        'agreement': m['agreement'], 'difficulty': m['difficulty'],
                        'dq': m['dq'],
                        'initial': _json_or_none(m['initial'] if 'initial' in cols else None),
                        'intent': _json_or_none(m['intent'] if 'intent' in cols else None),
                        'marketGlSource': (m['market_gl_source']
                                           if 'market_gl_source' in cols else None),
                        'hfMain': (m['hf_main'] if 'hf_main' in cols else None),
                        'hfTop3': (m['hf_top3'] if 'hf_top3' in cols else None),
                        'hfMarketUsed': (bool(m['hf_market_used'])
                                         if 'hf_market_used' in cols else None),
                        'hfTransitionUsed': (bool(m['hf_transition_used'])
                                             if 'hf_transition_used' in cols else None),
                        'hfHtRatioSource': (m['hf_ht_ratio_source']
                                            if 'hf_ht_ratio_source' in cols else None),
                        'hfRecalibrated': (bool(m['hf_recalibrated'])
                                          if 'hf_recalibrated' in cols else None),
                        'verify': verify,
                    })
                vms = [x['verify'] for x in ms if x['verify']]

                def _rate(field):
                    vals = [v[field] for v in vms if v.get(field) is not None]
                    return round(sum(1 for x in vals if x >= 1) / len(vals) * 100, 1) if vals else None

                rpss = [v['rps'] for v in vms if v.get('rps') is not None]
                backtest = {
                    'verified': len(vms), 'total': len(ms),
                    'hadRate': _rate('hadHit'), 'hhadRate': _rate('hhadHit'),
                    'scoreRate': _rate('scoreHit'), 'hfRate': _rate('hfHit'),
                    'tgRate': _rate('tgHit'),
                    'avgRps': round(sum(rpss) / len(rpss), 4) if rpss else None,
                    'hits': sum(1 for v in vms if (v.get('hadHit') or 0) >= 1),
                }
                try:
                    dates = json.loads(b['dates']) if b['dates'] else []
                except (ValueError, TypeError):
                    dates = []
                batches.append({
                    'id': b['id'], 'file': b['file'], 'savedAt': b['saved_at'],
                    'matchDate': b['match_date'], 'dates': dates, 'matches': ms,
                    'stats': {'count': b['n_matches'], 'leagues': b['n_leagues'],
                              'singles': b['n_singles']},
                    'backtest': backtest,
                })

            verify = []
            for r in _snapshot_verify_rows(self.layout.verify_stats_snapshot,
                                           _VERIFY_STATS_FIELD_MAP):
                if not r.get('verify_date'):
                    continue
                verify.append({
                    'date': r['verify_date'], 'total': r['total'], 'has_pred': r['has_pred'],
                    'had_rate': r['had_rate'], 'hhad_rate': r['hhad_rate'],
                    'score_rate': r['score_rate'], 'hf_rate': r['hf_rate'],
                    'tg_rate': r['tg_rate'],
                    'rps': r['rps'],
                    'primary_rate': r['primary_rate'], 'brier': r['brier'],
                })
            verify.sort(key=lambda r: str(r['date']), reverse=True)
            rates = [v['had_rate'] for v in verify if v['had_rate'] is not None]
            briers = [v['brier'] for v in verify if v['brier'] is not None]

            def _avg_verify_rate(field):
                """与 avg_rate 完全同口径: 按验证日命中率算术平均, 保留 1 位小数。"""
                vals = [v[field] for v in verify if v.get(field) is not None]
                return round(sum(vals) / len(vals), 1) if vals else None

            verify_summary = {
                'batches': len(verify),
                'matches': sum(v['has_pred'] for v in verify),
                'avg_rate': round(sum(rates) / len(rates), 1) if rates else None,
                'best_rate': max(rates) if rates else None,
                'avg_brier': round(sum(briers) / len(briers), 3) if briers else None,
                'avg_hhad_rate': _avg_verify_rate('hhad_rate'),
                'avg_score_rate': _avg_verify_rate('score_rate'),
                'avg_tg_rate': _avg_verify_rate('tg_rate'),
                'avg_hf_rate': _avg_verify_rate('hf_rate'),
            }
            v2 = []
            for r in conn.execute('SELECT * FROM v2_backtest'):
                try:
                    scores = json.loads(r['scores']) if r['scores'] else {}
                except (ValueError, TypeError):
                    scores = {}
                v2.append({'market': r['market'], 'n': r['n'], 'verdict': r['verdict'],
                           'gate_passed': bool(r['gate_passed']), 'scores': scores})
            recheck = [{'label': r['label'], 'ok': bool(r['ok']), 'elapsed_s': r['elapsed_s']}
                       for r in conn.execute('SELECT * FROM recheck')]
            meta = {r['key']: r['value'] for r in conn.execute('SELECT * FROM meta')}
            # 迁移台账 (PRAGMA user_version) 是 schema 版本的权威来源; meta 里的
            # schema_version 可能停留在建库当时, 旧库被 migrate 升级后需以台账为准。
            user_version = conn.execute('PRAGMA user_version').fetchone()[0]
            analytics = None
            has_analytics = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='analytics'").fetchone()
            if has_analytics:
                row = conn.execute(
                    "SELECT payload FROM analytics WHERE key='snapshot'").fetchone()
                if row and row['payload']:
                    try:
                        analytics = json.loads(row['payload'])
                    except (ValueError, TypeError):
                        analytics = None
            table_counts = {t: conn.execute(f'SELECT count(*) FROM {t}').fetchone()[0]
                            for t in schema.PORTAL_TABLES}
        finally:
            conn.close()

        backtest_global = {
            'verify': verify, 'verify_summary': verify_summary, 'v2': v2,
            'recheck': recheck, 'recheck_generated': meta.get('recheck_generated'),
            'available': bool(verify or v2 or recheck),
        }
        return {
            'batches': batches,
            'backtest': backtest_global,
            'analytics': analytics,
            'db': {
                'tables': table_counts,
                'table_desc': schema.table_descriptions(),
                'built_at': meta.get('built_at'),
                'schema_version': (str(user_version) if user_version else
                                   (meta.get('schema_version')
                                    or str(schema.PORTAL_SCHEMA_VERSION))),
                'name': self.db_path.name,
                'primary': True,
                'domain': schema.PORTAL_DOMAIN,
                'layers': dict(self.store.layers()),
            },
        }


# ---------------------------------------------------------------------------
# 全局门面单例
# ---------------------------------------------------------------------------

_STORE: Optional[Store] = None


def get_store(layout=None) -> Store:
    """返回统一门面; 显式传入 layout 时总是新建 (便于测试/多工作区)。"""
    global _STORE
    if layout is not None:
        return Store(layout)
    if _STORE is None:
        _STORE = Store()
    return _STORE
