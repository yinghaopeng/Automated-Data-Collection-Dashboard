"""Direct video URLs enter the same sealed precheck/resume contract."""
from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys
from urllib.parse import urlparse, parse_qs

from batch_contract import write_json_atomic


def normalize_url(value: str) -> tuple[str, str]:
    url = urlparse(value.strip())
    if url.scheme not in ('https', 'http') or url.username or url.password:
        raise ValueError('Provide a public http(s) video URL without embedded credentials')
    host = (url.hostname or '').lower()
    if host in ('youtube.com', 'www.youtube.com', 'm.youtube.com', 'youtu.be'):
        if host == 'youtu.be':
            video_id = url.path.strip('/')
        elif url.path == '/watch':
            video_id = parse_qs(url.query).get('v', [''])[0]
        else:
            match = re.fullmatch(r'/(?:shorts|live|embed)/([A-Za-z0-9_-]{11})/?', url.path)
            video_id = match[1] if match else ''
        if not re.fullmatch(r'[A-Za-z0-9_-]{11}', video_id):
            raise ValueError('YouTube direct mode accepts single-video URLs only')
        return 'youtube', f'https://www.youtube.com/watch?v={video_id}'
    if host in ('bilibili.com', 'www.bilibili.com', 'm.bilibili.com'):
        match = re.fullmatch(r'/video/(BV[A-Za-z0-9]{10}|av[0-9]+)/?', url.path)
        if match:
            part = parse_qs(url.query).get('p', [''])[0]
            if part and not part.isdigit():
                raise ValueError('Invalid Bilibili part')
            return 'bilibili', 'https://www.bilibili.com/video/' + match[1] + (f'?p={part}' if part else '')
    raise ValueError('Direct mode supports Bilibili/YouTube single videos; expand short links first')


def run(platform: str, urls: list[str], config: dict, batch: Path):
    batch.mkdir(parents=True, exist_ok=False)
    write_json_atomic(batch / 'config.json', config)
    report = {'schema_version': 1, 'platform': platform, 'status': 'running', 'keywords': [],
              'batch_dir': str(batch), 'started_at': datetime.now(timezone.utc).isoformat(),
              'stages': {'search': {'status': 'skipped', 'counts': {'candidates': len(urls)}, 'artifacts': {}},
                         'precheck': {'status': 'running', 'counts': {}, 'artifacts': {}},
                         'download': {'status': 'skipped', 'counts': {}, 'artifacts': {}},
                         'quality': {'status': 'skipped', 'counts': {}, 'artifacts': {}}}}
    write_json_atomic(batch / 'platform_report.json', report)
    try:
        root = Path(__file__).resolve().parent
        sys.path.insert(0, str(root / 'platforms' / platform))
        source = batch / 'urls.csv'
        with source.open('w', newline='', encoding='utf-8') as handle:
            writer = csv.DictWriter(handle, fieldnames=['url'])
            writer.writeheader()
            writer.writerows({'url': url} for url in urls)
        if platform == 'youtube':
            from youtube_keyword_pipeline import precheck_csv
            result = precheck_csv(config, source, batch / 'precheck')
            counts = result['counts']
        else:
            from bilibili_download import DownloadTask, PrecheckOptions, run_checks
            dl = config['download']
            settings = dl.get('precheck', {})
            precheck = PrecheckOptions(True, config.get('tools', {}).get('ffmpeg'),
                                       settings.get('min_duration_seconds', 300),
                                       settings.get('strict_greater_than_min_duration', False),
                                       tuple(settings.get('quality_priority', [])), settings.get('info_timeout_seconds', 60))
            manifest = batch / 'precheck_manifest.json'
            run_checks([DownloadTask(url, batch / 'downloads', source) for url in urls],
                       Path(dl['bbdown']), dl.get('max_workers', 1), precheck, batch / 'precheck', manifest)
            result = json.loads(manifest.read_text(encoding='utf-8'))
            counts = result['counts']
            counts['excluded'] = counts.get('rejected', 0) + counts.get('errors', 0)
        report['stages']['precheck'] = {'status': 'completed', 'counts': counts,
                                       'artifacts': {key: Path(result[key]).relative_to(batch).as_posix()
                                                     for key in ('passed_csv', 'excluded_csv')}}
        report['status'] = 'checked_with_errors' if counts.get('errors') else 'checked'
    except Exception as exc:
        report['status'] = 'failed'
        report['error'] = f'{type(exc).__name__}: {exc}'
        report['stages']['precheck']['status'] = 'failed'
    finally:
        report['finished_at'] = datetime.now(timezone.utc).isoformat()
        write_json_atomic(batch / 'platform_report.json', report)
        write_json_atomic(batch / 'run_report.json', report)
    return 0 if report['status'] == 'checked' else 1


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--platform', required=True, choices=('bilibili', 'youtube'))
    parser.add_argument('--url', action='append', required=True)
    parser.add_argument('--config', required=True)
    parser.add_argument('--batch-dir', required=True)
    args = parser.parse_args()
    urls = []
    for value in args.url:
        platform, url = normalize_url(value)
        if platform != args.platform:
            parser.error('URL does not match platform')
        if url not in urls:
            urls.append(url)
    return run(args.platform, urls, json.loads(Path(args.config).read_text(encoding='utf-8-sig')), Path(args.batch_dir).resolve())


if __name__ == '__main__':
    raise SystemExit(main())
