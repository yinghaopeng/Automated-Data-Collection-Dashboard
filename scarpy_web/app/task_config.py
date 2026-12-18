"""Task-specific configuration without editing the user's platform configs."""
from __future__ import annotations

import copy
import json
import math
from pathlib import Path
import shutil


def merge(base: dict, overrides: dict) -> dict:
    if not isinstance(base, dict) or not isinstance(overrides, dict):
        raise ValueError('Configuration sections must be JSON objects')
    result = copy.deepcopy(base)
    for key, value in overrides.items():
        result[key] = merge(result.get(key, {}), value) if isinstance(value, dict) else copy.deepcopy(value)
    return result


def resolve_tool(value, base):
    value = str(value)
    path = Path(value).expanduser()
    if path.is_absolute() or '/' in value or '\\' in value:
        return str((base / path).resolve())
    return shutil.which(value) or value


def validate_config(config: dict) -> None:
    if not isinstance(config, dict):
        raise ValueError('Configuration root must be a JSON object')
    for section in ('quality', 'download', 'search', 'language', 'tools', 'browser'):
        if section in config and not isinstance(config[section], dict):
            raise ValueError(f'{section} must be a JSON object')
    quality = config.get('quality', {})
    for field in ('min_duration_seconds', 'min_height', 'max_height', 'preferred_height', 'preferred_fps', 'fps_tolerance'):
        value = quality.get(field)
        if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0):
            raise ValueError(f'quality.{field} must be a finite nonnegative number')
    low, high = quality.get('min_height'), quality.get('max_height')
    if low is not None and high is not None and low > high:
        raise ValueError('min_height must not exceed max_height')
    workers = config.get('download', {}).get('max_workers', 1)
    if isinstance(workers, bool) or not isinstance(workers, int) or workers < 1:
        raise ValueError('download.max_workers must be a positive integer')
    tf = config.get('search', {}).get('title_filter') or {}
    if not isinstance(tf, dict):
        raise ValueError('search.title_filter must be an object')
    if tf.get('logic', 'any') not in ('any', 'all', 'must_have_any_and_exclude_all'):
        raise ValueError('title_filter.logic must be any or all')
    for field in ('must_have', 'exclude'):
        if field in tf and (not isinstance(tf[field], list) or not all(isinstance(v, str) for v in tf[field])):
            raise ValueError(f'title_filter.{field} must be a list of strings')
    language = config.get('language', {})
    if language.get('enabled'):
        targets = language.get('targets', [])
        if not targets or not isinstance(targets, list) or not all(isinstance(v, str) and v for v in targets):
            raise ValueError('language.targets must contain language codes')
        if language.get('unknown_policy', 'review') not in ('review', 'keep', 'reject'):
            raise ValueError('language.unknown_policy must be review, keep or reject')
        threshold = language.get('min_probability', 0.8)
        if not isinstance(threshold, (float, int)) or not 0 < threshold <= 1:
            raise ValueError('language.min_probability must be in (0, 1]')


