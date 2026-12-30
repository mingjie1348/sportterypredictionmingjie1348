"""scripts/market_release_common.py — 三玩法版本化候选产物公共底座

统一产出: params.json / gate_report.json / rollback.json + rollback/ 备份副本。
强制校验 HAD/HHAD 主链两参数文件零改动, 并标注适用范围、风险等级、失败状态与隔离约束。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAIN_CHAIN = ('predictions/model_calibration.json',
              'predictions/model_upgrades_params.json')
PROTECTED_MARKETS = ('HAD', 'HHAD')


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(65536), b''):
            h.update(chunk)
    return h.hexdigest()


def main_chain_hashes(root: str = ROOT) -> dict:
    return {rel: sha256_file(os.path.join(root, rel)) for rel in MAIN_CHAIN}


def make_release(root, market, version, *, scope, risk_level, status,
                 parameters, gate_report, backup_files=(), notes=()):
    """产出单套版本化目录, 返回目录路径。

    market: 'TTG' | 'CRS' | 'HAFU'
    status: 'PASS' | 'FAIL' | 'insufficient_data'
    backup_files: 相对于 root 的回滚点文件列表
    """
    before = main_chain_hashes(root)
    base = os.path.join(root, 'predictions', 'candidates', market.lower(), version)
    rb_dir = os.path.join(base, 'rollback')
    os.makedirs(rb_dir, exist_ok=True)

    isolation = {
        'main_chain_files': list(MAIN_CHAIN),
        'main_chain_sha256_before': before,
        'main_chain_sha256_after': main_chain_hashes(root),
        'main_chain_unchanged': before == main_chain_hashes(root),
        'write_namespace': {
            'TTG': ['total_goals.*', 'pools.ttg'],
            'CRS': ['score.*', 'pools.crs'],
            'HAFU': ['half_full.*', 'pools.hafu', 'advanced_calibration.ht_ft_transition'],
        }[market],
        'protected_markets': list(PROTECTED_MARKETS),
        'forbidden_writes': [f'{m}.*' for m in ('HAD', 'HHAD')]
                            + [f'{other}.*' for other in ('TTG', 'CRS', 'HAFU')
                               if other != market],
        'read_only_inputs': ['P(i,j)', 'lambda_h', 'lambda_a'],
    }
    assert isolation['main_chain_unchanged'], '主链参数文件被改动, 禁止发布'

    rollback = {'market': market, 'version': version,
                'created_at': datetime.now().isoformat(timespec='seconds'),
                'files': []}
    for rel in backup_files:
        src = os.path.join(root, rel)
        if os.path.isfile(src):
            dst = os.path.join(rb_dir, os.path.basename(rel))
            shutil.copy2(src, dst)
            rollback['files'].append({
                'original_path': rel,
                'backup_path': os.path.relpath(dst, root).replace('\\', '/'),
                'sha256': sha256_file(src),
            })

    common = {
        'market': market,
        'version': version,
        'scope': scope,
        'risk_level': risk_level,
        'status': status,
        'isolation': isolation,
        'rollback_ref': os.path.relpath(
            os.path.join(base, 'rollback.json'), root).replace('\\', '/'),
        'generated_at': datetime.now().isoformat(timespec='seconds'),
    }
    params = dict(common)
    params['parameters'] = parameters
    params['notes'] = list(notes)
    report = dict(common)
    report['gate_report'] = gate_report

    with open(os.path.join(base, 'params.json'), 'w', encoding='utf-8') as f:
        json.dump(params, f, ensure_ascii=False, indent=2)
    with open(os.path.join(base, 'gate_report.json'), 'w', encoding='utf-8') as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    with open(os.path.join(base, 'rollback.json'), 'w', encoding='utf-8') as f:
        json.dump(rollback, f, ensure_ascii=False, indent=2)
    return base
