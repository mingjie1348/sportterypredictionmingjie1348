#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自动发现竞彩当前在售批次 — 供全自动流水线使用。

调用体彩官方 Calculator API (与 v215_e2e.py 同源, 不受 WAF 拦截), 解析出
当前在售的所有销售批次 (按 matchNumDate = YYMMDD 编号日期分组), 并与已有的
pred_*.json 比对, 输出尚未预测的批次清单。

产出: predictions/discovered_batches.json
  {
    "generated_at": "...",
    "api_ok": true,
    "batches": [
      {"num_date": "261121", "weekday": "周六", "n_matches": 18,
       "match_keys": ["周六001", ...], "already_predicted": false,
       "pred_file": null}
    ],
    "pending": ["261121", ...]   # 尚未预测的批次编号日期
  }

用法:
    python scripts/discover_batches.py            # 写 discovered_batches.json
    python scripts/discover_batches.py --stdout   # 仅打印 JSON, 不写文件
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))  # 独立运行时也能导入 data.*
PRED_DIR = ROOT / 'predictions'
OUT_FILE = PRED_DIR / 'discovered_batches.json'

API = ("https://webapi.sporttery.cn/gateway/uniform/football/"
       "getMatchCalculatorV1.qry?poolCode=hhad,had&channel=c")
HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                  '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    'Referer': 'https://www.sporttery.cn/jc/jsq/zqspf/',
    'Accept': 'application/json',
}
PRED_FILE_RE = re.compile(r'^pred_(\d{6}|\d{8})_')


def _fetch():
    """请求 Calculator API, 返回 (data, error)。"""
    try:
        import requests
    except ImportError:
        return None, 'requests 未安装'
    last_err = ''
    for attempt in range(3):
        try:
            resp = requests.get(API, headers=HEADERS, timeout=15)
            if resp.status_code == 200:
                payload = resp.json()
                value = payload.get('value')
                if not isinstance(value, dict):
                    return None, 'API 响应缺少 value 对象'
                return value, None
            last_err = f'HTTP {resp.status_code}'
        except Exception as exc:  # noqa: BLE001 - 网络异常统一降级
            last_err = str(exc)[:120]
        if attempt < 2:
            import time
            time.sleep(2 * (attempt + 1))
    return None, last_err or '未知错误'


def _batch_allowed_dates(num_date):
    """编号日期 YYMMDD → 该批次允许的比赛日期 (开盘日当天 + 次日凌晨)。"""
    try:
        day = datetime.strptime('20' + num_date, '%Y%m%d').date()
    except (TypeError, ValueError):
        return set()
    return {day.isoformat(), (day + timedelta(days=1)).isoformat()}


def _entry_date(entry, fallback):
    """取 meta 场次的比赛日期; 缺失时退回文件名的日期。"""
    if isinstance(entry, dict):
        md = str(entry.get('match_date') or '').strip()
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}', md):
            return md
    return fallback


def _predicted_dates(grouped=None):
    """扫描已有预测文件, 返回 {编号日期: 文件名}。

    兼容两种命名:
      - pred_YYMMDD_*.json (销售编号日期)
      - pred_YYYYMMDD_周X.json (比赛日期): 用文件 meta 的场次编号与在售批次
        match_keys 求交集反查编号日期。场次编号(周几+序号)每周都会重复复用,
        因此必须同时校验 match_date 落在该编号日期的 [开盘日, 次日] 区间,
        否则上周/上月的同名编号文件会被误判为"已预测"(导致流水线不再产出)。
    """
    found = {}
    candidates = defaultdict(list)
    for path in PRED_DIR.glob('pred_*.json'):
        m = PRED_FILE_RE.match(path.name)
        if not m:
            continue
        token = m.group(1)
        if len(token) == 6:
            found[token] = path.name
            continue
        if not grouped:
            continue
        try:
            with path.open(encoding='utf-8') as f:
                doc = json.load(f)
            meta = doc.get('meta') or {}
            saved_at = str(doc.get('saved_at') or '')
        except (OSError, ValueError):
            continue
        if not isinstance(meta, dict) or not meta:
            continue
        fallback_date = f'{token[:4]}-{token[4:6]}-{token[6:8]}'
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', fallback_date):
            fallback_date = saved_at[:10]
        pred_keys = set(meta)
        for num_date, bucket in grouped.items():
            keys = set(bucket['keys'])
            matched = pred_keys & keys
            if len(matched) < min(2, len(keys)):
                continue
            allowed = _batch_allowed_dates(num_date)
            if not allowed:
                continue
            dated = sum(
                1 for k in matched
                if _entry_date(meta.get(k), fallback_date) in allowed
            )
            if dated == 0:
                continue
            candidates[num_date].append((len(matched), saved_at, path.name))
    for num_date, hits in candidates.items():
        if num_date not in found:
            hits.sort(reverse=True)
            found[num_date] = hits[0][2]
    return found


