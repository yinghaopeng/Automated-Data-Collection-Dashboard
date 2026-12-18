"""Connect the server's Bilibili keyword search and BBDownT to the workbench."""
from __future__ import annotations

from datetime import datetime, timezone
from functools import cache
import hashlib
import json
import math
import os
from pathlib import Path
import release_paths as paths23
import re
import runpy
import subprocess
import sys
import time
import traceback

from batch_contract import prepare_batch_dir
from history_page import update_batch
from process_control import ExecutionStopped, run_managed
from result_page import generate
from workspace_tasks import ACTIVE, WorkspaceTasks, csv_rows, read_json, run_task, save_task


ROOT = Path(__file__).resolve().parent.parent
PROJECT = paths23.BILI
SEARCH = PROJECT / 'headless-search' / 'search-bilibili'
DOWNLOADER = PROJECT / 'MultiTask' / 'bilibili_videos_get_duration_Nonefiltered_V2_BBDownT.py'
BBDOWN = paths23.BBDOWN
VIDEO_ID = re.compile(r'BV[0-9A-Za-z]{10}')
PART = re.compile(r'^.*?开始解析P\d+[:：][^\n]*\n', re.MULTILINE)
PART_COUNT = re.compile(r'共计\s*(\d+)\s*个分P')
STREAM = re.compile(r'^\s*\d+\.\s+\[([^\]]+)\]\s+\[(\d+)x(\d+)\]\s+\[([^\]]+)\]([^\r\n]*)', re.MULTILINE)
AUDIO = re.compile(r'^\s*\d+\.\s+\[(M4A|FLAC|EAC3)\]([^\r\n]*)', re.MULTILINE | re.IGNORECASE)
SIZE = re.compile(r'\[~([\d.]+)\s*([KMGT]B)\]', re.IGNORECASE)
LOW_QUALITIES = ('480P 清晰', '360P 流畅', '240P 极速')
MEDIA_SUFFIXES = {'.mp4', '.mkv'}
TRANSFER_SUFFIXES = MEDIA_SUFFIXES | {'.vclip', '.aclip', '.m4s', '.vdata', '.adata'}


