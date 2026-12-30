#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
环境自检入口 (纯自动化运维, 供监控/CI 调用)

用法:
  python run.py doctor [--json] [--offline]

业务执行全部由自动流水线 scripts/pipeline.py 编排, 不再提供人工交互命令。
"""
import json
import os
import shutil
import sqlite3
import sys
from datetime import datetime, timezone

# Windows 控制台 GBK 编码兼容: 输出含 emoji, 强制 UTF-8 (失败则忽略)
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding='utf-8')
    except Exception:
        pass

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
WORKSPACE = os.environ.get('SPORTTERY_WORKSPACE') or SCRIPT_DIR


def _find_node():
    """定位 node 可执行文件 (Windows 安装路径通常不在当前进程 PATH)"""
    p = shutil.which('node')
    if p:
        return p
    for c in (r'C:\Program Files\nodejs\node.exe',
              os.path.expanduser(r'~\AppData\Local\Programs\nodejs\node.exe'),
              r'C:\Program Files (x86)\nodejs\node.exe'):
        if os.path.isfile(c):
            return c
    return None


def doctor(*, json_output=False, offline=False):
    """环境自检: 依赖/数据文件/数据库完整性/模型参数/环境变量/网络连通

    返回 0=无致命问题 (可含警告), 1=存在 FAIL (环境不可用)
    json_output 时 stdout 仅包含一份 JSON; offline 时跳过外部网络请求。
    不触发 git 同步, 不修改业务文件 (仅一次只读数据库检查与临时写权限探测)。
    """
    results = []

    def rec(level, name, detail=''):
        results.append((level, name, detail))
        if not json_output:
            icon = {'OK': '✅', 'WARN': '⚠️', 'FAIL': '❌'}.get(level, '•')
            print(f"  {icon} [{level}] {name}" + (f": {detail}" if detail else ''))

    def section(title):
        if not json_output:
            print(f'\n{title}')

    if not json_output:
        print("=" * 66)
        print("竞彩预测环境自检 (doctor)")
        print("=" * 66)

    # ---- 1. Python 与依赖 ----
    section('[1/6] 运行时与依赖')
    if sys.version_info >= (3, 9):
        rec('OK', f"Python {sys.version.split()[0]}")
    else:
        rec('FAIL', f"Python {sys.version.split()[0]}", "需要 >= 3.9")
    import importlib.util
    for mod, label in (('requests', 'requests'),):
        spec = importlib.util.find_spec(mod)
        rec('OK' if spec else 'FAIL', f"依赖 {label}", '已安装' if spec else '缺失, 请 pip install')

    node = _find_node()
    if node:
        rec('OK', 'Node.js', node)
        jsdom_dir = os.path.join(SCRIPT_DIR, 'node_modules', 'jsdom')
        solver = os.path.join(SCRIPT_DIR, 'solve_waf_jsdom_v2.js')
        if os.path.isdir(jsdom_dir) and os.path.isfile(solver):
            rec('OK', 'SWOT WAF 求解器', 'jsdom + solve_waf_jsdom_v2.js')
        else:
            rec('WARN', 'SWOT WAF 求解器', 'jsdom/求解脚本缺失, SWOT 高级抓取会降级')
    else:
        rec('WARN', 'Node.js', '未找到, SWOT 高级抓取会降级 (可安装 Node + npm i jsdom)')

    # ---- 2. 关键文件 ----
    section('[2/6] 关键文件')
    for base, items in (
        (SCRIPT_DIR, (
            ('swot_fast_v3.py', 'SWOT 抓取'),
            ('v215_e2e.py', '预测主入口'),
            ('v215_verify.py', '验证主入口'),
        )),
        (WORKSPACE, (
            (os.path.join('predictions', 'model_upgrades_params.json'), '重训参数'),
            (os.path.join('predictions', 'advanced_calibration.json'), '高级标定'),
            (os.path.join('predictions', 'memory_store.json'), '记忆库'),
        )),
    ):
        for rel, label in items:
            path = os.path.join(base, rel)
            if os.path.isfile(path):
                rec('OK', label, rel)
            else:
                rec('WARN', label, f'缺失: {rel}')

    # ---- 3. 数据库 ----
    section('[3/6] 数据库完整性')

    def check_db(rel, label, required):
        path = os.path.join(WORKSPACE, rel)
        if not os.path.isfile(path):
            rec('FAIL' if required else 'WARN', label, f'数据库不存在: {rel}')
            return
        try:
            conn = sqlite3.connect(f'file:{path}?mode=ro', uri=True)
            try:
                qc = conn.execute('PRAGMA quick_check').fetchone()[0]
                tables = [r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
                counts = {}
                for t in tables:
                    qt = t.replace('"', '""')
                    counts[t] = conn.execute(f'SELECT COUNT(*) FROM "{qt}"').fetchone()[0]
            finally:
                conn.close()
            if qc != 'ok':
                rec('FAIL', label, f'完整性检查失败: {qc}')
                return
            total = sum(counts.values())
            summary = ', '.join(f'{t}={n}' for t, n in counts.items() if n > 0)
            rec('OK' if total > 0 else 'WARN', label,
                f"{total} 行 [{summary[:110]}] {os.path.getsize(path)//1024}KB")
        except Exception as e:
            rec('FAIL', label, f'无法读取: {str(e)[:80]}')

    check_db(os.path.join('predictions', 'regression.db'), '回归验证库 regression.db', True)

    # ---- 4. 模型参数 ----
    section('[4/6] 重训参数')
    params_path = os.path.join(WORKSPACE, 'predictions', 'model_upgrades_params.json')
    if os.path.isfile(params_path):
        try:
            with open(params_path, 'r', encoding='utf-8') as f:
                params = json.load(f)
            trained = sorted(params.keys())
            oc = params.get('odds_calibrator') or {}
            dc = params.get('dc_model') or {}
            detail = (f"trained_at={params.get('trained_at', '?')} | "
                      f"dc_model_trained_at={params.get('dc_model_trained_at', '-')} | "
                      f"odds_calibrator n={oc.get('n', '?')} | "
                      f"dc_model n={dc.get('n', '?')}/teams={len(dc.get('teams') or {})}")
            rec('OK', f"已训参数: {trained}", detail)
        except Exception as e:
            rec('FAIL', '重训参数解析', str(e)[:80])

        # 校准参数契约: 4 份静态历史标定 + 2 份门控参数按结构校验,
        # 新鲜度改由周期门控评估链路衡量, 不再以日历天数误报受控冻结参数。
        try:
            from scripts.calibration_cycle import check_freshness
            fresh = check_freshness(WORKSPACE)
            problems = [item for item in fresh['checks'] if item['status'] != 'ok']
            if problems:
                for item in problems:
                    rec('WARN', f"校准参数 {item['file']}", item['detail'])
            else:
                rec('OK', '校准参数契约',
                    f"{len(fresh['checks'])} 份标定文件完整 "
                    f"(4 静态历史标定 + 2 门控参数)")
            cycle = fresh['cycle']
            rec('OK' if cycle['status'] == 'ok' else 'WARN',
                '校准周期链路', cycle['detail'])
        except Exception as e:
            rec('WARN', '校准参数契约', f'检查失败: {str(e)[:80]}')

        # 漂移状态新鲜度: 自动流水线/每日桥接在验证后原子刷新, 超 14 天视为断链告警
        drift_path = os.path.join(WORKSPACE, 'predictions', 'drift_state.json')
        if os.path.isfile(drift_path):
            try:
                with open(drift_path, encoding='utf-8') as f:
                    ds = json.load(f)
                refreshed = ds.get('refreshed_at') or ds.get('activated_at') or ''
                days = None
                if refreshed:
                    try:
                        dt = datetime.fromisoformat(refreshed.replace('Z', '+00:00'))
                        # aware 时间统一转本地 naive, 与 calibration_cycle._parse_dt 同口径
                        if dt.tzinfo is not None:
                            dt = dt.astimezone().replace(tzinfo=None)
                        days = max(0, (datetime.now() - dt).days)
                    except ValueError:
                        days = None
                if days is None:
                    rec('WARN', '漂移状态新鲜度', '时间戳缺失或无法解析')
                elif days > 14:
                    rec('WARN', '漂移状态新鲜度',
                        f'距刷新 {days} 天 > 14 天 ({refreshed}), 自动刷新可能断链')
                else:
                    rec('OK', '漂移状态新鲜度',
                        f'距刷新 {days} 天, drift_detected={bool(ds.get("drift_detected"))}, '
                        f'as_of={ds.get("as_of_date", "?")}')
            except Exception as e:
                rec('WARN', '漂移状态新鲜度', f'解析失败: {str(e)[:80]}')
        else:
            rec('WARN', '漂移状态新鲜度', '缺失 predictions/drift_state.json')

    # ---- 5. 环境变量 ----
    section('[5/6] 环境变量')
    ws = os.environ.get('SPORTTERY_WORKSPACE')
    rec('OK', 'SPORTTERY_WORKSPACE', ws if ws else f'未设置, 使用脚本目录 {WORKSPACE}')
    if os.environ.get('SKIP_NOWSCORE'):
        rec('WARN', 'SKIP_NOWSCORE', '已启用 — 主力辅助源 nowscore 将被跳过, 全部降级 500.com')
    else:
        rec('OK', 'SKIP_NOWSCORE', '未启用 (nowscore 正常尝试)')
    if os.environ.get('SPORTTERY_USE_MANUAL_SCORES', '').lower() in ('1', 'true', 'yes', 'on'):
        rec('WARN', 'SPORTTERY_USE_MANUAL_SCORES', '已启用手动比分覆盖, 会写回归库, 请确认来源可靠')
    if os.environ.get('SPORTTERY_DB_BACKUP', '1').lower() in ('0', 'false', 'no', 'off'):
        rec('WARN', 'SPORTTERY_DB_BACKUP', '已关闭写库前自动备份')
    else:
        rec('OK', 'SPORTTERY_DB_BACKUP', '已开启 (写库前自动备份 regression.db)')

    # 写权限 (只探测 predictions 目录, 立即删除临时文件)
    try:
        data_dir = os.path.join(WORKSPACE, 'predictions')
        probe = os.path.join(data_dir, '.doctor_write_probe')
        os.makedirs(os.path.dirname(probe), exist_ok=True)
        with open(probe, 'w', encoding='utf-8') as f:
            f.write('ok')
        os.remove(probe)
        rec('OK', '数据目录可写', data_dir)
    except Exception as e:
        rec('FAIL', '数据目录可写', str(e)[:80])

    # ---- 6. 网络连通 ----
    section('[6/6] 数据源连通 (超时8s)')
    if offline:
        rec('SKIP', '数据源连通', '--offline: 未发起外部网络请求')
    else:
        try:
            import requests
        except ImportError:
            rec('FAIL', '网络自检', 'requests 未安装, 跳过连通检查')
        else:
            # 体彩 EdgeOne WAF 要求合法 Referer + 浏览器 UA, 缺 Referer 会返回 567
            headers = {
                'User-Agent': 'Mozilla/5.0',
                'Referer': 'https://www.sporttery.cn/jc/jsq/zqspf/',
                'Accept': 'application/json',
            }
            for url, label, level_on_fail in (
                ('https://webapi.sporttery.cn/gateway/jc/football/getMatchCalculatorV1.qry?poolCode=had&channel=c',
                 'sporttery 体彩(核心)', 'FAIL'),
                ('https://live.nowscore.com/schedule.aspx?f=sc1', 'nowscore(主力辅助)', 'WARN'),
                ('https://odds.500.com/', '500.com(降级备用)', 'WARN'),
            ):
                try:
                    r = requests.get(url, headers=headers, timeout=8)
                    if r.status_code == 200 and 'sporttery' in url:
                        try:
                            ok_api = isinstance(r.json().get('value'), dict)
                        except Exception:
                            ok_api = False
                        rec('OK' if ok_api else 'WARN', label,
                            'HTTP 200, API 结构正常' if ok_api else 'HTTP 200 但响应结构异常')
                    elif r.status_code in (403, 567):
                        rec('WARN', label, f'HTTP {r.status_code} (WAF 拦截, 引擎会自动退避重试)')
                    elif r.status_code < 500:
                        rec('OK', label, f'HTTP {r.status_code}')
                    else:
                        rec(level_on_fail, label, f'HTTP {r.status_code}')
                except Exception as e:
                    rec(level_on_fail, label, f'不可达: {str(e)[:60]}')

    # ---- 汇总 ----
    n_fail = sum(1 for lv, _, _ in results if lv == 'FAIL')
    n_warn = sum(1 for lv, _, _ in results if lv == 'WARN')
    n_skip = sum(1 for lv, _, _ in results if lv == 'SKIP')
    exit_code = 1 if n_fail else 0
    if json_output:
        report = {
            'schema': 'environment.doctor.v1',
            'generated_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
            'workspace': WORKSPACE,
            'offline': bool(offline),
            'status': 'fail' if n_fail else ('warn' if n_warn else 'ok'),
            'exit_code': exit_code,
            'summary': {'ok': len(results) - n_fail - n_warn - n_skip,
                        'warn': n_warn, 'fail': n_fail, 'skipped': n_skip},
            'checks': [{'level': level, 'name': name, 'detail': detail}
                       for level, name, detail in results],
        }
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return exit_code

    print("\n" + "=" * 66)
    if n_fail:
        print(f"自检结果: ❌ {n_fail} 项致命问题, ⚠️ {n_warn} 项警告 — 请先修复 FAIL 项")
    elif n_warn:
        print(f"自检结果: ✅ 可用, ⚠️ {n_warn} 项警告 (功能可能降级)")
    else:
        print("自检结果: ✅ 全部通过")
    print("=" * 66)
    return exit_code


def main():
    args = sys.argv[1:]
    if not args or args[0] != 'doctor':
        print(__doc__)
        return 2
    unknown = [arg for arg in args[1:] if arg not in ('--json', '--offline')]
    if unknown:
        print(f'[run] doctor 不支持参数: {" ".join(unknown)}')
        return 2
    return doctor(json_output='--json' in args, offline='--offline' in args)


if __name__ == '__main__':
    sys.exit(main())
