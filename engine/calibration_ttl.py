"""静态校准文件 TTL 门禁 (超龄降级诊断模式, 不参与概率修正)。

背景 (2026-12-31 校准审查): advanced / odds_movement / odds_change_analysis /
sporttery_pools / league_patterns 为一次性历史快照标定, 入库后无 TTL。
实测 136~156 天前的因子仍持续调整 HAD/TTG 概率, 与当前模型口径不同步。

本模块只做「是否超龄」的单一判断:
  - 时间戳优先取 generated_at / trained_at / analysis_meta.generated_at,
    缺失时回退文件 mtime;
  - 超过 max_age_days (默认 90 天) 的校准表在加载端返回 None (诊断模式),
    不应用任何因子; 告警由调用方打印。
"""
from __future__ import annotations

import json
import os
from datetime import datetime

STATIC_CALIB_MAX_AGE_DAYS = 90


def _parse_dt(value):
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    try:
        dt = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%Y-%m-%d'):
            try:
                dt = datetime.strptime(text[:19], fmt)
                break
            except ValueError:
                continue
        else:
            return None
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt


def calibration_timestamp(data, path=None):
    """返回校准表的生成时间 (naive datetime); 缺失回退文件 mtime, 失败返回 None。"""
    if isinstance(data, dict):
        raw = data.get('generated_at') or data.get('trained_at')
        if not raw and isinstance(data.get('analysis_meta'), dict):
            raw = data['analysis_meta'].get('generated_at')
        stamp = _parse_dt(raw)
        if stamp is not None:
            return stamp
    if path:
        try:
            return datetime.fromtimestamp(os.path.getmtime(path))
        except OSError:
            return None
    return None


def calibration_age_days(data, path=None, *, now=None):
    """校准表年龄 (天); 无法判断返回 None。"""
    stamp = calibration_timestamp(data, path)
    if stamp is None:
        return None
    now = now or datetime.now()
    return max(0, (now - stamp).days)


def static_calibration_stale(data, path=None, *, max_age_days=STATIC_CALIB_MAX_AGE_DAYS,
                             now=None):
    """返回 (stale, age_days); 超龄或无法判断年龄时 stale=True (保守降级)。"""
    age = calibration_age_days(data, path, now=now)
    if age is None:
        return True, None
    return age > max_age_days, age


def load_static_calibration(path, *, max_age_days=STATIC_CALIB_MAX_AGE_DAYS,
                            now=None, label=''):
    """加载并门禁静态校准 JSON。

    返回 (data, info):
      - data: 未超龄时为 dict; 缺失/损坏/超龄时为 None
      - info: {'ok', 'age_days', 'stale', 'reason'}
    """
    info = {'ok': False, 'age_days': None, 'stale': False, 'reason': ''}
    if not path or not os.path.exists(path):
        info['reason'] = '文件不存在'
        return None, info
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            info['reason'] = '顶层不是 JSON 对象'
            return None, info
    except Exception as exc:  # noqa: BLE001 - 加载端统一降级
        info['reason'] = f'加载失败: {exc}'
        return None, info
    stale, age = static_calibration_stale(
        data, path, max_age_days=max_age_days, now=now)
    info.update(age_days=age, stale=stale)
    if stale:
        info['reason'] = (f'超龄 {age} 天 > {max_age_days} 天, 降级诊断模式(不应用)'
                          if age is not None else '无法判断生成时间, 保守降级')
        return None, info
    info['ok'] = True
    return data, info
