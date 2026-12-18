"""Local readiness checks. No websites are contacted and no secrets are printed."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from task_config import resolve_tool, validate_config


def diagnose(configs: dict[str, dict], output_root: Path, *, check_only=False, launch_tools=True, search_required=True) -> dict:
    checks = []

    def add(name, ok, detail):
        checks.append({'name': name, 'status': 'ok' if ok else 'error', 'detail': detail})

    add('python', sys.version_info >= (3, 10), sys.version.split()[0])
    for platform, config in configs.items():
        try:
            validate_config(config)
            add(f'{platform}.config', True, 'valid')
        except (TypeError, ValueError) as exc:
            add(f'{platform}.config', False, str(exc))
        modules = (['playwright', 'requests', 'bs4'] if search_required else []) if platform == 'bilibili' else ['yt_dlp']
        if config.get('language', {}).get('enabled'):
            modules.append('faster_whisper')
            model = config['language'].get('model_path', '')
            add(f'{platform}.language_model', bool(model and Path(model).is_dir()), 'local model directory required; no implicit model download')
            if model and Path(model).is_dir() and importlib.util.find_spec('faster_whisper') is not None:
                # Native inference libraries can abort without a Python exception.
                # Probe them in a bounded subprocess before a paid download.
                code = ("import sys,json,numpy as np; from faster_whisper import WhisperModel; "
                        "m=WhisperModel(sys.argv[1],device='cpu',compute_type='int8',cpu_threads=4,local_files_only=True); "
                        "targets=json.loads(sys.argv[2]); assert set(targets)<=set(m.supported_languages),'unsupported language'; "
                        "segments,info=m.transcribe(np.zeros(16000,dtype=np.float32),vad_filter=True); list(segments)")
                from language_check import normalize_language
                targets = [normalize_language(v) for v in config['language'].get('targets', [])]
                try:
                    probe = subprocess.run([sys.executable, '-c', code, model, json.dumps(targets)], capture_output=True, timeout=45)
                    add(f'{platform}.language_runtime', probe.returncode == 0, f'local model/VAD probe exit={probe.returncode}')
                except (OSError, subprocess.TimeoutExpired) as exc:
                    add(f'{platform}.language_runtime', False, type(exc).__name__)
        for name in modules:
            add(f'{platform}.{name}', importlib.util.find_spec(name) is not None, 'Python dependency')
        dl = config.get('download', {})
        needed = {'ffmpeg': config.get('tools', {}).get('ffmpeg', 'ffmpeg')}
        if not check_only:
            needed['ffprobe'] = config.get('tools', {}).get('ffprobe', 'ffprobe')
        if platform == 'bilibili':
            needed['bbdown'] = dl.get('bbdown') or 'BBDown'
            channel = config.get('browser', {}).get('channel', 'chromium')
            try:
                if search_required:
                    from playwright.sync_api import sync_playwright
                    with sync_playwright() as p:
                        options = {'headless': True, 'timeout': 10000}
                        if channel != 'chromium':
                            options['channel'] = channel
                        browser = p.chromium.launch(**options)
                        browser.close()
                    add('bilibili.browser', True, f'{channel}: launched locally')
            except Exception as exc:
                add('bilibili.browser', False, f'{channel}: {type(exc).__name__}')
        elif not check_only and dl.get('external_downloader'):
            needed['external_downloader'] = dl['external_downloader']
        for name, value in needed.items():
            resolved = resolve_tool(value, Path.cwd())
            exists = bool(shutil.which(resolved) or Path(resolved).is_file())
            if exists and launch_tools:
                try:
                    flag = '-version' if name in ('ffmpeg', 'ffprobe') else '--help' if name == 'bbdown' else '--version'
                    result = subprocess.run([resolved, flag], cwd=str(Path(resolved).parent) if Path(resolved).is_file() else None,
                                            capture_output=True, timeout=10, check=False)
                    exists = result.returncode == 0
                except (OSError, subprocess.TimeoutExpired):
                    exists = False
            add(f'{platform}.{name}', exists, 'executable launch checked' if launch_tools else 'executable located')
        cookie = dl.get('cookies_file') if dl.get('use_cookies') else config.get('browser', {}).get('cookies_file') if search_required else None
        if cookie:
            add(f'{platform}.cookies', Path(cookie).is_file(), 'file existence only; login validity not tested')
    try:
        output_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=output_root) as file:
            file.write(b'probe')
        add('output', True, 'writable')
        free = shutil.disk_usage(output_root).free
        add('disk_space', free > 1024 ** 3, f'{free // (1024 ** 2)} MiB free')
    except OSError as exc:
        add('output', False, type(exc).__name__)
    return {'schema_version': 1, 'python': sys.executable,
            'status': 'ready' if all(c['status'] == 'ok' for c in checks) else 'not_ready',
            'network_tested': False, 'checks': checks}
