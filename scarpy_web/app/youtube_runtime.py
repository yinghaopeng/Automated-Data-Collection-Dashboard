"""Private runtime and per-request, non-persistent cookie jar for web workers."""
import io
import os
from pathlib import Path
import release_paths as paths23
import sys

ROOT = Path(__file__).resolve().parent.parent
RUNTIME = paths23.YOUTUBE
SESSION = ROOT / 'private_cookies' / 'youtube-cookies.txt'


def public_mode():
    # Only a missing file enables a public request. A bad or rejected login
    # must remain visible to the user instead of silently changing identity.
    return paths23.CFG.get('youtube_public_without_session') is True and not os.path.lexists(SESSION)


def web_environment(env=None, *, require_session=True):
    env = dict(os.environ if env is None else env)
    if not ((RUNTIME / 'packages/yt_dlp').is_dir() and os.access(RUNTIME / 'bin/deno', os.X_OK)):
        raise RuntimeError('YouTube 运行环境未就绪。')
    public = public_mode()
    if require_session and not public and (not SESSION.is_file() or SESSION.is_symlink() or not os.access(SESSION, os.R_OK)):
        raise RuntimeError('YouTube 登录文件不可用。')
    env.update(
        PATH=os.pathsep.join([str(RUNTIME / 'bin'), str(Path(sys.executable).parent), env.get('PATH', '')]),
        PYTHONPATH=os.pathsep.join([str(RUNTIME / 'packages'), str(ROOT / 'app')]),
        DENO_DIR=str(RUNTIME / 'deno-cache'), DENO_NO_UPDATE_CHECK='1',
        XDG_CACHE_HOME=str(RUNTIME / 'cache'), PYTHONDONTWRITEBYTECODE='1',
        SCARPY_YOUTUBE_WEB='0' if public else '1')
    return env


def with_session(options):
    # yt-dlp saves modified cookies on close. Never give it the actual filename.
    if not SESSION.is_file() or SESSION.is_symlink():
        raise ValueError('Invalid YouTube cookie file')
    session = SESSION.read_text(encoding='utf-8-sig')
    if not session.startswith(('# Netscape HTTP Cookie File', '# HTTP Cookie File')):
        raise ValueError('Invalid YouTube cookie file')
    return {**options, 'cookiefile': io.StringIO(session)}


def login_hint():
    if public_mode():
        return ''
    try:
        current = SESSION.stat().st_mtime_ns
    except OSError:
        return '未找到服务器上的 YouTube 登录文件。'
    try:
        if (RUNTIME/'login-warning').read_text().strip() == str(current):
            return 'YouTube 要求确认登录，请检查服务器上的 Cookie 后再试。'
    except OSError:
        pass
    return ''


def error_type(message):
    text = str(message).lower()
    if any(token in text for token in ('sign in', 'login required', 'cookie file',
                                       'cookies are no longer valid', 'confirm you', 'http error 401')):
        try:
            (RUNTIME/'login-warning').write_text(str(SESSION.stat().st_mtime_ns))
        except OSError:
            pass
        return 'login_required'
    if any(token in text for token in ('too many requests', 'rate-limit', 'rate limit', 'http error 429',
                                       'http error 403', 'http error 412')):
        return 'check_limited'
    if any(token in text for token in ('page needs to be reloaded', 'challenge solving failed')):
        return 'runtime_error'
    return ''
