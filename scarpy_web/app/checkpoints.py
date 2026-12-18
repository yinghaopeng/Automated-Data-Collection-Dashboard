"""Immutable precheck inputs and an OS-owned lock for resumable batches."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import os

from batch_contract import write_json_atomic


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def contained(batch: Path, relative: str) -> Path:
    path = (batch / relative).resolve()
    if not path.is_relative_to(batch.resolve()) or not path.is_file():
        raise ValueError('Checkpoint artifact missing or outside its batch')
    return path


def seal(batch: Path, platform: str) -> dict | None:
    target = batch / 'checkpoint.json'
    if target.exists():
        return load_checkpoint(batch)
    report = json.loads((batch / 'platform_report.json').read_text(encoding='utf-8'))
    stage = report.get('stages', {}).get('precheck', {})
    passed = stage.get('artifacts', {}).get('passed_csv')
    if not passed or stage.get('status') not in ('completed', 'failed'):
        return None
    files = {'config': 'config.json', 'passed_csv': passed}
    if stage.get('artifacts', {}).get('excluded_csv'):
        files['excluded_csv'] = stage['artifacts']['excluded_csv']
    checkpoint = {'schema_version': 1, 'platform': platform, 'files': {},
                  'precheck_report': report}
    for key, relative in files.items():
        path = contained(batch, relative)
        checkpoint['files'][key] = {'path': relative, 'sha256': digest(path)}
    write_json_atomic(target, checkpoint)
    return checkpoint


def load_checkpoint(batch: Path) -> dict:
    checkpoint = json.loads((batch / 'checkpoint.json').read_text(encoding='utf-8'))
    if checkpoint.get('schema_version') != 1 or checkpoint.get('platform') not in ('youtube', 'bilibili'):
        raise ValueError('Unsupported checkpoint')
    for item in checkpoint['files'].values():
        if digest(contained(batch, item['path'])) != item['sha256']:
            raise ValueError('Prechecked inputs changed; create a new precheck batch')
    return checkpoint


@contextmanager
def batch_lock(batch: Path):
    """Released by the OS even after a forced process termination."""
    path = batch / '.execution.lock'
    handle = path.open('a+b')
    try:
        if path.stat().st_size == 0:
            handle.write(b'0')
            handle.flush()
        handle.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError('This batch is already being executed') from exc
        yield
    finally:
        handle.close()
