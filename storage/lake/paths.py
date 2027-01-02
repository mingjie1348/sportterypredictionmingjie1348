"""storage.lake.paths — 湖仓路径常量 (无依赖, 避免 lake 子包循环导入)。"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LAKE_REL = Path('data') / 'lake'
FULL_REL = LAKE_REL / 'databases'