def effective_config(platform: str, source: Path, args) -> dict:
    config = json.loads(source.read_text(encoding='utf-8-sig'))
    validate_config(config)
    # A new topic is not implicitly tied to yesterday's title whitelist.
    if not getattr(args, 'use_config_title_filter', False):
        config.setdefault('search', {})['title_filter'] = {'enabled': False, 'must_have': [], 'exclude': [], 'logic': 'any'}
    task_path = getattr(args, 'task_config', None)
    task = {}
    if task_path:
        task = json.loads(Path(task_path).read_text(encoding='utf-8-sig'))
        if not isinstance(task, dict) or set(task) - {'common', 'youtube', 'bilibili'}:
            raise ValueError('Task JSON accepts only common, bilibili and youtube objects')
        config = merge(config, task.get('common', {}))
        config = merge(config, task.get(platform, {}))
    dl = config.setdefault('download', {})
    quality = config.setdefault('quality', {})
    search = config.setdefault('search', {})
    for arg, key in [('min_duration', 'min_duration_seconds'), ('min_height', 'min_height'),
                     ('max_height', 'max_height'), ('preferred_height', 'preferred_height')]:
        value = getattr(args, arg, None)
        if value is not None:
            quality[key] = value
    if getattr(args, 'min_duration', None) is not None:
        search['min_duration_seconds'] = args.min_duration
        dl.setdefault('precheck', {})['min_duration_seconds'] = args.min_duration
    elif any('min_duration_seconds' in task.get(section, {}).get('quality', {}) for section in ('common', platform)):
        if not any('min_duration_seconds' in task.get(section, {}).get('search', {}) for section in ('common', platform)):
            search['min_duration_seconds'] = quality['min_duration_seconds']
    if getattr(args, 'workers', None) is not None:
        dl['max_workers'] = args.workers
    for arg, key in [('title_include', 'must_have'), ('title_exclude', 'exclude')]:
        value = getattr(args, arg, None)
        if value is not None:
            search.setdefault('title_filter', {})[key] = value
            search['title_filter']['enabled'] = True
    if getattr(args, 'title_logic', None):
        search.setdefault('title_filter', {})['logic'] = args.title_logic
    if platform == 'youtube' and getattr(args, 'youtube_downloader', None):
        dl['external_downloader'] = '' if args.youtube_downloader == 'native' else 'aria2c'
    cookie = getattr(args, f'{platform}_cookies', None)
    if cookie:
        cookie = str(Path(cookie).expanduser().resolve())
        if platform == 'youtube':
            dl.update(use_cookies=True, cookies_file=cookie)
        else:
            config.setdefault('browser', {})['cookies_file'] = cookie
    if getattr(args, 'language', None):
        config['language'] = merge(config.get('language', {}), {'enabled': True, 'targets': args.language})
    for arg, key in [('language_model', 'model_path'), ('unknown_language', 'unknown_policy')]:
        if getattr(args, arg, None):
            config.setdefault('language', {})[key] = getattr(args, arg)
    if config.get('language', {}).get('model_path'):
        config['language']['model_path'] = str(Path(config['language']['model_path']).expanduser().resolve())
    if platform == 'bilibili':
        precheck = dl.setdefault('precheck', {})
        if 'min_duration_seconds' in quality:
            precheck['min_duration_seconds'] = quality['min_duration_seconds']
        precheck['strict_greater_than_min_duration'] = quality.get('strict_greater_than_min_duration', False)
        if any(getattr(args, key, None) is not None for key in ('min_height', 'max_height', 'preferred_height')) or task_path:
            labels = [(1080, '1080P 高清'), (720, '720P 高清'), (480, '480P 清晰'), (360, '360P 流畅')]
            minimum, maximum = quality.get('min_height') or 0, quality.get('max_height') or 10000
            preferred = quality.get('preferred_height', 1080)
            eligible = [(height, label) for height, label in labels if minimum <= height <= maximum]
            if not eligible:
                raise ValueError('No supported Bilibili quality within requested height range')
            precheck['quality_priority'] = [label for height, label in sorted(eligible, key=lambda v: (abs(v[0] - preferred), -v[0]))]
    # Normalize before copying to another directory. Relative local config paths
    # are relative to the source config; task/CLI file arguments use absolute paths.
    for key, value in config.get('tools', {}).items():
        config['tools'][key] = resolve_tool(value, source.parent)
    if platform == 'bilibili':
        dl['bbdown'] = resolve_tool(dl.get('bbdown') or config.get('tools', {}).get('bbdown') or 'BBDown', source.parent)
    for section, key in [(dl, 'cookies_file'), (config.get('browser', {}), 'cookies_file')]:
        if section.get(key):
            section[key] = str((source.parent / Path(section[key]).expanduser()).resolve())
    validate_config(config)
    return config
