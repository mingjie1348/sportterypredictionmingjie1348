#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自动发布: 把数据产物提交并推送到 main, 触发 GitHub Pages 自动部署。

只提交白名单内的数据产物路径 (预测 JSON / 报告 HTML), 绝不提交代码或用户
的其它工作区改动 — 避免全自动流水线误提交无关内容。

流程:
  1. 检查白名单路径下是否有变更 (git status --porcelain)
  2. 无变更 → 跳过 (返回 0, 不产生空提交)
  3. 有变更 → git add 白名单路径 → git commit → git push
  4. push 因代理 502 / 网络抖动失败 → 指数退避重试 (可配置次数)

用法:
    python scripts/publish_site.py                 # 检查并提交数据产物
    python scripts/publish_site.py --dry-run       # 仅检查变更, 不提交/推送
    python scripts/publish_site.py --retries 5     # 自定义 push 重试次数
    python scripts/publish_site.py --message "..." # 自定义提交信息
"""
from __future__ import annotations

import argparse
import base64
import fnmatch
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent

# 纯数据库设计: 只发布结构化数据/快照 (纯文本, 供统一库建库), 不碰代码/配置/
# 用户其它改动, 也不再发布任何 HTML/PDF 报告文件。
PUBLISH_PATHS = [
    'predictions/pred_*.json',
    'predictions/discovered_batches.json',
    'predictions/verify_stats_snapshot.json',
    'predictions/verify_details_snapshot.json',
    'predictions/v2_backtest.json',
    'predictions/recheck_report.json',
    'predictions/analytics_snapshot.json',
    'predictions/model_calibration.json',
    'predictions/model_calibration.validation.json',
    'predictions/model_upgrades_params.json',
    'predictions/calibration_cycle.json',
    'predictions/calibration_ablation.json',
    'predictions/drift_state.json',
    'predictions/storage_health.json',
]

DEFAULT_MESSAGE = 'auto(pipeline): 更新结构化预测与回测数据'

# GitHub Actions checkout 处于 detached HEAD, 不能用 `git push origin main`;
# 且 GITHUB_TOKEN 触发的 push 不会再触发新工作流运行 (GitHub 内置防循环),
# 因此云端把数据回写到 main 不会造成定时工作流无限自触发。
IN_CI = bool(os.environ.get('GITHUB_ACTIONS'))


def _mask(text):
    """脱敏 git 输出中的推送凭据, 防止令牌出现在 CI 日志里。"""
    return re.sub(r'(https?://)[^/\s@:]+:[^/\s@]+@', r'\1<REDACTED>@', text)


def _git(args, check=False, extra_env=None):
    """执行 git 命令, 返回 CompletedProcess (输出已脱敏)。"""
    p = subprocess.run(
        ['git'] + args, cwd=str(ROOT), capture_output=True, text=True,
        encoding='utf-8', errors='replace', check=check,
        env={**os.environ, 'GIT_TERMINAL_PROMPT': '0', **(extra_env or {})},
    )
    p.stdout = _mask(p.stdout)
    p.stderr = _mask(p.stderr)
    return p


def _empty_discover_overwrite(path):
    """云端取数失败时, 避免用空发现结果覆盖 HEAD 中已有的有效结果。"""
    if path != 'predictions/discovered_batches.json':
        return False
    try:
        cur_ok = json.loads((ROOT / path).read_text(encoding='utf-8')).get('api_ok')
    except (OSError, ValueError):
        return False
    if cur_ok:
        return False
    head = _git(['show', f'HEAD:{path}'])
    if head.returncode != 0:
        return False
    try:
        head_ok = json.loads(head.stdout).get('api_ok')
    except ValueError:
        return False
    return bool(head_ok)


def _changed_files():
    """返回白名单路径下发生变更的文件列表。"""
    # core.quotePath=false: 中文文件名不转义为 "\345\221\250..." 八进制
    # (否则 git add 时 pathspec 无法匹配真实文件名)
    proc = _git(['-c', 'core.quotePath=false', 'status', '--porcelain',
                 '--'] + PUBLISH_PATHS)
    if proc.returncode != 0:
        raise RuntimeError(f'git status 失败: {proc.stderr.strip()[:200]}')
    files = []
    for line in proc.stdout.splitlines():
        if len(line) < 4:
            continue
        status = line[:2]
        name = line[3:].strip()
        # git 对含特殊字符的路径会加双引号: 去掉外层引号
        if name.startswith('"') and name.endswith('"'):
            try:
                name = json.loads(name)
            except ValueError:
                name = name[1:-1]
        # 处理重命名 "old -> new": 取新名
        if ' -> ' in name:
            name = name.split(' -> ', 1)[1]
        if status.strip() == 'D':
            continue  # 删除的文件不自动提交, 避免误删远端数据
        if _empty_discover_overwrite(name):
            print(f'[publish] 跳过空发现结果覆盖: {name}', flush=True)
            continue
        files.append(name)
    return files


def _ensure_identity():
    """云端 checkout 没有提交身份, 补一个 bot 身份 (仅当本地未配置时)。"""
    if not IN_CI:
        return
    name = _git(['config', 'user.name'])
    if not name.stdout.strip():
        _git(['config', 'user.name', 'github-actions[bot]'])
        _git(['config', 'user.email',
              '41898282+github-actions[bot]@users.noreply.github.com'])


def _commit(files, message):
    _ensure_identity()
    add = _git(['add', '--'] + files)
    if add.returncode != 0:
        raise RuntimeError(f'git add 失败: {add.stderr.strip()[:200]}')
    # 检查暂存区是否真有内容 (glob 可能未匹配到实际变更)
    staged = _git(['diff', '--cached', '--name-only'])
    if not staged.stdout.strip():
        return False
    full_msg = f'{message}\n\n自动生成时间: {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}'
    if IN_CI:
        # GITHUB_TOKEN 推送不触发新工作流; [skip ci] 双保险, 避免 ci.yml 被数据提交反复触发
        full_msg += '\n[skip ci]'
    commit = _git(['commit', '-m', full_msg])
    if commit.returncode != 0:
        raise RuntimeError(f'git commit 失败: {commit.stderr.strip()[:200]}')
    return True


def _rebase_onto_remote():
    """push 前把本地数据提交 rebase 到远端最新, 自愈 non-fast-forward。

    云端与本地无人值守桥接均适用: 运行期间可能有其它提交(并发工作流/自动回写),
    直接 push 会被拒。仅在工作区除白名单数据外干净时执行, 避免误带本地改动;
    冲突时放弃 rebase 保持原状。
    """
    status = _git(['-c', 'core.quotePath=false', 'status', '--porcelain'])
    if status.returncode != 0:
        return
    for line in status.stdout.splitlines():
        if len(line) < 4:
            continue
        name = line[3:].strip().strip('"')
        if not any(fnmatch.fnmatch(name, pat) for pat in PUBLISH_PATHS):
            return  # 存在无关本地改动, 不自动 rebase
    fetched = _git(['fetch', 'origin', 'main', '--quiet'],
                   extra_env={'GIT_HTTP_LOW_SPEED_LIMIT': '1024', 'GIT_HTTP_LOW_SPEED_TIME': '10'})
    if fetched.returncode != 0:
        return  # 网络问题留给 push 重试处理
    rb = _git(['rebase', 'origin/main'])
    if rb.returncode != 0:
        _git(['rebase', '--abort'])  # 冲突则回退到 rebase 前, 不破坏数据提交


def _api_token():
    """获取 GitHub API 令牌: 优先环境变量, 其次 gh CLI 已登录凭据。"""
    token = os.environ.get('GITHUB_TOKEN') or os.environ.get('GH_TOKEN')
    if token:
        return token
    try:
        proc = subprocess.run(['gh', 'auth', 'token'], capture_output=True, text=True,
                              timeout=15, check=False)
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return ''


def _repo_slug():
    """从 origin 远端解析 owner/repo。"""
    proc = _git(['remote', 'get-url', 'origin'])
    if proc.returncode != 0:
        return ''
    url = proc.stdout.strip()
    m = re.search(r'github\.com[:/]([^/]+)/([^/\s]+?)(?:\.git)?$', url)
    return f'{m.group(1)}/{m.group(2)}' if m else ''


def _push_via_api(files, message):
    """git push 不可达时的降级通道: 经 api.github.com 单次原子提交。

    国内网络有时能连 api.github.com 但 github.com:443 的 git 传输超时;
    用 Git Data API (blobs → tree → commit → ref) 一次提交全部白名单文件,
    同样触发 push 事件驱动 GitHub Pages 部署。
    """
    token = _api_token()
    repo = _repo_slug()
    if not token or not repo:
        return False, 'API 降级缺少 GITHUB_TOKEN 或 origin 仓库信息'
    api = 'https://api.github.com'
    sess = requests.Session()
    sess.headers.update({
        'Accept': 'application/vnd.github+json',
        'Authorization': f'Bearer {token}',
        'X-GitHub-Api-Version': '2022-11-28',
        'User-Agent': 'sporttery-auto-pipeline',
    })

    def _req(method, path, **kwargs):
        r = sess.request(method, api + path, timeout=20, **kwargs)
        r.raise_for_status()
        return r.json()

    try:
        ref = _req('GET', f'/repos/{repo}/git/ref/heads/main')
        base_sha = ref['object']['sha']
        base_commit = _req('GET', f'/repos/{repo}/git/commits/{base_sha}')
        base_tree = base_commit['tree']['sha']
        tree = []
        for name in files:
            path = ROOT / name
            if not path.is_file():
                continue
            content = base64.b64encode(path.read_bytes()).decode('ascii')
            blob = _req('POST', f'/repos/{repo}/git/blobs',
                        json={'content': content, 'encoding': 'base64'})
            tree.append({'path': name, 'mode': '100644', 'type': 'blob', 'sha': blob['sha']})
        if not tree:
            return True, ''
        new_tree = _req('POST', f'/repos/{repo}/git/trees',
                        json={'base_tree': base_tree, 'tree': tree})
        new_commit = _req('POST', f'/repos/{repo}/git/commits',
                          json={'message': message, 'tree': new_tree['sha'],
                                'parents': [base_sha]})
        _req('PATCH', f'/repos/{repo}/git/refs/heads/main',
             json={'sha': new_commit['sha']})
        return True, new_commit['sha'][:7]
    except (requests.RequestException, KeyError, OSError) as exc:
        return False, f'GitHub API 降级失败: {type(exc).__name__} {str(exc)[:160]}'


def _git_transport_available():
    """快速探测 github.com:443 是否可达 (无代理直连场景), 避免 push 挂起两分钟。"""
    import socket
    if os.environ.get('HTTPS_PROXY') or os.environ.get('HTTP_PROXY') or os.environ.get('ALL_PROXY'):
        return True  # 走代理时探测直连无意义, 交给 git 自行处理
    try:
        with socket.create_connection(('github.com', 443), timeout=3):
            return True
    except OSError:
        return False


def _push(retries, files=None, message=None):
    """git push, 失败时指数退避重试; 仍不可达则降级 GitHub API。返回 (成功, 详情)。

    云端 detached HEAD 用 HEAD:main; 本地正常分支用 origin main。
    每次重试前先尝试 rebase 到远端最新, 自愈并发导致的 non-fast-forward。
    """
    refspec = ['push', 'origin', 'HEAD:main'] if IN_CI else ['push', 'origin', 'main']
    # 网络阻断时避免每次 push 挂起两分钟: 10 秒无数据即判失败, 快速降级 API
    push_env = {'GIT_HTTP_LOW_SPEED_LIMIT': '1024', 'GIT_HTTP_LOW_SPEED_TIME': '10'}
    if files is not None and not _git_transport_available():
        print('[publish] github.com:443 不可达, 直接降级 GitHub Contents API 提交', file=sys.stderr)
        ok, detail = _push_via_api(files, message or DEFAULT_MESSAGE)
        return (True, f'api commit {detail}') if ok else (False, detail)
    last_err = ''
    for attempt in range(retries + 1):
        proc = _git(refspec, extra_env=push_env)
        if proc.returncode == 0:
            return True, ''
        last_err = ((proc.stderr or proc.stdout).strip()[-300:])
        if attempt < retries:
            wait = min(2 ** attempt, 16)
            print(f'[publish] push 失败 (第 {attempt + 1} 次), {wait}s 后重试: '
                  f'{last_err[:100]}', file=sys.stderr)
            time.sleep(wait)
            _rebase_onto_remote()
    if files is not None:
        print('[publish] git push 不可达, 降级 GitHub Contents API 提交', file=sys.stderr)
        ok, detail = _push_via_api(files, message or DEFAULT_MESSAGE)
        if ok:
            return True, f'api commit {detail}'
        return False, last_err + ' | ' + detail
    return False, last_err


def publish(message=DEFAULT_MESSAGE, retries=3, dry_run=False):
    """执行发布流程。返回结果 dict。"""
    result = {
        'ok': False, 'changed': [], 'committed': False, 'pushed': False,
        'skipped': False, 'error': '', 'commit': '',
    }
    try:
        files = _changed_files()
    except RuntimeError as exc:
        result['error'] = str(exc)
        return result
    result['changed'] = files

    if dry_run:
        result['ok'] = True
        return result

    # 上次推送失败可能留下未推送的数据提交: 本次先补推, 避免永久卡住
    ahead = _git(['rev-list', '--count', 'origin/main..HEAD'])
    last_msg = _git(['log', '-1', '--format=%s']).stdout.strip()
    if (ahead.returncode == 0 and ahead.stdout.strip().isdigit()
            and int(ahead.stdout.strip()) > 0 and last_msg.startswith('auto(pipeline):')):
        pending_files = [p for p in _git(['diff', '--name-only', 'HEAD~1', 'HEAD']).stdout.splitlines()
                         if any(fnmatch.fnmatch(p, pat) for pat in PUBLISH_PATHS)]
        pushed, detail = _push(retries, pending_files, last_msg)
        if not pushed:
            result['error'] = f'补推上次未推送提交失败: {detail[:200]}'
            return result
        result['pushed'] = True
        result['commit'] = (detail.split()[-1] if detail.startswith('api commit ')
                            else _git(['rev-parse', '--short', 'HEAD']).stdout.strip())

    if not files:
        result['skipped'] = True
        result['ok'] = True
    else:
        try:
            committed = _commit(files, message)
        except RuntimeError as exc:
            result['error'] = str(exc)
            return result
        result['committed'] = committed
        if not committed:
            result['skipped'] = True
            result['ok'] = True
        else:
            head = _git(['rev-parse', '--short', 'HEAD'])
            result['commit'] = head.stdout.strip()

            pushed, detail = _push(retries, files, message)
            result['pushed'] = pushed
            if not pushed:
                result['error'] = f'已提交 {result["commit"]} 但 push 失败: {detail[:200]}'
                return result
            if detail.startswith('api commit '):
                result['commit'] = detail.split()[-1]
            result['ok'] = True
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description='自动发布数据产物到 GitHub Pages')
    parser.add_argument('--dry-run', action='store_true', help='仅检查变更')
    parser.add_argument('--retries', type=int, default=3, help='push 重试次数 (默认 3)')
    parser.add_argument('--message', default=DEFAULT_MESSAGE, help='提交信息')
    parser.add_argument('--json', action='store_true', help='以 JSON 输出结果')
    args = parser.parse_args(argv)

    result = publish(message=args.message, retries=args.retries, dry_run=args.dry_run)
    if args.json:
        print(__import__('json').dumps(result, ensure_ascii=False, indent=2))
    else:
        if result['skipped']:
            print('[publish] 无数据变更, 跳过')
        elif result['ok']:
            print(f'[publish] 已发布 commit {result["commit"]} — Pages 将自动部署')
        else:
            print(f'[publish] 失败: {result["error"]}', file=sys.stderr)
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    sys.exit(main())
