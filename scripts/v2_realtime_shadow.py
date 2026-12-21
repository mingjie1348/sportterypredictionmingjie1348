#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从冻结输入生成 V2 实时影子概率; 不写生产数据库, 不改生产结果。"""
import argparse
import json
import os
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from prediction_v2.artifacts import load_models, load_runtime  # noqa: E402
from prediction_v2.live_data import LiveFeatureStore  # noqa: E402
from prediction_v2.model import predict_model  # noqa: E402
from prediction_v2.realtime import (  # noqa: E402
    RealtimeInput, infer_realtime, v1_probability_reference,
)
from storage.json_store import atomic_write_json  # noqa: E402

WORKSPACE = os.environ.get('SPORTTERY_WORKSPACE') or ROOT
ARTIFACT_PATH = os.path.join(WORKSPACE, 'predictions', 'v2', 'runtime.json')
DB_PATH = os.path.join(WORKSPACE, 'predictions', 'historical_odds.db')
OUT_PATH = os.path.join(WORKSPACE, 'predictions', 'v2', 'realtime_shadow.json')


def main():
    parser = argparse.ArgumentParser(description='V2 实时影子推理 (不切生产)')
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--input', help='冻结 V2 输入 JSON; 单场或含 matches 数组')
    source.add_argument('--production-input', help='生产原始比赛数据 JSON; 配合 --db 构造 V2 特征')
    parser.add_argument('--db', default=DB_PATH, help='生产输入模式的历史特征库 (只读)')
    parser.add_argument('--artifacts', default=ARTIFACT_PATH)
    parser.add_argument('--v1-results', help='可选 V1 result JSON, 按 match_key 对照数值概率')
    parser.add_argument('--out', default=OUT_PATH)
    parser.add_argument('--write', action='store_true')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args()
    if args.production_input and not args.db:
        parser.error('--production-input 需要 --db')

    manifest = load_runtime(args.artifacts)
    models, runtimes = load_models(args.artifacts, manifest)
    with open(args.production_input or args.input, encoding='utf-8') as handle:
        payload = json.load(handle)
    raw_matches = _match_list(payload)
    v1_results = _load_v1_results(args.v1_results) if args.v1_results else {}
    predictions, errors = [], []
    store = LiveFeatureStore(args.db) if args.production_input else None
    try:
        for index, raw in enumerate(raw_matches):
            match_key = _raw_match_key(raw) or f'index:{index}'
            try:
                match = store.prepare_payload(raw) if store else RealtimeInput.from_mapping(raw)
                if manifest['training_before'] > match.date:
                    raise ValueError('模型工件包含比赛当日或之后的数据, 拒绝推理')
                prediction = infer_realtime(match, models, runtimes, predict_fn=predict_model)
                v1_result = raw.get('v1_result') if isinstance(raw, dict) else None
                prediction['v1_reference'] = v1_probability_reference(
                    v1_results.get(match.match_key, v1_result)
                )
                predictions.append(prediction)
            except (TypeError, ValueError, RuntimeError) as exc:
                errors.append({'match_key': match_key, 'error': str(exc)})
    finally:
        if store:
            store.close()

    report = {
        'schema': 'prediction_v2.realtime_shadow.v1',
        'generated_at': datetime.now().astimezone().isoformat(timespec='seconds'),
        'production_changed': False,
        'artifact': {
            'schema': manifest['schema'], 'training_before': manifest['training_before'],
            'feature_names': manifest['feature_names'], 'markets': manifest['markets'],
        },
        'predictions': predictions,
        'errors': errors,
    }
    if args.write:
        _atomic_json(args.out, report)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1))
    else:
        print(f"V2 实时影子: {len(predictions)} 场成功, {len(errors)} 场拒绝")
        for prediction in predictions:
            states = ', '.join(
                f"{item['market']}={item['candidate_dir']}({item['candidate_confidence']:.1%})"
                for item in prediction['markets']
            ) or '无开盘市场'
            print(f"  {prediction['match_key']}: {states}")
        for error in errors:
            print(f"  [拒绝] {error['match_key']}: {error['error']}", file=sys.stderr)
        if args.write:
            print(f"已写入 {args.out}; production_changed=False")
    return 1 if errors else 0


def _match_list(payload):
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict) and isinstance(payload.get('matches'), list):
        return payload['matches']
    return [payload]


def _raw_match_key(raw):
    if not isinstance(raw, dict):
        return None
    return raw.get('match_key') or raw.get('key') or raw.get('sp_match_num') or raw.get('sporttery_match_id')


def _load_v1_results(path):
    with open(path, encoding='utf-8') as handle:
        payload = json.load(handle)
    if isinstance(payload, dict) and isinstance(payload.get('results'), dict):
        return payload['results']
    if isinstance(payload, dict):
        return payload
    if isinstance(payload, list):
        return {str(item['match_key']): item.get('result') for item in payload
                if isinstance(item, dict) and item.get('match_key') is not None}
    raise ValueError('V1 对照文件格式不支持')


def _atomic_json(path, payload):
    atomic_write_json(path, payload, ensure_ascii=False, indent=1)


if __name__ == '__main__':
    sys.exit(main())
