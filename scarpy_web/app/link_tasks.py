"""Direct links in manual mode. Only canonical, server-resolved videos may be queued."""
from __future__ import annotations

from argparse import Namespace
from datetime import datetime, timezone
import hashlib
import json
import tempfile
from functools import partial
from contextlib import ExitStack, nullcontext
import os
from pathlib import Path
import release_paths as paths23
import re
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit

from batch_contract import write_json_atomic
from history_page import normalize_name, update_batch
from result_page import generate
from task_config import effective_config
from url_precheck import normalize_url
from workspace_searches import WorkspaceSearches
from workspace_tasks import (ACTIVE, JOB_ID, RequestError, WorkspaceTasks, read_json,
                             read_optional_json, run_task, save_task)
from youtube_auto import ROOT, DATA, BVID, history_names, video_url
from youtube_runtime import RUNTIME, SESSION, web_environment, error_type
import green_video as green
import direct_media
import bugpk
import wanyi_resolver as wanyi

LINKS = DATA / 'link_tasks'
LIMIT = 200
SELECTABLE = {'passed', 'selectable', 'gv_ready', 'direct_ready', 'bp_ready', 'wy_ready'}
EXTERNAL = ('greenvideo', 'bugpk', 'wanyi', 'direct')
TRANSIENT = {'timeout', 'failed_metadata', 'download_failed'}
CODES = {'login_required', 'check_limited', 'skipped_resolution', 'runtime_error',
         'failed_metadata', 'skipped_fps', 'passed', 'proxy_error', 'invalid_part'}


def inputs(text):
    if not isinstance(text, str) or not text.strip():
        raise RequestError('请粘贴视频链接，每行一条。')
    groups = {}
    for line, raw in enumerate(text.splitlines(), 1):
        raw = raw.strip()
        if not raw:
            continue
        try:
            parsed = urlsplit(raw)
            if (len(raw) > 4096 or any(c.isspace() for c in raw) or '@' in parsed.netloc
                    or parsed.port is not None or ';' in parsed.path):
                raise ValueError
            site, url = normalize_url(raw)
            query = parse_qs(parsed.query, keep_blank_values=True)
            if site == 'bilibili':
                parts = query.get('p', [])
                if parts and (len(parts) != 1 or not re.fullmatch(r'[1-9][0-9]{0,5}', parts[0])):
                    raise ValueError
                if not BVID.fullmatch(urlsplit(url).path.split('/')[-1]):
                    raise ValueError
            elif len(query.get('v', [])) > 1:
                raise ValueError
        except ValueError:
            raise RequestError(f'第 {line} 行无法识别，请使用 YouTube 单视频链接或 B 站完整 BV 链接，分 P 请写 ?p=数字。') from None
        groups.setdefault(site, {})[url] = None
    if not groups or sum(map(len, groups.values())) > LIMIT:
        raise RequestError(f'每次可提交 1 至 {LIMIT} 条不同的视频链接。')
    return {site: {'urls': list(urls)} for site, urls in groups.items()}


class LinkSearches(WorkspaceSearches):
    def __init__(self, directory, platforms, providers=EXTERNAL):
        self.providers = tuple(providers)
        self.native = bool(platforms)
        super().__init__(directory / 'groups', {s: LinkTasks(directory / s) for s in (*platforms, *self.providers)})

    def snapshot(self, search_id=None, download_sources=None):
        state = super().snapshot(search_id, download_sources)
        for site in self.providers:
            state['available_platforms'].remove(site)
        state['available_providers'] = (['native'] if self.native else []) + list(self.providers)
        return state

    def submit_search(self, data):
        provider = data.get('provider', 'native')
        if provider not in ('native', *EXTERNAL):
            raise RequestError('请选择有效的解析渠道。')
        if provider == 'wanyi':
            per_site = wanyi.inputs(data.get('urls'), LIMIT)
        elif provider == 'bugpk':
            per_site = bugpk.inputs(data.get('urls'), LIMIT)
        elif provider == 'direct':
            per_site = direct_media.inputs(data.get('urls'), data.get('title',''), LIMIT)
        else:
            per_site = green.inputs(data.get('urls'), LIMIT) if provider == 'greenvideo' else inputs(data.get('urls'))
        height, force, start = data.get('min_height', 0), data.get('force', False), data.get('start', False)
        if (type(height) is not int or height not in (0, 720, 1080)
                or type(force) is not bool or type(start) is not bool):
            raise RequestError('链接下载参数无效。')
        if per_site.keys() - self.collectors.keys():
            raise RequestError('当前工作台未启用所需平台。')
        options = dict(keyword='链接下载', provider=provider, min_duration=0, min_height=height,
                       max_results=sum(len(o['urls']) for o in per_site.values()), force=force, start=start)
        return self.launch(list(per_site), options, per_site)

    @staticmethod
    def _summary(record, sources):
        view = WorkspaceSearches._summary(record, sources)
        return {**view, 'force': record['force'], 'start': record['start'], 'provider':record.get('provider', 'native')}


