"""config — 路径与铁律常量配置层。

标定文件的唯一契约注册表见 scripts.calibration_cycle.CALIBRATION_FILES
（含类别、必需顶层键与值类型），本模块不再重复声明清单或加载器。
"""
from .settings import SETTINGS, Settings

__all__ = ["Settings", "SETTINGS"]