class BilibiliTasks(WorkspaceTasks):
    platform = 'bilibili'
    worker_path = Path(__file__).resolve()
    video_id = VIDEO_ID

    @classmethod
    def for_workspace(cls, directory):
        if (paths23.enabled('bilibili') and Path(directory).resolve() == paths23.HISTORY
                and DOWNLOADER.is_file() and paths23.browser_ready()
                and paths23.executable(paths23.BILI_FFMPEG)
                and paths23.executable(paths23.BILI_FFMPEG.with_name('ffprobe'))
                and all(p.is_file() and os.access(p, os.X_OK) for p in (SEARCH, BBDOWN))):
            return cls(paths23.DATA / 'bilibili_web_tasks')

    def download_snapshot(self, path):
        task = self.load_task(path)
        titles = task.pop('titles', {})
        if 'items' not in task:
            task['items'] = [
                {'id': video_id, 'title': titles.get(video_id, video_id), 'status': 'queued'}
                for video_id in task['candidate_ids']
            ]
        for item in task['items']:
            estimate = item.pop('estimated_bytes', None)
            if task['status'] == 'failed' and item['status'] in ('queued', 'preparing', 'checking'):
                item.update(status='stopped', message='处理已中断')
            if task['status'] not in ACTIVE or item['status'] != 'preparing':
                continue
            received = transfer_bytes(batch_path(task) / 'bilibili' / 'items' / item['id'])
            if received:
                item.update(status='downloading', downloaded_bytes=received)
                if estimate:
                    item.update(total_bytes=estimate, percent=min(99, received * 100 // estimate), estimated=True)
        return task


@cache
def native_downloader():
    # Reuse the deployed scheduler's BBDownT arguments and format preferences.
    return runpy.run_path(str(DOWNLOADER))


def video_url(video_id):
    return 'https://www.bilibili.com/video/' + video_id


def request_limited(text):
    return bool(re.search(r'HTTP\s+(?:412|429)\b', text))


def estimated_bytes(raw):
    size = SIZE.search(raw)
    if not size:
        return 0
    return int(float(size[1]) * 1024 ** ('KMGT'.index(size[2][0].upper()) + 1))


def quality_for_streams(info, min_height, settings):
    rank = {codec: index for index, codec in enumerate(settings['ENCODING_PRIORITY'].split(','))}
    videos = sorted([(label, min(int(width), int(height)), codec.lower(), estimated_bytes(extra))
                     for label, width, height, codec, extra in STREAM.findall(info)],
                    key=lambda track: rank.get(track[2], len(rank)))
    audio = sorted(AUDIO.findall(info), key=lambda track: rank.get(track[0].lower(), len(rank)))
    for quality in (*settings['QUALITY_PRIORITY'], *LOW_QUALITIES):
        chosen = next((track for track in videos if track[0] == quality and track[1] >= min_height), None)
        if chosen:
            audio_bytes = estimated_bytes(audio[0][1]) if audio else 0
            estimate = chosen[3] + audio_bytes if chosen[3] and audio_bytes else 0
            return quality, chosen[1], estimate
    return None, max((track[1] for track in videos), default=0), 0


def inspect_video(video_id, task, log_path, env):
    native = native_downloader()
    settings = native['build_download_command'].__globals__
    command = [settings['BBDOWN_PATH'], video_url(video_id), '--only-show-info', '--show-all',
               '--select-page=1', '--ffmpeg-path', settings['FFMPEG_PATH']]
    try:
        with log_path.open('wb') as log:
            result = run_managed(command, cwd=log_path.parent, env=env, stdin=subprocess.DEVNULL,
                                 stdout=log, stderr=subprocess.STDOUT, timeout=60)
    except (OSError, ExecutionStopped):
        return {'action': 'failed_metadata'}
    output = log_path.read_text(encoding='utf-8', errors='replace')
    if request_limited(output):
        return {'action': 'check_limited'}
    duration = native['parse_total_duration'](output)
    parts = len(settings['DURATION_RE'].findall(output))
    declared = PART_COUNT.search(output)
    streams = PART.split(output)[1:]
    if result.returncode or duration is None or not parts or (declared and int(declared[1]) != parts):
        return {'action': 'failed_metadata'}
    if len(streams) != 1:
        return {'action': 'failed_metadata', 'duration_seconds': duration}
    quality, height, estimate = quality_for_streams(streams[0], task['min_height'], settings)
    if parts > 1:
        estimate = 0
    if duration < task['min_duration']:
        action = 'skipped_duration'
    elif not quality:
        action = 'login_required' if '尚未登录' in output else 'skipped_resolution'
    else:
        action = 'passed'
    return {'action': action, 'duration_seconds': duration, 'height': height, 'quality': quality,
            'estimated_bytes': estimate, 'parts': parts}


def search_bilibili(task, folder, env):
    manifest = folder / 'search.json'
    discovery = folder / 'discovery'
    limit = task['max_results']
    pages = max(2, (limit + 19) // 20)
    command = [str(SEARCH), f'--keyword={task["keyword"]}', '--pages', str(pages),
               '--max-results', str(limit), '--output-dir', str(discovery),
               '--manifest', str(manifest), '--timeout', '30']
    if task['min_duration']:
        command.extend(['--min-duration', str(task['min_duration'])])
    result = run_managed(command, cwd=folder, env=env, stdin=subprocess.DEVNULL, timeout=60 + 45 * pages)
    if not manifest.is_file():
        return {'status': 'failed', 'message': 'Bilibili 检索未能取得结果，可重试。'}
    report = read_json(manifest)
    csv_path = Path(report['csv']).resolve()
    if not csv_path.is_relative_to(discovery.resolve()) or not csv_path.is_file():
        return {'status': 'failed', 'message': 'Bilibili 检索未能取得候选清单，可重试。'}
    found = {row['bvid']: row for row in csv_rows(csv_path) if VIDEO_ID.fullmatch(row['bvid'])}
    if result.returncode and not found:
        return {'status': 'failed', 'message': 'Bilibili 检索失败，可重试。'}

    candidates = []
    limited = False
    for row in list(found.values())[:limit]:
        video_id = row['bvid']
        if limited:
            item = {'action': 'check_limited'}
        else:
            if candidates:
                time.sleep(1)
            item = inspect_video(video_id, task, folder / (video_id + '.log'), env)
            limited = item['action'] == 'check_limited'
        candidates.append({
            'id': video_id, 'title': row['title'] or video_id, 'height': 0,
            'duration_seconds': int(row['duration_seconds'] or 0) or None, **item,
        })
    outcome = {'status': 'completed', 'candidates': candidates}
    notices = ['Bilibili 暂时限制预检请求，可稍后重试'] if limited else []
    if result.returncode or report.get('status') == 'partial':
        notices.append('部分检索未完成')
    if any(row['action'] == 'login_required' for row in candidates):
        notices.append('部分视频需要重新登录 BBDownT 才能达到所选画质')
    errors = sum(row['action'] == 'failed_metadata' for row in candidates)
    if errors:
        notices.append(f'有 {errors} 项预检失败')
    if notices:
        outcome['message'] = '，'.join(notices) + '。'
    return outcome


def batch_path(task):
    stamp = datetime.fromtimestamp(task['created_at']).strftime('%Y%m%d_%H%M%S')
    return paths23.DATA / 'batches' / task['id'] / f'batch_{stamp}_{task["id"][-8:]}'


def transfer_bytes(directory):
    received = 0
    for path in directory.rglob('*'):
        if path.suffix.lower() in TRANSFER_SUFFIXES and path.is_file() and not path.is_symlink():
            try:
                received += path.stat().st_size
            except FileNotFoundError:
                continue
    return received


def probe_file(path, ffmpeg):
    completed = subprocess.run(
        [str(ffmpeg.with_name('ffprobe')), '-v', 'error', '-show_entries',
         'format=duration:stream=codec_type,width,height:stream_disposition=attached_pic', '-of', 'json', str(path)],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=45, check=True,
    )
    info = json.loads(completed.stdout)
    streams = info.get('streams', [])
    main = next((s for s in streams if s.get('codec_type') == 'video'
                 and not s.get('disposition', {}).get('attached_pic')), {})
    if not main or not any(s.get('codec_type') == 'audio' for s in streams):
        raise ValueError('missing audio or video')
    duration = float(info['format']['duration'])
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError('invalid file duration')
    quality = {'status': 'pass', 'duration_seconds': duration, 'width': main['width'], 'height': main['height']}
    subprocess.run([str(ffmpeg), '-nostdin', '-v', 'error', '-xerror', '-threads', '2', '-i', str(path),
                    '-map', '0:V:0', '-map', '0:a:0', '-t', '2', '-f', 'null', '-'],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   timeout=45, check=True)
    return {'path': str(path), 'bytes': path.stat().st_size, 'quality': quality,
            'language': {'status': 'disabled'}}


def verify_download(directory, info, min_height, ffmpeg):
    paths = sorted(p for p in directory.rglob('*')
                   if p.suffix.lower() in MEDIA_SUFFIXES and p.is_file() and not p.is_symlink())
    if len(paths) != info['parts']:
        raise ValueError('expected media files were not produced')
    media = [probe_file(path, ffmpeg) for path in paths]
    duration = sum(m['quality']['duration_seconds'] for m in media)
    required_height = info['height'] if info['parts'] == 1 else min_height
    if (duration + max(3, info['parts'] * 2) < info['duration_seconds']
            or any(min(m['quality']['width'], m['quality']['height']) < required_height for m in media)):
        raise ValueError('duration or resolution does not match precheck')
    return media


def download_bilibili(task, folder, env):
    native = native_downloader()
    settings = native['build_download_command'].__globals__
    ffmpeg = Path(settings['FFMPEG_PATH'])
    search_path = folder.parents[1] / 'search' / task['search_id'] / 'task.json'
    checked = {item['id']: item for item in read_json(search_path)['candidates'] if item['action'] == 'passed'}
    target = batch_path(task)
    batch = prepare_batch_dir(target, target.parent)
    items_root = batch / 'bilibili' / 'items'
    state = {}
    task_path = folder / 'task.json'
    task['items'] = [{'id': video_id, 'title': task['titles'][video_id], 'status': 'queued'}
                     for video_id in task['candidate_ids']]
    started = datetime.now(timezone.utc).isoformat()
    for item in task['items']:
        video_id = item['id']
        item['status'] = 'preparing'
        save_task(task_path, task)
        folder_for_video = items_root / video_id
        folder_for_video.mkdir(parents=True)
        info = checked[video_id]
        limited = False
        url = video_url(video_id)
        record = {'title': item['title'], 'url': url, 'media': []}
        item['estimated_bytes'] = info['estimated_bytes']
        save_task(task_path, task)
        quality = info['quality']
        if info['parts'] > 1:
            fallback = [label for label in (*settings['QUALITY_PRIORITY'], *LOW_QUALITIES)
                        if label != quality and int(label.split('P', 1)[0]) >= task['min_height']]
            quality = ','.join([quality, *fallback])
        command = native['build_download_command'](url, str(folder_for_video), quality)
        log_path = folder / (video_id + '-download.log')
        try:
            with log_path.open('wb') as log:
                result = run_managed(command, cwd=folder_for_video, env=env, stdin=subprocess.DEVNULL,
                                     stdout=log, stderr=subprocess.STDOUT,
                                     timeout=settings['DOWNLOAD_TIMEOUT_SECONDS'], monitor_root=folder_for_video,
                                     minimum_free_bytes=100 * 1024 ** 2)
        except ExecutionStopped as exc:
            message = '服务器磁盘空间不足。' if exc.status == 'disk_full' else 'BBDownT 下载超时，可重试。'
            record.update(status=exc.status, error=message)
        except OSError:
            record.update(status='download_failed', error='服务器未能启动 BBDownT。')
        else:
            with log_path.open('rb') as log:
                log.seek(max(0, log_path.stat().st_size - 131072))
                limited = request_limited(log.read().decode('utf-8', errors='replace'))
            if limited:
                record.update(status='download_failed', error='Bilibili 暂时限制下载请求，可稍后重试。')
            elif result.returncode:
                record.update(status='download_failed', error='BBDownT 下载失败，可重试。')
            else:
                item.update(status='checking', percent=100)
                save_task(task_path, task)
                try:
                    media = verify_download(folder_for_video, info, task['min_height'], ffmpeg)
                    record.update(status='accepted', media=media)
                except (OSError, subprocess.SubprocessError, ValueError, KeyError):
                    record.update(status='quality_failed', error='下载文件未通过音视频、时长或画质检查。')
        state['bilibili_' + video_id] = record
        item.pop('estimated_bytes', None)
        if record['status'] == 'accepted':
            item.update(status='completed', percent=100,
                        downloaded_bytes=sum(m['bytes'] for m in record['media']))
        else:
            item.pop('percent', None)
            item.update(status='failed', message=record['error'])
        save_task(batch / 'bilibili' / 'execution_state.json', {'items': state})
        save_task(task_path, task)
        if limited or record['status'] == 'disk_full':
            for awaiting in task['items']:
                if awaiting['status'] == 'queued':
                    awaiting.update(status='stopped', message=record['error'])
            break

    accepted = sum(record['status'] == 'accepted' for record in state.values())
    outcome = {'status': 'completed' if accepted == task['count'] else 'partial' if accepted else 'failed',
               'accepted': accepted}
    if accepted != task['count']:
        outcome['message'] = '部分视频未通过下载或质检。' if accepted else '本批次没有视频通过下载和质检。'
    report = {'schema_version': 2, 'type': 'topic_batch', 'status': outcome['status'],
              'keywords': [task['keyword']], 'batch_dir': str(batch), 'started_at': started,
              'finished_at': datetime.now(timezone.utc).isoformat(), 'accepted_items': accepted,
              'platforms': {'bilibili': {'status': outcome['status']}}}
    save_task(batch / 'run_report.json', report)
    try:
        page = generate(batch, thumbnails=False)
        workspace_page = update_batch(batch, output=paths23.DATA / 'history')
        report.update(results_page=page.name, workspace_page=str(workspace_page))
        save_task(batch / 'run_report.json', report)
        outcome['batch_token'] = hashlib.sha256(str(batch).encode()).hexdigest()
    except (OSError, ValueError, KeyError):
        traceback.print_exc()
        outcome['message'] = (outcome.get('message', '') + '采集结果登记失败。')
    return outcome


if __name__ == '__main__':
    task_path = Path(sys.argv[1])
    run_task(task_path, search_bilibili, download_bilibili, 'Bilibili',
             lock_path=task_path.parents[2] / 'worker.lock')