def batch_path(task):
    name = datetime.fromtimestamp(task['created_at'], timezone.utc).strftime('batch_%Y%m%d_%H%M%S_links_')
    return DATA / 'batches' / task['id'] / (name + task['id'][:16])


class LinkTasks(WorkspaceTasks):
    worker_path = Path(__file__).resolve()

    def __init__(self, directory):
        super().__init__(directory)
        self.platform = directory.name
        self.previews = {}

    def create(self, kind, *, job_id=None, addresses=None, **fields):
        if not addresses:
            return super().create(kind, job_id=job_id, **fields)
        # Do not persist signed URLs in task JSON, command lines or reports.
        if kind == 'search' and not fields.get('start'):
            with self.lock:
                now = time.monotonic()
                self.previews = {k:v for k,v in self.previews.items() if v[0] > now}
                if len(self.previews) >= 24:
                    self.previews.pop(next(iter(self.previews)))
                self.previews[job_id] = (now + 1800, addresses)
        with tempfile.TemporaryFile(dir='/dev/shm') as stream:
            stream.write(json.dumps(addresses).encode())
            stream.seek(0)
            return super().create(kind, job_id=job_id, worker_input=stream, **fields)

    def enqueue(self, task, rows, addresses=None):
        items = [dict(id=r['id'], title=r['title'], status='queued') for r in rows]
        if self.platform in EXTERNAL:
            for item, candidate in zip(items, rows):
                item.update(source=candidate['source'], provider=self.platform, url=candidate.get('url',''))
        if self.platform in ('direct', 'wanyi') and addresses is None:
            expires, addresses = self.previews.get(task['id'], (0, {}))
            if expires <= time.monotonic() or any(r['id'] not in addresses for r in rows):
                self.previews.pop(task['id'], None)
                if self.platform == 'wanyi':
                    raise RequestError('Wanyi 预览已过期，请重新粘贴完整分享链接并解析。')
                raise RequestError('直链预览已过期，请重新粘贴并检测。')
        tickets = {r['id']: addresses[r['id']] for r in rows if addresses and r['id'] in addresses}
        title = items[0]['title']
        if len(title) > 22:
            title = title[:21] + '…'
        if len(items) > 1:
            title += f' 等 {len(items)} 项'
        return self.create('download', search_id=task['id'], addresses=tickets, candidate_ids=[r['id'] for r in rows],
                           keyword='链接下载 · ' + title, count=len(items), items=items,
                           min_height=task['min_height'], force=task['force'])

    def submit_download(self, data):
        key, ids = data.get('search_id'), data.get('candidate_ids')
        if (not isinstance(key, str) or not JOB_ID.fullmatch(key) or not isinstance(ids, list) or not ids
                or any(not isinstance(i, str) for i in ids) or len(set(ids)) != len(ids)):
            raise RequestError('请勾选要下载的视频或分 P。')
        with self.lock:
            task = self.search_snapshot(key)
            wanted = set(ids)
            rows = [r for r in task.get('candidates', []) if r['id'] in wanted and r['action'] in SELECTABLE]
            if task['status'] != 'completed' or len(rows) != len(ids):
                raise RequestError('仅可提交本次解析中尚未下载的可选项。')
            job = self.enqueue(task, rows)
            for r in rows:
                r['action'] = 'submitted'
            if self.platform in ('direct', 'wanyi') and key in self.previews:
                remaining = self.previews[key][1]
                for ident in ids:
                    remaining.pop(ident, None)
                if not remaining:
                    del self.previews[key]
            if self.platform in EXTERNAL:
                task['message'] = green_summary(task['candidates'])
            save_task(self.directory / 'search' / key / 'task.json', task)
            return job

    def download_snapshot(self, path):
        task = self.load_task(path)
        for row in task['items']:
            if row['status'] not in ('preparing', 'queued'):
                continue
            if task['status'] not in ACTIVE:
                row['status'] = 'stopped'
            elif row['status'] == 'preparing':
                folder = batch_path(task) / self.platform
                if self.platform == 'bilibili':
                    from bilibili_auto import progress
                    state = progress(folder, row['id'])
                else:
                    state = read_optional_json(folder / 'items' / row['id'] / 'progress.json')
                row.update({k: state[k] for k in ('status', 'percent', 'total_bytes', 'downloaded_bytes', 'estimated', 'method', 'message')
                            if k in state})
        return task


