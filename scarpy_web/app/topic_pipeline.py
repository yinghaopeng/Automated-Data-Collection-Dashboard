"""Bounded topic orchestration: precheck once, then consume sealed candidates."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import copy
import json
import math
import os
from pathlib import Path
import release_paths as paths23
import subprocess
import sys
import threading
import time

from batch_contract import prepare_batch_dir, write_json_atomic
from checkpoints import batch_lock, load_checkpoint, seal
from doctor import diagnose
from process_control import ExecutionStopped, run_managed
from task_config import effective_config
from url_precheck import normalize_url

PROJECT_ROOT = Path(__file__).resolve().parent
PLATFORM_SCRIPTS = {name: PROJECT_ROOT / 'platforms' / name / f'run_{name}_pipeline.py' for name in ('bilibili', 'youtube')}


def _now():
    return datetime.now(timezone.utc).isoformat()


def _config_path(value):
    return (PROJECT_ROOT / Path(value).expanduser()).resolve()


def _command(platform, keywords, config, batch, args):
    command = [sys.executable, str(PLATFORM_SCRIPTS[platform]), '--config', str(config)]
    for keyword in keywords:
        command += ['--keyword', keyword]
    command += ['--batch-dir', str(batch / platform)]
    if args.check_only:
        command.append('--check-only')
    if platform == 'bilibili':
        command += ['--pages', str(args.pages)]
        if not args.check_only:
            command += ['--quality-check', '--fail-on-reject']
    if args.max_results is not None:
        command += ['--max-results', str(args.max_results)]
    if platform == 'youtube' and args.preview_limit is not None:
        command += ['--preview-limit', str(args.preview_limit)]
    if platform == 'bilibili' and args.preview_limit is not None:
        command += ['--precheck-limit', str(args.preview_limit)]
    return command


def _limits(args):
    for name in ('timeout', 'item_timeout', 'max_downloads', 'max_total_mb'):
        value = getattr(args, name, None)
        if value is not None and (not math.isfinite(value) or value <= 0):
            raise ValueError(f'{name} must be finite and positive')
    return {'timeout': getattr(args, 'timeout', 1800), 'item_timeout': getattr(args, 'item_timeout', 900),
            'max_bytes': int(args.max_total_mb * 1024 ** 2) if getattr(args, 'max_total_mb', None) else None}


def _worker_command(batch, args, remaining):
    command = [sys.executable, str(PROJECT_ROOT / 'batch_worker.py'), '--batch-dir', str(batch),
               '--timeout', str(max(0.01, remaining)), '--item-timeout', str(getattr(args, 'item_timeout', 900))]
    if getattr(args, 'max_downloads', None) is not None:
        command += ['--max-downloads', str(args.max_downloads)]
    if getattr(args, 'max_total_mb', None) is not None:
        command += ['--max-bytes', str(int(args.max_total_mb * 1024 ** 2))]
    if getattr(args, 'retry_failed', False):
        command.append('--retry-failed')
    if getattr(args, 'deduplicate', False):
        command += ['--index', str(paths23.DATA / 'download_index.sqlite3')]
    return command


def _run_platform(platform, command, batch, *, args=None, cancel=None, deadline=None, resume=False):
    log_path = batch / 'logs' / f'{platform}.log'
    log_path.parent.mkdir(parents=True, exist_ok=True)
    child_dir = batch / platform
    child_path = child_dir / 'platform_report.json'
    timeout = getattr(args, 'timeout', 1800)
    deadline = deadline or time.monotonic() + timeout
    launch_error, forced_status = None, None
    exit_code = 1
    print(f'[TOPIC] {platform}: log={log_path}', flush=True)
    with log_path.open('a', encoding='utf-8') as log:
        def execute(cmd):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ExecutionStopped('timeout')
            return run_managed(cmd, timeout=remaining, cancel=cancel, cwd=PROJECT_ROOT,
                               stdout=log, stderr=subprocess.STDOUT,
                               env={**os.environ, 'PYTHONIOENCODING': 'utf-8', 'PYTHONUNBUFFERED': '1'},
                               monitor_root=batch, max_bytes=_limits(args)['max_bytes'] if args else None,
                               minimum_free_bytes=100 * 1024 ** 2).returncode
        try:
            if not resume:
                exit_code = execute(command)
                checkpoint = seal(child_dir, platform) if child_path.is_file() else None
                if not checkpoint and not getattr(args, 'check_only', True):
                    native = json.loads(child_path.read_text(encoding='utf-8')) if child_path.is_file() else {}
                    if native.get('status') != 'no_candidates':
                        raise ValueError('Precheck did not create a resumable candidate checkpoint')
            else:
                checkpoint = load_checkpoint(child_dir)
            if checkpoint and (resume or not getattr(args, 'check_only', True)):
                exit_code = execute(_worker_command(child_dir, args, deadline - time.monotonic()))
        except ExecutionStopped as exc:
            exit_code = 130 if exc.status == 'interrupted' else 1
            forced_status = exc.status
            launch_error = exc.status
        except (OSError, ValueError, KeyError) as exc:
            exit_code = 1
            launch_error = f'{type(exc).__name__}: {exc}'
            log.write(launch_error + '\n')
    child = None
    if child_path.is_file():
        try:
            child = json.loads(child_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            launch_error = 'Cannot read platform report'
    if forced_status and child:
        child['status'] = forced_status
        child['finished_at'] = _now()
        for stage in child.get('stages', {}).values():
            if stage['status'] == 'running':
                stage['status'] = forced_status
        write_json_atomic(child_path, child)
    entry = {'status': forced_status or (child.get('status', 'failed') if child else 'failed'),
             'exit_code': exit_code, 'report': child_path.relative_to(batch).as_posix() if child else None,
             'log': log_path.relative_to(batch).as_posix(), 'stages': child.get('stages', {}) if child else {},
             'resumable': (child_dir / 'checkpoint.json').is_file()}
    if entry['status'] in ('pending', 'running'):
        entry['status'] = 'failed'
        launch_error = launch_error or 'Platform exited before writing a final report'
    if launch_error or (child and child.get('error')):
        entry['error'] = launch_error or child['error']
    return entry


def _execute(batch, platforms, commands, args, *, resume=False):
    report_path = batch / 'run_report.json'
    report = {'schema_version': 2, 'type': 'topic_batch', 'status': 'running',
              'keywords': getattr(args, 'keyword', None) or [], 'batch_dir': str(batch),
              'check_only': bool(getattr(args, 'check_only', False)), 'resume': resume,
              'started_at': _now(), 'finished_at': None, 'platforms': {}}
    if resume and report_path.exists():
        previous = json.loads(report_path.read_text(encoding='utf-8'))
        report['keywords'] = previous.get('keywords', [])
        report['platforms'] = {k: v for k, v in previous.get('platforms', {}).items() if k not in platforms}
    write_json_atomic(report_path, report)
    cancel = threading.Event()
    deadline = time.monotonic() + getattr(args, 'timeout', 1800)
    pool = ThreadPoolExecutor(max_workers=len(platforms), thread_name_prefix='topic')
    futures = {pool.submit(_run_platform, name, commands.get(name), batch, args=args,
                           cancel=cancel, deadline=deadline, resume=resume): name for name in platforms}
    interrupted = False
    try:
        for future in as_completed(futures):
            name = futures[future]
            try:
                report['platforms'][name] = future.result()
            except Exception as exc:
                report['platforms'][name] = {'status': 'failed', 'exit_code': 1, 'error': str(exc)}
            write_json_atomic(report_path, report)
    except KeyboardInterrupt:
        interrupted = True
        cancel.set()
    finally:
        pool.shutdown(wait=True)
        for future, name in futures.items():
            if name not in report['platforms']:
                try:
                    report['platforms'][name] = future.result()
                except Exception:
                    report['platforms'][name] = {'status': 'interrupted', 'exit_code': 130}
        good = {'checked', 'completed', 'no_candidates', 'no_downloads', 'limit_reached'}
        succeeded = sum(e['exit_code'] == 0 and e.get('report') is not None and e['status'] in good for e in report['platforms'].values())
        limited = any(e['status'] == 'limit_reached' for e in report['platforms'].values())
        report['status'] = 'interrupted' if interrupted else ('limit_reached' if limited else 'completed') if succeeded == len(report['platforms']) else 'partial_failure' if succeeded else 'failed'
        report['finished_at'] = _now()
        report['accepted_items'] = sum(e.get('stages', {}).get('download', {}).get('counts', {}).get('accepted', 0) for e in report['platforms'].values())
        write_json_atomic(report_path, report)
        try:
            from result_page import generate
            page = generate(batch)
            from history_page import update_batch
            workspace_page = None
            try:
                workspace_page = update_batch(batch)
            except (OSError, ValueError, KeyError) as exc:
                print(f'[WARN] Workspace refresh failed: {type(exc).__name__}: {exc}')
            report['results_page'] = page.name
            if workspace_page:
                report['workspace_page'] = str(workspace_page)
            write_json_atomic(report_path, report)
            print(f'[RESULTS] {page}', flush=True)
            if getattr(args, 'open_results', False):
                import webbrowser
                url = page.as_uri()
                if workspace_page:
                    from workspace_server import serve_url
                    try:
                        url = serve_url(workspace_page.parent)
                    except OSError as exc:
                        print(f'[WARN] {exc}')
                        url = workspace_page.as_uri()
                webbrowser.open(url)
        except Exception as exc:
            report['results_page_error'] = f'{type(exc).__name__}: {exc}'
            write_json_atomic(report_path, report)
            print(f'[WARN] Results page unavailable: {exc}', flush=True)
    print(f"[TOPIC] {report['status']}; report={report_path}", flush=True)
    return 0 if report['status'] in ('completed', 'limit_reached') else 130 if interrupted else 1


def _configs(args, agent_cfg, selected=None):
    platforms = selected or (['bilibili', 'youtube'] if args.platform == 'both' else [args.platform])
    paths = agent_cfg.get('paths', {})
    configs = {name: effective_config(name, _config_path(paths.get(f'{name}_config', '')), args) for name in platforms}
    root = Path(args.batch_root).expanduser().resolve() if args.batch_root else _config_path(paths.get('topic_batches_root', 'pipeline_output/topic_batches'))
    return platforms, configs, root


def run_doctor(args, agent_cfg):
    try:
        _, configs, root = _configs(args, agent_cfg)
        result = diagnose(configs, root, check_only=args.check_only)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result['status'] == 'ready' else 2
    except (OSError, ValueError, TypeError) as exc:
        print(f'[ERROR] {exc}')
        return 2


def run_topic_batch(args, agent_cfg):
    try:
        _limits(args)
        keywords = list(dict.fromkeys(k.strip() for k in (args.keyword or []) if k.strip()))
        urls = {}
        for value in getattr(args, 'url', None) or []:
            platform, url = normalize_url(value)
            if args.platform != 'both' and args.platform != platform:
                raise ValueError('URL does not match selected platform')
            if url not in urls.setdefault(platform, []):
                urls[platform].append(url)
        if (not keywords and not urls) or args.pages < 1 or (args.max_results is not None and args.max_results < 1) or (args.preview_limit is not None and args.preview_limit < 1):
            raise ValueError('Keywords must be nonempty; pages and limits must be positive')
        platforms, configs, root = _configs(args, agent_cfg, list(urls) if urls else None)
        if urls:
            platforms = list(urls)
            configs = {p: configs[p] for p in platforms}
        if args.dry_run:
            for name in platforms:
                print(f"[DRY-RUN] {name}: " + (str(urls[name]) if urls else subprocess.list2cmdline(_command(name, keywords, root / 'config' / f'{name}.json', root / 'batch_<timestamp>', args))))
            print('[DRY-RUN] Execution uses precheck, sealed checkpoint, then download/quality. No network or files created.')
            return 0
        readiness = diagnose(configs, root, check_only=args.check_only, search_required=not bool(urls))
        if readiness['status'] != 'ready':
            print(json.dumps(readiness, ensure_ascii=False, indent=2))
            return 2
        batch = prepare_batch_dir(None, root)
        write_json_atomic(batch / 'doctor.json', readiness)
        commands = {}
        precheck_args = copy.copy(args)
        precheck_args.check_only = True
        for name in platforms:
            path = batch / 'config' / f'{name}.json'
            write_json_atomic(path, configs[name])
            if urls:
                commands[name] = [sys.executable, str(PROJECT_ROOT / 'url_precheck.py'), '--platform', name,
                                  '--config', str(path), '--batch-dir', str(batch / name)]
                selected = urls[name][:args.preview_limit] if args.preview_limit else urls[name]
                for url in selected:
                    commands[name] += ['--url', url]
            else:
                commands[name] = _command(name, keywords, path, batch, precheck_args)
        args = copy.copy(args)
        args.keyword = keywords
        print(f'[TOPIC] Batch: {batch}', flush=True)
        with batch_lock(batch):
            return _execute(batch, platforms, commands, args)
    except (OSError, ValueError, TypeError) as exc:
        print(f'[ERROR] {exc}')
        return 2


def run_resume_batch(args):
    try:
        _limits(args)
        batch = Path(args.resume).expanduser().resolve()
        if not batch.is_dir():
            raise ValueError('Resume requires an existing topic batch directory')
        platforms = [p for p in ('bilibili', 'youtube') if (batch / p / 'checkpoint.json').is_file()]
        if args.platform != 'both':
            platforms = [p for p in platforms if p == args.platform]
        if not platforms:
            raise ValueError('No sealed precheck checkpoint for selected platforms')
        configs = {}
        for name in platforms:
            checkpoint = load_checkpoint(batch / name)
            configs[name] = json.loads((batch / name / checkpoint['files']['config']['path']).read_text(encoding='utf-8'))
        if args.dry_run:
            print(json.dumps({'resume': str(batch), 'platforms': platforms, 'network': False, 'inputs_verified': True}))
            return 0
        readiness = diagnose(configs, batch, check_only=False, search_required=False)
        if readiness['status'] != 'ready':
            print(json.dumps(readiness, ensure_ascii=False, indent=2))
            return 2
        with batch_lock(batch):
            return _execute(batch, platforms, {}, args, resume=True)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print(f'[ERROR] {exc}')
        return 2
