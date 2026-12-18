"""Explicit GreenVideo web adapter. No private API, account, or stored CDN tickets."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import release_paths as paths23
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
from urllib.parse import parse_qsl, urljoin, urlsplit, urlunsplit

from batch_contract import write_json_atomic
from history_page import normalize_name
from workspace_tasks import RequestError, save_task

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = paths23.BROWSER
HOME = 'https://greenvideo.cc/'
MB = 1024**2
RESERVE = 5 * 1024**3
CHUNK = 4 * MB
BASE_DOMAINS = {
    '小红书': ('xiaohongshu.com', 'xhslink.com', 'rednote.com'),
    '抖音': ('douyin.com', 'iesdouyin.com'),
    'bilibili': ('bilibili.com', 'b23.tv'),
    'youtube': ('youtube.com', 'youtu.be'),
    'Vimeo': ('vimeo.com',),
    'TikTok': ('tiktok.com',), 'Instagram': ('instagram.com',),
    '微博': ('weibo.com', 'weibo.cn'), '快手': ('kuaishou.com', 'gifshow.com'),
    'X': ('x.com', 'twitter.com'), 'Facebook': ('facebook.com', 'fb.watch'),
    '知乎': ('zhihu.com',), '微信公众号': ('mp.weixin.qq.com',),
}
MESSAGES = {
    'gv_paused': 'GreenVideo 已暂停该平台的解析，请改用自有解析。',
    'gv_unavailable': 'GreenVideo 没有返回可下载的视频，请检查是否为公开视频。',
    'gv_check': 'GreenVideo 要求验证。请在本机解析后，改用视频直链下载。',
    'direct_expired': '直链已失效或被拒绝，请重新复制播放器的完整地址。',
    'direct_invalid': '未检测到 MP4 或 WebM，请复制视频播放页的地址，保留问号后的参数。',
    'direct_failed': '服务器无法读取该视频直链，请检查地址或稍后重试。',
    'direct_timeout': '读取直链超时，请检查链接是否仍有效。',
    'gv_timeout': 'GreenVideo 响应超时，请稍后重试。',
    'gv_ambiguous': '结果包含多条视频，无法确定目标，请使用单条视频链接。',
    'gv_part': '无法核实分 P，请改用自有解析选择分 P。',
    'gv_changed': '视频信息已发生变化，请重新解析后确认。',
    'gv_unsafe': '不支持该地址，仅可处理公开的视频分享链接。',
    'gv_runtime': 'GreenVideo 浏览器环境不可用，请检查服务器运行环境。',
    'gv_failed': 'GreenVideo 未能完成下载，请重新解析。',
    'gv_invalid': '文件未通过音视频完整性检查。',
    'gv_quality': '实际画质低于所选下限，未保留该视频。',
    'disk_full': '存储空间不足，需保留至少 5 GiB。',
}
DOMAIN = re.compile(r'(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}')
SENSITIVE = re.compile(r'^(?:cookie|token|session(?:id)?|auth(?:orization)?|access_token|password|x-amz-.*|signature|sig|api_key|key-pair-id)$', re.I)


class Problem(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def parsed_url(value, *, media=False):
    try:
        u = urlsplit(value)
        host = u.hostname or ''
        if (not DOMAIN.fullmatch(host) or host.endswith(('.internal', '.local', '.localhost', '.lan', '.home', '.arpa'))
                or u.netloc.lower() != host or u.scheme not in (('https',) if media else ('http', 'https'))
                or any(ord(c) < 33 or c == '\\' for c in value)):
            raise ValueError
        return u
    except (TypeError, ValueError):
        raise Problem('gv_unsafe') from None


def original(value):
    u = parsed_url(value)
    if any(u.hostname == domain or u.hostname.endswith('.' + domain)
           for domain in ('ixigua.com', 'douyinvod.com', 'xhscdn.com', 'bilivideo.com', 'googlevideo.com')) and (
            'playaddrkey=' in u.query.lower() or 'mime_type=video' in u.query.lower()
            or u.path.lower().endswith(('.mp4', '.webm'))):
        raise Problem('gv_unsafe')
    if (len(value) > 4096 or (not u.path.strip('/') and not u.query)
            or any(SENSITIVE.fullmatch(k) for k, _ in parse_qsl(u.query, keep_blank_values=True))):
        raise Problem('gv_unsafe')
    return urlunsplit((u.scheme, u.hostname, u.path, u.query, ''))


def platform(value):
    host = parsed_url(value).hostname
    for name, domains in BASE_DOMAINS.items():
        if any(host == dom or host.endswith('.' + dom) for dom in domains):
            return name
    return host.removeprefix('www.')


def inputs(text, limit):
    if not isinstance(text, str):
        raise RequestError('每行粘贴一条公开视频链接。')
    urls = {}
    for line, raw in enumerate(text.splitlines(), 1):
        if not raw.strip():
            continue
        try:
            urls[original(raw.strip())] = None
        except Problem:
            raise RequestError(f'第 {line} 行不是支持的公开链接，请勿输入内网地址、账号信息或下载凭据。') from None
    if not 1 <= len(urls) <= limit:
        raise RequestError(f'请提交 1 至 {limit} 条不同的视频链接。')
    return {'greenvideo': {'urls': list(urls)}}


def public_addresses(host):
    try:
        addresses = [r[4][0] for r in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)]
    except OSError:
        raise Problem('gv_unavailable') from None
    for addr in addresses:
        ip = ipaddress.ip_address(addr)
        if not ip.is_global or ip.is_multicast or ip.is_reserved:
            raise Problem('gv_unsafe')
    if not addresses:
        raise Problem('gv_unsafe')
    return addresses


def notice(text):
    if re.search(r'安全验证|请完成验证|需完成验证|人机验证|请先验证|请求频繁|操作频繁|访问(?:过于|较)频繁|[Cc]hecking your browser', text):
        return 'gv_check'
    if '暂停解析' in text or re.search('暂停.{0,12}YouTube', text, re.I):
        return 'gv_paused'
    if re.search('本站无法解析|解析失败|不支持该|无法提取|无效链接|解析出错|下载失败|无可下载|暂不支持', text):
        return 'gv_unavailable'
    return None


def video_title(body, fallback):
    lines = [s.strip() for s in body.splitlines() if s.strip()]
    for key in ('标题', '文案'):
        if key in lines:
            value = next(iter(lines[lines.index(key)+1:]), '')
            if value not in ('', '文案', '图片', '视频', '下载') and not value.startswith(('http://', 'https://')):
                return value[:450]
    return fallback


def save_progress(folder, status, **data):
    write_json_atomic(folder / 'progress.json', {'status': status, **data})


@contextmanager
def browser_session(folder):
    # Only detached GreenVideo workers use Playwright. No desktop or account profile.
    with tempfile.TemporaryDirectory(dir=folder) as temp:
        sys.path.insert(0, str(RUNTIME / 'python'))
        env = {k: os.environ[k] for k in ('PATH', 'LANG', 'LC_ALL') if k in os.environ}
        env.update(HOME=temp, TMPDIR=temp, XDG_CACHE_HOME=temp, XDG_CONFIG_HOME=temp,
                   PLAYWRIGHT_BROWSERS_PATH=str(RUNTIME / 'browsers'),
                   LD_LIBRARY_PATH=os.pathsep.join([str(RUNTIME / 'sysroot/usr/lib/x86_64-linux-gnu'),
                                                     str(Path(sys.executable).parent.parent / 'lib')]))
        os.environ['PLAYWRIGHT_BROWSERS_PATH'] = env['PLAYWRIGHT_BROWSERS_PATH']
        os.environ['TMPDIR'] = temp
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, env=env, downloads_path=temp,
                                         args=['--disable-dev-shm-usage'])
            try:
                yield browser
            finally:
                browser.close()


def existing_proxy():
    # Only the optional loopback proxy explicitly configured for this service.
    try:
        value = paths23.CFG.get('green_video_proxy') or ''
        if re.fullmatch(r'http://127\.0\.0\.1:[0-9]{2,5}', value):
            with socket.create_connection(('127.0.0.1', urlsplit(value).port), timeout=1):
                return {'server': value}
    except (OSError, ValueError, KeyError):
        pass
    return None


def isolated_page(browser, proxy=None):
    ctx = browser.new_context(locale='zh-CN', accept_downloads=True, service_workers='block', proxy=proxy)
    ctx.set_default_timeout(15000)
    checked = set()
    def guard(route):
        try:
            url = route.request.url
            u = parsed_url(url, media=True)
            if u.hostname not in checked:
                public_addresses(u.hostname)
                checked.add(u.hostname)
        except Problem:
            return route.abort()
        route.continue_()
    ctx.route('**/*', guard)
    page = ctx.new_page()
    page.on('dialog', lambda dialog: dialog.dismiss())
    return page


def lookup(browser, url, fallback):
    from playwright.sync_api import Error as BrowserError
    source = platform(url)
    if source == 'bilibili' and 'p' in dict(parse_qsl(urlsplit(url).query, keep_blank_values=True)):
        raise Problem('gv_part')
    public_addresses(parsed_url(url).hostname)
    for attempt in range(2):
        page = isolated_page(browser, existing_proxy() if attempt else None)
        try:
            prepare_form(page, url)
        except (BrowserError, Problem) as exc:
            try:
                issue = notice(page.locator('body').inner_text(timeout=1500))
            except BrowserError:
                issue = None
            page.context.close()
            if issue == 'gv_check':
                raise Problem('gv_check') from None
            if isinstance(exc, Problem) and exc.code != 'gv_timeout':
                raise
            if attempt:
                raise Problem('gv_timeout') from None
            time.sleep(1)
            continue
        # A site response, including verification, must never trigger a new submission.
        try:
            title, button = submit_form(page, fallback)
            return page, title, button
        except Exception:
            page.context.close()
            raise


def prepare_form(page, url):
    response = page.goto(HOME, wait_until='commit', timeout=20000)
    if not response or response.status in (401, 403, 429):
        raise Problem('gv_check')
    if not response.ok or urlsplit(page.url).hostname != 'greenvideo.cc':
        raise Problem('gv_unavailable')
    page.wait_for_load_state('domcontentloaded', timeout=23000)
    box = page.locator('input:visible').first
    box.wait_for(state='visible')
    page.wait_for_timeout(1900)
    # The visible placeholder only disappears once the form responds to input.
    ready = time.monotonic() + 8
    while True:
        box.fill('')
        box.fill(url)
        page.wait_for_timeout(500)
        body = page.locator('body').inner_text()
        if notice(body) == 'gv_check':
            raise Problem('gv_check')
        if box.input_value() == url and '请将复制的视频链接粘贴到此处' not in body[:250]:
            break
        if time.monotonic() >= ready:
            raise Problem('gv_timeout')
        page.wait_for_timeout(1000)


def submit_form(page, fallback):
    page.get_by_role('button', name='开始', exact=True).first.click()
    button = page.get_by_role('button', name=re.compile(r'^(?:点击)?下载(?:视频)?$'))
    end = time.monotonic() + 32
    while time.monotonic() < end:
        page.wait_for_timeout(350)
        body = page.locator('body').inner_text()
        issue = notice(body)
        if issue:
            raise Problem(issue)
        if button.count() > 1:
            raise Problem('gv_ambiguous')
        if button.count() and button.first.is_visible():
            return video_title(body, fallback), button.first
    raise Problem('gv_timeout')


def obtain(page, button, folder):
    targets, downloads = [], []
    def response(r):
        kind = r.headers.get('content-type', '').split(';')[0].lower()
        if r.status in (200, 206) and (kind.startswith('video/') or kind == 'application/octet-stream'):
            if r.request.resource_type in ('media', 'document'):
                targets.append(r.url)
    page.context.on('response', response)
    def on_download(download):
        downloads.append(download)
    page.on('download', on_download)
    page.context.on('page', lambda tab: tab.on('download', on_download))
    button.click(no_wait_after=True)
    confirmed = False
    # Site-side generation can take several minutes and use separate progress
    # counters for the audio and video. Bound both inactivity and overall time.
    end = time.monotonic() + 1200
    idle = time.monotonic() + 180
    last = None
    while time.monotonic() < min(end, idle):
        page.wait_for_timeout(380)
        if downloads or targets:
            page.wait_for_timeout(280)
            url = downloads[0].url if downloads else targets[0]
            for download in downloads:
                download.cancel()
            for tab in page.context.pages:
                if tab != page:
                    tab.close()
            parsed_url(url, media=True)
            return url
        body = page.locator('body').inner_text()
        issue = notice(body)
        if issue:
            raise Problem(issue)
        ready = page.get_by_role('button', name='点击下载', exact=True)
        if not confirmed and ready.count() and ready.first.is_visible():
            confirmed = True
            idle = time.monotonic() + 180
            ready.first.click(no_wait_after=True)
            continue
        percent = re.search(r'(?m)^(\d{1,3})%$', body)
        if percent and percent[1] != last:
            last = percent[1]
            idle = time.monotonic() + 180
            save_progress(folder, 'preparing', message='GreenVideo 正在准备视频 · ' + last + '%')
    raise Problem('gv_timeout')


def check_size(folder, required):
    if required < 0 or shutil.disk_usage(folder).free < required + RESERVE:
        raise Problem('disk_full')


def progress(item, method, got, total):
    save_progress(item, 'downloading', method=method, downloaded_bytes=got, total_bytes=total,
                  percent=min(99, 100 * got // total) if total else None)


def write_block(f, block, total, item, method):
    if not block or (total and f.tell() + len(block) > total):
        raise Problem('gv_failed')
    if f.tell() == 0 and block[4:8] != b'ftyp' and not block.startswith(b'\x1a\x45\xdf\xa3'):
        raise Problem('gv_invalid')
    check_size(item, len(block))
    f.write(block)
    progress(item, method, f.tell(), total)


def direct(addr, path, item, *, probe=False, probe_buffer=None):
    """Stream a direct HTTPS download, without cookies. Pin DNS on each redirect."""
    end = time.monotonic() + 3600
    prefix_size = 768 * 1024 if probe_buffer is not None else 4096
    for _ in range(5):
        u = parsed_url(addr, media=True)
        ips = public_addresses(u.hostname)
        tls = ssl.create_default_context()
        conn = http.client.HTTPSConnection(u.hostname, timeout=30, context=tls)
        try:
            raw = socket.create_connection((ips[0], 443), timeout=30)
            conn.sock = tls.wrap_socket(raw, server_hostname=u.hostname)
            conn.request('GET', urlunsplit(('', '', u.path or '/', u.query, '')),
                         headers={'Range': f'bytes=0-{prefix_size - 1}'} if probe else {})
            with conn.getresponse() as response:
                if response.status in (301, 302, 303, 307, 308):
                    addr = urljoin(addr, response.getheader('Location', ''))
                    continue
                if response.status in (401, 403, 404, 410):
                    raise Problem('direct_expired')
                if probe and response.status in (200, 206):
                    prefix = response.read(prefix_size)
                    if prefix[4:8] != b'ftyp' and not prefix.startswith(b'\x1a\x45\xdf\xa3'):
                        raise Problem('direct_invalid')
                    size = response.getheader('content-length') or '0'
                    if response.status == 206:
                        span = re.fullmatch(r'bytes 0-(\d+)/(\d+)', response.getheader('content-range', ''))
                        if not span or int(span[1])+1 != len(prefix):
                            raise Problem('direct_invalid')
                        size = span[2]
                    if probe_buffer is not None:
                        probe_buffer.extend(prefix)
                    return int(size)
                if response.status != 200:
                    raise Problem('gv_failed')
                total = int(response.getheader('content-length') or 0)
                check_size(item, total)
                with path.open('wb') as f:
                    while block := response.read(MB):
                        if time.monotonic() > end:
                            raise Problem('gv_timeout')
                        write_block(f, block, total, item, 'direct')
                    if not f.tell() or (total and f.tell() != total):
                        raise Problem('gv_failed')
                return
        finally:
            conn.close()
    raise Problem('gv_failed')


def in_browser(ctx, addr, path, item):
    """Use this job's own browser context. Each range must match the file and offset."""
    end = time.monotonic() + 3600
    total, redirects = 0, 0
    with path.open('wb') as f:
        while not total or f.tell() < total:
            if time.monotonic() > end:
                raise Problem('gv_timeout')
            public_addresses(parsed_url(addr, media=True).hostname)
            pos = f.tell()
            last = min(total or pos + CHUNK, pos + CHUNK) - 1
            response = ctx.request.get(addr, headers={'Range': f'bytes={pos}-{last}'},
                                       max_redirects=0, timeout=55000)
            try:
                if response.status in (301, 302, 303, 307, 308) and redirects < 4:
                    redirects += 1
                    addr = urljoin(addr, response.headers.get('location', ''))
                    continue
                if response.status == 206:
                    match = re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)', response.headers.get('content-range', ''))
                    if (not match or int(match[1]) != pos or int(match[2]) > last
                            or (total and total != int(match[3]))):
                        raise Problem('gv_failed')
                    total = int(match[3])
                    amount = int(match[2]) - pos + 1
                elif response.status == 200 and not pos:
                    total = amount = int(response.headers.get('content-length', '0'))
                else:
                    raise Problem('gv_failed')
                if not total or amount <= 0:
                    raise Problem('gv_failed')
                check_size(item, total - pos)
                chunk = response.body()
                if len(chunk) != amount:
                    raise Problem('gv_failed')
                write_block(f, chunk, total, item, 'browser')
            finally:
                response.dispose()


