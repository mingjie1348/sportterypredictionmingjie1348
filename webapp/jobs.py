"""webapp.jobs — 后台任务管理 (子进程 + 日志 + 停止)

任务通过固定脚本 + 参数列表启动 (webapp.actions.build_command), 输出写入
outputs/web_jobs/<id>.log, 元数据写入同目录 <id>.json, 服务重启后自动恢复列表
(重启前仍标记 running 的任务会改为 interrupted, 不伪造完成态)。
每个任务由守护进程托管，Web 进程异常退出时会自动终止任务进程树。
"""
import codecs
import json
import os
import signal
import subprocess
import sys
import threading
import uuid
import weakref
from datetime import datetime
from pathlib import Path

from storage.json_store import atomic_write_json
from webapp import actions

MAX_RUNNING = 3
TAIL_LIMIT = 200_000  # 单次返回的日志字节上限
_WATCHDOG_BOOTSTRAP = (
    "import sys; sys.path.insert(0, sys.argv[1]); "
    "from webapp.jobs import run_watchdog; "
    "run_watchdog(sys.argv[2], sys.argv[3:])"
)


class JobError(Exception):
    """任务不存在/不可停止等 (HTTP 404/409)"""


class JobLimitError(JobError):
    """并发任务超限 (HTTP 429)"""


def _now():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def _signal_process_tree(proc, force=True):
    if os.name == 'nt':
        cmd = ['taskkill', '/PID', str(proc.pid), '/T']
        if force:
            cmd.append('/F')
        try:
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           check=False, timeout=10)
            return
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL if force else signal.SIGTERM)
            return
        except (OSError, ProcessLookupError):
            pass
    try:
        proc.kill() if force else proc.terminate()
    except OSError:
        pass


def _acquire_parent_guard(path):
    handle = open(path, 'a+b')
    handle.seek(0, os.SEEK_END)
    if handle.tell() == 0:
        handle.write(b'\0')
        handle.flush()
    handle.seek(0)
    try:
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        handle.close()
        raise
    return handle


def _parent_guard_released(path):
    try:
        handle = open(path, 'r+b')
    except OSError:
        return True
    try:
        handle.seek(0)
        if os.name == 'nt':
            import msvcrt
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                return False
        else:
            import fcntl
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
        return True
    finally:
        handle.close()


def _release_parent_guard(handle, path):
    if handle is not None:
        handle.close()
    try:
        Path(path).unlink()
    except FileNotFoundError:
        pass


def run_watchdog(guard_path, command):
    proc = subprocess.Popen(command)
    while True:
        try:
            return proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            if _parent_guard_released(guard_path):
                _signal_process_tree(proc, force=True)
                try:
                    return proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    return 1


