"""Serve the unified workspace and only its explicitly registered media on loopback."""
import argparse
import hashlib
import subprocess
import sys
import time
from urllib.request import urlopen, Request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import release_paths as paths23
import re
import sqlite3
from urllib.parse import parse_qs, urlsplit

from history_page import DEFAULT_OUTPUT, HistoryConflict, change_record, manual_entry, recheck_batch
from workspace_searches import PLATFORMS, WorkspaceSearches
from workspace_tasks import RequestError


def handler_for(directory):
    directory = Path(directory).resolve()
    collectors = {}
    if os.name == 'posix':
        from bilibili_tasks import BilibiliTasks
        from youtube_tasks import YoutubeTasks
        for task_class in (YoutubeTasks, BilibiliTasks):
            tasks = task_class.for_workspace(directory)
            if tasks is not None:
                collectors[tasks.platform] = tasks
    searches = WorkspaceSearches(directory.parent / 'web_searches', collectors)
    auto = links = None
    download_sources = list(collectors.values())
    if os.name == 'posix' and directory == paths23.HISTORY:
        from youtube_auto import AutoService
        from link_tasks import LinkSearches, EXTERNAL
        def usable(name):
            if not paths23.enabled(name):
                return False
            if name == 'greenvideo':
                return paths23.browser_ready()
            if name == 'wanyi':
                return paths23.executable(paths23.WANYI)
            return True
        external = [name for name in EXTERNAL if usable(name)]
        links = LinkSearches(directory.parent / 'link_tasks', collectors, external)
        download_sources.extend(links.collectors.values())
        auto = AutoService(tuple(collectors))

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path in ('/api/links', '/api/links/download') and links:
                submit = links.submit_search if self.path == '/api/links' else links.submit_download
                return self.send_task_request('链接下载', submit=submit)
            if self.path in ('/api/auto', '/api/youtube/auto') and auto:
                return self.send_task_request('自动采集', submit=auto.submit)
            if self.path in ('/api/searches', '/api/searches/download'):
                submit = searches.submit_search if self.path == '/api/searches' else searches.submit_download
                if not collectors:
                    return self.send_json({'message': '当前工作台未启用检索。'}, 404)
                return self.send_task_request('平台', submit=submit)
            task = re.fullmatch(r'/api/(youtube|bilibili)/(search|download)', self.path)
            if task:
                return self.send_tasks(*task.groups())
            route = re.fullmatch(r'/api/history/([0-9a-f]{16})/(edit|delete|restore)', self.path)
            check = re.fullmatch(r'/api/batches/([0-9a-f]{64})/check', self.path)
            if self.path != '/api/history' and not route and not check:
                return self.send_error(404)
            host = f'127.0.0.1:{self.server.server_port}'
            if self.headers.get('Host') != host or self.headers.get('Origin') != 'http://' + host:
                return self.send_error(403)
            if self.headers.get_content_type() != 'application/json':
                return self.send_error(415)
            try:
                size = int(self.headers.get('Content-Length', '0'))
                if not 0 < size <= 1048576:
                    return self.send_error(413)
                data = json.loads(self.rfile.read(size))
                if check:
                    batch = recheck_batch(directory, check[1])
                    body = json.dumps(batch, ensure_ascii=False).encode()
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json; charset=utf-8')
                    self.send_header('Cache-Control', 'no-store')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if route:
                    change_record(directory, *route.groups(), data)
                else:
                    manual_entry(directory, data)
            except LookupError:
                return self.send_error(404)
            except HistoryConflict as conflict:
                body = str(conflict).encode('utf-8')
                self.send_response(409)
                self.send_header('Content-Type', 'text/plain; charset=utf-8')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            except (ValueError, UnicodeError):
                return self.send_error(400)
            except Exception:
                self.log_error('History write failed')
                return self.send_error(500)
            self.send_response(204)
            self.end_headers()

        def do_HEAD(self):
            self.send_asset(head=True)

        def do_GET(self):
            self.send_asset()

        def send_tasks(self, platform, operation, head=False):
            tasks = collectors.get(platform)
            label = PLATFORMS[platform]
            if tasks is None:
                return self.send_json({'message': f'当前工作台未启用 {label} 检索。'}, 404, head)

            def snapshot(params):
                sources = collectors.values() if params.get('downloads') == ['all'] else None
                return tasks.snapshot(params.get('search_id', [None])[0], sources)

            submit = tasks.submit_search if operation == 'search' else tasks.submit_download
            return self.send_task_request(label, submit=submit, snapshot=snapshot, head=head)

        def send_task_request(self, label, *, submit=None, snapshot=None, head=False):
            host = f'127.0.0.1:{self.server.server_port}'
            submitting = self.command == 'POST'
            if (self.headers.get('Host') != host or
                    (submitting and self.headers.get('Origin') != 'http://' + host)):
                return self.send_error(403)
            try:
                if submitting:
                    if self.headers.get_content_type() != 'application/json':
                        return self.send_error(415)
                    size = int(self.headers.get('Content-Length', '0'))
                    limit = 262144 if self.path in ('/api/links', '/api/links/download') else 8192
                    if not 0 < size <= limit:
                        return self.send_error(413)
                    data = json.loads(self.rfile.read(size))
                    if not isinstance(data, dict):
                        raise RequestError('任务参数应为对象。')
                    return self.send_json(submit(data), 202)
                params = parse_qs(urlsplit(self.path).query)
                return self.send_json(snapshot(params), head=head)
            except RequestError as exc:
                return self.send_json({'message': str(exc)}, 400, head)
            except LookupError as exc:
                return self.send_json({'message': str(exc)}, 404, head)
            except (ValueError, UnicodeError):
                return self.send_json({'message': '任务参数无效。'}, 400, head)
            except (OSError, RuntimeError, sqlite3.Error):
                self.log_error('%s task request failed', label)
                return self.send_json({'message': f'服务器暂时无法处理 {label} 任务。'}, 500, head)

        def send_json(self, data, status=200, head=False):
            body = json.dumps(data, ensure_ascii=False).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            if not head:
                self.wfile.write(body)

        def send_catalog(self, head, include_batches=False):
            if self.headers.get('Host') != f'127.0.0.1:{self.server.server_port}':
                return self.send_error(403)
            try:
                with (directory / 'history.json').open('rb') as snapshot:
                    stat = os.fstat(snapshot.fileno())
                    tag = f'"{stat.st_ino:x}-{stat.st_mtime_ns:x}-{stat.st_size:x}"'
                    if self.headers.get('If-None-Match') == tag:
                        self.send_response(304)
                        self.send_header('ETag', tag)
                        self.end_headers()
                        return
                    catalog = json.load(snapshot)
            except (ValueError, OSError):
                return self.send_error(503)
            public = {key: catalog[key] for key in ('records', 'source_name', 'imported_at')}
            if include_batches:
                public['batches'] = catalog.get('batches', [])
            body = json.dumps(public, ensure_ascii=False).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('ETag', tag)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            if not head:
                self.wfile.write(body)

        def send_asset(self, head=False):
            route = urlsplit(self.path).path
            if route in ('/api/auto', '/api/youtube/auto') and auto:
                return self.send_task_request('自动采集', snapshot=auto.state, head=head)
            if route == '/api/searches' or (route == '/api/links' and links):
                service = links if route == '/api/links' else searches
                def snapshot(params):
                    return service.snapshot(params.get('search_id', [None])[0], download_sources)
                return self.send_task_request('平台', snapshot=snapshot, head=head)
            task = re.fullmatch(r'/api/(youtube|bilibili)/tasks', route)
            if task:
                return self.send_tasks(task[1], 'tasks', head)
            if route in ('/api/history/records', '/api/workspace'):
                return self.send_catalog(head, include_batches=route == '/api/workspace')
            path = None
            report = re.fullmatch(r'/batches/([0-9a-f]{64})/(results\.csv|run_report\.json)', route)
            if route in ('/', '/index.html'):
                path = directory / 'index.html'
            elif report:
                if self.headers.get('Host') != f'127.0.0.1:{self.server.server_port}':
                    return self.send_error(403)
                payload = json.loads((directory / 'history.json').read_text(encoding='utf-8'))
                batch = next((b for b in payload['batches'] if b.get('token') == report[1]), None)
                if batch:
                    root = Path(batch['id']).resolve()
                    candidate = (root / report[2]).resolve()
                    if candidate.parent == root:
                        path = candidate
            elif re.fullmatch(r'/media/[a-f0-9]{64}', route):
                try:
                    payload = json.loads((directory / 'history.json').read_text(encoding='utf-8'))
                    for batch in payload.get('batches', []):
                        for item in batch['items']:
                            for media in item.get('media', []):
                                if media['media_id'] == route.split('/')[-1] and media.get('exists'):
                                    candidate = Path(media['path'])
                                    if candidate.suffix.lower() in ('.mp4', '.webm', '.mkv', '.mov', '.flv', '.m4v'):
                                        path = candidate
                except (OSError, ValueError, KeyError):
                    pass
            if path is None or not path.is_file():
                self.send_error(404)
                return
            try:
                with path.open('rb') as handle:
                    size = path.stat().st_size
                    start, end = 0, size - 1
                    request_range = self.headers.get('Range')
                    if request_range:
                        match = re.fullmatch(r'bytes=(\d*)-(\d*)', request_range)
                        if not match or not any(match.groups()):
                            self.send_error(416)
                            return
                        left, right = match.groups()
                        if left:
                            start = int(left)
                            end = min(int(right), end) if right else end
                        else:
                            start = max(0, size - int(right))
                        if start >= size or end < start:
                            self.send_response(416)
                            self.send_header('Content-Range', f'bytes */{size}')
                            self.end_headers()
                            return
                    self.send_response(206 if request_range else 200)
                    mime = mimetypes.guess_type(path.name)[0] or 'application/octet-stream'
                    if report:
                        mime = 'application/json; charset=utf-8'
                        if report[2] == 'results.csv':
                            mime = 'text/csv; charset=utf-8'
                            self.send_header('Content-Disposition', 'attachment; filename="results.csv"')
                    self.send_header('Content-Type', mime)
                    self.send_header('Content-Length', str(max(0, end - start + 1)))
                    self.send_header('Accept-Ranges', 'bytes')
                    self.send_header('X-Workspace', workspace_id(directory))
                    self.send_header('Cache-Control', 'no-cache')
                    self.send_header('X-Content-Type-Options', 'nosniff')
                    if request_range:
                        self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
                    self.end_headers()
                    if not head:
                        handle.seek(start)
                        remaining = end - start + 1
                        while remaining > 0:
                            chunk = handle.read(min(65536, remaining))
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass

    return Handler


def workspace_id(directory):
    return hashlib.sha256(str(Path(directory).resolve()).encode()).hexdigest()


def serve_url(directory, port=paths23.PORT):
    url = f'http://127.0.0.1:{port}/'
    def ready():
        try:
            with urlopen(Request(url, method='HEAD'), timeout=1) as response:
                return response.headers.get('X-Workspace') == workspace_id(directory)
        except OSError:
            return False
    if not ready():
        process = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), '--directory',
                                    str(directory), '--port', str(port)], stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        for _ in range(40):
            if ready():
                return url
            if process.poll() is not None:
                break
            time.sleep(0.1)
        raise OSError(f'Cannot open workspace on port {port}')
    return url


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory', type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument('--port', type=int, default=paths23.PORT)
    args = parser.parse_args()
    if args.port == 18765 or args.directory.resolve() != paths23.HISTORY:
        parser.error('请使用独立的端口和副本数据目录')
    print(f'Unified workspace: http://127.0.0.1:{args.port}/', flush=True)
    ThreadingHTTPServer(('127.0.0.1', args.port), handler_for(args.directory)).serve_forever()
