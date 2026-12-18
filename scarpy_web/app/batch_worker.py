"""Resume exact prechecked candidates, with per-item persistence and deduplication."""
from __future__ import annotations

import argparse
import copy
import csv
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
from urllib.parse import parse_qs, urlparse

from batch_contract import write_json_atomic
from checkpoints import batch_lock, contained, digest, load_checkpoint
from process_control import ExecutionStopped, directory_bytes, run_managed

ROOT = Path(__file__).resolve().parent


def candidate_key(platform: str, row: dict) -> str:
    url = urlparse(row.get('url', ''))
    if platform == 'youtube':
        value = row.get('video_id', '')
        if url.hostname not in ('youtube.com', 'www.youtube.com', 'youtu.be') or not re.fullmatch(r'[A-Za-z0-9_-]{11}', value):
            raise ValueError('Invalid YouTube candidate')
        url_id = url.path.strip('/') if url.hostname == 'youtu.be' else parse_qs(url.query).get('v', [''])[0]
        if url_id != value:
            raise ValueError('YouTube URL does not match prechecked video_id')
        if row.get('action') != 'passed' or not row.get('format_selector'):
            raise ValueError('Candidate was not prechecked')
    else:
        if url.hostname not in ('bilibili.com', 'www.bilibili.com'):
            raise ValueError('Invalid Bilibili candidate host')
        match = re.search(r'/video/(BV[A-Za-z0-9]+|av[0-9]+)', url.path)
        if not match or row.get('status') != 'PASS':
            raise ValueError('Invalid/unapproved Bilibili candidate')
        value = match.group(1)
        # Preserve explicitly selected parts rather than collapsing them.
        part = parse_qs(url.query).get('p', [''])[0]
        if part:
            if not part.isdigit():
                raise ValueError('Invalid Bilibili part')
            value += '_p' + part
    return platform + '_' + value


def intact(result: dict) -> bool:
    files = result.get('media', [])
    try:
        return bool(files) and all(Path(m['path']).is_file() and Path(m['path']).stat().st_size == m.get('bytes')
                                   and m.get('sha256') == digest(Path(m['path'])) for m in files)
    except (OSError, KeyError):
        return False


def policy_key(config: dict, row: dict) -> str:
    value = {'quality': {k: v for k, v in config.get('quality', {}).items() if k not in ('report_dir', 'reject_dir')}, 'language': config.get('language', {}),
             'format': row.get('format_selector') or row.get('selected_quality')}
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


class DownloadIndex:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=30)
        self.db.execute('CREATE TABLE IF NOT EXISTS media (id TEXT, policy TEXT, result TEXT, PRIMARY KEY(id, policy))')
        self.db.commit()

    def lookup(self, key, policy):
        row = self.db.execute('SELECT result FROM media WHERE id=? AND policy=?', (key, policy)).fetchone()
        if row:
            result = json.loads(row[0])
            if result.get('status') == 'accepted' and intact(result):
                return result
        return None

    def record(self, key, policy, result):
        if result.get('status') == 'accepted' and intact(result):
            self.db.execute('INSERT OR REPLACE INTO media VALUES(?,?,?)', (key, policy, json.dumps(result)))
            self.db.commit()

    def close(self):
        self.db.close()


