"""domain.enums — 全系统枚举（玩法/方向/数据源/置信度）

所有字符串值与 v215 系列脚本保持一致，便于新旧代码共存。
"""
from enum import Enum


class Market(str, Enum):
    """竞彩五大玩法"""
    HAD = "HAD"      # 胜平负
    HHAD = "HHAD"    # 让球胜平负
    CRS = "CRS"      # 比分
    TTG = "TTG"      # 总进球
    HAFU = "HAFU"    # 半全场


class Direction(str, Enum):
    """预测/赛果方向（HAD 与 HHAD 末字统一为 胜/平/负）"""
    # HAD
    WIN = "胜"
    DRAW = "平"
    LOSS = "负"
    # HHAD（让球）
    HANDICAP_WIN = "让胜"
    HANDICAP_DRAW = "让平"
    HANDICAP_LOSS = "让负"

    @property
    def last_char(self) -> str:
        """HHAD 末字归一化为 HAD 方向（让胜→胜, 让平→平, 让负→负）"""
        return self.value[-1]


class DataSourceName(str, Enum):
    """数据源名称（优先级由编排层排序，此处仅定义标识）"""
    SPORTTERY = "sporttery"        # 体彩官方：核心赔率+赛果+场次
    NOWSCORE = "nowscore"          # 主力辅助：盘口/近况/交锋/积分
    FETCH500 = "500.com"           # 降级备用：欧指/大小球
    LEISU = "leisu"                # SWOT 情报源


class DataQuality(str, Enum):
    """数据质量等级"""
    HIGH = "高"
    MEDIUM = "中"
    LOW = "低"


class ConfidenceLevel(str, Enum):
    """置信度星级（与 engine.formatting.STAR_SCORE 词表一致，0.5–5.0 半星）

    基础分档最低 1.0★; ★½ (0.5★) 由 HHAD 低概率门槛与 SWOT 降星等封顶产生,
    属于合法词表值, 表示低于常规单关门槛。
    """
    FIVE = "★★★★★"
    FOUR_HALF = "★★★★½"
    FOUR = "★★★★"
    THREE_HALF = "★★★½"
    THREE = "★★★"
    TWO_HALF = "★★½"
    TWO = "★★"
    ONE_HALF = "★½"
    ONE = "★"
    HALF = "½"