def _grouped_from_official(value):
    grouped = defaultdict(lambda: {'keys': [], 'weekdays': set()})
    for group in value.get('matchInfoList') or []:
        weekday = str(group.get('weekday', '') or '')
        for sub in group.get('subMatchList') or []:
            num_date = str(sub.get('matchNumDate', '') or '').strip()
            match_num = str(sub.get('matchNum', '') or '').strip()[-3:]
            if not re.fullmatch(r'\d{6}', num_date) or not match_num:
                continue
            key = f'{weekday}{match_num}'
            bucket = grouped[num_date]
            bucket['keys'].append(key)
            if weekday:
                bucket['weekdays'].add(weekday)
    return grouped


def _grouped_from_500():
    """境外 runner 兜底: 体彩 API 被 WAF 拦截时改读 500.com 竞彩交易页。"""
    try:
        from data.jc500 import discover_batches
        alt = discover_batches()
    except Exception as exc:  # noqa: BLE001 - 兜底源异常只记录, 不覆盖主错误
        print(f'[discover] 500.com 兜底异常: {exc}', file=sys.stderr)
        return None
    if not alt:
        return None
    grouped = defaultdict(lambda: {'keys': [], 'weekdays': set()})
    for num_date, bucket in alt.items():
        grouped[num_date]['keys'] = list(bucket.get('keys') or [])
        grouped[num_date]['weekdays'] = set(bucket.get('weekdays') or set())
    return grouped


def discover():
    """返回发现结果 dict。"""
    value, error = _fetch()
    source = 'sporttery'
    grouped = _grouped_from_official(value) if error is None else {}
    if not grouped:
        alt = _grouped_from_500()
        if alt:
            grouped = alt
            source = '500.com'
            error = None
            print('[discover] 体彩 API 不可用, 已切换 500.com 国内境外均可达数据源',
                  file=sys.stderr)
    result = {
        'generated_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'api_ok': error is None,
        'error': error,
        'source': source,
        'batches': [],
        'pending': [],
    }
    if error is not None:
        return result

    predicted = _predicted_dates(grouped)
    for num_date in sorted(grouped, reverse=True):
        bucket = grouped[num_date]
        keys = sorted(set(bucket['keys']))
        pred_file = predicted.get(num_date)
        result['batches'].append({
            'num_date': num_date,
            'weekday': '/'.join(sorted(bucket['weekdays'])),
            'n_matches': len(keys),
            'match_keys': keys,
            'already_predicted': pred_file is not None,
            'pred_file': pred_file,
        })
        if pred_file is None:
            result['pending'].append(num_date)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description='自动发现竞彩在售批次')
    parser.add_argument('--stdout', action='store_true', help='仅打印 JSON, 不写文件')
    args = parser.parse_args(argv)

    result = discover()
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if not args.stdout:
        OUT_FILE.parent.mkdir(parents=True, exist_ok=True)
        OUT_FILE.write_text(text, encoding='utf-8')
    print(text)

    if not result['api_ok']:
        print(f'[discover] API 不可用: {result["error"]}', file=sys.stderr)
        return 2
    print(f'[discover] 批次 {len(result["batches"])} 个, 待预测 {len(result["pending"])} 个',
          file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
