"""BugPk's public Douyin API. Signed media addresses stay inside workers."""
import hashlib
import http.client
import json
import re
from urllib.parse import parse_qs, urlsplit

import green_video as media
from history_page import normalize_name
from workspace_tasks import RequestError

API = 'https://api.bugpk.com/api/douyin'
LONG = {'douyin.com', 'www.douyin.com', 'm.douyin.com', 'www.iesdouyin.com', 'iesdouyin.com'}
CDNS = ('douyinvod.com', 'douyin.com', 'iesdouyin.com', 'ixigua.com', 'usergrowth.com.cn')
NUMBER = re.compile(r'[0-9]{15,22}')
MAX_JSON = 1024 * 1024
MESSAGES = {
    'skipped_resolution': 'BugPk 返回的画质低于所选下限。',
    'bp_unavailable': 'BugPk 未返回可下载的视频，请确认链接为公开的抖音视频。',
    'bp_nonvideo': '仅支持单条视频，暂不采集图集或实况照片。',
    'bp_limit': 'BugPk 暂时限制访问，请稍后再试。',
    'bp_timeout': 'BugPk 请求超时，请稍后再试。',
    'bp_changed': '解析结果与原视频不一致，请重新确认链接。',
    'bp_media': '抖音视频地址不可用，请重新解析或改用视频直链。',
    'bp_failed': 'BugPk 服务暂不可用，请稍后再试。',
}


def canonical(url):
    """Strip tracking fields before persisting or sending a public URL."""
    u = urlsplit(media.original(url))
    if u.hostname == 'v.douyin.com' and re.fullmatch(r'/[A-Za-z0-9_-]{4,64}/?', u.path):
        return 'https://v.douyin.com' + u.path.rstrip('/') + '/'
    if u.hostname in LONG:
        m = re.fullmatch(r'/(?:share/)?(?:video|note)/([0-9]{15,22})/?', u.path)
        ids = parse_qs(u.query, keep_blank_values=True).get('modal_id', [])
        if m and (not ids or ids == [m[1]]):
            return 'https://www.douyin.com/video/' + m[1]
        if not m and len(ids) == 1 and NUMBER.fullmatch(ids[0]):
            return 'https://www.douyin.com/video/' + ids[0]
    raise media.Problem('gv_unsafe')


def inputs(text, limit):
    if not isinstance(text, str):
        raise RequestError('请粘贴抖音视频链接。')
    urls = {}
    for line, raw in enumerate(text.splitlines(), 1):
        if not raw.strip():
            continue
        parts = re.findall(r'https?://[^\s<>"，。！、]+', raw, re.I)
        try:
            if len(parts) != 1:
                raise media.Problem('gv_unsafe')
            urls[canonical(parts[0])] = None
        except (media.Problem, ValueError):
            raise RequestError(f'第 {line} 行请提供一条公开抖音视频链接或 v.douyin.com 短链。') from None
    if not 1 <= len(urls) <= limit:
        raise RequestError(f'每次可提交 1 至 {limit} 条不同的抖音视频链接。')
    return {'bugpk': {'urls': list(urls)}}


def fetch(url):
    import requests
    try:
        with requests.Session() as session:
            session.trust_env = False
            with session.get(API, params={'url': url}, timeout=(6, 20), allow_redirects=False,
                             headers={'Accept': 'application/json'}, stream=True) as r:
                if r.status_code in (401, 403, 429):
                    raise media.Problem('bp_limit')
                if r.status_code != 200:
                    raise media.Problem('bp_failed')
                raw = bytearray()
                for block in r.iter_content(16384):
                    raw.extend(block)
                    if len(raw) > MAX_JSON:
                        raise media.Problem('bp_failed')
                return json.loads(raw)
    except requests.Timeout:
        raise media.Problem('bp_timeout') from None
    except (requests.RequestException, ValueError, RecursionError):
        raise media.Problem('bp_failed') from None


def number(value):
    try:
        n = int(float(value))
        return n if 0 < n < 2**53 else 0
    except (TypeError, OverflowError, ValueError):
        return 0


