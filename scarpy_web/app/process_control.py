"""Bounded subprocess execution, including descendant cleanup on cancellation."""
from __future__ import annotations

import os
from pathlib import Path
import signal
import subprocess
import threading
import time


class ExecutionStopped(RuntimeError):
    def __init__(self, status: str):
        self.status = status
        super().__init__(status)


def directory_bytes(root: Path) -> int:
    total = 0
    for path in root.rglob('*'):
        try:
            if path.is_file() and not path.is_symlink():
                total += path.stat().st_size
        except OSError:
            pass
    return total


def stop_tree(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    if os.name == 'nt':
        subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       creationflags=subprocess.CREATE_NO_WINDOW, timeout=15, check=False)
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def run_managed(command, *, timeout=1800, cancel: threading.Event | None = None,
                monitor_root: Path | None = None, max_bytes: int | None = None,
                minimum_free_bytes: int = 0, **kwargs):
    """No PIPE capture: callers supply a file, DEVNULL, or inherited output."""
    kwargs.pop('check', None)
    if kwargs.get('stdout') == subprocess.PIPE or kwargs.get('stderr') == subprocess.PIPE:
        raise ValueError('run_managed requires a file output, not PIPE')
    if timeout <= 0:
        raise ValueError('timeout must be positive')
    if os.name == 'nt':
        kwargs['creationflags'] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs['start_new_session'] = True
    process = subprocess.Popen(command, **kwargs)
    started = time.monotonic()
    last_disk_check = 0.0
    try:
        while process.poll() is None:
            now = time.monotonic()
            if cancel is not None and cancel.is_set():
                raise ExecutionStopped('interrupted')
            if now - started >= timeout:
                raise ExecutionStopped('timeout')
            if monitor_root is not None and now - last_disk_check >= 1:
                import shutil
                if max_bytes is not None and directory_bytes(monitor_root) >= max_bytes:
                    raise ExecutionStopped('size_limit')
                if minimum_free_bytes and shutil.disk_usage(monitor_root).free < minimum_free_bytes:
                    raise ExecutionStopped('disk_full')
                last_disk_check = now
            time.sleep(0.1)
        return subprocess.CompletedProcess(command, process.returncode)
    except BaseException:
        stop_tree(process)
        raise
