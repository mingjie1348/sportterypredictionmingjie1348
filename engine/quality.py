"""engine.quality — 数据质量评分（纯函数）

从 v215_e2e.py 迁入，行为完全一致。
"""


def assess_data_quality(data):
    """评估单场比赛数据质量 0-100分
    检查: HAD是否完整、HHAD是否完整、ouzhi是否有数据、shuju是否有数据、daxiao是否有数据、init三盘是否有数据
    """
    score = 0
    details = []
    # HAD完整 (15分): h/d/a 三项齐备才算完整 (与 _triple_ok 口径一致,
    # 之前只检查 'h', HAD 只有主赔时仍记满分)
    if all(k in (data.get('HAD') or {}) for k in ('h', 'd', 'a')):
        score += 15; details.append('HAD✓')
    else:
        details.append('HAD✗')
    # HHAD完整 (15分): 同上口径
    if all(k in (data.get('HHAD') or {}) for k in ('h', 'd', 'a')):
        score += 15; details.append('HHAD✓')
    else:
        details.append('HHAD✗')
    # ouzhi数据 (15分)
    if data.get('ouzhi'):
        score += 15; details.append('欧指✓')
    else:
        details.append('欧指✗')
    # shuju数据 (20分): 近况10分 + 球队统计10分
    shuju = data.get('shuju') or {}
    if shuju:
        has_form = bool(shuju.get('form_home'))
        has_stats = any(k.startswith('stats_') for k in shuju)
        if has_form:
            score += 10
        if has_stats:
            score += 10
        details.append(f'近况{"✓" if has_form else "△"}统计{"✓" if has_stats else "△"}')
    else:
        details.append('近况✗')
    # daxiao数据 (10分)
    if (data.get('daxiao') or {}).get('num_bookmakers', 0) > 0:
        score += 10; details.append('大小✓')
    else:
        details.append('大小✗')
    # init三盘 (24分: 每个8分; 满分合计 15+15+15+20+10+24=99, 上限99非100)
    init_count = sum(1 for x in ['init_ouzhi', 'init_yazhi', 'init_daxiao'] if data.get(x))
    score += init_count * 8  # 每个8分,最多24分
    if init_count == 3:
        details.append('初赔三盘✓')
    elif init_count > 0:
        details.append(f'初赔{init_count}/3')
    else:
        details.append('初赔✗')
    
    quality = '高' if score >= 80 else '中' if score >= 50 else '低'
    return {'score': score, 'quality': quality, 'details': ' '.join(details)}