class Adapter:
    """Import the isolated YouTube runtime in its worker only, never in the web server."""
    def __init__(self, task):
        self.site = task['platform']
        self.cancel = threading.Event()
        if self.site == 'youtube':
            os.environ.update(web_environment(require_session=False))
            sys.path.insert(0, str(RUNTIME / 'packages'))
            self.cfg = effective_config('youtube', paths23.YOUTUBE_CONFIG,
                                        Namespace(min_duration=0, min_height=task['min_height']))
            self.cfg['quality'].update(preferred_height=0, max_height=None)
            self.cfg['download'].update(use_cookies=False, max_download_retries=1)
            # Use the same private, in-memory session as keyword downloads. A
            # previous warning is advisory and never replaces a fresh check.
            if not SESSION.is_file():
                os.environ.pop('SCARPY_YOUTUBE_WEB', None)
        else:
            self.cfg = dict(min_duration=0, min_height=task['min_height'], direct=True)
        import youtube_queue
        self.worker = youtube_queue
        self.bili = youtube_queue.bili

    def classify(self, code, detail):
        if self.site == 'youtube' and detail:
            if re.search(r'proxyerror|unable to connect to proxy|connection refused|cannot connect to proxy',
                         str(detail), re.I):
                return 'proxy_error'
            return error_type(detail) or code
        return code

    def probe(self, row, folder):
        if self.site == 'youtube':
            result = self.worker.probe(row['id'], self.cfg)
            result['action'] = self.classify(result['action'], result.get('reason'))
            if result['action'] == 'passed' and not result.get('duration_seconds'):
                result['action'] = 'unbounded'
        else:
            result = self.bili.probe(row['id'], row['title'], self.cfg, folder, self.cancel)
        return result

    def transfer(self, row, preview, folder):
        worker = self.bili if self.site == 'bilibili' else self.worker
        result = worker.download(folder, row['id'], preview, self.cfg, self.cancel)
        code = self.classify(result.get('status', 'download_failed'), result.get('error'))
        return code, result

    def message(self, code):
        if code == 'proxy_error':
            return 'YouTube 代理未连接，请检查服务器转发。'
        if self.site == 'bilibili' and code in self.worker.BILI_MESSAGES:
            return self.worker.BILI_MESSAGES[code]
        return self.worker.MESSAGES.get(code, '处理失败，请重新解析。')


def retry(operation):
    for attempt in range(3):
        code, value = operation()
        if code not in TRANSIENT or attempt == 2:
            return code, value
        time.sleep(2 ** attempt)


def metadata(adapter, row, folder):
    def run():
        result = adapter.probe(row, folder)
        return result['action'], result
    return retry(run)


