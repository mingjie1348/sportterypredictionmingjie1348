"""webapp.server — 本地 Web 控制台 HTTP 服务 (纯标准库)

启动:
    python web.py                      # 默认 http://127.0.0.1:8765
    python web.py --port 9000 --open
    python web.py --host 0.0.0.0 --token my-secret   # 局域网访问 (需口令)

环境变量:
    SPORTTERY_WEB_TOKEN    未显式 --token 时的口令
    SPORTTERY_WORKSPACE    工作目录 (缺省=仓库根)
    SPORTTERY_WEB_LOG_LEVEL 日志级别 (缺省 INFO, 输出 JSON 行到 stderr)
"""
import argparse
import json
import logging
import mimetypes
import os
import re
import sys
import threading
import time
import uuid
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from webapp import actions, store  # noqa: E402
from webapp.jobs import JobError, JobLimitError, JobManager  # noqa: E402
from webapp.scheduler import Scheduler, SchedulerError  # noqa: E402
from storage.health import run_health  # noqa: E402

MAX_BODY = 1_000_000
COOKIE_NAME = 'st_web_token'
READINESS_CACHE_SECONDS = 30
REQUEST_ID_PATTERN = re.compile(r'[A-Za-z0-9._-]{1,64}')
ERROR_CODES = {
    400: 'bad_request',
    401: 'authentication_required',
    403: 'forbidden',
    404: 'not_found',
    409: 'conflict',
    429: 'too_many_requests',
    500: 'internal_error',
}
LOGGER = logging.getLogger('webapp.server')
LOOPBACK_HOSTS = frozenset({'127.0.0.1', 'localhost', '::1'})


def _parse_authority(value, default_port=80):
    if not value or any(char.isspace() or char in '/\\@?#' for char in value):
        return None
    try:
        parsed = urlsplit('//' + value)
        hostname = parsed.hostname
        port = parsed.port if parsed.port is not None else default_port
    except ValueError:
        return None
    if not hostname or parsed.username or parsed.password:
        return None
    return hostname.rstrip('.').lower(), port


class JsonLogFormatter(logging.Formatter):
    fields = ('request_id', 'method', 'route', 'status', 'duration_ms', 'error_code')

    def format(self, record):
        payload = {
            'timestamp': datetime.fromtimestamp(record.created, timezone.utc).isoformat(
                timespec='milliseconds'),
            'level': record.levelname,
            'logger': record.name,
            'message': record.getMessage(),
        }
        for field in self.fields:
            if hasattr(record, field):
                payload[field] = getattr(record, field)
        if record.exc_info:
            payload['exception'] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, separators=(',', ':'))


def configure_logging():
    level_name = os.environ.get('SPORTTERY_WEB_LOG_LEVEL', 'INFO').upper()
    level = getattr(logging, level_name, None)
    if not isinstance(level, int):
        level = logging.INFO
    LOGGER.setLevel(level)
    if not LOGGER.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(JsonLogFormatter())
        LOGGER.addHandler(handler)
        LOGGER.propagate = False


class App:
    def __init__(self, root, token='', allowed_hosts=None, allow_any_host=False):
        self.root = Path(root).resolve()
        self.token = (token or '').strip()
        if allow_any_host and not self.token:
            raise ValueError('非本机监听必须设置访问口令')
        names = LOOPBACK_HOSTS if allowed_hosts is None else allowed_hosts
        self.allowed_hosts = frozenset(name.rstrip('.').lower() for name in names)
        self.allow_any_host = allow_any_host
        self.jobs = JobManager(self.root)
        self.scheduler = Scheduler(self.root, self.jobs)
        self.scheduler.start()
        self.version = store.engine_version()
        self._readiness_lock = threading.Lock()
        self._readiness_cache = None
        self._readiness_checked_at = None

    def overview(self):
        return store.overview(self.version, {
            'running': self.jobs.running_count(),
            'total': len(self.jobs.list(500)),
        })

    def readiness(self):
        now = time.monotonic()
        with self._readiness_lock:
            if (self._readiness_cache is not None and self._readiness_checked_at is not None
                    and now - self._readiness_checked_at < READINESS_CACHE_SECONDS):
                return self._readiness_cache
            report = run_health(self.root)
            report['ready'] = report['overall'] != 'fail'
            self._readiness_cache = report
            self._readiness_checked_at = time.monotonic()
            return report

    def shutdown(self):
        try:
            self.scheduler.shutdown()
        finally:
            try:
                self.jobs.stop_all()
            finally:
                self.jobs.close()


