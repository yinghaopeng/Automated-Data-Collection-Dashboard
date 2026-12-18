"""Bounded Bilibili operations for the shared automatic queue, one file per part."""
from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import redirect_stdout
import errno
import hashlib
import json
import os
from pathlib import Path
import release_paths as paths23
import re
import runpy
import subprocess
import sys
import tempfile
import time

from batch_contract import write_json_atomic
from history_page import normalize_name
import bilibili_tasks as manual
from process_control import ExecutionStopped, run_managed
from workspace_tasks import read_optional_json


SEARCH_HOME = manual.SEARCH.parent
VID = re.compile(r'(BV[A-Za-z0-9]{10})_p([1-9][0-9]{0,5})')
PART = re.compile(
    r'^[ \t]*(?:\[[^\n]*?\][ \t]*-[ \t]*)?P(\d+)[:：][ \t]*\[(\d+)\][ \t]*'
    r'\[(.*)\][ \t]*\[((?:\d+h)?(?:\d+m)?\d+s)\][ \t]*\r?$', re.MULTILINE)
SELECTED = re.compile(r'开始解析P(\d+)[:：]')
ANSI = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')
RESERVE = 5 * 1024**3


def _blocker(message):
    # Do not transfer the downloader's raw logs, stream URLs or browser state into task data.
    text = re.sub(r'^.*?(?:视频标题:| - P\d+[:：]).*$', '', str(message), flags=re.MULTILINE)
    code = r"""(?:HTTP(?:\s+status|\s+error)?|["']?(?:status|code)["']?\s*[:=])\s*"""
    if re.search(code + r'(?:403|412|429|-412|-352|-509)\b|访问过于频繁|请求过于频繁|请完成验证|风控拦截',
                 text, re.I):
        return 'check_limited'
    if re.search(code + r'(?:401|-101)\b|请先登录|登录已失效|需要重新登录|Cookie已失效', text, re.I):
        return 'login_required'
    return None


async def _browser_page(term, page):
    # The original CLI always starts from page 1. Use its page function directly
    # so the scheduler can resume each keyword at its own saved page.
    from playwright.async_api import async_playwright
    search = runpy.run_path(str(SEARCH_HOME / 'search_videos.py'))['search_page']
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            context = await browser.new_context(locale='zh-CN')
            tab = await context.new_page()
            entries, more, raw, _ = await search(tab, term, page, 'totalrank', 30_000)
            if raw.get('source') == 'dom':
                blocker = _blocker(raw.get('warnings', []))
                if blocker:
                    return [], blocker
            rows = [dict(video_id=e['bvid'], title=e['title'].strip(), duration_seconds=e.get('duration_seconds'))
                    for e in entries if manual.VIDEO_ID.fullmatch(e['bvid']) and e.get('title', '').strip()]
            if entries and not rows:
                return [], 'search_error'
            return rows, 'end' if more is False or not rows else 'ok'
        finally:
            await browser.close()


def _page_child(term, page):
    with open(os.devnull, 'w') as quiet, redirect_stdout(quiet):
        try:
            rows, status = asyncio.run(_browser_page(term, page))
        except (ImportError, FileNotFoundError, PermissionError):
            rows, status = [], 'runtime_error'
        except Exception as exc:
            missing = 'executable doesn' in str(exc).lower() or 'shared libraries' in str(exc)
            rows, status = [], _blocker(exc) or ('runtime_error' if missing else 'search_error')
    json.dump([rows, status], sys.stdout)


def search_page(term, page, folder, cancel):
    if cancel.is_set():
        return [], 'interrupted'
    if type(page) is not int or page < 1 or not isinstance(term, str) or not term.strip():
        return [], 'search_error'
    env = dict(os.environ, **paths23.browser_environment())
    try:
        folder.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=folder) as tmp, tempfile.TemporaryFile(dir=tmp) as out:
            cmd = [sys.executable, '-B', '-X', 'utf8', str(Path(__file__).resolve()), str(page), term]
            result = run_managed(cmd, timeout=65, cancel=cancel, cwd=tmp, env=env, stdin=subprocess.DEVNULL,
                                 stdout=out, stderr=subprocess.DEVNULL)
            if result.returncode:
                return [], 'runtime_error'
            out.seek(0)
            rows, status = json.load(out)
            return rows, status
    except ExecutionStopped as exc:
        return [], 'interrupted' if exc.status == 'interrupted' else 'search_error'
    except (OSError, ValueError):
        return [], 'search_error'


def _part_rows(text, native):
    count = manual.PART_COUNT.search(text)
    rows = [{'page': int(number), 'cid': cid, 'subtitle': name.strip(),
             'duration_seconds': native['duration_to_seconds'](duration)}
            for number, cid, name, duration in PART.findall(text)]
    if not count or not rows or len(rows) != int(count[1]):
        return []
    if any(row['page'] != idx for idx, row in enumerate(rows, 1)):
        return []
    return rows


