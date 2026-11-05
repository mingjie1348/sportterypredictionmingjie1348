"""config.calibration_loader — 标定 JSON 统一加载

将散落在 predictions/ 下的多个标定文件统一为一个接口，
避免各脚本重复写 open(json) 逻辑。

文件不存在时返回空 dict（不抛异常），由调用方决定是否回退。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .settings import SETTINGS

# 标定文件名 → 语义键
CALIBRATION_FILES: dict[str, str] = {
    "model_calibration.json": "model",
    "advanced_calibration.json": "advanced",
    "odds_change_analysis_calibration.json": "odds_change",
    "odds_movement_calibration.json": "odds_movement",
    "sporttery_pools_calibration.json": "sporttery_pools",
}


def _load_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}


def load_calibration(name: str) -> dict[str, Any]:
    """按语义键加载单个标定文件

    Args:
        name: 语义键 (model/advanced/odds_change/odds_movement/sporttery_pools)
    Returns:
        标定数据 dict，文件不存在或损坏时返回 {}
    """
    filename = next(
        (f for f, k in CALIBRATION_FILES.items() if k == name), None
    )
    if not filename:
        return {}
    return _load_json(SETTINGS.predictions_dir / filename)


def load_all_calibrations() -> dict[str, dict]:
    """一次性加载全部标定文件（键=语义键）"""
    return {key: _load_json(SETTINGS.predictions_dir / fname)
            for fname, key in CALIBRATION_FILES.items()}