def resolve_bili(urls, adapter, folder):
    requested = {}
    for url in urls:
        target = urlsplit(url)
        part = int(parse_qs(target.query).get('p', ['0'])[0])
        requested.setdefault(target.path.split('/')[-1], set()).add(part)
    for bvid, pages in requested.items():
        def expand():
            parts, code = adapter.bili.expand(bvid, None, folder, adapter.cancel)
            return code, parts
        code, parts = retry(expand)
        if code != 'ok':
            yield dict(id=bvid, title=bvid, url=video_url('bilibili', bvid), action=code)
            continue
        for page, part in enumerate(parts, 1):
            if 0 not in pages and page not in pages:
                continue
            vid = part['video_id']
            yield dict(id=vid, title=part['title'], page=page, url=video_url('bilibili', vid),
                       duration_seconds=part['duration_seconds'],
                       action='selectable' if 0 in pages and len(parts) > 1 else 'probe')
        for page in sorted(p for p in pages if p > len(parts)):
            vid = f'{bvid}_p{page}'
            yield dict(id=vid, title=f'{bvid} · P{page}（共 {len(parts)} P）',
                       url=video_url('bilibili', vid), action='invalid_part')


def green_summary(rows):
    parts = []
    for action, label in [('submitted','已提交'), ('gv_ready','可选'), ('bp_ready','可选'), ('wy_ready','可选'), ('direct_ready','直链可用'), ('history','历史重复')]:
        count = sum(r['action']==action for r in rows)
        if count:
            parts.append(f'{count} 项{label}')
    if any(r['action']=='gv_ready' and r['source']=='bilibili' for r in rows):
        parts.append('B 站仅列出网站返回的视频，请确认后勾选。分 P 请用自有解析')
    messages = {**green.MESSAGES, **bugpk.MESSAGES, **wanyi.MESSAGES}
    for issue in dict.fromkeys(r['action'] for r in rows if r['action'] in messages):
        parts.append(messages[issue])
    return ' · '.join(parts)


def resolve_green(task, folder):
    verified = {}
    known = set() if task['force'] else history_names(include_external=True, verified_links=verified)
    seen, rows, ready = set(), [], []
    addresses = {}
    def prepare(row, page, button):
        key = (normalize_name(row['source']), normalize_name(row['title']))
        if row['source'] == 'bilibili' or key in known or key in seen:
            return
        task['message'] = f'正在准备第 {len(rows)+1} / {len(task["urls"])} 条视频'
        save_task(folder / 'task.json', task)
        addresses[row['id']] = green.obtain(page, button, folder)
    try:
        with ExitStack() as stack:
            browser = None
            for idx, url in enumerate(task['urls'], 1):
                task['message'] = f'正在解析第 {idx} / {len(task["urls"])} 条'
                save_task(folder / 'task.json', task)
                # Reuse the title only for the same verified provider, origin and public link.
                origin = normalize_name(green.platform(url))
                title = verified.get(('greenvideo', origin, url))
                if title and (origin, normalize_name(title)) in known:
                    rows.append(dict(green.candidate(url), title=title, action='history'))
                    continue
                if browser is None:
                    browser = stack.enter_context(green.browser_session(folder))
                row = green.inspect_one(browser, url, prepare if task['start'] else None)
                key = (normalize_name(row['source']), normalize_name(row['title']))
                if row['action'] == 'gv_ready':
                    if key in known:
                        row['action'] = 'history'
                    elif key in seen:
                        row['action'] = 'gv_repeat'
                    elif task['start'] and row['source'] != 'bilibili':
                        ready.append(row)
                    seen.add(key)
                rows.append(row)
                if row['action'] == 'gv_check':
                    ready.clear()
                    rows.extend(dict(green.candidate(rest), action='gv_stopped') for rest in task['urls'][idx:])
                    break
    except Exception:
        return dict(status='failed', message=green.MESSAGES['gv_runtime'])
    if ready:
        LinkTasks(LINKS / 'greenvideo').enqueue(task, ready, addresses=addresses)
        for row in ready:
            row['action'] = 'submitted'
    return dict(status='completed', candidates=rows, message=green_summary(rows))


