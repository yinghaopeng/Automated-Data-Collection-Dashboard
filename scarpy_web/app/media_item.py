"""One download + media validation, isolated for bounded process execution."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from batch_contract import write_json_atomic
from language_check import check_language

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / 'platforms' / 'youtube'))
sys.path.insert(0, str(ROOT / 'platforms' / 'bilibili'))


def execute_item(platform: str, row: dict, config: dict, directory: Path, *, quality_only=False,
                 report_progress=None) -> dict:
    directory.mkdir(parents=True, exist_ok=True)
    if not quality_only:
        if platform == 'youtube':
            from youtube_keyword_pipeline import download_one
            result = download_one(row, config, directory, report_progress=report_progress)
            if result['action'] != 'downloaded':
                return {'status': 'download_failed', 'error': result.get('reason', 'download failed'), 'media': []}
        else:
            from bilibili_download import build_bbdown_command
            from process_control import run_managed
            dl = config['download']
            command = build_bbdown_command(Path(dl['bbdown']), row['url'], directory,
                                          dl.get('extra_args', []), row.get('selected_quality'),
                                          config.get('tools', {}).get('ffmpeg'))
            with (directory / 'download.log').open('w', encoding='utf-8') as log:
                result = run_managed(command, cwd=Path(dl['bbdown']).parent, stdout=log,
                                     stderr=-2, timeout=dl.get('item_timeout_seconds', 900))
            if result.returncode:
                return {'status': 'download_failed', 'error': f'BBDown exit {result.returncode}', 'media': []}
    extensions = config.get('quality', {}).get('media_extensions', ['.mp4', '.mkv', '.webm', '.flv', '.mov', '.m4v'])
    files = sorted(p for p in directory.rglob('*') if p.is_file() and p.suffix.lower() in extensions and p.stat().st_size > 0)
    if not files:
        return {'status': 'download_failed', 'error': 'No media after downloader completion', 'media': []}
    if report_progress is not None:
        report_progress({'status': 'checking', 'percent': 100})
    media = []
    # Both platforms use the same final ffprobe rules and output schema.
    from youtube_quality_check import analyze_file
    for path in files:
        quality = analyze_file(path, config)
        language = {'status': 'not_checked', 'accepted': False}
        if quality['status'] == 'pass':
            language = check_language(path, float(quality.get('duration_seconds') or 0), config)
        media.append({'path': str(path.resolve()), 'bytes': path.stat().st_size,
                      'quality': quality, 'language': language})
    if any(m['quality']['status'] != 'pass' for m in media):
        status = 'quality_failed'
    elif any(not m['language']['accepted'] for m in media):
        status = 'needs_review' if any(m['language']['status'] == 'unknown' and m['language'].get('unknown_policy') == 'review' for m in media) else 'language_rejected'
    else:
        status = 'accepted'
    return {'status': status, 'media': media}


def progress_writer(path):
    snapshot = {}
    warned = False

    def report(update):
        nonlocal warned
        if update['status'] == 'preparing':
            snapshot.clear()
        snapshot.update(update)
        try:
            write_json_atomic(path, snapshot)
        except OSError as exc:
            if not warned:
                print(f'Could not record download progress: {exc}', file=sys.stderr)
                warned = True

    return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--request', required=True)
    parser.add_argument('--result', required=True)
    parser.add_argument('--progress', type=Path)
    args = parser.parse_args()
    request = json.loads(Path(args.request).read_text(encoding='utf-8'))
    progress = progress_writer(args.progress) if args.progress else None
    try:
        result = execute_item(request['platform'], request['row'], request['config'],
                              Path(request['directory']), quality_only=request.get('quality_only', False),
                              report_progress=progress)
    except Exception as exc:
        result = {'status': 'failed', 'error': f'{type(exc).__name__}: {exc}', 'media': []}
    write_json_atomic(Path(args.result), result)
    return 0 if result['status'] == 'accepted' else 1


if __name__ == '__main__':
    raise SystemExit(main())
