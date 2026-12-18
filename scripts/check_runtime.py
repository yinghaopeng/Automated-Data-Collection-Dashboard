"""Check local dependencies without submitting jobs or contacting media sites."""
from pathlib import Path
import subprocess
import sys

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / 'scarpy_web/app'))
import release_paths as paths


def run(name, command, extra=None):
    env = paths.worker_env()
    env.update(extra or {})
    result = subprocess.run(command, cwd=paths.RUNTIME / 'tmp', env=env, text=True,
                            stdout=subprocess.PIPE, timeout=60, check=True)
    print(name, result.stdout.strip().splitlines()[0] if result.stdout.strip() else 'OK')


def main():
    python = paths.MAIN / 'bin/python'
    run('Python', [python, '-I', '-B', '-c', 'import requests,pandas,sqlite3,sys; print(sys.version.split()[0])'])
    for folder in (python.parent, paths.BILI_FFMPEG.parent):
        for name in ('ffmpeg', 'ffprobe'):
            run(folder.parent.name, [folder / name, '-version'])
    run('yt-dlp', [python, '-B', '-c', 'import yt_dlp,yt_dlp_ejs; from yt_dlp.version import __version__; print(__version__)'],
        {'PYTHONPATH': str(paths.YOUTUBE / 'packages')})
    run('Deno', [paths.YOUTUBE / 'bin/deno', '--version'], {'DENO_NO_UPDATE_CHECK': '1'})
    run('BBDownT', [paths.BBDOWN, '--version'])
    run('Wanyi', [paths.WANYI, '-I', '-B', '-c', 'from wanyi_watermark.resolver import resolve_media'])
    run('Chromium', [python, '-B', '-c', """
from playwright.sync_api import sync_playwright
with sync_playwright() as pw:
    browser = pw.chromium.launch(headless=True)
    try:
        print(browser.version)
    finally:
        browser.close()
"""], paths.browser_environment())
    if not paths.executable(paths.BILI / 'headless-search/search-bilibili'):
        raise SystemExit('Bilibili search entry is not executable')
    print('Runtime checks passed.')


if __name__ == '__main__':
    main()
