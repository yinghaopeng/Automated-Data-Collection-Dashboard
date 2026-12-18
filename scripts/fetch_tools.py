"""Fetch pinned Linux x86-64 tools into the checkout. No system install."""
from __future__ import annotations

import hashlib
from pathlib import Path
import platform
import shutil
import subprocess
import tempfile
import time
from urllib.request import urlopen
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1] / 'runtime'
CHROME = '145.0.7632.6'
REVISION = '1208'
FOCAL_LIBS = [
    ('m/mesa/libgbm1_21.2.6-0ubuntu0.1~20.04.2_amd64.deb',
     '58b610bf61b00e2fb599d44c5247850ea422ff712085639224b0a1cbcee95e50'),
    ('w/wayland/libwayland-server0_1.18.0-1ubuntu0.1_amd64.deb',
     'c1470c26861afaaafda54c9b9802b55a7bcc873841c239d4a844f6f5160e2363'),
]


def fetch(tmp: Path, url: str, expected: str) -> Path:
    path = tmp / url.rsplit('/', 1)[-1]
    print('Downloading', path.name, flush=True)
    for attempt in range(3):
        try:
            with urlopen(url, timeout=60) as response, path.open('wb') as out:
                shutil.copyfileobj(response, out)
            with path.open('rb') as f:
                if hashlib.file_digest(f, 'sha256').hexdigest() != expected:
                    raise OSError(f'SHA256 mismatch: {path.name}')
            return path
        except OSError:
            if attempt == 2:
                raise
            time.sleep(3 * (attempt + 1))
    raise RuntimeError('No download attempted')


def main() -> None:
    if (platform.system(), platform.machine()) != ('Linux', 'x86_64'):
        raise SystemExit('Only Linux x86-64 is supported.')
    with tempfile.TemporaryDirectory(dir=ROOT) as name:
        tmp = Path(name)
        bb = fetch(tmp, 'https://github.com/LOVAHE/BBDownT/releases/download/v2.1.7/BBDownT_linux-x64',
                   '740fb5b68279fc542b71349e628501e1a19cf1cd687b1be644b5529054415427')
        deno = fetch(tmp, 'https://github.com/denoland/deno/releases/download/v2.9.9/deno-x86_64-unknown-linux-gnu.zip',
                     '96d071a7efe3104f3aab665ea4cfd7be8268a9b0e1ecdb4648b0108da91dd909')
        shell = fetch(tmp, f'https://storage.googleapis.com/chrome-for-testing-public/{CHROME}/linux64/chrome-headless-shell-linux64.zip',
                      '2536e97d8f410df0394b3e7c4252e88ce9f239f04f3af4e247a26caf45baf49e')
        with ZipFile(deno) as archive:
            executable = Path(archive.extract('deno', tmp))
        for source, dest in [(executable, ROOT / 'youtube/bin/deno'), (bb, ROOT / 'bbdown' / bb.name)]:
            dest.parent.mkdir(parents=True, exist_ok=True)
            source.chmod(0o700)
            source.replace(dest)
        browsers = ROOT / 'browser/browsers'
        browsers.mkdir(parents=True, exist_ok=True)
        unpack = tmp / 'browser'
        with ZipFile(shell) as archive:
            for member in archive.infolist():
                file = Path(archive.extract(member, unpack))
                if member.external_attr >> 16 & 0o111:
                    file.chmod(0o700)
        (unpack / 'INSTALLATION_COMPLETE').touch()
        unpack.rename(browsers / f'chromium_headless_shell-{REVISION}')
        os_info = platform.freedesktop_os_release()
        if os_info.get('ID') == 'ubuntu' and os_info.get('VERSION_ID') == '20.04':
            for suffix, checksum in FOCAL_LIBS:
                pkg = fetch(tmp, 'https://archive.ubuntu.com/ubuntu/pool/main/' + suffix, checksum)
                subprocess.run(['dpkg-deb', '-x', pkg, ROOT / 'browser/sysroot'], check=True)


if __name__ == '__main__':
    main()