class JobManager:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.dir = self.root / 'outputs' / 'web_jobs'
        self.dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._jobs = {}
        self._procs = {}
        self._guards = {}
        lock_path = self.dir / 'manager.lock'
        try:
            guard = _acquire_parent_guard(lock_path)
        except OSError as exc:
            raise JobError('当前工作目录已有 Web 控制台实例运行') from exc
        # Keep the lock inode in place so a new instance cannot lock an unlinked stale file.
        self._manager_finalizer = weakref.finalize(self, guard.close)
        try:
            self._load()
        except Exception:
            self.close()
            raise

    def close(self):
        self._manager_finalizer()

    # ---- 持久化 ----
    def _meta_path(self, job_id):
        return self.dir / f'{job_id}.json'

    def _log_path(self, job_id):
        return self.dir / f'{job_id}.log'

    def _save(self, job):
        atomic_write_json(self._meta_path(job['id']), job, ensure_ascii=False, indent=2)

    def _load(self):
        for path in sorted(self.dir.glob('*.json')):
            try:
                job = json.loads(path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            if not isinstance(job, dict) or 'id' not in job:
                continue
            try:
                (self.dir / f'{path.stem}.guard').unlink()
            except OSError:
                pass
            if job.get('status') == 'running':
                job['status'] = 'interrupted'
                job['finished_at'] = job.get('finished_at') or _now()
                job['note'] = '服务重启前任务未正常结束'
                try:
                    self._save(job)
                except OSError:
                    pass
            self._jobs[job['id']] = job
        for guard_path in self.dir.glob('*.guard'):
            if guard_path.stem not in self._jobs:
                try:
                    guard_path.unlink()
                except OSError:
                    pass

    # ---- 查询 ----
    def list(self, limit=50):
        with self._lock:
            jobs = sorted(self._jobs.values(), key=lambda j: j.get('created_at', ''),
                          reverse=True)
        return jobs[:limit]

    def get(self, job_id):
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None:
            raise JobError('任务不存在')
        return job

    def running_count(self):
        with self._lock:
            return sum(1 for j in self._jobs.values() if j.get('status') == 'running')

    # ---- 启动 ----
    def start(self, action, params):
        cmd, title = actions.build_command(action, params)
        with self._lock:
            if sum(1 for j in self._jobs.values() if j.get('status') == 'running') >= MAX_RUNNING:
                raise JobLimitError(f'已有 {MAX_RUNNING} 个任务在执行, 请等待或先停止')
            job_id = datetime.now().strftime('%Y%m%d_%H%M%S') + '_' + uuid.uuid4().hex[:6]
            job = {
                'id': job_id, 'action': action, 'title': title,
                'argv': cmd[1:], 'status': 'running',
                'created_at': _now(), 'started_at': _now(), 'finished_at': None,
                'exit_code': None, 'pid': None, 'stop_requested': False,
            }
            log_path = self._log_path(job_id)
            env = os.environ.copy()
            env.setdefault('PYTHONIOENCODING', 'utf-8')
            env['PYTHONUNBUFFERED'] = '1'
            env['SPORTTERY_WEB_JOB'] = '1'
            kwargs = {}
            if os.name == 'nt':
                kwargs['creationflags'] = subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                kwargs['start_new_session'] = True
            guard_path = self.dir / f'{job_id}.guard'
            guard = None
            try:
                guard = _acquire_parent_guard(guard_path)
                watchdog_cmd = [
                    sys.executable, '-c', _WATCHDOG_BOOTSTRAP,
                    str(Path(__file__).resolve().parent.parent), str(guard_path), *cmd,
                ]
                with open(log_path, 'wb') as log_fh:
                    proc = subprocess.Popen(
                        watchdog_cmd, cwd=str(self.root), stdin=subprocess.DEVNULL,
                        stdout=log_fh, stderr=subprocess.STDOUT, env=env, **kwargs)
            except OSError as exc:
                _release_parent_guard(guard, guard_path)
                job['status'] = 'failed'
                job['finished_at'] = _now()
                job['note'] = f'启动失败: {exc}'
                self._jobs[job_id] = job
                self._save(job)
                raise JobError(job['note'])
            job['pid'] = proc.pid
            self._jobs[job_id] = job
            self._procs[job_id] = proc
            self._guards[job_id] = guard
            self._save(job)
        threading.Thread(target=self._wait, args=(job_id, proc), daemon=True).start()
        return job

    def _wait(self, job_id, proc):
        rc = proc.wait()
        with self._lock:
            job = self._jobs.get(job_id)
            self._procs.pop(job_id, None)
            guard = self._guards.pop(job_id, None)
            if job is not None:
                requested = job.get('stop_requested')
                job['exit_code'] = rc
                job['finished_at'] = _now()
                if requested:
                    job['status'] = 'stopped'
                else:
                    job['status'] = 'done' if rc == 0 else 'failed'
        _release_parent_guard(guard, self.dir / f'{job_id}.guard')
        if job is None:
            return
        try:
            self._save(job)
        except OSError:
            pass

    # ---- 停止 ----
    def stop(self, job_id):
        with self._lock:
            job = self._jobs.get(job_id)
            proc = self._procs.get(job_id)
            if job is None:
                raise JobError('任务不存在')
            if job.get('status') != 'running' or proc is None:
                raise JobError('任务已结束, 无需停止')
            job['stop_requested'] = True
            self._save(job)
        _signal_process_tree(proc, force=True)
        timer = threading.Timer(5.0, self._kill, args=(job_id, proc))
        timer.daemon = True
        timer.start()

    def _kill(self, job_id, proc):
        if self.get(job_id).get('status') == 'running':
            _signal_process_tree(proc, force=True)

    def stop_all(self):
        with self._lock:
            job_ids = [job_id for job_id, job in self._jobs.items()
                       if job.get('status') == 'running']
        for job_id in job_ids:
            try:
                self.stop(job_id)
            except JobError:
                continue

    # ---- 日志 ----
    def log(self, job_id, offset=0):
        with self._lock:
            exists = job_id in self._jobs
        if not exists:
            raise JobError('任务不存在')
        path = self._log_path(job_id)
        if not path.is_file():
            return {'text': '', 'offset': 0, 'eof': True}
        size = path.stat().st_size
        try:
            offset = max(0, int(offset or 0))
        except (TypeError, ValueError):
            offset = 0
        if offset > size:
            offset = 0
        start = offset
        if offset == 0 and size > TAIL_LIMIT:
            start = size - TAIL_LIMIT
        with open(path, 'rb') as f:
            f.seek(start)
            data = f.read(TAIL_LIMIT)
        # 对齐 UTF-8 边界: 跳过 tail 截断处的续字节
        lead = 0
        while lead < len(data) and (data[lead] & 0xC0) == 0x80:
            lead += 1
        start += lead
        data = data[lead:]
        eof = (start + len(data)) >= size
        # 增量解码, 不完整的多字节序列留到下次读取, 避免中文乱码
        decoder = codecs.getincrementaldecoder('utf-8')('replace')
        text = decoder.decode(data, final=eof)
        pending = decoder.getstate()[0]
        consumed = len(data) if eof else len(data) - len(pending)
        return {
            'text': text,
            'offset': start + consumed,
            'eof': eof,
        }
