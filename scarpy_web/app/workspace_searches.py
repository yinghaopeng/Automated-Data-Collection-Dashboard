"""Group platform searches that share a keyword and filters."""
from __future__ import annotations

import logging
from pathlib import Path
import time

from workspace_tasks import ACTIVE, JOB_ID, RequestError, download_snapshots, make_job_id, read_json, save_task, search_fields


PLATFORMS = {'youtube': 'YouTube', 'bilibili': 'Bilibili'}
SEARCH_KEYS = ('keyword', 'min_duration', 'min_height', 'max_results')
logger = logging.getLogger(__name__)


class WorkspaceSearches:
    def __init__(self, directory: Path, collectors):
        self.directory = directory
        self.collectors = collectors
        if collectors:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)

    def submit_search(self, data):
        platforms = data.get('platforms')
        if (not isinstance(platforms, list) or not 1 <= len(platforms) <= len(PLATFORMS)
                or any(not isinstance(key, str) or key not in PLATFORMS for key in platforms)
                or len(set(platforms)) != len(platforms)):
            raise RequestError('请选择至少一个有效的检索平台。')
        filters = search_fields(data)
        return self.launch(platforms, filters)

    def launch(self, platforms, filters, per_site=None):
        now = time.time_ns()
        batch_id = make_job_id(now)
        record = dict(id=batch_id, platforms=platforms, created_at=now / 1e9,
                      launch_finished=False, **filters)
        path = self.directory / (batch_id + '.json')
        save_task(path, record)
        # Each collector starts its own detached worker. One launch can fail
        # while the other worker keeps running and publishing its candidates.
        for platform in platforms:
            collector = self.collectors.get(platform)
            if collector is not None:
                try:
                    collector.create('search', job_id=batch_id, **filters, **(per_site or {}).get(platform, {}))
                except (OSError, RuntimeError):
                    logger.exception('Could not start %s search %s', platform, batch_id)
        record['launch_finished'] = True
        save_task(path, record)
        return self._view(record)

    def _view(self, record):
        sources = {}
        batch_id = record['id']
        starting = not record['launch_finished'] and time.time() - record['created_at'] < 30
        for platform in record['platforms']:
            collector = self.collectors.get(platform)
            if collector is None:
                sources[platform] = {'status': 'failed', 'message': '当前工作台未启用此平台。'}
                continue
            try:
                task = collector.search_snapshot(batch_id)
            except LookupError:
                sources[platform] = {'status': 'queued'} if starting else {
                    'status': 'failed', 'message': '未能启动检索，可重试。'}
            except (OSError, ValueError):
                logger.exception('Could not read %s search %s', platform, batch_id)
                sources[platform] = {'status': 'failed', 'message': '无法读取检索状态，可重试。'}
            else:
                sources[platform] = self._source(task)
        return self._summary(record, sources)

    @staticmethod
    def _source(task):
        return {key: task[key] for key in ('status', 'candidates', 'message') if key in task}

    @staticmethod
    def _summary(record, sources):
        states = {source['status'] for source in sources.values()}
        if states & ACTIVE:
            status = 'running' if 'running' in states else 'queued'
        elif 'completed' in states:
            status = 'completed' if states == {'completed'} else 'partial'
        else:
            status = 'failed'
        return dict(id=record['id'], platforms=list(sources), status=status, sources=sources,
                    **{key: record[key] for key in SEARCH_KEYS})

    def _search(self, search_id):
        if search_id is None:
            path = max(self.directory.glob('*.json'), default=None)
        else:
            if not isinstance(search_id, str) or not JOB_ID.fullmatch(search_id):
                raise RequestError('检索任务编号无效。')
            path = self.directory / (search_id + '.json')
            if not path.is_file():
                path = None
        if path is not None:
            return self._view(read_json(path))
        # A saved single-platform search is still visible and downloadable
        # when the workspace has yet to create a search with the new interface.
        for platform, collector in self.collectors.items():
            try:
                task = collector.search_snapshot(search_id)
            except LookupError:
                continue
            if task is not None:
                return self._summary(task, {platform: self._source(task)})
        if search_id is not None:
            raise LookupError('找不到这次检索，请重新检索。')
        return None

    def snapshot(self, search_id=None, download_sources=None):
        return {'search': self._search(search_id), 'downloads': download_snapshots(download_sources or self.collectors.values()),
                'available_platforms': list(self.collectors)}

    def submit_download(self, data):
        search_id = data.get('search_id')
        if not isinstance(search_id, str) or not JOB_ID.fullmatch(search_id):
            raise RequestError('请先检索视频。')
        selected = data.get('candidate_ids')
        search = self._search(search_id)
        if not isinstance(selected, dict) or not selected or selected.keys() - search['sources'].keys():
            raise RequestError('请选择这次检索中通过预检的视频。')
        results = {}
        for platform, ids in selected.items():
            collector = self.collectors.get(platform)
            if collector is None:
                results[platform] = {'message': '当前工作台未启用此平台。'}
                continue
            try:
                task = collector.submit_download({'search_id': search_id, 'candidate_ids': ids})
            except (RequestError, LookupError) as exc:
                results[platform] = {'message': str(exc)}
            except (OSError, RuntimeError, ValueError):
                logger.exception('Could not start %s download for search %s', platform, search_id)
                results[platform] = {'message': '无法启动下载，可重试。'}
            else:
                results[platform] = {key: task[key] for key in ('id', 'count', 'status')}
        return {'results': results}