def _handler_factory(app):
    class Handler(BaseHTTPRequestHandler):
        server_version = 'SportteryWeb/1.0'
        protocol_version = 'HTTP/1.1'

        # ---- 基础响应 ----
        def log_message(self, fmt, *args):
            return

        def send_response(self, code, message=None):
            self._response_status = code
            super().send_response(code, message)
            if getattr(self, '_request_id', None):
                self.send_header('X-Request-ID', self._request_id)

        def handle_one_request(self):
            self._request_started = time.monotonic()
            self._request_id = uuid.uuid4().hex
            self._response_status = None
            self._error_code = None
            try:
                super().handle_one_request()
            finally:
                LOGGER.info('request_completed', extra=self._log_fields())

        def parse_request(self):
            parsed = super().parse_request()
            if parsed:
                self._request_id = self._new_request_id()
            return parsed

        def _url_parts(self):
            try:
                return urlsplit(getattr(self, 'path', '') or '')
            except ValueError:
                return urlsplit('')

        def _new_request_id(self):
            candidate = (self.headers.get('X-Request-ID') or '').strip()
            query = parse_qs(self._url_parts().query)
            secrets = {
                app.token,
                self.headers.get('X-Web-Token') or '',
                self._cookie_token(),
                (query.get('token') or [''])[0],
            }
            if candidate and REQUEST_ID_PATTERN.fullmatch(candidate) and candidate not in secrets:
                return candidate
            return uuid.uuid4().hex

        def _route_template(self):
            path = unquote(self._url_parts().path)
            if path in ('/', '/index.html'):
                return '/'
            if path.startswith('/static/'):
                return '/static/{name}'
            if path in {
                '/api/health', '/api/readiness', '/api/overview', '/api/actions',
                '/api/jobs', '/api/predictions', '/api/prediction', '/api/outputs',
                '/api/db', '/api/datafiles', '/api/datafile', '/download', '/view',
                '/api/scheduler', '/api/scheduler/config', '/api/scheduler/runs',
                '/api/scheduler/run', '/api/scheduler/stop',
            }:
                return path
            if path.startswith('/api/jobs/'):
                rest = path[len('/api/jobs/'):].strip('/')
                if rest.endswith('/log'):
                    return '/api/jobs/{id}/log'
                if rest.endswith('/stop'):
                    return '/api/jobs/{id}/stop'
                if rest and '/' not in rest:
                    return '/api/jobs/{id}'
            return '/unmatched'

        def _log_fields(self):
            return {
                'request_id': getattr(self, '_request_id', None),
                'method': getattr(self, 'command', None),
                'route': self._route_template(),
                'status': getattr(self, '_response_status', None),
                'duration_ms': round((time.monotonic() - getattr(
                    self, '_request_started', time.monotonic())) * 1000, 3),
                'error_code': getattr(self, '_error_code', None),
            }

        def _headers(self, status, content_type, length, extra=None):
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(length))
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('X-Frame-Options', 'DENY')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('Cache-Control', 'no-store')
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()

        def _json(self, payload, status=200, extra=None):
            data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
            self._headers(status, 'application/json; charset=utf-8', len(data), extra)
            if self.command != 'HEAD':
                self.wfile.write(data)

        def _text(self, text, status=200, content_type='text/plain; charset=utf-8', extra=None):
            data = text.encode('utf-8')
            self._headers(status, content_type, len(data), extra)
            if self.command != 'HEAD':
                self.wfile.write(data)

        def _error(self, status, message, code=None):
            self._error_code = code or ERROR_CODES.get(status, 'http_error')
            self._json({
                'error': message,
                'code': self._error_code,
                'request_id': self._request_id,
            }, status=status)

        # ---- 鉴权 ----
        def _cookie_token(self):
            raw = self.headers.get('Cookie') or ''
            for part in raw.split(';'):
                if '=' not in part:
                    continue
                key, value = part.split('=', 1)
                if key.strip() == COOKIE_NAME:
                    return value.strip()
            return ''

        def _authorized(self):
            if not app.token:
                return True
            supplied = (self.headers.get('X-Web-Token') or self._cookie_token() or '').strip()
            return supplied == app.token

        # ---- 请求解析 ----
        def _split(self):
            parts = urlsplit(self.path)
            path = unquote(parts.path)
            query = parse_qs(parts.query)
            return path, query

        def _body(self):
            ctype = (self.headers.get('Content-Type') or '').split(';')[0].strip().lower()
            if ctype != 'application/json':
                raise ValueError('Content-Type 必须为 application/json')
            try:
                length = int(self.headers.get('Content-Length') or 0)
            except ValueError:
                raise ValueError('Content-Length 不合法')
            if length > MAX_BODY:
                raise ValueError('请求体过大')
            raw = self.rfile.read(length) if length else b''
            if not raw:
                return {}
            try:
                payload = json.loads(raw.decode('utf-8'))
            except (UnicodeDecodeError, ValueError):
                raise ValueError('请求体必须是 UTF-8 JSON')
            if not isinstance(payload, dict):
                raise ValueError('请求体必须是 JSON 对象')
            return payload

        def _host_allowed(self):
            values = self.headers.get_all('Host') or []
            if len(values) != 1:
                return False
            authority = _parse_authority(values[0])
            if authority is None:
                return False
            return app.allow_any_host or authority[0] in app.allowed_hosts

        def _same_origin(self):
            origins = self.headers.get_all('Origin') or []
            if not origins:
                return True
            if len(origins) != 1 or not self._host_allowed():
                return False
            try:
                origin = urlsplit(origins[0])
            except ValueError:
                return False
            if (origin.scheme != 'http' or origin.path not in ('', '/')
                    or origin.query or origin.fragment):
                return False
            origin_authority = _parse_authority(origin.netloc)
            host_values = self.headers.get_all('Host') or []
            host_authority = _parse_authority(host_values[0]) if len(host_values) == 1 else None
            return origin_authority is not None and origin_authority == host_authority

        # ---- GET ----
        def do_GET(self):
            try:
                if not self._host_allowed():
                    self._error(403, '拒绝不受信任的 Host 请求', 'host_rejected')
                    return
                parts = urlsplit(self.path)
                path = unquote(parts.path)
                query = parse_qs(parts.query)
                if app.token and not self._authorized():
                    supplied = (query.get('token') or [''])[0].strip()
                    if supplied == app.token:
                        clean_query = urlencode(
                            [(key, value) for key, values in query.items()
                             if key != 'token' for value in values])
                        target = parts.path or '/'
                        decoded_target = unquote(target)
                        if (not target.startswith('/') or target.startswith('//')
                                or '\\' in target or decoded_target.startswith('//')
                                or decoded_target.startswith('/\\')):
                            target = '/'
                        if clean_query:
                            target += '?' + clean_query
                        cookie = f'{COOKIE_NAME}={app.token}; Path=/; HttpOnly; SameSite=Lax'
                        self._headers(302, 'text/plain; charset=utf-8', 0,
                                      {'Location': target, 'Set-Cookie': cookie})
                        return
                    self._error(401, '需要访问口令 (在 URL 加 ?token=... 或请求头 X-Web-Token)')
                    return
                if path == '/' or path == '/index.html':
                    return self._static('index.html')
                if path.startswith('/static/'):
                    return self._static(path[len('/static/'):])
                if path == '/api/health':
                    return self._json({'ok': True, 'status': 'live', 'version': app.version,
                                       'auth': bool(app.token)})
                if path == '/api/readiness':
                    report = app.readiness()
                    return self._json(report, status=200 if report['ready'] else 503)
                if path == '/api/overview':
                    return self._json(app.overview())
                if path == '/api/actions':
                    return self._json({'actions': actions.public_actions()})
                if path == '/api/jobs':
                    return self._json({'jobs': app.jobs.list(50),
                                       'running': app.jobs.running_count()})
                if path.startswith('/api/jobs/'):
                    rest = path[len('/api/jobs/'):].strip('/')
                    if rest.endswith('/log'):
                        return self._job_detail(rest[:-len('/log')].strip('/'), query)
                    if rest and '/' not in rest:
                        return self._json({'job': app.jobs.get(rest)})
                    return self._error(404, '未找到')
                if path == '/api/predictions':
                    return self._json({'items': store.list_predictions(50)})
                if path == '/api/prediction':
                    name = (query.get('file') or [''])[0]
                    return self._json({'file': name, 'content': store.prediction_text(name)})
                if path == '/api/outputs':
                    kind = (query.get('kind') or ['pred_pdf'])[0]
                    return self._json({'kind': kind, 'items': store.list_outputs(kind)})
                if path == '/api/db':
                    return self._json(store.db_overview())
                if path == '/api/datafiles':
                    return self._json({'items': store.list_data_files()})
                if path == '/api/scheduler':
                    return self._json(app.scheduler.status())
                if path == '/api/scheduler/config':
                    return self._json(app.scheduler.get_config())
                if path == '/api/scheduler/runs':
                    return self._json({'runs': store.list_scheduler_runs()})
                if path == '/api/datafile':
                    name = (query.get('name') or [''])[0]
                    if not name or '/' in name or '\\' in name or name.startswith('.'):
                        raise PermissionError('文件名不合法')
                    return self._json({'name': name,
                                       'content': store.artifact_text(f'predictions/{name}')})
                if path == '/download':
                    return self._file(query, inline=False)
                if path == '/view':
                    return self._file(query, inline=True)
                return self._error(404, '未找到')
            except PermissionError as exc:
                self._error(403, str(exc))
            except FileNotFoundError as exc:
                self._error(404, str(exc))
            except JobError as exc:
                self._error(404, str(exc))
            except KeyError as exc:
                self._error(400, f'参数不合法: {exc}')
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception:
                self._error_code = 'internal_error'
                self._response_status = 500
                LOGGER.exception('request_failed', extra=self._log_fields())
                self._error(500, '服务器内部错误')

        def _job_detail(self, job_id, query):
            job_id = job_id.strip('/')
            job = app.jobs.get(job_id)
            offset = (query.get('offset') or ['0'])[0]
            log = app.jobs.log(job_id, offset)
            return self._json({'job': job, 'log': log})

        def _static(self, name):
            base = store.STATIC_DIR.resolve()
            candidate = (base / name).resolve()
            if base not in candidate.parents or not candidate.is_file():
                return self._error(404, '静态文件不存在')
            data = candidate.read_bytes()
            ctype = mimetypes.guess_type(str(candidate))[0] or 'application/octet-stream'
            if ctype.startswith('text/') or ctype in ('application/javascript',):
                ctype += '; charset=utf-8'
            extra = {}
            if ctype.startswith('text/html'):
                extra['Content-Security-Policy'] = (
                    "default-src 'self'; img-src 'self' data:; "
                    "style-src 'self'; script-src 'self'; connect-src 'self'")
            self._headers(200, ctype, len(data), extra)
            if self.command != 'HEAD':
                self.wfile.write(data)

        def _file(self, query, inline):
            rel = (query.get('path') or [''])[0].lstrip('/')
            path = store.resolve_artifact(rel)
            data = path.read_bytes()
            ctype = mimetypes.guess_type(str(path))[0] or 'application/octet-stream'
            if ctype.startswith('text/'):
                ctype += '; charset=utf-8'
            disposition = 'inline' if inline else 'attachment'
            extra = {'Content-Disposition':
                     f"{disposition}; filename*=UTF-8''{quote(path.name)}"}
            self._headers(200, ctype, len(data), extra)
            if self.command != 'HEAD':
                self.wfile.write(data)

        # ---- POST ----
        def do_POST(self):
            try:
                if not self._host_allowed():
                    self._error(403, '拒绝不受信任的 Host 请求', 'host_rejected')
                    return
                if not self._authorized():
                    self._error(401, '需要访问口令')
                    return
                if not self._same_origin():
                    self._error(403, '拒绝跨站请求', 'origin_rejected')
                    return
                if (self.headers.get('X-Requested-With') or '') != 'XMLHttpRequest':
                    self._error(403, '缺少 X-Requested-With 头 (仅页面脚本可调用)',
                                'ajax_header_required')
                    return
                path, _query = self._split()
                if path == '/api/jobs':
                    payload = self._body()
                    action = payload.get('action')
                    params = payload.get('params') or {}
                    if not isinstance(action, str):
                        raise actions.ValidationError('缺少 action')
                    job = app.jobs.start(action, params)
                    return self._json({'job': job}, status=201)
                if path.startswith('/api/jobs/') and path.endswith('/stop'):
                    job_id = path[len('/api/jobs/'):-len('/stop')].strip('/')
                    app.jobs.stop(job_id)
                    return self._json({'job': app.jobs.get(job_id)})
                if path == '/api/db/backup':
                    result = store.backup_database()
                    if not result:
                        return self._error(409, '备份未执行 (库不存在或备份已关闭)',
                                   'backup_unavailable')
                    return self._json({'backup': result})
                if path == '/api/scheduler/config':
                    payload = self._body()
                    return self._json(app.scheduler.update_config(payload))
                if path == '/api/scheduler/run':
                    payload = self._body()
                    return self._json(app.scheduler.run_now(
                        task_id=payload.get('task_id'), stage=payload.get('stage'),
                        dry_run=payload.get('dry_run')), status=201)
                if path == '/api/scheduler/stop':
                    return self._json(app.scheduler.stop())
                return self._error(404, '未找到')
            except actions.ValidationError as exc:
                self._error(400, str(exc))
            except SchedulerError as exc:
                self._error(409, str(exc))
            except JobLimitError as exc:
                self._error(429, str(exc))
            except JobError as exc:
                self._error(409, str(exc))
            except (ValueError, PermissionError) as exc:
                self._error(400, str(exc))
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception:
                self._error_code = 'internal_error'
                self._response_status = 500
                LOGGER.exception('request_failed', extra=self._log_fields())
                self._error(500, '服务器内部错误')

        def do_HEAD(self):
            self.do_GET()

    return Handler