def part_titles(title, rows):
    """Keep the part number in unnamed or ambiguous titles, even after truncation."""
    if len(rows) == 1:
        return [title[:500]]
    main = title[:300].rstrip()
    names = [(row['subtitle'] or f"P{row['page']}")[:175].rstrip() for row in rows]
    freq = Counter(map(normalize_name, names))
    result = []
    for row, name in zip(rows, names):
        suffix = f" (P{row['page']})" if freq[normalize_name(name)] > 1 else ''
        result.append(f'{main} - {name}{suffix}')
    # A literal subtitle may itself contain the disambiguation suffix.
    if len(set(map(normalize_name, result))) != len(rows):
        return [f"{main} - P{r['page']} {name}" for r, name in zip(rows, names)]
    return result


def _command(command, folder, cancel, *, media=False, timeout=60):
    """Use a private, unnamed log for each subprocess and expose only parsed fields."""
    if cancel.is_set():
        return '', 'interrupted'
    env = dict(os.environ, PATH=str(Path(sys.executable).parent) + os.pathsep + os.environ.get('PATH', ''))
    try:
        with tempfile.TemporaryFile(dir=folder) as log:
            result = run_managed(command, timeout=timeout, cancel=cancel, env=env, cwd=folder,
                                 stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                 monitor_root=folder if media else None, minimum_free_bytes=RESERVE)
            size = log.seek(0, os.SEEK_END)
            log.seek(0)
            # Keep headers and errors without loading the entire progress trace.
            data = log.read(2 * 1024**2)
            if size > len(data):
                log.seek(max(len(data), size - 131072))
                data += b'\n' + log.read()
    except ExecutionStopped as exc:
        return '', 'failed_metadata' if not media and exc.status == 'timeout' else exc.status
    except OSError as exc:
        return '', 'disk_full' if exc.errno == errno.ENOSPC else 'runtime_error'
    text = ANSI.sub('', data.decode('utf-8', errors='replace'))
    issue = _blocker(text)
    if not issue and result.returncode:
        issue = 'download_failed' if media else 'failed_metadata'
    return text, issue


def _inspect(bvid, page, folder, cancel, *, direct=False):
    try:
        native = manual.native_downloader()
        settings = native['build_download_command'].__globals__
    except (ImportError, OSError, KeyError):
        return [], {}, 'runtime_error'
    folder.mkdir(parents=True, exist_ok=True)
    cmd = [settings['BBDOWN_PATH'], manual.video_url(bvid), '--only-show-info', '--show-all',
           f'--select-page={page}', '--ffmpeg-path', settings['FFMPEG_PATH']]
    text, error = _command(cmd, folder, cancel)
    if error:
        return [], {}, error
    parts = _part_rows(text, native)
    if not parts or page > len(parts) or SELECTED.findall(text) != [str(page)]:
        return [], {}, 'failed_metadata'
    # Capture only the allowed format choices. No signed URL or credential is kept.
    section = text[SELECTED.search(text).end():]
    if direct:
        streams = sorted(manual.STREAM.findall(section),
                         key=lambda row: min(int(row[1]), int(row[2])), reverse=True)
        settings = {**settings, 'QUALITY_PRIORITY': [row[0] for row in streams]}
    choices = {str(height): manual.quality_for_streams(section, height, settings)
               for height in (0, 720, 1080)}
    info = dict(choices=choices, logged_out='尚未登录' in text, timestamp=time.time())
    if direct and page == 1:
        match = re.search(r'视频标题[:：][ \t]*([^\r\n]+)', text)
        info['title'] = match[1].strip() if match else ''
    return parts, info, None


def expand(bvid, title, folder, cancel):
    if not manual.VIDEO_ID.fullmatch(bvid):
        return [], 'failed_metadata'
    if cancel.is_set():
        return [], 'interrupted'
    item = folder / 'sources' / bvid
    if title is None:
        parts, info, error = _inspect(bvid, 1, item, cancel, direct=True)
        title = info.get('title') or ''
        if not title:
            return [], error or 'failed_metadata'
    else:
        parts, info, error = _inspect(bvid, 1, item, cancel)
    if error:
        return [], error
    titles = part_titles(title.strip() or bvid, parts)
    rows = [dict(video_id=f"{bvid}_p{p['page']}", title=name, duration_seconds=p['duration_seconds'])
            for p, name in zip(parts, titles)]
    # Keep the CID to catch parts reordered between discovery and download.
    write_json_atomic(item / 'parts.json', {'parts': parts, 'first': info})
    return rows, 'ok'