def retrieve(ctx, addr, path, item):
    try:
        direct(addr, path, item)
        return 'direct'
    except Problem as exc:
        if exc.code in ('disk_full', 'gv_unsafe'):
            raise
    except (http.client.HTTPException, OSError, ValueError):
        pass
    path.unlink(missing_ok=True)
    save_progress(item, 'preparing', method='browser', message='直连不可用，正在使用本次浏览器会话')
    in_browser(ctx, addr, path, item)
    return 'browser'


def verify(path, minimum):
    from bilibili_tasks import probe_file
    try:
        media = probe_file(path, Path(sys.executable).parent / 'ffmpeg')
    except (ValueError, OSError, KeyError, subprocess.SubprocessError):
        raise Problem('gv_invalid') from None
    quality = media['quality']
    if min(quality['width'], quality['height']) < minimum:
        raise Problem('gv_quality')
    with path.open('rb') as f:
        media['sha256'] = hashlib.file_digest(f, 'sha256').hexdigest()
    return media


def candidate(url):
    ident = hashlib.sha256(url.encode()).hexdigest()[:24]
    source = platform(url)
    fallback = f'{source} · {ident[:10]}'
    return dict(id=ident, url=url, source=source, provider='greenvideo', title=fallback)


def inspect_one(browser, url, prepare=None):
    row = candidate(url)
    page = None
    try:
        page, title, button = lookup(browser, url, row['title'])
        row.update(title=title, action='gv_ready')
        if prepare is not None:
            prepare(row, page, button)
    except Problem as e:
        row['action'] = e.code
    except Exception as e:
        row['action'] = 'gv_timeout' if type(e).__name__ == 'TimeoutError' else 'gv_unavailable'
    finally:
        if page:
            page.context.close()
    return row