def resolve_bugpk(task, folder):
    verified = {}
    known = set() if task['force'] else history_names(include_external=True, verified_links=verified)
    previous = bugpk.history_urls(verified)
    seen_urls, seen_names, addresses = set(), set(), {}
    rows, ready = [], []
    next_call = 0
    for idx, url in enumerate(task['urls'], 1):
        task['message'] = f'正在解析抖音视频 {idx} / {len(task["urls"])}'
        save_task(folder / 'task.json', task)
        row = bugpk.candidate(url)
        rows.append(row)
        if url in previous:
            row.update(action='history', title=previous[url])
            continue
        try:
            if next_call > time.monotonic():
                time.sleep(max(0, next_call - time.monotonic()))
            next_call = time.monotonic() + 1
            fields, tracks = bugpk.lookup(url)
            row.update(fields)
            name = normalize_name(row['title'])
            if row['url'] in previous or ('抖音', name) in known:
                row['action'] = 'history'
            elif row['url'] in seen_urls or name in seen_names:
                row['action'] = 'gv_repeat'
            else:
                ticket = bugpk.probe(row, tracks, task['min_height'])
                seen_urls.add(row['url'])
                seen_names.add(name)
                if task['start']:
                    addresses[row['id']] = ticket
                    ready.append(row)
        except green.Problem as exc:
            row['action'] = exc.code
            if exc.code == 'bp_limit':
                rows.extend(dict(bugpk.candidate(s), action='gv_stopped') for s in task['urls'][idx:])
                break
    if ready:
        LinkTasks(LINKS / 'bugpk').enqueue(task, ready, addresses=addresses)
        for row in ready:
            row['action'] = 'submitted'
    return dict(status='completed', candidates=rows, message=green_summary(rows))


def resolve_wanyi(task, folder, addresses):
    verified = {}
    known = set() if task['force'] else history_names(include_external=True, verified_links=verified)
    previous = wanyi.history_urls(verified)
    seen_urls, seen_names, tickets = set(), set(), {}
    rows, ready = [], []
    for idx, item in enumerate(task['urls'], 1):
        row = dict(item)
        rows.append(row)
        task['message'] = f'正在解析{row["source"]}视频 {idx} / {len(task["urls"])}'
        save_task(folder / 'task.json', task)
        if row['url'] in previous:
            row.update(action='history', title=previous[row['url']])
            continue
        try:
            share = addresses.get(row['id'])
            fields, addr = wanyi.lookup(share)
            row.update(fields)
            key = (normalize_name(row['source']), normalize_name(row['title']))
            if row['url'] in previous or key in known:
                row['action'] = 'history'
            elif row['url'] in seen_urls or key in seen_names:
                row['action'] = 'gv_repeat'
            else:
                ticket = wanyi.probe(row, share, addr, task['min_height'])
                seen_urls.add(row['url'])
                seen_names.add(key)
                if task['start']:
                    tickets[row['id']] = ticket
                    ready.append(row)
        except green.Problem as exc:
            row['action'] = exc.code
            if exc.code == 'wy_env':
                rows.extend(dict(s, action='gv_stopped') for s in task['urls'][idx:])
                break
    if ready:
        LinkTasks(LINKS / 'wanyi').enqueue(task, ready, addresses=tickets)
        for row in ready:
            row['action'] = 'submitted'
    return dict(status='completed', candidates=rows, message=green_summary(rows))


def resolve_direct(task, folder, addresses):
    verified = {}
    known = set() if task['force'] else history_names(include_external=True, verified_links=verified)
    rows, ready = [], []
    for i, row in enumerate(task['urls'], 1):
        task['message'] = f'正在检测直链 {i} / {len(task["urls"])}'
        save_task(folder / 'task.json', task)
        origin = normalize_name(row['source'])
        previous = verified.get(('direct', origin, 'direct_' + row['id']))
        if previous or (origin, normalize_name(row['title'])) in known:
            rows.append(dict(row, title=previous or row['title'], action='history'))
            continue
        item = direct_media.probe(row, addresses.get(row['id'], ''))
        rows.append(item)
        if task['start'] and item['action'] == 'direct_ready':
            ready.append(item)
    if ready:
        LinkTasks(LINKS / 'direct').enqueue(task, ready, addresses=addresses)
        for item in ready:
            item['action'] = 'submitted'
    return dict(status='completed', candidates=rows, message=green_summary(rows))