def main(argv=None):
    configure_logging()
    parser = argparse.ArgumentParser(description='竞彩预测系统 Web 控制台')
    parser.add_argument('--host', default='127.0.0.1',
                        help='监听地址 (默认 127.0.0.1; 局域网用 0.0.0.0)')
    parser.add_argument('--port', type=int, default=8765, help='端口 (默认 8765)')
    parser.add_argument('--token', default=os.environ.get('SPORTTERY_WEB_TOKEN', ''),
                        help='访问口令 (设置后 API/页面需携带)')
    parser.add_argument('--allowed-host', action='append', default=[],
                        help='额外允许的 Host 主机名或 IP (可重复)')
    parser.add_argument('--open', action='store_true', help='启动后自动打开浏览器')
    args = parser.parse_args(argv)

    token = (args.token or '').strip()
    if args.host not in LOOPBACK_HOSTS and not token:
        parser.error('监听非本机地址必须设置 --token 或 SPORTTERY_WEB_TOKEN')
    allowed_hosts = set(LOOPBACK_HOSTS)
    if args.host not in ('0.0.0.0', '::'):
        allowed_hosts.add(args.host.strip('[]').rstrip('.').lower())
    for value in args.allowed_host:
        authority = _parse_authority(value)
        if authority is None:
            parser.error(f'--allowed-host 不合法: {value}')
        allowed_hosts.add(authority[0])

    root = store.ROOT
    app = App(root, token, allowed_hosts, allow_any_host=args.host in ('0.0.0.0', '::'))
    handler = _handler_factory(app)
    server = ThreadingHTTPServer((args.host, args.port), handler)
    server.daemon_threads = True
    url = f'http://{"127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host}:{args.port}/'
    print('=' * 62)
    print(f' 竞彩预测系统 · Web 控制台  {app.version}')
    print(f' 工作目录: {app.root}')
    print(f' 访问地址: {url}')
    if app.token:
        print(' 已启用访问口令 (首次打开可在地址后加 ?token=...)')
    print(' Ctrl+C 停止服务')
    print('=' * 62)
    if args.open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print('\n  已停止')
    finally:
        app.shutdown()
        server.server_close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
