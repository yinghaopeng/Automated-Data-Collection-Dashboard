"""Run the deployed YouTube collector for the loopback workbench."""
from __future__ import annotations

from argparse import Namespace
import hashlib
import json
from pathlib import Path
import release_paths as paths23
import re
import subprocess
import sys
from urllib.parse import parse_qs, urlsplit

from process_control import run_managed
from youtube_runtime import web_environment, error_type
from task_config import effective_config
from workspace_tasks import ACTIVE, WorkspaceTasks, csv_rows, read_json, read_optional_json, run_task


ROOT = Path(__file__).resolve().parent.parent
PIPELINE = ROOT / 'app' / 'platforms' / 'youtube' / 'run_youtube_pipeline.py'
COLLECT = ROOT / 'bin' / 'collect-youtube'
CONFIG = paths23.YOUTUBE_CONFIG
VIDEO_ID = re.compile(r'[A-Za-z0-9_-]{11}')


class YoutubeTasks(WorkspaceTasks):
    platform = 'youtube'
    worker_path = Path(__file__).resolve()
    video_id = VIDEO_ID

    @classmethod
    def for_workspace(cls, directory):
        if (paths23.enabled('youtube') and Path(directory).resolve() == paths23.HISTORY
                and paths23.executable(paths23.YOUTUBE / 'bin/deno')
                and (paths23.YOUTUBE / 'packages/yt_dlp').is_dir()
                and all(path.is_file() for path in (CONFIG, PIPELINE, COLLECT))):
            return cls(paths23.DATA / 'web_tasks')

    def download_snapshot(self, path):
        task = self.load_task(path)
        titles = task.pop('titles', None)
        if 'items' in task:
            return task
        if titles is None:
            search = read_optional_json(self.directory / 'search' / task['search_id'] / 'task.json')
            titles = {item['id']: item['title'] for item in search.get('candidates', [])}
        report_path = next(iter((paths23.DATA / 'batches' / task['id']).glob('*/run_report.json')), None)
        task['items'] = download_items(task, report_path.parent if report_path else None, titles)
        return task


def candidate_results(batch):
    discovery = {row['video_url']: row['title']
                 for row in csv_rows(batch / 'search' / 'youtube_search_results.csv')}
    rows = csv_rows(batch / 'precheck' / 'passed.csv') + csv_rows(batch / 'precheck' / 'excluded.csv')
    candidates = {}
    for row in sorted(rows, key=lambda item: int(item['index'])):
        parts = urlsplit(row['url'])
        video_id = parse_qs(parts.query).get('v', [''])[0]
        if parts.netloc != 'www.youtube.com' or parts.path != '/watch' or not VIDEO_ID.fullmatch(video_id):
            continue
        candidates[video_id] = {
            'id': video_id,
            'title': row['title'] or discovery.get(row['url']) or video_id,
            'duration_seconds': float(row['duration_seconds']) if row['duration_seconds'] else None,
            'height': int(float(row['chosen_height'] or row['max_available_height'] or 0)),
            'action': (error_type(row.get('reason')) or row['action']) if row['action']=='failed_metadata' else row['action'],
        }
    return list(candidates.values())


def search_youtube(task, folder, env):
    configuration = effective_config('youtube', CONFIG, Namespace(
        min_duration=task['min_duration'], min_height=task['min_height'],
    ))
    config_path = folder / 'youtube.json'
    config_path.write_text(json.dumps(configuration, ensure_ascii=False), encoding='utf-8')
    limit = str(task['max_results'])
    batch = folder / 'precheck_run'
    run_managed(
        [sys.executable, '-B', str(PIPELINE), f'--keyword={task["keyword"]}',
         '--config', str(config_path), '--check-only', '--max-results', limit,
         '--preview-limit', limit, '--batch-dir', str(batch)],
        cwd=ROOT, env=web_environment(env), stdin=subprocess.DEVNULL,
    )
    report = read_json(batch / 'run_report.json')
    if report['status'] == 'no_candidates':
        return {'status': 'completed', 'candidates': []}
    if report['status'] not in ('checked', 'checked_with_errors'):
        return {'status': 'failed', 'message': 'YouTube 检索失败，可重试。'}
    candidates = candidate_results(batch)
    outcome = {'status': 'completed', 'candidates': candidates}
    errors = sum(row['action'] == 'failed_metadata' for row in candidates)
    if errors:
        outcome['message'] = f'有 {errors} 项预检失败，可重试检索。'
    for code, notice in [('login_required', 'YouTube 需要更新登录凭据。'),
                         ('check_limited', 'YouTube 暂时限制请求，请稍后再试。'),
                         ('runtime_error', 'YouTube 暂时无法解析画质，请检查运行环境。')]:
        if any(row['action'] == code for row in candidates):
            outcome['message'] = notice
            break
    return outcome


