#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每日境内取数桥 — 在可直连体彩 API 的国内网络上运行, 把数据推送到 GitHub。

背景: 体彩 webapi.sporttery.cn 由 Tencent EdgeOne WAF 按境外出口 IP 拦截
(HTTP 567), GitHub Actions 境外 runner 即使带齐合法 Referer/UA 仍无法直连。
本桥在国内网络执行取数(发现 → 预测 → 赛果验证 → 建库导出快照), 然后只把
白名单结构化数据推送到 main; GitHub Actions 的 push 事件随即自动完成
建库、DuckDB 聚合、静态门户构建与 Pages 部署。

若已在 GitHub Secrets 配置可用的国内代理(HTTPS_PROXY), 则无需启用本桥,
云端 deploy-pages 可自行完成全链路。

用法:
    python scripts/daily_fetch_bridge.py            # 每日定时入口
    python scripts/daily_fetch_bridge.py --dry-run  # 只取数, 不推送
    python scripts/daily_fetch_bridge.py --date 261221
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DISCOVER = ROOT / 'predictions' / 'discovered_batches.json'
LOG_DIR = ROOT / 'outputs' / 'scheduler' / 'runs'


class _Tee:
    """同时输出到控制台与日志文件, 便于无人值守排查。"""

    def __init__(self, *streams):
        self.streams = streams

    def write(self, text):
        for s in self.streams:
            s.write(text)
            s.flush()

    def flush(self):
        for s in self.streams:
            s.flush()


def run(cmd, desc):
    """执行一步并打印输出尾部, 返回退出码。"""
    print(f'[bridge] {desc}: {" ".join(cmd)}', flush=True)
    proc = subprocess.run(
        cmd, cwd=str(ROOT), capture_output=True, text=True,
        encoding='utf-8', errors='replace')
    tail = ((proc.stdout or '') + '\n' + (proc.stderr or '')).strip()
    if tail:
        print(tail[-2500:], flush=True)
    print(f'[bridge] {desc} exit={proc.returncode}', flush=True)
    return proc.returncode


def main(argv=None):
    parser = argparse.ArgumentParser(description='每日境内取数桥')
    parser.add_argument('--dry-run', action='store_true', help='仅取数, 不推送')
    parser.add_argument('--date', help='验证开盘日 (YYMMDD), 默认昨天')
    args = parser.parse_args(argv)

    # 本地用户级 CJK 字体 (无需 sudo), 兼容历史依赖字体的辅助抓取路径
    font_dir = Path.home() / '.local' / 'share' / 'sportery-fonts'
    if not os.environ.get('SPORTTERY_FONT_DIR') and font_dir.is_dir():
        os.environ['SPORTTERY_FONT_DIR'] = str(font_dir)

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / f'bridge_{datetime.now().strftime("%Y%m%d_%H%M%S")}.log'
    orig_stdout, orig_stderr = sys.stdout, sys.stderr
    with open(log_path, 'a', encoding='utf-8') as log_fh:
        sys.stdout = _Tee(orig_stdout, log_fh)
        sys.stderr = _Tee(orig_stderr, log_fh)
        try:
            print(f'[bridge] 日志: {log_path}', flush=True)
            return _execute(args, py=sys.executable)
        finally:
            sys.stdout, sys.stderr = orig_stdout, orig_stderr


def _execute(args, py):
    """按序执行取数 → 建库 → 推送。"""

    # 1. 发现在售批次 (调用带完整 WAF 请求头的体彩 Calculator API)
    if run([py, str(ROOT / 'scripts' / 'discover_batches.py')], '发现在售批次') != 0:
        print('[bridge] 发现失败, 保留仓库既有数据后退出', flush=True)
        return 1

    try:
        data = json.loads(DISCOVER.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        print(f'[bridge] 读取发现结果失败: {exc}', flush=True)
        return 1

    # 2. 逐个预测新批次
    for batch in data.get('pending') or []:
        rc = run([py, str(ROOT / 'predict.py'), batch], f'预测批次 {batch}')
        if rc != 0:
            print(f'[bridge] 批次 {batch} 预测失败, 继续后续步骤', flush=True)

    # 3. 结算昨日开盘日 (对应今日凌晨完赛的场次); portal_db 会导出回测快照
    verify_date = args.date or (datetime.now() - timedelta(days=1)).strftime('%y%m%d')
    run([py, str(ROOT / 'verify.py'), verify_date], f'验证赛果 {verify_date}')

    # 4. 重建统一库并导出结构化快照
    run([py, str(ROOT / 'scripts' / 'portal_db.py'), '--build'], '重建 portal.db')

    # 4.2 刷新 CUSUM 漂移状态: 基于最新验证结果原子更新 drift_state.json,
    #     供下一轮预测融合权重与后续校准周期评估使用 (失败不阻断取数与部署)。
    run([py, str(ROOT / 'gen_drift_state.py')], '刷新 CUSUM 漂移状态')

    # 4.5 校准周期门控评估: 每 7 天评估一次 recalibrate_model, 仅通过留出检验才
    #     晋升生产参数; 非到期日直接跳过, 失败也不阻断取数与部署。
    run([py, str(ROOT / 'scripts' / 'calibration_cycle.py'), '--run'], '校准周期门控评估')

    # 4.6 静态校准月度重算: 仅对到期(默认 30 天)且有生成器的静态表重算;
    #     无生成器/超龄表在运行时由 TTL 门禁降级诊断模式, 失败不阻断取数。
    run([py, str(ROOT / 'scripts' / 'refresh_static_calibrations.py')], '静态校准月度重算')

    # 4.8 收尾: 同步全库 Parquet 湖仓, 保证日更后湖仓立即新鲜 (失败不阻断推送)
    run([py, str(ROOT / 'scripts' / 'lake_all.py'), '--export'], '同步全库 Parquet 湖仓')

    # 5. 推送白名单数据到 main → 触发 GitHub Actions 自动部署
    cmd = [py, str(ROOT / 'scripts' / 'publish_site.py')]
    if args.dry_run:
        cmd.append('--dry-run')
    rc = run(cmd, '推送数据到 GitHub')
    print(f'[bridge] 完成 at {datetime.now().isoformat(timespec="seconds")}', flush=True)
    return rc


if __name__ == '__main__':
    sys.exit(main())