def collect_one(browser, row, folder, minimum, address=None):
    item = folder / 'items' / row['id']
    item.mkdir(parents=True, exist_ok=True)
    standalone = row.get('provider') in ('direct', 'bugpk', 'wanyi')
    save_progress(item, 'preparing', message='正在连接视频源' if address else '正在获取新的下载地址')
    active = folder / 'downloads' / row['id']
    active.mkdir(parents=True, exist_ok=True)
    temp = active / 'video.part'
    page = None
    try:
        check_size(active, 0)
        title, method = row['title'], None
        if standalone and not address:
            raise Problem('direct_expired')
        if address:
            try:
                direct(address, temp, item)
                method = 'direct'
            except Problem as exc:
                if standalone or exc.code in ('gv_unsafe', 'disk_full'):
                    raise
            except (http.client.HTTPException, OSError, ValueError):
                if standalone:
                    raise
        if method is None:
            temp.unlink(missing_ok=True)
            page, title, button = lookup(browser, row['url'], row['title'])
            if normalize_name(title) != normalize_name(row['title']):
                raise Problem('gv_changed')
            addr = obtain(page, button, item)
            method = retrieve(page.context, addr, temp, item)
            page.context.close()
            page = None
        save_progress(item, 'checking', method=method, percent=100)
        media = verify(temp, minimum)
        with temp.open('rb') as stream:
            suffix = '.webm' if stream.read(4) == b'\x1a\x45\xdf\xa3' else '.mp4'
        final = active / ('video' + suffix)
        temp.replace(final)
        media['path'] = str(final)
        return 'accepted', dict(status='accepted', title=title, url=row.get('url',''), source=row['source'],
                                provider=row.get('provider','greenvideo'), method=method, media=[media])
    except Problem as exc:
        if standalone and exc.code in ('gv_failed', 'gv_unavailable', 'gv_timeout'):
            return ('direct_timeout' if exc.code == 'gv_timeout' else 'direct_failed'), {}
        return exc.code, {}
    except Exception as exc:
        if standalone:
            return ('direct_timeout' if isinstance(exc, TimeoutError) else 'direct_failed'), {}
        return ('gv_timeout' if type(exc).__name__ == 'TimeoutError' else 'gv_failed'), {}
    finally:
        temp.unlink(missing_ok=True)
        if page:
            page.context.close()
