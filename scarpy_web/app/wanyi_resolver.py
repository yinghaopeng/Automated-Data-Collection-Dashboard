"""Wanyi in its own interpreter. No API keys or ASR, only single public videos."""
from __future__ import annotations

import hashlib
import http.client
import json
from pathlib import Path
import release_paths as paths23
import re
import subprocess
import sys
import tempfile
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import bugpk
import green_video as media
from history_page import normalize_name
from workspace_tasks import RequestError

PYTHON = paths23.WANYI
# Use the installed resolver, keeping private share arguments off the command line.
RESOLVE = ('import sys,json; from wanyi_watermark.resolver import resolve_media; '
           'json.dump(resolve_media(sys.stdin.read()),sys.stdout)')
SITES = {'抖音': 'douyin', '小红书': 'xiaohongshu'}
XHS = 'https://www.xiaohongshu.com/explore/'
DY = 'https://www.douyin.com/video/'
CDNS = {'小红书': ('xhscdn.com',), '抖音': (*bugpk.CDNS, 'snssdk.com')}
MESSAGES = {
    'wy_env': '服务器上的 Wanyi 环境不可用，请检查独立虚拟环境。',
    'wy_quality': '视频画质低于所选下限，已跳过。',
    'wy_timeout': 'Wanyi 解析超时，请稍后重试。',
    'wy_nonvideo': '当前只下载单条视频，暂不支持图集和实况照片。',
    'wy_unavailable': '未能解析视频，请重新复制完整的公开分享链接。',
    'wy_changed': '解析结果与所选视频不符，请重新解析。',
    'wy_media': '视频流不可用，请更新分享链接后重试。',
}


def split_link(value):
    """Return a public identity and the private input for a single worker."""
    u = urlsplit(media.original(value))
    if u.hostname in bugpk.LONG or u.hostname == 'v.douyin.com':
        # Reuse the local modal_id normalizer only. No calls to BugPk.
        link = bugpk.canonical(value)
        return link, link
    if u.hostname in ('xhslink.com', 'www.xhslink.com') and re.fullmatch(
            r'/(?:o/)?[a-zA-Z0-9_-]{4,80}/?', u.path):
        url = 'https://xhslink.com' + u.path
        return url, url
    if u.hostname in ('www.xiaohongshu.com','xiaohongshu.com','m.xiaohongshu.com'):
        m = re.fullmatch(r'/(?:explore|discovery/item|user/profile/[a-fA-F0-9]{24})/([a-fA-F0-9]{24})/?', u.path)
        if m:
            # Only pass the share fields required by the source. Never publish these.
            args = [(k, v) for k, v in parse_qsl(u.query) if k in ('xsec_token', 'xsec_source')]
            private = urlunsplit(('https', u.hostname, u.path, urlencode(args), ''))
            return XHS + m[1].lower(), private
    raise media.Problem('gv_unsafe')


def candidate(link):
    return dict(id=hashlib.sha256(link.encode()).hexdigest()[:24], provider='wanyi',
                source=media.platform(link), title=link, url=link)


def inputs(text, limit):
    if not isinstance(text, str):
        raise RequestError('请粘贴抖音或小红书视频链接。')
    rows, addresses = {}, {}
    for line, raw in enumerate(text.splitlines(), 1):
        if not raw.strip():
            continue
        parts = re.findall(r'https?://[^\s<>"，。！、）】]+', raw, re.I)
        try:
            if len(parts) != 1:
                raise media.Problem('gv_unsafe')
            link, share = split_link(parts[0])
        except (media.Problem, ValueError):
            raise RequestError(f'第 {line} 行请粘贴一条公开的抖音或小红书视频链接。') from None
        row = candidate(link)
        key = row['id']
        rows[key] = row
        if key not in addresses or '?' in share:
            addresses[key] = share
    if not 1 <= len(rows) <= limit:
        raise RequestError(f'每次可提交 1 至 {limit} 条不同的视频链接。')
    return {'wanyi': dict(urls=list(rows.values()), addresses=addresses)}


def run_resolver(share):
    try:
        with tempfile.TemporaryDirectory(prefix='wanyi-') as tmp:
            env = dict(PATH=f'{PYTHON.parent}:/usr/bin:/bin', LANG='C.UTF-8', HOME=tmp, TMPDIR=tmp)
            proc = subprocess.run([PYTHON, '-I', '-B', '-c', RESOLVE], cwd=tmp, env=env,
                                  input=share, text=True, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, timeout=50)
        if proc.returncode:
            raise media.Problem('wy_env')
        return json.loads(proc.stdout)
    except subprocess.TimeoutExpired:
        raise media.Problem('wy_timeout') from None
    except OSError:
        raise media.Problem('wy_env') from None
    except (ValueError, RecursionError):
        raise media.Problem('wy_unavailable') from None