ITEM_ERRORS = {
    'failed_metadata': '预检时无法读取视频信息',
    'skipped_duration': '复检时长未达要求',
    'skipped_resolution': '复检画质未达要求',
    'skipped_fps': '复检帧率未达要求',
    'download_failed': '采集脚本下载失败',
    'quality_failed': '音视频质检未通过',
    'language_rejected': '语言筛选未通过',
    'needs_review': '语言筛选待审核',
    'timeout': '处理超时',
    'size_limit': '已达批次大小上限',
    'disk_full': '服务器磁盘空间不足',
    'interrupted': '处理已中断',
}


def download_items(task, batch, titles):
    platform = batch / 'youtube' if batch else None
    states = read_optional_json(platform / 'execution_state.json').get('items', {}) if platform else {}
    excluded_path = platform / 'precheck' / 'excluded.csv' if platform else None
    excluded = {}
    if excluded_path and excluded_path.is_file():
        for row in csv_rows(excluded_path):
            query = parse_qs(urlsplit(row['url']).query)
            video_id = row.get('video_id') or query.get('v', [''])[0]
            excluded[video_id] = row['action']

    items = []
    active = task['status'] in ACTIVE
    for video_id in task['candidate_ids']:
        key = 'youtube_' + video_id
        state = states.get(key, {})
        status = state.get('status') or excluded.get(video_id)
        item = {'id': video_id, 'title': titles.get(video_id) or video_id, 'status': 'queued'}
        if status == 'accepted':
            media = state.get('media', [])
            item.update(status='completed', percent=100, downloaded_bytes=sum(m['bytes'] for m in media))
        elif status == 'running' and active:
            item['status'] = 'preparing'
            progress = read_optional_json(platform / 'items' / key / 'progress.json')
            item.update(progress)
        elif status and status not in ('pending', 'running'):
            item.update(status='failed', message=ITEM_ERRORS.get(status, '处理失败'))
        elif not active:
            message = '处理已中断' if status == 'running' else '本批次未处理此视频'
            item.update(status='stopped', message=message)
        items.append(item)
    return items


def download_youtube(task, _folder, env):
    batch_root = paths23.DATA / 'batches' / task['id']
    selection = [f'--url=https://www.youtube.com/watch?v={video_id}' for video_id in task['candidate_ids']]
    command = [str(COLLECT), *selection, '--batch-root', str(batch_root),
               '--min-duration', str(task['min_duration']), '--min-height', str(task['min_height']),
               '--max-downloads', str(task['count'])]
    completed = subprocess.run(command, cwd=ROOT, env={**web_environment(env), 'SCARPY_WEB_PROGRESS': '1'},
                               stdin=subprocess.DEVNULL, check=False)
    report_path = next(iter(batch_root.glob('*/run_report.json')), None)
    if report_path is None:
        return {'status': 'failed', 'message': '采集脚本未生成批次，可重新提交。'}
    report = read_json(report_path)
    accepted = report.get('accepted_items', 0)
    success = completed.returncode == 0 and accepted == task['count']
    outcome = {
        'status': 'completed' if success else 'partial' if accepted else 'failed',
        'accepted': accepted,
    }
    if report.get('workspace_page'):
        outcome['batch_token'] = hashlib.sha256(str(report_path.parent.resolve()).encode()).hexdigest()
    if not success:
        outcome['message'] = '部分视频未通过下载或质检。' if accepted else '本批次没有视频通过下载和质检。'
    outcome['items'] = download_items({**task, **outcome}, report_path.parent, task.get('titles', {}))
    return outcome


if __name__ == '__main__':
    run_task(Path(sys.argv[1]), search_youtube, download_youtube, 'YouTube')