def resolve(task, folder, env, addresses=None):
    if task['platform'] == 'wanyi':
        return resolve_wanyi(task, folder, addresses or {})
    if task['platform'] == 'bugpk':
        return resolve_bugpk(task, folder)
    if task['platform'] == 'direct':
        return resolve_direct(task, folder, addresses or {})
    if task['platform'] == 'greenvideo':
        return resolve_green(task, folder)
    adapter = Adapter(task)
    site = task['platform']
    known = set() if task['force'] else history_names()
    if site == 'bilibili':
        pending = resolve_bili(task['urls'], adapter, folder)
    else:
        pending = (dict(id=url.split('=')[-1], title='', url=url, action='probe') for url in task['urls'])
    rows, ready = [], []
    for row in pending:
        if row['action'] == 'probe':
            code, preview = metadata(adapter, row, folder)
            row.update(action=code if code in CODES or code == 'unbounded' else 'failed_metadata',
                       height=preview.get('chosen_height') or preview.get('max_available_height') or 0,
                       duration_seconds=preview.get('duration_seconds', row.get('duration_seconds')))
            if site == 'youtube':
                row['title'] = preview.get('title') or row['id']
            if code == 'passed':
                write_json_atomic(folder / 'previews' / (row['id'] + '.json'), preview)
        if row['action'] in SELECTABLE and (site, normalize_name(row['title'])) in known:
            row['action'] = 'history'
        if row['action'] == 'passed' and task['start']:
            ready.append(row)
        rows.append(row)
    message = []
    if ready:
        # Both workers share a queue lock. The new worker cannot start reading the
        # search until run_task has persisted its final, immutable selection data.
        LinkTasks(LINKS / site).enqueue(task, ready)
        for row in ready:
            row['action'] = 'submitted'
        message.append(f'{len(ready)} 项已提交下载')
    if any(r['action'] == 'selectable' for r in rows):
        message.append('请勾选分 P 后点击「下载所选」')
    if any(r['action'] == 'history' for r in rows):
        message.append('已跳过历史记录，重新下载请勾选后再次解析')
    return dict(status='completed', candidates=rows, message=' · '.join(message))


def transfer_one(adapter, row, source, folder, force):
    site, vid = adapter.site, row['id']
    if site == 'bilibili':
        bvid = vid.split('_')[0]
        path = Path('sources') / bvid / 'parts.json'
        if not (folder / path).exists():
            write_json_atomic(folder / path, read_json(source / path))
    cache = source / 'previews' / (vid + '.json')
    def run():
        if cache.exists() and time.time() - cache.stat().st_mtime <= 120:
            preview = read_json(cache)
            cache.unlink()
        else:
            preview = adapter.probe(row, folder)
        if preview['action'] != 'passed':
            return preview['action'], {}
        if not force and (site, normalize_name(row['title'])) in history_names():
            return 'history', {}
        return adapter.transfer(row, preview, folder)
    return retry(run)


def publish(task, batch, accepted, status):
    site = task['platform']
    gv = site in EXTERNAL
    label = {'greenvideo':'GreenVideo 链接下载', 'direct':'视频直链下载', 'bugpk':'BugPk 抖音下载',
             'wanyi':'Wanyi 链接下载'}.get(site,'链接下载')
    report = dict(schema_version=2, type='topic_batch', keywords=[label],
                  platforms={site: {'status': status, 'accepted': len(accepted)}},
                  accepted_items=len(accepted), status=status,
                  started_at=datetime.fromtimestamp(task['created_at'], timezone.utc).isoformat())
    if status != 'running':
        report['finished_at'] = datetime.now(timezone.utc).isoformat()
    if gv:
        report.update(provider=site, sources=list(dict.fromkeys(r['source'] for r in accepted.values())))
    write_json_atomic(batch / site / 'execution_state.json', {'items': accepted})
    write_json_atomic(batch / 'run_report.json', report)
    generate(batch, thumbnails=False)
    update_batch(batch, output=DATA / 'history')
    task['batch_token'] = hashlib.sha256(str(batch.resolve()).encode()).hexdigest()


