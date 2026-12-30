"""verification.directions — 方向标签归一化 (胜/平/负 白名单)

从 v215_verify.py 迁入, 行为完全一致:
只做方向末字对齐 (受让胜/让胜→胜 等), 仅接受白名单标签;
None / 空串 / 非标准标签一律不可判定 (返回 None), 不猜测、不模糊匹配。
白名单与编码转换统一由 domain.directions 提供。
"""
from domain.directions import DIR_ALIASES


def norm_dir(label):
    """方向标签 → 胜/平/负; 无法归一返回 None(不可判定)。"""
    if not isinstance(label, str):
        return None
    return DIR_ALIASES.get(label.strip().replace(' ', ''))


def cmp_dir(pred_label, actual_label):
    """方向命中判定(三态): True 命中 / False 未命中 / None 不可判定。"""
    p = norm_dir(pred_label)
    a = norm_dir(actual_label)
    if p is None or a is None:
        return None
    return p == a