def summarize(batch: Path, checkpoint: dict, state: dict, *, final=False, stop_status=None) -> dict:
    report = copy.deepcopy(checkpoint['precheck_report'])
    report['schema_version'] = 2
    report['check_only'] = False
    report['execution_state'] = 'execution_state.json'
    report['checkpoint'] = 'checkpoint.json'
    if state.get('error'):
        report['error'] = state['error']
    items = list(state['items'].values())
    media = [m for item in items for m in item.get('media', [])]
    accepted = sum(item.get('status') == 'accepted' for item in items)
    reused = sum(item.get('status') == 'accepted' and item.get('reused', False) for item in items)
    failed = sum(item.get('status') not in ('accepted', 'pending', 'running') for item in items)
    pending = state['candidate_count'] - accepted - failed
    report['stages']['download'] = {
        'status': 'completed' if final else 'running',
        'counts': {'candidates': state['candidate_count'], 'accepted': accepted, 'reused': reused,
                   'downloaded': sum(bool(i.get('media')) and not i.get('reused') for i in items),
                   'failed': sum(i.get('status') in ('download_failed', 'failed', 'timeout', 'size_limit', 'disk_full') for i in items),
                   'pending': pending},
        'artifacts': {'results_json': 'execution_state.json'}}
    report['stages']['quality'] = {
        'status': 'completed' if final else 'running',
        'counts': {'checked': len(media), 'passed': sum(m['quality']['status'] == 'pass' for m in media),
                   'failed': sum(m['quality']['status'] != 'pass' for m in media)},
        'artifacts': {'report_csv': 'quality_report.csv'}}
    report['stages']['language'] = {
        'status': 'completed' if final else 'running',
        'counts': {s: sum(m.get('language', {}).get('status') == s for m in media)
                   for s in ('match', 'mismatch', 'unknown', 'disabled')},
        'artifacts': {'results_json': 'execution_state.json'}}
    precheck_errors = report['stages'].get('precheck', {}).get('counts', {}).get('errors', 0)
    search_errors = report['stages'].get('search', {}).get('counts', {}).get('failed_queries', 0)
    if stop_status == 'limit_reached' and (failed or precheck_errors or search_errors):
        stop_status = None
    report['status'] = ('running' if not final else stop_status or
                        ('completed_with_errors' if failed or precheck_errors or search_errors else
                         'limit_reached' if pending else 'completed' if accepted else 'no_downloads'))
    report['accepted_items'] = accepted
    report['finished_at'] = state.get('finished_at') if final else None
    if stop_status:
        report['stages']['download']['status'] = stop_status
    rows = []
    for key, item in state['items'].items():
        for entry in item.get('media', []):
            rows.append({'candidate': key, 'file_path': entry['path'], 'quality': entry['quality']['status'],
                         'reason': entry['quality'].get('reason', ''),
                         'language': entry.get('language', {}).get('status', ''), 'accepted': item['status'] == 'accepted'})
    target = batch / 'quality_report.csv'
    temp = target.with_suffix('.tmp')
    with temp.open('w', encoding='utf-8-sig', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=['candidate', 'file_path', 'quality', 'reason', 'language', 'accepted'])
        writer.writeheader()
        writer.writerows(rows)
    temp.replace(target)
    write_json_atomic(batch / 'platform_report.json', report)
    write_json_atomic(batch / 'execution_report.json', report)
    return report


