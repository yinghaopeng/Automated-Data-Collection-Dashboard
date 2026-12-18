"""Paths shared by the release service and its detached workers."""
import json
import os
import sys
from pathlib import Path

WEB = Path(__file__).resolve().parents[1]
BASE = WEB.parent
RUNTIME = BASE / 'runtime'
MAIN = RUNTIME / 'main'
BROWSER = RUNTIME / 'browser'
YOUTUBE = RUNTIME / 'youtube'
BILI = BASE / 'bili_project'
BBDOWN = RUNTIME / 'bbdown' / 'BBDownT_linux-x64'
BILI_FFMPEG = RUNTIME / 'bili-media/bin/ffmpeg'
WANYI = BASE / 'wanyi/.venv/bin/python'


def read_settings(name):
    config = WEB / 'config'
    p = config / (name + '.json')
    if not p.is_file():
        p = config / (name + '.example.json')
    return json.loads(p.read_text(encoding='utf-8-sig'))


CFG = read_settings('web')
PORT = int(CFG.get('port', 18766))
if not 1024 <= PORT <= 65535 or PORT == 18765:
    raise ValueError('请选择独立的非特权端口，18765 已留给原服务。')
# Only a private subtree of the release can hold data for this instance.
data_path = Path(os.environ.get('SCARPY_DATA_DIR') or CFG.get('data_dir', 'data'))
DATA = (WEB / data_path).resolve()
if (not DATA.is_relative_to(WEB) or DATA == WEB or
        DATA.relative_to(WEB).parts[0] in ('app', 'bin', 'config', 'logs', 'run', 'tests', 'private_cookies')):
    raise ValueError('数据目录应位于独立看板的工作目录内。')
HISTORY = DATA / 'history'
SETTINGS = DATA / '.settings'
YOUTUBE_CONFIG = SETTINGS / 'youtube.json'
AGENT_CONFIG = SETTINGS / 'agent.json'
PROVIDERS = CFG.get('providers', {})


def enabled(name):
    return PROVIDERS.get(name, True) is True


def executable(p):
    return p.is_file() and os.access(p, os.X_OK)


def browser_ready():
    return (BROWSER / 'python/playwright').is_dir() and any(
        executable(f) for f in (BROWSER / 'browsers').glob('chromium*/**/chrome-headless-shell'))


def browser_environment():
    return dict(PYTHONPATH=str(BROWSER / 'python'),
                PLAYWRIGHT_BROWSERS_PATH=str(BROWSER / 'browsers'),
                LD_LIBRARY_PATH=os.pathsep.join([str(BROWSER / 'sysroot/usr/lib/x86_64-linux-gnu'),
                                                  str(MAIN / 'lib')]))


def worker_env():
    # A private HOME prevents tools from silently reusing user profiles.
    home, tmp = RUNTIME / 'home', RUNTIME / 'tmp'
    for folder in (home, tmp):
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return dict(PATH=os.pathsep.join([str(MAIN / 'bin'), str(YOUTUBE / 'bin'), '/usr/bin', '/bin']),
                LANG='C.UTF-8', LC_ALL='C.UTF-8', HOME=str(home), TMPDIR=str(tmp),
                XDG_CACHE_HOME=str(home / '.cache'), XDG_CONFIG_HOME=str(home / '.config'),
                PYTHONNOUSERSITE='1', PYTHONDONTWRITEBYTECODE='1',
                PYTHONPATH=str(WEB / 'app'), OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1',
                SCARPY_DATA_DIR=str(DATA), SCARPY_AGENT_CONFIG=str(AGENT_CONFIG),
                DOTNET_CLI_HOME=str(home), DOTNET_CLI_TELEMETRY_OPTOUT='1',
                DOTNET_BUNDLE_EXTRACT_BASE_DIR=str(home / '.net'))


def _write(path, settings):
    tmp = path.with_name('.' + path.name + '.' + str(os.getpid()))
    try:
        with tmp.open('x', encoding='utf-8') as stream:
            json.dump(settings, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def initialize():
    # Only derived files are regenerated. Existing records remain authoritative.
    from history_page import catalog_write
    from contextlib import closing
    from youtube_auto import connect, init_schema, STATE
    os.umask(0o077)
    for folder in (DATA, HISTORY, SETTINGS, STATE, DATA / 'batches',
                   WEB / 'private_cookies', WEB / 'logs', WEB / 'run'):
        if folder.resolve() != folder:
            raise RuntimeError('请使用副本内部的实际目录。')
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    yt = read_settings('youtube')
    for section in (yt['discover'], yt['download'], yt['quality'], yt['reports'],
                    yt['search'], yt['search']['filter_report']):
        for key in ('output_dir', 'input_csv', 'output_root', 'archive_file', 'report_dir', 'reject_dir'):
            if key not in section:
                continue
            value = Path(section[key])
            if value.parts and value.parts[0] == 'data':
                value = Path(*value.parts[1:])
            dest = (DATA / value).resolve()
            if not dest.is_relative_to(DATA):
                raise ValueError('采集输出路径超出副本数据目录。')
            section[key] = str(dest)
    yt['tools'].update(ffmpeg=str(MAIN / 'bin/ffmpeg'), ffprobe=str(MAIN / 'bin/ffprobe'))
    agent = read_settings('agent')
    agent['paths'].update(youtube_config=str(YOUTUBE_CONFIG), topic_batches_root=str(DATA / 'batches'))
    _write(YOUTUBE_CONFIG, yt)
    _write(AGENT_CONFIG, agent)
    with catalog_write(HISTORY) as catalog:
        if not isinstance(catalog.get('records'), list) or not isinstance(catalog.get('batches'), list):
            raise ValueError('历史目录结构异常，保留原记录。')
    with closing(connect()) as db:
        init_schema(db)
