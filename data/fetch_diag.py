"""data.fetch_diag — 取数失败原因分层记录 (JSONL, 不写 regression.db)

一条记录 = 一次「可定位的失败/异常/缺失」事件, 而不是笼统的「均失败」。
分层维度:
  - 网络:      dns_error / connect_error / connection_reset / proxy_error / tls_error / timeout
  - HTTP:      http_status (带状态码)
  - 反爬:      soft_block (带命中特征), 见 data.softblock
  - 页面结构:  structure_changed (锚点缺失) / node_missing (具体节点/属性缺失)
  - 解析结果:  field_missing (字段级缺失) / empty_but_healthy (页面正常但解析为空)
  - 本来没有:  record_absent (页面正常, 该场/该项确实不存在)

输出: <workspace>/outputs/fetch_diagnostics/fetch_diag_YYYYMMDD.jsonl
开关: SPORTTERY_FETCH_DIAG=off|0|false 关闭 (默认开启)
目录: SPORTTERY_FETCH_DIAG_DIR 可覆盖
本模块只追加 JSONL, 绝不写 regression.db, 绝不抛异常影响主链路。
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from datetime import datetime

_LOCK = threading.Lock()
_TLS = threading.local()
_COUNTERS = {}
_RUN_ID = os.environ.get('SPORTTERY_RUN_ID') or uuid.uuid4().hex[:8]
_DISABLED = os.environ.get('SPORTTERY_FETCH_DIAG', 'on').strip().lower() in ('off', '0', 'false', 'no')
_DIR = os.environ.get('SPORTTERY_FETCH_DIAG_DIR') or ''

# 原因常量 (供调用方引用, 避免各写各的字符串)
DNS_ERROR = 'dns_error'
CONNECT_ERROR = 'connect_error'
CONNECTION_RESET = 'connection_reset'
PROXY_ERROR = 'proxy_error'
TLS_ERROR = 'tls_error'
TIMEOUT = 'timeout'
HTTP_STATUS = 'http_status'
SOFT_BLOCK = 'soft_block'
STRUCTURE_CHANGED = 'structure_changed'
NODE_MISSING = 'node_missing'
FIELD_MISSING = 'field_missing'
EMPTY_BUT_HEALTHY = 'empty_but_healthy'
RECORD_ABSENT = 'record_absent'
NOT_FOUND = 'not_found'
INVALID_JSON = 'invalid_json'
# 解析异常 (结构/字段可读但单场转换失败), 与取数失败(http/timeout/dns)区分
PARSE_ERROR = 'parse_error'
LEGACY_FALLBACK = 'legacy_fallback'
SOURCE_UNAVAILABLE = 'source_unavailable'


def classify_exception(exc):
    """把异常分层为 reason + detail (按类名判断, 不依赖 requests 是否导入)"""
    name = type(exc).__name__
    msg = str(exc)[:300]
    low = (name + ' ' + msg).lower()
    if 'timeout' in low:
        reason = TIMEOUT
    elif 'proxy' in low:
        reason = PROXY_ERROR
    elif 'ssl' in low:
        reason = TLS_ERROR
    elif 'dns' in low or 'name or service not known' in low or 'getaddrinfo' in low:
        reason = DNS_ERROR
    elif 'reset' in low or 'remotedisconnected' in low or 'aborted' in low:
        reason = CONNECTION_RESET
    elif 'connection' in name.lower():
        reason = CONNECT_ERROR
    elif 'json' in name.lower():
        reason = INVALID_JSON
    else:
        reason = 'request_error'
    return reason, f'{name}: {msg}'


def _workspace():
    return os.environ.get('SPORTTERY_WORKSPACE') or os.path.dirname(
        os.path.dirname(os.path.abspath(__file__)))


def _log_path():
    base = _DIR or os.path.join(_workspace(), 'outputs', 'fetch_diagnostics')
    return os.path.join(base, f'fetch_diag_{datetime.now().strftime("%Y%m%d")}.jsonl')


def _safe_url(url, max_len=300):
    if not url:
        return ''
    s = str(url)
    return s[:max_len]


def mark_request():
    """在当前线程记录一次请求的起点; 后续 record 未显式给 elapsed_ms 时自动补上耗时"""
    _TLS.t0 = time.perf_counter()


def _auto_elapsed():
    t0 = getattr(_TLS, 't0', None)
    if t0 is None:
        return None
    return int((time.perf_counter() - t0) * 1000)


def record(source, url_type, reason, stage=None, match_num=None, fixture_id=None,
           url=None, http_status=None, elapsed_ms=None, attempt=None, detail=None,
           html_len=None, content_type=None, marker=None, verdict=None, extra=None):
    """追加一条诊断记录。任何异常都被吞掉, 不影响主链路。"""
    if elapsed_ms is None:
        elapsed_ms = _auto_elapsed()
    try:
        with _LOCK:
            key = (str(source), str(reason))
            _COUNTERS[key] = _COUNTERS.get(key, 0) + 1
        if _DISABLED:
            return None
        rec = {
            'ts': datetime.now().strftime('%Y-%m-%dT%H:%M:%S'),
            'run_id': _RUN_ID,
            'thread': threading.current_thread().name,
            'source': source,
            'url_type': url_type,
            'stage': stage,
            'match_num': match_num,
            'fixture_id': None if fixture_id is None else str(fixture_id),
            'url': _safe_url(url),
            'http_status': http_status,
            'elapsed_ms': None if elapsed_ms is None else int(elapsed_ms),
            'attempt': attempt,
            'reason': reason,
            'detail': None if detail is None else str(detail)[:500],
            'html_len': html_len,
            'content_type': content_type,
            'marker': marker,
            'verdict': verdict,
        }
        if extra:
            try:
                rec['extra'] = {k: (str(v)[:200] if v is not None else None)
                                for k, v in dict(extra).items()}
            except Exception:
                pass
        path = _log_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with _LOCK:
            with open(path, 'a', encoding='utf-8') as f:
                f.write(json.dumps(rec, ensure_ascii=False) + '\n')
        return rec
    except Exception:
        return None


def summary():
    """进程内聚合 (source, reason) → 次数, 供运行摘要/调试打印"""
    with _LOCK:
        return {f'{s}:{r}': n for (s, r), n in sorted(_COUNTERS.items())}


def reset_counters():
    with _LOCK:
        _COUNTERS.clear()
