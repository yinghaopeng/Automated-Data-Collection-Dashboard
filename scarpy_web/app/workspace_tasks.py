"""Persistent search and download tasks for the workbench."""
from __future__ import annotations

import csv
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
import traceback
from uuid import uuid4

from process_control import ExecutionStopped


MAX_RESULTS = 200
JOB_ID = re.compile(r'[0-9a-f]{24}')
ACTIVE = {'queued', 'running'}


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def read_optional_json(path):
    try:
        return read_json(path)
    except FileNotFoundError:
        return {}


def save_task(path, task):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(task, ensure_ascii=False, allow_nan=False), encoding='utf-8')
    temporary.replace(path)


def csv_rows(path):
    with path.open(encoding='utf-8-sig', newline='') as handle:
        return list(csv.DictReader(handle))


class RequestError(ValueError):
    pass


def search_fields(data):
    keyword = data.get('keyword')
    if not isinstance(keyword, str) or not 0 < len(keyword.strip()) <= 200 or '\0' in keyword:
        raise RequestError('请输入 1 至 200 个字符的关键词。')
    min_duration = data.get('min_duration')
    min_height = data.get('min_height')
    max_results = data.get('max_results')
    if (type(min_duration) is not int or min_duration not in (0, 300, 600)
            or type(min_height) is not int or min_height not in (0, 720, 1080)):
        raise RequestError('时长或画质选项无效。')
    if type(max_results) is not int or not 1 <= max_results <= MAX_RESULTS:
        raise RequestError(f'候选上限应为 1 至 {MAX_RESULTS} 的整数。')
    return {'keyword': keyword.strip(), 'min_duration': min_duration, 'min_height': min_height,
            'max_results': max_results}


def make_job_id(now):
    return f'{now:016x}{uuid4().hex[:8]}'


def download_snapshots(sources):
    downloads = [(job, source) for source in sources for job in source.task_paths('download')]
    downloads.sort(key=lambda entry: entry[0].parent.name, reverse=True)
    return [source.download_snapshot(job) for job, source in downloads[:30]]


class WorkspaceTasks:
    platform: str
    worker_path: Path
    video_id: re.Pattern[str]

    def __init__(self, directory):
        self.directory = directory
        self.lock = threading.Lock()
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)

    def task_paths(self, kind):
        return sorted((self.directory / kind).glob('*/task.json'), reverse=True)

    def load_task(self, path):
        task = read_json(path)
        if task['status'] in ACTIVE:
            pid = task.get('pid')
            if pid:
                try:
                    args = Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')
                except OSError:
                    args = []
                live = os.fsencode(str(path)) in args and os.fsencode(self.worker_path) in args
            else:
                live = time.time() - task['created_at'] < 30
            if not live:
                task.update(status='failed', message='任务进程已中断，可重新提交。')
        task.pop('pid', None)
        task['platform'] = self.platform
        return task

    def search_snapshot(self, search_id=None):
        if search_id is None:
            path = next(iter(self.task_paths('search')), None)
        else:
            if not JOB_ID.fullmatch(search_id):
                raise RequestError('检索任务编号无效。')
            path = self.directory / 'search' / search_id / 'task.json'
            if not path.is_file():
                raise LookupError('找不到这次检索，请重新检索。')
        return self.load_task(path) if path else None

    def snapshot(self, search_id=None, download_sources=None):
        return {'search': self.search_snapshot(search_id),
                'downloads': download_snapshots(download_sources or (self,))}

    def create(self, kind, *, job_id=None, worker_input=subprocess.DEVNULL, **fields):
        now = time.time_ns()
        job_id = job_id or make_job_id(now)
        folder = self.directory / kind / job_id
        folder.mkdir(mode=0o700, parents=True)
        path = folder / 'task.json'
        task = dict(id=job_id, kind=kind, platform=self.platform, created_at=now / 1e9,
                    status='queued', **fields)
        save_task(path, task)
        try:
            with (folder / 'collector.log').open('ab') as log:
                process = subprocess.Popen(
                    [sys.executable, '-B', str(self.worker_path), str(path)],
                    cwd=self.worker_path.parent.parent, stdin=worker_input, stdout=log, stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            threading.Thread(target=process.wait, daemon=True).start()
        except OSError as exc:
            task.update(status='failed', message='服务器无法启动任务，请稍后重试。')
            save_task(path, task)
            raise RuntimeError(f'Could not launch {self.platform} task') from exc
        return task

    def submit_search(self, data):
        return self.create('search', **search_fields(data))

    def submit_download(self, data):
        search_id = data.get('search_id')
        ids = data.get('candidate_ids')
        if not isinstance(search_id, str) or not JOB_ID.fullmatch(search_id):
            raise RequestError('请先检索视频。')
        if (not isinstance(ids, list) or not 0 < len(ids) <= MAX_RESULTS
                or any(not isinstance(item, str) or not self.video_id.fullmatch(item) for item in ids)):
            raise RequestError('请选择至少一项通过预检的视频。')
        search = self.search_snapshot(search_id)
        available = {item['id']: item for item in search.get('candidates', []) if item['action'] == 'passed'}
        requested = set(ids)
        if search['status'] != 'completed' or requested - available.keys():
            raise RequestError('所选视频中有项目未通过预检，请刷新候选后重试。')
        selected = [video_id for video_id in available if video_id in requested]
        with self.lock:
            for task_path in self.task_paths('download')[:30]:
                task = self.load_task(task_path)
                if (task['status'] in ACTIVE and task['search_id'] == search_id
                        and task['candidate_ids'] == selected):
                    return task
            return self.create('download', search_id=search_id, candidate_ids=selected,
                               titles={video_id: available[video_id]['title'] for video_id in selected},
                               keyword=search['keyword'], min_duration=search['min_duration'],
                               min_height=search['min_height'], count=len(selected))


def run_task(path, search, download, label, *, lock_path=None):
    import fcntl

    task = read_json(path)
    folder = path.parent
    env = dict(os.environ, PATH=str(Path(sys.executable).parent) + os.pathsep + os.environ.get('PATH', ''))
    task['pid'] = os.getpid()
    save_task(path, task)
    # Each platform operation runs sequentially within its own queue. A workbench
    # restart leaves the detached worker and its persisted result intact.
    with (lock_path or folder.parent / 'worker.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        task['status'] = 'running'
        save_task(path, task)
        try:
            operation = search if task['kind'] == 'search' else download
            result = operation(task, folder, env)
        except ExecutionStopped:
            kind = '检索' if task['kind'] == 'search' else '下载'
            result = {'status': 'failed', 'message': f'{label} {kind}超时，可重试。'}
        except Exception:
            traceback.print_exc()
            result = {'status': 'failed', 'message': '服务器执行任务失败，可重试。'}
        task.update(result)
        task.pop('pid')
        save_task(path, task)
