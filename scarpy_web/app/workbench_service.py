#!/usr/bin/env python3
"""Manage the local workbench service for this deployment."""
import argparse
import fcntl
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent))
import release_paths as settings
ROOT = settings.WEB
APP = ROOT / "app" / "workspace_server.py"
HISTORY = settings.HISTORY
RUN = ROOT / "run"
LOG = ROOT / "logs" / "workbench.log"
PID_FILE = RUN / "workbench.pid"
PORT = settings.PORT
URL = f"http://127.0.0.1:{PORT}/"


def tracked_pid():
    try:
        pid = int(PID_FILE.read_text())
        if pid <= 1:
            return None
        command = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\x00")
    except (OSError, ValueError):
        return None
    return pid if os.fsencode(APP) in command and os.fsencode(HISTORY) in command else None


def ready():
    try:
        with urlopen(Request(URL, method="HEAD"), timeout=1) as response:
            return response.status == 200
    except (URLError, OSError):
        return False


def status():
    pid = tracked_pid()
    if not pid:
        print("Workbench is stopped.")
        return 1
    if not ready():
        print(f"Workbench PID {pid} has not answered at {URL}.", file=sys.stderr)
        return 1
    print(f"Workbench PID {pid} listening at {URL}.")
    return 0


def start():
    if tracked_pid():
        return status()
    import socket
    with socket.socket() as sock:
        if sock.connect_ex(('127.0.0.1', PORT)) == 0:
            raise RuntimeError(f'{PORT} is already in use')
    settings.initialize()
    LOG.parent.mkdir(exist_ok=True)
    with LOG.open("ab") as log:
        process = subprocess.Popen(
            [sys.executable, "-B", str(APP), "--directory", str(HISTORY), "--port", str(PORT)],
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            cwd=ROOT, start_new_session=True, env=settings.worker_env(),
        )
    PID_FILE.write_text(str(process.pid) + "\n")
    try:
        for _ in range(35):
            if process.poll() is not None:
                break
            if ready() and process.poll() is None:
                return status()
            time.sleep(0.15)
        raise RuntimeError(f"Workbench startup failed. Check {LOG}")
    except BaseException:
        if process.poll() is None:
            process.terminate()
        PID_FILE.unlink(missing_ok=True)
        raise


def stop():
    pid = tracked_pid()
    if pid:
        os.kill(pid, signal.SIGTERM)
        for _ in range(25):
            if not tracked_pid():
                break
            time.sleep(0.1)
        if tracked_pid():
            raise RuntimeError(f"Workbench PID {pid} is still stopping.")
    PID_FILE.unlink(missing_ok=True)
    print("Workbench is stopped.")
    return 0


def initialize():
    if tracked_pid():
        raise RuntimeError("Stop this release before reinitializing")
    settings.initialize()
    print(f"Initialized {HISTORY}")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("start", "status", "stop", "init"))
    args = parser.parse_args()
    RUN.mkdir(exist_ok=True)
    with (RUN / "workbench.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return {"init": initialize, "start": start, "status": status, "stop": stop}[args.action]()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError) as error:
        raise SystemExit(str(error))
