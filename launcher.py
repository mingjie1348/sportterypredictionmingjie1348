#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
竞彩预测系统 · 启动器 (双击 启动.bat 即可使用)

用法:
  python launcher.py                            # 交互菜单
  python launcher.py predict 261102周一001-005   # 直传命令 (等价 python run.py predict ...)
  python launcher.py doctor                     # 直传任意 run.py 命令

设计:
  - 只负责「菜单 + 调用 run.py」, 不复制任何预测/验证逻辑
  - 所有子命令都走统一入口 run.py (自动 git 同步; 非 git 仓库自动跳过)
  - 执行完停在结果页, 回车返回菜单, 便于双击使用
"""
import glob
import os
import subprocess
import sys
import time

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding='utf-8')
    except Exception:
        pass

BASE = os.path.dirname(os.path.abspath(__file__))
WORKSPACE = os.environ.get('SPORTTERY_WORKSPACE') or BASE
RUN = os.path.join(BASE, 'run.py')
PRED_DIR = os.path.join(WORKSPACE, 'predictions')
OUT_DIR = os.path.join(WORKSPACE, 'outputs')

MENU = """
============================================================
 竞彩足球预测系统 · 启动器
============================================================
  1) 环境自检 (doctor: 依赖/数据库/参数/网络)
  2) 预测 (如 261102周一001-005, 或只给 261101 跑整批)
  3) 赛果验证 (如 261101)
  4) 更新预测 (编号日期 + 场次, 如 261102 001,002)
  5) 生成投注指南 (自动选最新预测 JSON)
  6) 重训参数 (model_upgrades.py)
  7) 查看最近产物 (预测 JSON / PDF / 指南)
  8) Web 控制台 (浏览器操作: 任务/产物/数据库; Ctrl+C 停止)
  0) 退出
============================================================"""


def _run(args, wait=True):
    cmd = [sys.executable, RUN] + args
    print(f"\n[执行] {' '.join(cmd)}\n" + '-' * 64, flush=True)
    rc = subprocess.call(cmd, cwd=BASE)
    print('-' * 64 + f"\n[完成] 退出码 {rc}", flush=True)
    if wait:
        try:
            input('\n按回车返回菜单...')
        except (EOFError, KeyboardInterrupt):
            pass
    return rc


def _ask(prompt):
    try:
        return input(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        return ''


def _latest_pred():
    files = sorted(glob.glob(os.path.join(PRED_DIR, 'pred_*.json')), key=os.path.getmtime)
    return files[-1] if files else None


def _recent_artifacts(n=5):
    """最近产物: 预测 JSON / PDF 报告 / 投注指南"""
    groups = {
        '预测 JSON': glob.glob(os.path.join(PRED_DIR, 'pred_*.json')),
        '预测 PDF': glob.glob(os.path.join(OUT_DIR, 'pred_pdf', 'pred_*.pdf')),
        '投注指南': glob.glob(os.path.join(OUT_DIR, 'bet_guide', 'bet_guide_*.html')),
        '验证报告': glob.glob(os.path.join(OUT_DIR, 'verify', 'verify_*.pdf'))
                    + glob.glob(os.path.join(OUT_DIR, 'verify', 'verify_analysis_*.html')),
    }
    for label, files in groups.items():
        files = sorted(files, key=os.path.getmtime, reverse=True)[:n]
        print(f"\n[{label}] 最近 {len(files)} 个:")
        if not files:
            print('  (无)')
        for f in files:
            ts = os.path.getmtime(f)
            size = os.path.getsize(f) / 1024
            print(f"  {os.path.basename(f)}  "
                  f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(ts))}  {size:.0f}KB")


def menu():
    while True:
        print(MENU)
        choice = _ask('\n请选择 [0-8]: ')
        if choice in ('0', 'q', 'Q', ''):
            print('已退出。')
            return 0
        if choice == '1':
            _run(['doctor'])
        elif choice == '2':
            code = _ask('输入编号或批次 (如 261102周一001-005 / 261101), 回车取消: ')
            if code:
                _run(['predict', code])
            else:
                print('已取消')
        elif choice == '3':
            batch = _ask('输入验证批次 (如 261101), 回车取消: ')
            if batch:
                _run(['verify', batch])
            else:
                print('已取消')
        elif choice == '4':
            date = _ask('输入编号日期 (如 261102), 回车取消: ')
            if not date:
                print('已取消')
                continue
            nums = _ask('输入场次 (如 001,002), 留空=该日期全部: ')
            _run(['update', date] + ([nums] if nums else []))
        elif choice == '5':
            latest = _latest_pred()
            if not latest:
                print('\n[提示] predictions/ 下没有 pred_*.json, 请先跑预测')
                continue
            path = _ask(f'预测文件 [{os.path.basename(latest)}], 回车用最新, 或输入其他路径: ')
            _run(['guide', path or latest])
        elif choice == '6':
            _run(['--', 'model_upgrades.py'])
        elif choice == '7':
            _recent_artifacts()
        elif choice == '8':
            print('\n[Web] 启动控制台并打开浏览器; 按 Ctrl+C 停止服务')
            try:
                _run(['web', '--open'])
            except KeyboardInterrupt:
                print('\n[Web] 已停止')
        else:
            print('无效选项, 请输入 0-8')


def main():
    # 直传模式: python launcher.py <run.py 命令及参数>
    if len(sys.argv) > 1:
        try:
            return _run(sys.argv[1:], wait=False)
        except KeyboardInterrupt:
            print('\n已中断。')
            return 130
    try:
        return menu()
    except KeyboardInterrupt:
        print('\n已中断。')
        return 130


if __name__ == '__main__':
    sys.exit(main())