def probe(vid, title, cfg, folder, cancel):
    match = VID.fullmatch(vid)
    result = dict(video_id=vid, title=title, action='failed_metadata', chosen_height=0)
    if not match or cancel.is_set():
        return {**result, 'action': 'interrupted'} if cancel.is_set() else result
    bvid, page = match[1], int(match[2])
    meta = folder / 'sources' / bvid / 'parts.json'
    source = read_optional_json(meta)
    parts = source.get('parts', [])
    if page > len(parts):
        return result
    part = parts[page - 1]
    result.update(duration_seconds=part['duration_seconds'], cid=part['cid'])
    if part['duration_seconds'] < cfg['min_duration']:
        return {**result, 'action': 'skipped_duration'}
    # Expansion already queried P1. Consume that precheck only once; a retry gets fresh streams.
    info = source.get('first') if page == 1 else None
    if info:
        write_json_atomic(meta, {'parts': parts})
    if not info or time.time() - info['timestamp'] > 120:
        options = {'direct': True} if cfg.get('direct') else {}
        current, info, error = _inspect(bvid, page, folder / 'items' / vid, cancel, **options)
        if error:
            return {**result, 'action': error}
        if current[page - 1] != part:
            return result
    quality, height, estimate = info['choices'][str(cfg['min_height'])]
    result.update(chosen_height=height, max_available_height=height, quality=quality, estimated_bytes=estimate)
    if quality and height >= cfg['min_height']:
        result['action'] = 'passed'
    elif info['logged_out']:
        result['action'] = 'login_required'
    elif height:
        result['action'] = 'skipped_resolution'
    return result


def progress(folder, vid):
    if not VID.fullmatch(vid):
        return {}
    try:
        state = read_optional_json(folder / 'items' / vid / 'progress.json')
        if state.get('status') == 'preparing':
            received = manual.transfer_bytes(folder / 'downloads' / vid)
            if received:
                total = state.get('total_bytes')
                state.update(status='downloading', downloaded_bytes=received,
                             estimated=bool(total), percent=min(99, received * 100 // total) if total else None)
        return state
    except (OSError, ValueError):
        return {}


def _verified(active, preview, cfg, ffmpeg):
    info = dict(parts=1, height=preview['chosen_height'], duration_seconds=preview['duration_seconds'])
    media = manual.verify_download(active, info, cfg['min_height'], ffmpeg)
    record, = media
    path = Path(record['path'])
    if not path.resolve().is_relative_to(active.resolve()) or path.is_symlink():
        raise ValueError('Unexpected media path')
    actual = record['quality']['duration_seconds']
    if (actual < cfg['min_duration'] or abs(actual - info['duration_seconds']) > 3 or
            record['quality']['status'] != 'pass'):
        raise ValueError('File does not match selected part')
    with path.open('rb') as stream:
        record['sha256'] = hashlib.file_digest(stream, 'sha256').hexdigest()
    return media


def _download(folder, vid, preview, cfg, cancel):
    match = VID.fullmatch(vid)
    if (not match or preview.get('video_id') != vid or preview.get('action') != 'passed'
            or preview['chosen_height'] < cfg['min_height'] or preview['duration_seconds'] < cfg['min_duration']):
        return {'status': 'failed_metadata'}
    if cancel.is_set():
        return {'status': 'interrupted'}
    bvid, page = match[1], int(match[2])
    native = manual.native_downloader()
    settings = native['build_download_command'].__globals__
    ffmpeg = Path(settings['FFMPEG_PATH'])
    active = folder / 'downloads' / vid
    item = folder / 'items' / vid
    item.mkdir(parents=True, exist_ok=True)
    result_path = item / 'result.json'
    progress_path = item / 'progress.json'
    previous = read_optional_json(result_path)
    if previous.get('status') == 'accepted' and previous.get('cid') == preview['cid']:
        try:
            files = _verified(active, preview, cfg, ffmpeg)
            if previous['media'][0]['sha256'] == files[0]['sha256']:
                return previous
        except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError):
            pass
    if active.exists() and any(active.iterdir()):
        # Rejected or interrupted results must never be mistaken for the retried part.
        active.rename(active.with_name(vid + '.failed.' + str(time.time_ns())))
    active.mkdir(parents=True, exist_ok=True)
    write_json_atomic(progress_path, {'status': 'preparing', 'total_bytes': preview['estimated_bytes'] or None})
    command = native['build_download_command'](manual.video_url(bvid), str(active), preview['quality'])
    command.extend([f'--select-page={page}', '--show-all'])
    text, error = _command(command, active, cancel, media=True, timeout=settings['DOWNLOAD_TIMEOUT_SECONDS'])
    if error:
        return {'status': error}
    parts = _part_rows(text, native)
    if (SELECTED.findall(text) != [str(page)] or len(parts) < page
            or parts[page - 1]['cid'] != preview['cid']):
        return {'status': 'quality_failed'}
    write_json_atomic(progress_path, {'status': 'checking', 'percent': 100})
    try:
        media = _verified(active, preview, cfg, ffmpeg)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return {'status': 'quality_failed'}
    result = dict(status='accepted', cid=preview['cid'], media=media, title=preview['title'],
                  url=manual.video_url(bvid) + f'?p={page}')
    write_json_atomic(result_path, result)
    write_json_atomic(progress_path, {'status': 'completed', 'percent': 100, 'downloaded_bytes': media[0]['bytes']})
    return result


def download(folder, vid, preview, cfg, cancel):
    try:
        return _download(folder, vid, preview, cfg, cancel)
    except OSError as exc:
        return {'status': 'disk_full' if exc.errno == errno.ENOSPC else 'download_failed'}
    except (ImportError, KeyError, ValueError):
        return {'status': 'runtime_error'}


if __name__ == '__main__':
    _page_child(sys.argv[2], int(sys.argv[1]))