def run_batch(args) -> int:
    batch = Path(args.batch_dir).resolve()
    checkpoint = load_checkpoint(batch)
    platform = checkpoint['platform']
    config = json.loads(contained(batch, checkpoint['files']['config']['path']).read_text(encoding='utf-8-sig'))
    with contained(batch, checkpoint['files']['passed_csv']['path']).open(encoding='utf-8-sig', newline='') as handle:
        candidates = list(csv.DictReader(handle))
    keyed = {candidate_key(platform, row): row for row in candidates}
    if args.dry_run:
        print(json.dumps({'platform': platform, 'candidates': len(keyed), 'batch': str(batch), 'network': False}))
        return 0
    state_path = batch / 'execution_state.json'
    web_progress = platform == 'youtube' and os.environ.get('SCARPY_WEB_PROGRESS') == '1'
    with batch_lock(batch):
        state = json.loads(state_path.read_text(encoding='utf-8')) if state_path.exists() else {'schema_version': 1, 'items': {}}
        state['candidate_count'] = len(keyed)
        state.pop('error', None)
        index = DownloadIndex(Path(args.index)) if args.index else None
        started = time.monotonic()
        stop_status = None
        attempts = 0
        try:
            summarize(batch, checkpoint, state)
            for key, row in keyed.items():
                previous = state['items'].get(key, {})
                if previous.get('status') == 'accepted' and intact(previous):
                    if index:
                        index.record(key, policy_key(config, row), previous)
                    continue
                if previous and previous.get('status') not in ('pending', 'running', 'accepted') and not args.retry_failed:
                    continue
                if args.max_downloads is not None and attempts >= args.max_downloads:
                    stop_status = 'limit_reached'
                    break
                remaining = args.timeout - (time.monotonic() - started)
                if remaining <= 0:
                    stop_status = 'timeout'
                    break
                if args.max_bytes is not None and directory_bytes(batch) >= args.max_bytes:
                    stop_status = 'size_limit'
                    break
                policy = policy_key(config, row)
                cached = index.lookup(key, policy) if index else None
                if cached:
                    state['items'][key] = {**cached, 'reused': True}
                    write_json_atomic(state_path, state)
                    summarize(batch, checkpoint, state)
                    continue
                attempts += 1
                directory = batch / 'downloads' / key
                item_dir = batch / 'items' / key
                item_dir.mkdir(parents=True, exist_ok=True)
                request_path, result_path = item_dir / 'request.json', item_dir / 'result.json'
                result_path.unlink(missing_ok=True)
                command = [sys.executable, str(ROOT / 'media_item.py'),
                           '--request', str(request_path), '--result', str(result_path)]
                if web_progress:
                    progress_path = item_dir / 'progress.json'
                    progress_path.unlink(missing_ok=True)
                    command.extend(['--progress', str(progress_path)])
                request = {'platform': platform, 'row': row, 'config': config, 'directory': str(directory),
                           'quality_only': bool(previous.get('media')) and intact(previous)}
                write_json_atomic(request_path, request)
                state['items'][key] = {**previous, 'status': 'running'}
                write_json_atomic(state_path, state)
                result = None
                try:
                    with (item_dir / 'worker.log').open('a', encoding='utf-8') as log:
                        process = run_managed(command,
                                              timeout=min(remaining, args.item_timeout), stdout=log, stderr=subprocess.STDOUT,
                                              env={**os.environ, 'PYTHONIOENCODING': 'utf-8', 'PYTHONUNBUFFERED': '1'},
                                              monitor_root=batch, max_bytes=args.max_bytes, minimum_free_bytes=100 * 1024 ** 2)
                    if result_path.exists():
                        result = json.loads(result_path.read_text(encoding='utf-8'))
                    else:
                        result = {'status': 'failed', 'error': f'Worker exited {process.returncode} without result', 'media': []}
                except ExecutionStopped as exc:
                    result = {'status': exc.status, 'error': exc.status, 'media': []}
                    if exc.status in ('size_limit', 'disk_full'):
                        stop_status = exc.status
                for media in result.get('media', []):
                    path = Path(media['path']).resolve()
                    if not path.is_relative_to(directory.resolve()):
                        raise ValueError('Worker returned media outside item directory')
                    media['sha256'] = digest(path)
                state['items'][key] = result
                write_json_atomic(state_path, state)
                if index:
                    index.record(key, policy, result)
                summarize(batch, checkpoint, state)
                if stop_status:
                    break
        except KeyboardInterrupt:
            stop_status = 'interrupted'
        except Exception as exc:
            stop_status = 'failed'
            state['error'] = f'{type(exc).__name__}: {exc}'
        finally:
            from datetime import datetime, timezone
            state['finished_at'] = datetime.now(timezone.utc).isoformat()
            write_json_atomic(state_path, state)
            final = summarize(batch, checkpoint, state, final=True, stop_status=stop_status)
            if index:
                index.close()
        print(f"[RESUME] {platform}: {final['status']}; accepted={final['accepted_items']}")
        return 0 if final['status'] in ('completed', 'no_downloads', 'limit_reached') else 130 if final['status'] == 'interrupted' else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--batch-dir', required=True)
    parser.add_argument('--retry-failed', action='store_true')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--max-downloads', type=int)
    parser.add_argument('--max-bytes', type=int)
    parser.add_argument('--timeout', type=float, default=1800)
    parser.add_argument('--item-timeout', type=float, default=900)
    parser.add_argument('--index')
    args = parser.parse_args()
    if args.timeout <= 0 or args.item_timeout <= 0 or (args.max_downloads is not None and args.max_downloads < 1) or (args.max_bytes is not None and args.max_bytes < 1):
        parser.error('Limits must be positive')
    try:
        return run_batch(args)
    except (OSError, ValueError, KeyError) as exc:
        print(f'[ERROR] {exc}')
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
