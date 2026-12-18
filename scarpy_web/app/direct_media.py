"""Validate browser media addresses without publishing signed URLs."""
import hashlib
import re
from urllib.parse import urlunsplit

import green_video as green
from workspace_tasks import RequestError


def origin(url):
    host = green.parsed_url(url, media=True).hostname
    if host.endswith('.ixigua.com') and ('-dy.' in host or 'dy_q=' in url):
        return '抖音'
    for suffix, name in (('douyinvod.com', '抖音'), ('xhscdn.com', '小红书'),
                         ('bilivideo.com', 'bilibili'), ('googlevideo.com', 'youtube')):
        if host == suffix or host.endswith('.' + suffix):
            return name
    return green.platform(url)


def inputs(text, title, limit):
    if not isinstance(text, str) or not isinstance(title, str):
        raise RequestError('请粘贴 HTTPS 视频直链，每行一条。')
    title = title.strip()
    if len(title) > 200 or re.search(r'(?i)https?://|[\x00-\x1f]', title):
        raise RequestError('请填写视频标题，不要填写网址。')
    rows, addresses = [], {}
    for line, raw in enumerate(text.splitlines(), 1):
        if not raw.strip():
            continue
        try:
            raw = raw.strip()
            u = green.parsed_url(raw, media=True)
            if not u.path.strip('/') or not raw.isascii() or len(raw) > 16384:
                raise green.Problem('gv_unsafe')
        except green.Problem:
            raise RequestError(f'第 {line} 行请使用完整的公开 HTTPS 视频直链。') from None
        url = urlunsplit((u.scheme, u.hostname, u.path, u.query, ''))
        key = hashlib.sha256(url.encode()).hexdigest()[:24]
        if key in addresses:
            continue
        source = origin(url)
        rows.append(dict(id=key, provider='direct', source=source,
                         title=title or f'{source} · 视频 {key[:10]}'))
        addresses[key] = url
    if not 1 <= len(rows) <= limit:
        raise RequestError(f'每次可提交 1 至 {limit} 条不同的视频直链。')
    if title and len(rows) > 1:
        raise RequestError('批量下载请清空单条视频标题。')
    return {'direct': dict(urls=rows, addresses=addresses)}


def probe(row, address):
    try:
        size = green.direct(address, None, None, probe=True)
        return dict(row, action='direct_ready', size=size)
    except green.Problem as exc:
        code = exc.code if exc.code in ('gv_unsafe','direct_invalid','direct_expired') else 'direct_failed'
    except TimeoutError:
        code = 'direct_timeout'
    except Exception:
        # Network exceptions can contain the requested path and its signature.
        code = 'direct_failed'
    return dict(row, action=code)
