"""config — 配置层（唯一入口）

集中管理路径、铁律常量、标定文件加载。
"""
from .calibration_loader import (
    CALIBRATION_FILES,
    load_all_calibrations,
    load_calibration,
)
from .settings import SETTINGS, Settings

__all__ = [
    "Settings", "SETTINGS",
    "load_calibration", "load_all_calibrations", "CALIBRATION_FILES",
]