def streams(data):
    backups = data.get('video_backup')
    tracks = [data] + (backups[:8] if isinstance(backups, list) else [])
    seen = set()
    for track in tracks:
        address = track.get('url') if isinstance(track, dict) else None
        if not isinstance(address, str) or len(address) > 16384 or not address.isascii():
            continue
        try:
            host = media.parsed_url(address, media=True).hostname
        except media.Problem:
            continue
        if address in seen or not any(host == d or host.endswith('.' + d) for d in CDNS):
            continue
        seen.add(address)
        yield address, min(number(track.get('width')), number(track.get('height')))


def lookup(url):
    url = canonical(url)
    payload = fetch(url)
    if not isinstance(payload, dict):
        raise media.Problem('bp_failed')
    if str(payload.get('code')) in ('401', '403', '429'):
        raise media.Problem('bp_limit')
    data = payload.get('data')
    if str(payload.get('code')) != '200' or not isinstance(data, dict):
        raise media.Problem('bp_unavailable')
    if data.get('type') in ('images', 'image', 'live', 'album', 'note'):
        raise media.Problem('bp_nonvideo')
    extra = data.get('extra')
    extra = extra if isinstance(extra, dict) else {}
    vid = str(extra.get('aweme_id') or '')
    if vid:
        target = 'https://www.douyin.com/video/' + vid
        if not NUMBER.fullmatch(vid) or ('/video/' in url and url != target):
            raise media.Problem('bp_changed')
        url = target
    title = data.get('title') or data.get('desc')
    title = ' '.join(title.split())[:500] if isinstance(title, str) else ''
    if not title or re.search(r'https?://', title, re.I):
        title = '抖音视频 ' + url.rstrip('/').split('/')[-1]
    duration = number(data.get('duration')) or number(extra.get('duration_ms')) // 1000
    tracks = list(streams(data))
    if not tracks:
        raise media.Problem('bp_media' if data.get('url') else 'bp_unavailable')
    return dict(title=title, url=url, duration_seconds=duration), tracks


def candidate(url):
    ident = hashlib.sha256(url.encode()).hexdigest()[:24]
    return dict(provider='bugpk', source='抖音', url=url, id=ident, title=url)


def probe(row, tracks, minimum):
    """Require a readable video header. The saved file is verified separately."""
    for idx, (address, height) in enumerate(tracks[:3]):
        if minimum and height and height < minimum:
            continue
        try:
            size = media.direct(address, None, None, probe=True)
        except media.Problem as exc:
            if exc.code == 'gv_unsafe':
                raise
            continue
        except (OSError, ValueError, http.client.HTTPException):
            continue
        row.update(action='bp_ready', size=size, height=height)
        return [a for a, h in tracks[idx:idx+3] if not h or h >= minimum]
    if all(h and h < minimum for _, h in tracks):
        raise media.Problem('skipped_resolution')
    raise media.Problem('bp_media')


def history_urls(verified):
    found = {}
    for (_, source, link), title in verified.items():
        if source == '抖音':
            try:
                found[canonical(link)] = title
            except (media.Problem, ValueError):
                pass
    return found


def collect(row, target, minimum, addresses):
    # A delayed selection or an expired ticket requires fresh media URLs.
    # Only the original, public Douyin URL and the selected metadata persist.
    code = 'bp_media'
    for fresh in (False, True):
        if fresh:
            try:
                fields, tracks = lookup(row['url'])
                if (fields['url'] != row['url'] or
                        normalize_name(fields['title']) != normalize_name(row['title'])):
                    return 'bp_changed', {}
                addresses = [a for a, h in tracks if not h or h >= minimum][:3]
                if not addresses:
                    return 'skipped_resolution', {}
            except media.Problem as exc:
                return exc.code, {}
        for address in addresses or []:
            code, result = media.collect_one(None, row, target, minimum, address)
            if code in ('accepted', 'gv_unsafe', 'disk_full'):
                return code, result
            if code == 'gv_quality':
                return code, {}
        if code != 'direct_expired' and addresses:
            break
    return ('gv_invalid' if code == 'gv_invalid' else 'bp_media'), {}
