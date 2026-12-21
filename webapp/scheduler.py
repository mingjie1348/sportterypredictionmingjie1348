"""webapp.scheduler — 全自动流水线调度器 (后台守护线程)

按配置定时触发 scripts/pipeline.py 的各阶段。只在 Web 常驻服务进程内运行,
与 JobManager 共用单实例锁语义: 同一时刻只允许一条流水线执行, 不与手动任务
争抢 (通过并发上限与运行标志双重保护)。

配置文件: outputs/scheduler/config.json (可经 API 修改, 首次运行写默认配置)
状态文件: outputs/scheduler/state.json  (启停/上次运行/下次运行/历史摘要)
运行详情: outputs/scheduler/runs/<run_id>.json|.log (由 pipeline.py 写出)

设计要点:
  - 默认关闭 (enabled=false), 需用户在页面显式开启 — 避免无人值守误跑耗时任务
  - 每条计划(task)独立: id/stage/time(每日 HH:MM)/enabled/interval_hours
  - 触发时把 pipeline.py 作为子进程启动, 用看门狗式守护: Web 进程退出时不残留
  - 所有 API 变更都持久化; 状态读操作带锁, 线程安全
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import uuid
import weakref
from datetime import datetime, timedelta
from pathlib import Path

from storage.json_store import atomic_write_json

TICK_SECONDS = 20          # 调度检查周期
DEFAULT_RUN_TIMEOUT = 5400  # 单条流水线最长 90 分钟

DEFAULT_CONFIG = {
    'enabled': False,
    'timezone': 'local',
    'tasks': [
        {'id': 'forecast', 'label': '赛前预测', 'stage': 'forecast',
         'enabled': True, 'mode': 'daily', 'time': '12:00',
         'interval_hours': 12, 'dry_run': False},
        {'id': 'review', 'label': '赛后回测', 'stage': 'review',
         'enabled': True, 'mode': 'daily', 'time': '23:30',
         'interval_hours': 24, 'dry_run': False},
    ],
}


class SchedulerError(Exception):
    """调度器操作非法 (HTTP 400/409)"""


def _now():
    return datetime.now()


def _stamp(dt=None):
    return (dt or _now()).strftime('%Y-%m-%d %H:%M:%S')


def _parse_hhmm(value):
    try:
        hour, minute = str(value).split(':')
        hour, minute = int(hour), int(minute)
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return hour, minute
    except (ValueError, TypeError):
        pass
    return None


class Scheduler:
    """后台调度器: 定时触发流水线, 维护配置与状态。"""

    def __init__(self, root, jobs=None):
        self.root = Path(root).resolve()
        self.dir = self.root / 'outputs' / 'scheduler'
        self.dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.dir / 'config.json'
        self.state_path = self.dir / 'state.json'
        self.jobs = jobs  # 预留: 未来可复用 JobManager 并发上限
        self._lock = threading.RLock()
        self._thread = None
        self._stop = threading.Event()
        self._active_id = None
        self._active_proc = None
        self._finalizer = None

        self.config = self._load_config()
        self.state = self._load_state()
        # 首次写入
        self._save_config()
        self._save_state()

    # ---- 持久化 ----
    def _load_config(self):
        if self.config_path.is_file():
            try:
                data = json.loads(self.config_path.read_text(encoding='utf-8'))
                if isinstance(data, dict) and isinstance(data.get('tasks'), list):
                    return data
            except (OSError, ValueError):
                pass
        return json.loads(json.dumps(DEFAULT_CONFIG))

    def _load_state(self):
        if self.state_path.is_file():
            try:
                data = json.loads(self.state_path.read_text(encoding='utf-8'))
                if isinstance(data, dict):
                    data.setdefault('history', [])
                    data.setdefault('last_run', {})
                    data.setdefault('next_run', {})
                    return data
            except (OSError, ValueError):
                pass
        return {
            'running': False, 'active_task': None, 'active_run_id': None,
            'last_run': {}, 'next_run': {}, 'history': [],
        }

    def _save_config(self):
        atomic_write_json(self.config_path, self.config, ensure_ascii=False, indent=2)

    def _save_state(self):
        atomic_write_json(self.state_path, self.state, ensure_ascii=False, indent=2)

    # ---- 生命周期 ----
    def start(self):
        """启动后台调度线程。"""
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, name='scheduler', daemon=True)
            self._thread.start()
            self._finalizer = weakref.finalize(self, self._stop.set)

    def shutdown(self):
        """停止调度线程; 杀掉运行中的流水线进程树。"""
        self._stop.set()
        proc = None
        with self._lock:
            proc = self._active_proc
        if proc and proc.poll() is None:
            try:
                if os.name == 'nt':
                    subprocess.run(['taskkill', '/PID', str(proc.pid), '/T', '/F'],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   timeout=10, check=False)
                else:
                    proc.terminate()
            except (OSError, subprocess.TimeoutExpired):
                pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)
        if self._finalizer:
            try:
                self._finalizer()
            except Exception:
                pass

    # ---- 查询 ----
    def status(self):
        with self._lock:
            cfg = json.loads(json.dumps(self.config))
            st = json.loads(json.dumps(self.state))
        st.update({
            'enabled': bool(cfg.get('enabled')),
            'tasks': cfg.get('tasks', []),
            'server_time': _stamp(),
        })
        return st

    def get_config(self):
        with self._lock:
            return json.loads(json.dumps(self.config))

    def update_config(self, patch):
        """更新配置 (合并式), 校验字段合法性。"""
        if not isinstance(patch, dict):
            raise SchedulerError('配置必须是对象')
        with self._lock:
            cfg = json.loads(json.dumps(self.config))
            if 'enabled' in patch:
                if not isinstance(patch['enabled'], bool):
                    raise SchedulerError('enabled 必须是布尔值')
                cfg['enabled'] = patch['enabled']
            if 'tasks' in patch:
                tasks = patch['tasks']
                if not isinstance(tasks, list):
                    raise SchedulerError('tasks 必须是数组')
                by_id = {t.get('id'): t for t in cfg.get('tasks', [])
                         if isinstance(t, dict)}
                for t in tasks:
                    if not isinstance(t, dict) or not t.get('id'):
                        raise SchedulerError('每个 task 必须有 id')
                    tid = t['id']
                    merged = dict(by_id.get(tid, t))
                    merged.update(t)
                    if 'time' in t and _parse_hhmm(t['time']) is None:
                        raise SchedulerError(f'task {tid} 的 time 必须是 HH:MM')
                    if merged.get('mode') not in ('daily', 'interval'):
                        raise SchedulerError(f'task {tid} 的 mode 只能是 daily/interval')
                    if 'enabled' in t and not isinstance(t['enabled'], bool):
                        raise SchedulerError(f'task {tid} 的 enabled 必须是布尔值')
                    merged['enabled'] = bool(merged.get('enabled', True))
                    by_id[tid] = merged
                cfg['tasks'] = list(by_id.values())
            self.config = cfg
            self._save_config()
            # 配置变更后重算下次运行时间
            self._recompute_next()
            return json.loads(json.dumps(cfg))

    # ---- 触发 ----
    def run_now(self, task_id=None, stage=None, dry_run=None):
        """手动触发一次流水线 (异步启动, 立即返回)。"""
        with self._lock:
            if self.state.get('running'):
                raise SchedulerError('已有流水线在执行, 请等待完成')
            task = None
            if task_id:
                task = next((t for t in self.config.get('tasks', [])
                             if t.get('id') == task_id), None)
                if task is None:
                    raise SchedulerError(f'未知任务: {task_id}')
            resolved_stage = stage or (task or {}).get('stage') or 'forecast'
            if resolved_stage not in ('forecast', 'review', 'full'):
                raise SchedulerError('stage 只能是 forecast/review/full')
            is_dry = (dry_run if dry_run is not None
                      else bool((task or {}).get('dry_run', False)))

        run_id = datetime.now().strftime('%Y%m%d_%H%M%S') + '_' + uuid.uuid4().hex[:6]
        cmd = [sys.executable, str(self.root / 'scripts' / 'pipeline.py'),
               '--stage', resolved_stage, '--json', '--run-id', run_id]
        if is_dry:
            cmd.append('--dry-run')
        env = os.environ.copy()
        env.setdefault('PYTHONIOENCODING', 'utf-8')
        env['PYTHONUNBUFFERED'] = '1'
        env['SPORTTERY_SCHEDULER_JOB'] = '1'
        # pipeline.py 自己会写 <run_id>.log 与 <run_id>.json; 这里仅捕获 stdout
        # 作为兜底诊断 (正常情况下为空或仅 JSON 输出)。
        log_path = self.dir / 'runs' / f'{run_id}.scheduler.log'
        log_path.parent.mkdir(parents=True, exist_ok=True)

        with self._lock:
            self.state['running'] = True
            self.state['active_task'] = task_id or 'manual'
            self.state['active_run_id'] = run_id
            self._active_id = task_id or 'manual'
            self._save_state()

        try:
            with open(log_path, 'wb') as log_fh:
                proc = subprocess.Popen(
                    cmd, cwd=str(self.root), stdin=subprocess.DEVNULL,
                    stdout=log_fh, stderr=subprocess.STDOUT, env=env)
        except OSError as exc:
            with self._lock:
                self.state['running'] = False
                self.state['active_task'] = None
                self.state['active_run_id'] = None
                self._active_proc = None
                self._save_state()
            raise SchedulerError(f'启动流水线失败: {exc}') from exc

        with self._lock:
            self._active_proc = proc

        threading.Thread(target=self._wait, args=(run_id, task_id or 'manual', proc,
                                                  resolved_stage, cmd, env), daemon=True).start()
        return {'run_id': run_id, 'stage': resolved_stage, 'task': task_id or 'manual',
                'status': 'started'}

    def _wait(self, run_id, task_id, proc, stage, cmd=None, env=None):
        try:
            rc = proc.wait(timeout=DEFAULT_RUN_TIMEOUT)
        except subprocess.TimeoutExpired:
            rc = -9
            try:
                if os.name == 'nt':
                    subprocess.run(['taskkill', '/PID', str(proc.pid), '/T', '/F'],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   timeout=10, check=False)
                else:
                    proc.terminate()
            except (OSError, subprocess.TimeoutExpired):
                pass

        # 启动失败自愈: Windows 上并发创建进程偶发 exit=5 (进程未真正启动),
        # 退避后重启整条流水线, 最多重试 2 次。
        result_json = self.dir / 'runs' / f'{run_id}.json'
        if rc == 5 and cmd and env and not result_json.is_file():
            for attempt in range(2):
                time.sleep(2 * (attempt + 1))
                try:
                    with open(self.dir / 'runs' / f'{run_id}.scheduler.log', 'ab') as log_fh:
                        log_fh.write(f'\n[调度器] exit=5 启动失败, 第 {attempt + 1} 次重试\n'.encode())
                    proc = subprocess.Popen(
                        cmd, cwd=str(self.root), stdin=subprocess.DEVNULL,
                        stdout=log_fh, stderr=subprocess.STDOUT, env=env)
                    with self._lock:
                        self._active_proc = proc
                    rc = proc.wait(timeout=DEFAULT_RUN_TIMEOUT)
                except (OSError, subprocess.TimeoutExpired):
                    rc = -9
                if result_json.is_file() or rc != 5:
                    break

        with self._lock:
            self._active_proc = None
            self._active_id = None
            self.state['running'] = False
            self.state['active_task'] = None
            self.state['active_run_id'] = None
            self.state['last_run'] = {
                'run_id': run_id, 'task': task_id, 'stage': stage,
                'exit_code': rc, 'status': 'done' if rc == 0 else 'failed',
                'finished_at': _stamp(),
            }
            hist = self.state.setdefault('history', [])
            hist.insert(0, dict(self.state['last_run']))
            del hist[30:]
            self._recompute_next()
            self._save_state()

    def stop(self):
        """停止当前运行的流水线。"""
        with self._lock:
            proc = self._active_proc
        if proc is None or proc.poll() is not None:
            raise SchedulerError('当前没有运行中的流水线')
        try:
            if os.name == 'nt':
                subprocess.run(['taskkill', '/PID', str(proc.pid), '/T', '/F'],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=10, check=False)
            else:
                proc.terminate()
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SchedulerError(f'停止失败: {exc}') from exc
        return {'status': 'stopping'}

    # ---- 调度循环 ----
    def _recompute_next(self):
        """根据配置与上次运行, 计算每个 task 的下次运行时间。"""
        now = _now()
        nxt = {}
        for task in self.config.get('tasks', []):
            tid = task.get('id')
            if not task.get('enabled') or not self.config.get('enabled'):
                nxt[tid] = None
                continue
            last = self.state.get('last_run', {})
            if last.get('task') != tid or not last.get('finished_at'):
                # 尚未跑过: 计算今天的计划时间 (若已过则次日)
                if task.get('mode') == 'interval':
                    due = now + timedelta(hours=float(task.get('interval_hours', 12)))
                else:
                    hm = _parse_hhmm(task.get('time')) or (12, 0)
                    due = now.replace(hour=hm[0], minute=hm[1], second=0, microsecond=0)
                    if due <= now:
                        due += timedelta(days=1)
            else:
                base = datetime.strptime(last['finished_at'], '%Y-%m-%d %H:%M:%S')
                if task.get('mode') == 'interval':
                    due = base + timedelta(hours=float(task.get('interval_hours', 12)))
                else:
                    hm = _parse_hhmm(task.get('time')) or (12, 0)
                    due = base.replace(hour=hm[0], minute=hm[1], second=0, microsecond=0)
                    if due <= base:
                        due += timedelta(days=1)
                while due <= now:
                    if task.get('mode') == 'interval':
                        due += timedelta(hours=float(task.get('interval_hours', 12)))
                    else:
                        due += timedelta(days=1)
            nxt[tid] = _stamp(due)
        self.state['next_run'] = nxt

    def _due_tasks(self):
        now = _now()
        due = []
        with self._lock:
            if not self.config.get('enabled') or self.state.get('running'):
                return due
            for task in self.config.get('tasks', []):
                if not task.get('enabled'):
                    continue
                tid = task.get('id')
                nxt = self.state.get('next_run', {}).get(tid)
                if not nxt:
                    continue
                try:
                    due_at = datetime.strptime(nxt, '%Y-%m-%d %H:%M:%S')
                except (ValueError, TypeError):
                    continue
                if due_at <= now:
                    due.append(task)
                    break  # 一次只触发一个, 避免并发
        return due

    def _loop(self):
        # 启动即计算一次下次运行
        with self._lock:
            self._recompute_next()
            self._save_state()
        while not self._stop.is_set():
            self._stop.wait(TICK_SECONDS)
            if self._stop.is_set():
                break
            for task in self._due_tasks():
                try:
                    self.run_now(task_id=task['id'])
                except SchedulerError:
                    pass  # 并发冲突等, 下个 tick 再试
                break