def lookup(share):
    if not isinstance(share, str):
        raise media.Problem('wy_unavailable')
    link, private = split_link(share)
    site = media.platform(link)
    data = run_resolver(private)
    if not isinstance(data, dict) or data.get('status') != 'success':
        raise media.Problem('wy_unavailable')
    if data.get('type') != 'video':
        raise media.Problem('wy_nonvideo')
    if data.get('platform') != SITES[site]:
        raise media.Problem('wy_changed')
    if site == '抖音':
        vid = str(data.get('video_id', ''))
        url = DY + vid if bugpk.NUMBER.fullmatch(vid) else ''
    else:
        vid = str(data.get('note_id', '')).lower()
        url = XHS + vid if re.fullmatch('[a-f0-9]{24}', vid) else ''
    if not url or (link.startswith((DY, XHS)) and url != link):
        raise media.Problem('wy_changed')
    addr = data.get('url')
    if not isinstance(addr, str) or not addr.isascii() or len(addr) > 16384:
        raise media.Problem('wy_media')
    host = media.parsed_url(addr, media=True).hostname
    if not any(host == d or host.endswith('.' + d) for d in CDNS[site]):
        raise media.Problem('gv_unsafe')
    title = data.get('title') or data.get('caption')
    title = ' '.join(title.split())[:500] if isinstance(title, str) else ''
    if not title or re.search(r'https?://|xsec_token|[?&]sign=', title, re.I):
        title = site + '视频 ' + vid
    return dict(url=url, title=title), addr


def history_urls(verified):
    known = {}
    for (_, source, link), title in verified.items():
        if source not in SITES:
            continue
        try:
            public, _ = split_link(link)
            if media.platform(public) == source:
                known[public] = title
        except (media.Problem, ValueError):
            continue
    return known


def preview_info(prefix):
    # Only read the capped local MP4 prefix. The metadata may be at the end.
    if prefix[4:8] != b'ftyp':
        return {}
    try:
        proc = subprocess.run([Path(sys.executable).parent / 'ffprobe', '-v', 'error',
                               '-protocol_whitelist', 'pipe', '-f', 'mov', '-select_streams', 'v:0',
                               '-show_entries', 'stream=width,height,duration', '-of', 'json', 'pipe:0'],
                              input=bytes(prefix), capture_output=True, timeout=6)
        v = json.loads(proc.stdout)['streams'][0]
        return dict(height=min(bugpk.number(v.get('width')), bugpk.number(v.get('height'))),
                    duration_seconds=round(float(v['duration'])) if bugpk.number(v.get('duration')) else 0)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, IndexError):
        return {}


def probe(row, share, addr, minimum):
    for attempt in range(2):
        prefix = bytearray()
        try:
            size = media.direct(addr, None, None, probe=True, probe_buffer=prefix)
            break
        except media.Problem as exc:
            if exc.code == 'gv_unsafe':
                raise
            if attempt or exc.code != 'direct_expired':
                raise media.Problem('wy_media') from None
            addr = refresh(row, share)
        except (OSError, http.client.HTTPException, ValueError):
            raise media.Problem('wy_media') from None
    row.update(size=size, **preview_info(prefix))
    if 0 < row.get('height', 0) < minimum:
        raise media.Problem('wy_quality')
    row['action'] = 'wy_ready'
    return [share, addr]


def refresh(row, share):
    info, address = lookup(share)
    if info['url'] != row['url'] or normalize_name(info['title']) != normalize_name(row['title']):
        raise media.Problem('wy_changed')
    return address


def collect(row, target, minimum, ticket):
    # Immediate submissions carry a stream. Manual selections re-resolve the
    # private share and check the video identity before writing any media.
    share, addr = ticket if isinstance(ticket, list) else (ticket, None)
    for attempt in range(2):
        if not addr:
            try:
                addr = refresh(row, share)
            except media.Problem as exc:
                return exc.code, {}
        code, result = media.collect_one(None, row, target, minimum, addr)
        if code in ('accepted', 'gv_invalid', 'gv_quality', 'disk_full', 'gv_unsafe'):
            return code, result
        if code != 'direct_expired':
            break
        addr = None
    return 'wy_media', {}