def download(task, folder, env, addresses=None):
    site = task['platform']
    with green.browser_session(folder) if site == 'greenvideo' else nullcontext(None) as browser:
        return run_download(task, folder, browser, addresses)


def run_download(task, folder, browser, addresses=None):
    site = task['platform']
    gv = site in EXTERNAL
    adapter = None if gv else Adapter(task)
    source = LINKS / site / 'search' / task['search_id']
    batch = batch_path(task)
    target = batch / site
    target.mkdir(parents=True, exist_ok=True)
    accepted, names = {}, set()
    path = folder / 'task.json'
    failed = 0
    for row in task['items']:
        row['status'] = 'preparing'
        save_task(path, task)
        name = (normalize_name(row.get('source',site)), normalize_name(row['title']))
        if name in names and not task['force']:
            code, result = 'history', {}
        elif gv:
            verified = {}
            known = set() if task['force'] else history_names(include_external=True, verified_links=verified)
            if (name in known or (site == 'direct' and ('direct', name[0], 'direct_' + row['id']) in verified)
                    or (site == 'wanyi' and row['url'] in wanyi.history_urls(verified))
                    or (site == 'bugpk' and row['url'] in bugpk.history_urls(verified))):
                code, result = 'history', {}
            elif site == 'wanyi':
                code, result = wanyi.collect(row, target, task['min_height'], (addresses or {}).get(row['id']))
            elif site == 'bugpk':
                code, result = bugpk.collect(row, target, task['min_height'], (addresses or {}).get(row['id']))
            else:
                code, result = green.collect_one(browser, row, target, task['min_height'],
                                                 (addresses or {}).get(row['id']))
        else:
            code, result = transfer_one(adapter, row, source, target, task['force'])
        if code == 'accepted' and result.get('media'):
            names.add(name)
            if gv:
                q = result['media'][0]['quality']
                row.update(method=result['method'], width=q['width'], height=q['height'])
            else:
                result.update(title=row['title'], url=video_url(site, row['id']))
            accepted[site + '_' + row['id']] = result
            row.update(status='completed', percent=100, downloaded_bytes=sum(m['bytes'] for m in result['media']))
            if len(accepted) % 10 == 0 and row is not task['items'][-1]:
                publish(task, batch, accepted, 'running')
        elif code == 'history':
            row.update(status='skipped', message='已存在相同视频或同平台同名记录')
        else:
            if site == 'wanyi':
                message = wanyi.MESSAGES.get(code) or green.MESSAGES.get(code, wanyi.MESSAGES['wy_media'])
            elif site == 'bugpk':
                message = bugpk.MESSAGES.get(code) or green.MESSAGES.get(code, bugpk.MESSAGES['bp_failed'])
            else:
                message = green.MESSAGES[code] if gv else adapter.message(code)
            row.update(status='failed', message=message)
            failed += 1
            if code in ('gv_check', 'bp_limit', 'wy_env', 'disk_full'):
                for pending in task['items']:
                    if pending['status']=='queued':
                        pending.update(status='stopped', message='本批次已停止，请稍后重新解析。')
                break
        save_task(path, task)
    if accepted:
        publish(task, batch, accepted, 'partial_failure' if failed else 'completed')
    return dict(accepted=len(accepted), status='completed' if not failed else 'partial' if accepted else 'failed')


if __name__ == '__main__':
    path = Path(sys.argv[1])
    site = path.parents[2].name
    lock = DATA / 'bilibili_web_tasks' / 'worker.lock' if site == 'bilibili' else LINKS / site / 'worker.lock'
    private = json.loads(sys.stdin.buffer.read() or b'{}') if site in EXTERNAL else {}
    run_task(path, partial(resolve, addresses=private), partial(download, addresses=private), '链接', lock_path=lock)
