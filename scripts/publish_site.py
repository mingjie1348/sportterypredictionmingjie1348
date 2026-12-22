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
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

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
]

DEFAULT_MESSAGE = 'auto(pipeline): 更新结构化预测与回测数据'

# GitHub Actions checkout 处于 detached HEAD, 不能用 `git push origin main`;
# 且 GITHUB_TOKEN 触发的 push 不会再触发新工作流运行 (GitHub 内置防循环),
# 因此云端把数据回写到 main 不会造成定时工作流无限自触发。
IN_CI = bool(os.environ.get('GITHUB_ACTIONS') or os.environ.get('GITEE_GO'))
IN_GITEE = bool(os.environ.get('GITEE_GO'))


def _mask(text):
    """脱敏 git 输出中的推送凭据, 防止令牌出现在 CI 日志里。"""
    url = os.environ.get('PUSH_REPO_URL', '').strip()
    if url:
        text = text.replace(url, '<REDACTED>')
    return re.sub(r'(https?://)[^/\s@:]+:[^/\s@]+@', r'\1<REDACTED>@', text)


def _git(args, check=False):
    """执行 git 命令, 返回 CompletedProcess (输出已脱敏)。"""
    p = subprocess.run(
        ['git'] + args, cwd=str(ROOT), capture_output=True, text=True,
        encoding='utf-8', errors='replace', check=check,
        env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'},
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
        if IN_GITEE:
            _git(['config', 'user.name', 'gitee-go[bot]'])
            _git(['config', 'user.email',
                  'gitee-go[bot]@users.noreply.gitee.com'])
        else:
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
    """云端: push 前把本地数据提交 rebase 到远端最新, 自愈 non-fast-forward。

    运行期间可能有其它提交(并发工作流/人工推送), 直接 push HEAD:main 会被拒。
    数据提交只改白名单数据文件, 与代码提交通常无冲突; 冲突时放弃 rebase 保持原状。
    """
    if not IN_CI:
        return
    fetched = _git(['fetch', 'origin', 'main', '--quiet'])
    if fetched.returncode != 0:
        return  # 网络问题留给 push 重试处理
    rb = _git(['rebase', 'origin/main'])
    if rb.returncode != 0:
        _git(['rebase', '--abort'])  # 冲突则回退到 rebase 前, 不破坏数据提交


def _push(retries):
    """git push, 失败时指数退避重试。返回 (成功, 最后错误)。

    云端 detached HEAD 用 HEAD:main; 本地正常分支用 origin main。
    每次重试前先尝试 rebase 到远端最新, 自愈并发导致的 non-fast-forward。
    """
    refspec = ['push', 'origin', 'HEAD:main'] if IN_CI else ['push', 'origin', 'main']
    last_err = ''
    for attempt in range(retries + 1):
        proc = _git(refspec)
        if proc.returncode == 0:
            return True, ''
        last_err = ((proc.stderr or proc.stdout).strip()[-300:])
        if attempt < retries:
            wait = min(2 ** attempt, 16)
            print(f'[publish] push 失败 (第 {attempt + 1} 次), {wait}s 后重试: '
                  f'{last_err[:100]}', file=sys.stderr)
            time.sleep(wait)
            _rebase_onto_remote()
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

    if not files:
        result['skipped'] = True
        result['ok'] = True
        return result

    if dry_run:
        result['ok'] = True
        return result

    # Gitee Go 密文变量: 用带令牌的 URL 替换 origin, 不打印凭据
    push_url = os.environ.get('PUSH_REPO_URL', '').strip()
    if IN_GITEE and not push_url:
        result['error'] = ('未注入 PUSH_REPO_URL 密文变量: 请在 Gitee 仓库「设置 → 变量设置」'
                           '配置后, 在流水线 YAML 中以 ${PUSH_REPO_URL} 引用')
        return result
    if push_url and '://' not in push_url:
        # 兼容只填私人令牌、user:token 或省略 scheme 的配置
        if 'gitee.com' in push_url:
            push_url = 'https://' + push_url.lstrip('/')
        elif ':' in push_url:
            push_url = ('https://' + push_url.strip()
                        + '@gitee.com/mingjie1348/sportterypredictionmingjie1348.git')
        else:
            push_url = ('https://oauth2:' + push_url.strip()
                        + '@gitee.com/mingjie1348/sportterypredictionmingjie1348.git')
    if IN_CI and push_url:
        from urllib.parse import urlparse
        import hashlib
        u = urlparse(push_url)
        tok = u.password or ''
        fp = hashlib.sha256(tok.encode()).hexdigest()[:8] if tok else '-'
        print(f'[publish] 推送目标形态: scheme={u.scheme} host={u.hostname} '
              f'path={u.path} auth={"yes" if u.username else "no"} '
              f'token_len={len(tok)} token_sha={fp}', flush=True)
        _git(['remote', 'set-url', 'origin', push_url])

    try:
        committed = _commit(files, message)
    except RuntimeError as exc:
        result['error'] = str(exc)
        return result
    result['committed'] = committed
    if not committed:
        result['skipped'] = True
        result['ok'] = True
        return result

    head = _git(['rev-parse', '--short', 'HEAD'])
    result['commit'] = head.stdout.strip()

    pushed, err = _push(retries)
    result['pushed'] = pushed
    if not pushed:
        result['error'] = f'已提交 {result["commit"]} 但 push 失败: {err[:200]}'
        return result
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
