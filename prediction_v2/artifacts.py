"""V2 最终影子模型工件与运行配置 (不切换生产)。"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import tempfile
from datetime import datetime

from prediction_v2.dataset import FEATURE_NAMES
from prediction_v2.model import ModelConfig, fit_model
from prediction_v2.realtime import MarketRuntime
from storage.json_store import atomic_write_json

ARTIFACT_VERSION = 'prediction_v2.runtime.v1'  # 影子模型工件契约版本（非引擎版本）


def train_artifacts(dataset, backtest_report, out_dir, *, training_before,
                    backtest_source=None, config=None):
    training_before = _valid_date(training_before)
    config = config or ModelConfig(**backtest_report.get('config', {}))
    report_results = {r['market']: r for r in backtest_report.get('results', [])}
    out_dir = os.path.abspath(out_dir)
    os.makedirs(out_dir, exist_ok=True)
    staging_root = tempfile.mkdtemp(prefix='.v2-artifacts-', dir=out_dir)
    generation_id = os.path.basename(staging_root)[len('.v2-artifacts-'):]
    generation_rel = f'generations/{generation_id}'
    generation_stage = os.path.join(staging_root, generation_rel)
    models_dir = os.path.join(generation_stage, 'models')
    os.makedirs(models_dir)
    try:
        markets = {}
        for market in ('HAD', 'HHAD'):
            train = tuple(s for s in dataset.samples if s.market == market and s.date < training_before)
            if len(train) < 100:
                raise ValueError(f'{market} 训练样本不足: {len(train)}')
            model = fit_model(train, config)
            model_name = f'{market}.json'
            model.booster.save_model(os.path.join(models_dir, model_name))
            report = report_results.get(market) or {}
            folds = report.get('folds') or []
            gate = report.get('historical_gate') or {}
            gate_passed = bool(
                report.get('historical_gate_passed') and gate.get('passed')
                and gate.get('cluster_ci_ok') and gate.get('consistency_ok')
                and gate.get('effect_ok')
            )
            active = bool(gate_passed and folds)
            verdict = report.get('verdict')
            if report.get('historical_gate_passed') and not gate_passed:
                verdict = '历史报告缺少新版门控证据, 维持市场基线'
            markets[market] = {
                'model_path': f'{generation_rel}/models/{model_name}',
                'active': active,
                'weight': float(folds[-1]['weight']) if active else 0.0,
                'temperature': float(folds[-1]['temperature']) if active else 1.0,
                'train_samples': len(train),
                'train_date_range': [train[0].date, train[-1].date],
                'historical_gate_passed': gate_passed,
                'gate_evidence': gate,
                'verdict': verdict,
            }
        manifest = {
            'schema': ARTIFACT_VERSION,
            'status': 'shadow_only',
            'production_changed': False,
            'generated_at': datetime.now().astimezone().isoformat(timespec='seconds'),
            'training_before': training_before,
            'feature_names': list(FEATURE_NAMES),
            'model_config': config.__dict__,
            'snapshot_mode': dataset.metadata.get('snapshot_mode'),
            'source_database': dataset.metadata.get('source'),
            'backtest_source': backtest_source,
            'markets': markets,
            'note': '仅用于 V2 实时影子; active 也不代表允许切换生产',
        }
        staged_manifest = os.path.join(staging_root, 'runtime.json')
        atomic_write_json(staged_manifest, manifest, ensure_ascii=False, indent=1)
        load_runtime(staged_manifest)
        load_models(staged_manifest, manifest)
        generation_path = os.path.join(out_dir, generation_rel)
        os.makedirs(os.path.dirname(generation_path), exist_ok=True)
        os.replace(generation_stage, generation_path)
        atomic_write_json(os.path.join(out_dir, 'runtime.json'), manifest,
                          ensure_ascii=False, indent=1)
        return manifest
    finally:
        shutil.rmtree(staging_root, ignore_errors=True)


def load_runtime(path):
    with open(path, encoding='utf-8') as handle:
        manifest = json.load(handle)
    if manifest.get('schema') != ARTIFACT_VERSION:
        raise ValueError('V2 运行工件版本不支持')
    if manifest.get('status') != 'shadow_only' or manifest.get('production_changed') is not False:
        raise ValueError('V2 运行工件必须标记为 shadow_only')
    if manifest.get('feature_names') != list(FEATURE_NAMES):
        raise ValueError('V2 运行工件特征契约不一致')
    _valid_date(manifest.get('training_before'))
    markets = manifest.get('markets')
    if not isinstance(markets, dict) or not all(m in markets for m in ('HAD', 'HHAD')):
        raise ValueError('V2 运行工件缺少市场配置')
    for market, item in markets.items():
        if not isinstance(item, dict) or not isinstance(item.get('active'), bool):
            raise ValueError(f'{market} active 配置非法')
        try:
            weight, temperature = float(item['weight']), float(item['temperature'])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f'{market} 权重或温度非法') from exc
        if not math.isfinite(weight) or not 0 <= weight <= 1:
            raise ValueError(f'{market} 权重必须在 [0,1]')
        if not math.isfinite(temperature) or temperature <= 0:
            raise ValueError(f'{market} 温度必须为正数')
        if item['active'] and weight <= 0:
            raise ValueError(f'{market} active 配置必须使用正模型权重')
        if not item['active'] and (weight != 0 or temperature != 1):
            raise ValueError(f'{market} 未通过门控时必须严格使用市场基线')
        if not isinstance(item.get('model_path'), str):
            raise ValueError(f'{market} 模型路径缺失')
    return manifest


def load_models(manifest_path, manifest):
    from xgboost import Booster

    from prediction_v2.model import NativeModel

    base = os.path.dirname(os.path.abspath(manifest_path))
    models, runtimes = {}, {}
    for market, item in manifest['markets'].items():
        relative = item['model_path']
        if not isinstance(relative, str):
            raise ValueError('模型路径必须位于当前市场的 models 目录')
        parts = relative.split('/')
        legacy = len(parts) == 2 and parts[0] == 'models'
        generation = (len(parts) == 4 and parts[0] == 'generations'
                      and re.fullmatch(r'[A-Za-z0-9_-]+', parts[1]) is not None
                      and parts[2] == 'models')
        if ('\\' in relative or not (legacy or generation)
                or parts[-1] != f'{market}.json'):
            raise ValueError('模型路径必须位于当前市场的 models 目录')
        booster = Booster()
        booster.load_model(os.path.join(base, *parts))
        models[market] = NativeModel(booster)
        runtimes[market] = MarketRuntime(
            active=bool(item['active']), weight=float(item['weight']),
            temperature=float(item['temperature']),
        )
    return models, runtimes


def _valid_date(value):
    try:
        return datetime.strptime(value, '%Y-%m-%d').strftime('%Y-%m-%d')
    except (TypeError, ValueError) as exc:
        raise ValueError('training_before 必须是 YYYY-MM-DD') from exc
