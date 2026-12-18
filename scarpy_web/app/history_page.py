"""Import a name-based historical CSV and build a local, searchable dashboard.

This directory records names, not verified downloads. Platforms never define
identity. Regenerate explicitly after editing the source CSV.
"""
from __future__ import annotations

import argparse
import csv
from contextlib import contextmanager, closing
import sqlite3
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import release_paths as paths23
import unicodedata

ROOT = Path(__file__).resolve().parent
DEFAULT_OUTPUT = paths23.HISTORY


@contextmanager
def catalog_write(output):
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(output / 'catalog.lock.sqlite', timeout=30)) as lock:
        lock.execute('BEGIN IMMEDIATE')
        snapshot = output / 'history.json'
        payload = json.loads(snapshot.read_text(encoding='utf-8')) if snapshot.exists() else {
            'records': [], 'batches': [], 'source_name': '本地历史', 'input_rows': 0,
            'imported_at': datetime.now(timezone.utc).isoformat()}
        yield payload
        write_dashboard(payload, output)


def register(payload, name, category, source, kind, note=''):
    key = normalize_name(name)
    if not key:
        raise ValueError('请输入名称')
    entry = [name, category, source, kind, note]
    additions = payload.setdefault('additions', [])
    change = override_for(payload, key)
    if change and change['deleted']:
        if kind == '自动登记视频':
            return
        change['deleted'] = False
        payload['records'].append(change['record'])
    elif change and entry in additions:
        return
    if entry not in additions:
        additions.append(entry)
    record = merge_entry(payload, entry, change['record']['key'] if change else key)
    if change:
        change['record'] = record


def merge_entry(payload, entry, key=None):
    name, category, source, kind, note = entry
    key = key or normalize_name(name)
    record = next((r for r in payload['records'] if r['key'] == key), None)
    if record is None:
        record = {'id': hashlib.sha256(key.encode()).hexdigest()[:16], 'key': key,
                  'name': name, 'categories': [], 'sources': [], 'original_names': [], 'source_rows': []}
        payload['records'].append(record)
    for field, value in [('categories', category), ('sources', source), ('original_names', name),
                         ('registrations', kind), ('notes', note)]:
        values = record.setdefault(field, [])
        if value and value not in values:
            values.append(value)
    return record


class HistoryConflict(ValueError):
    pass


def override_for(payload, key):
    return next((change for change in payload.get('record_changes', {}).values()
                 if key in change['keys']), None)


def change_record(output, record_id, action, data):
    if not isinstance(data, dict):
        raise ValueError('无效表单')
    with catalog_write(output) as payload:
        changes = payload.setdefault('record_changes', {})
        change = changes.get(record_id)
        if action == 'restore':
            if not change or not change['deleted']:
                raise HistoryConflict('记录已变化，请刷新后重试。')
            change['deleted'] = False
            payload['records'].append(change['record'])
            return
        record = next((r for r in payload['records'] if r['id'] == record_id), None)
        if not record or record != data.get('original'):
            raise HistoryConflict('这条记录已经更新，请刷新后重试。')
        change = changes.setdefault(record_id, {'keys': [record['key']], 'deleted': False})
        change['record'] = record
        if action == 'delete':
            change['deleted'] = True
            payload['records'].remove(record)
            return
        name = data.get('name')
        if not isinstance(name, str) or not name.strip() or len(name) > 500:
            raise ValueError('请输入有效名称。')
        key = normalize_name(name)
        owner = override_for(payload, key)
        if ((owner and owner is not change) or
                any(r['id'] != record_id and r['key'] == key for r in payload['records'])):
            raise HistoryConflict('该名称已被另一条历史记录使用。')
        for field, limit in [('categories', 80), ('sources', 200), ('notes', 1000)]:
            values = data.get(field)
            if not isinstance(values, list) or any(not isinstance(v, str) or len(v) > limit for v in values):
                raise ValueError('字段格式或长度有误。')
            record[field] = list(dict.fromkeys(v.strip() for v in values if v.strip()))
        record.update(name=name.strip(), key=key)
        if key not in change['keys']:
            change['keys'].append(key)


def apply_record_changes(payload):
    changes = payload.get('record_changes', {})
    keys = {key for change in changes.values() for key in change['keys']}
    payload['records'] = [r for r in payload['records'] if r['key'] not in keys]
    payload['records'].extend(c['record'] for c in changes.values() if not c['deleted'])


def manual_entry(output, data):
    if not isinstance(data, dict):
        raise ValueError('表单格式错误')
    fields = []
    for field, limit in [('name', 500), ('category', 80), ('source', 200), ('note', 1000)]:
        value = data.get(field, '')
        if not isinstance(value, str) or len(value) > limit:
            raise ValueError('字段过长或格式不正确')
        fields.append(value.strip())
    name, category, source, note = fields
    with catalog_write(output) as payload:
        register(payload, name, category, source, '手动登记', note)



def normalize_name(value):
    return ''.join(unicodedata.normalize('NFKC', value).lower().split())


def read_catalog(source):
    records = {}
    with Path(source).open(encoding='utf-8-sig', newline='') as handle:
        reader = csv.DictReader(handle)
        required = {'节目名称', '内容', '来源方式'}
        if not required.issubset(reader.fieldnames or []):
            raise ValueError('CSV must contain 节目名称、内容、来源方式')
        for line, row in enumerate(reader, 2):
            title = (row.get('节目名称') or '').strip()
            if not title:
                raise ValueError(f'Empty name at CSV row {line}')
            key = normalize_name(title)
            category = (row.get('内容') or '').strip() or '未分类'
            origin = (row.get('来源方式') or '').strip() or '未登记'
            record = records.setdefault(key, {
                'id': hashlib.sha256(key.encode()).hexdigest()[:16],
                'name': title, 'key': key, 'categories': [], 'sources': [],
                'original_names': [], 'source_rows': [],
            })
            for field, value in [('categories', category), ('sources', origin), ('original_names', title)]:
                if value not in record[field]:
                    record[field].append(value)
            record['source_rows'].append(line)
    return list(records.values())


def batch_metadata(batch):
    try:
        run = json.loads((batch / 'run_report.json').read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        run = {}
    if not isinstance(run, dict):
        run = {}
    keywords = run.get('keywords')
    platforms = run.get('platforms')
    if run.get('provider') in ('greenvideo','bugpk','wanyi','direct') and isinstance(run.get('sources'), list):
        platforms = dict.fromkeys(run['sources'])
    return {
        'started_at': run.get('started_at'),
        'keywords': [k.strip() for k in keywords if isinstance(k, str) and k.strip()]
                    if isinstance(keywords, list) else [],
        'platforms': list(platforms) if isinstance(platforms, dict) else [],
    }


def check_media(media):
    try:
        path = Path(media['path'])
        size = path.stat().st_size
        if not path.is_file():
            return '原路径不是文件'
        if not size or size != media.get('bytes'):
            return '文件大小与采集记录不符'
    except FileNotFoundError:
        return '原路径找不到文件'
    except OSError:
        return '原路径无法访问'
    return ''


def check_item_files(item):
    for media in item['media']:
        media['file_issue'] = check_media(media)
        media['exists'] = not media['file_issue']
    # A missing status in a results report means accepted media failed its file check.
    if item.get('status') in ('accepted', 'missing'):
        available = item['media'] and all(m['exists'] for m in item['media'])
        item['status'] = 'accepted' if available else 'missing'


def recheck_batch(directory, token):
    with catalog_write(directory) as payload:
        batch = next((b for b in payload['batches'] if b.get('token') == token), None)
        if batch is None:
            raise LookupError('Unknown batch')
        for item in batch['items']:
            check_item_files(item)
        batch['files_checked_at'] = datetime.now(timezone.utc).isoformat()
    return batch


def add_batch(payload, batch):
    """Add a generated batch report without claiming absent files are usable."""
    batch = Path(batch).resolve()
    report = json.loads((batch / 'results.json').read_text(encoding='utf-8-sig'))
    items = []
    for original in report.get('items', []):
        row = dict(original)
        row['media'] = []
        for media in original.get('media', []):
            m = dict(media)
            path = Path(m['path']).resolve()
            m['media_id'] = hashlib.sha256(str(path).encode()).hexdigest()
            m['href'] = path.as_uri()
            m.pop('poster', None)
            row['media'].append(m)
        check_item_files(row)
        items.append(row)
    entry = {'id': str(batch), 'name': batch.name, 'status': report.get('status'), 'items': items}
    entry['metadata'] = batch_metadata(batch)
    payload['batches'] = [b for b in payload.get('batches', []) if b['id'] != str(batch)] + [entry]
    payload['batches'].sort(key=lambda b: b['name'], reverse=True)


def write_dashboard(payload, output):
    output = Path(output)
    for batch in payload.get('batches', []):
        batch['token'] = hashlib.sha256(batch['id'].encode()).hexdigest()
        if 'metadata' not in batch and batch.get('id'):
            batch['metadata'] = batch_metadata(Path(batch['id']))
    serialized = json.dumps(payload, ensure_ascii=False)
    visible = {k: v for k, v in payload.items() if k not in ('record_changes', 'additions')}
    safe = json.dumps(visible, ensure_ascii=False).replace('&', '\\u0026').replace('<', '\\u003c').replace('>', '\\u003e')
    template = (ROOT / 'history_view.html').read_text(encoding='utf-8')
    workspace_js = (ROOT / 'workspace_view.js').read_text(encoding='utf-8').replace('__RELEASE_PORT__', str(paths23.PORT))
    template = template.replace('</body>', '<script>' + workspace_js + '</script></body>')
    output.mkdir(parents=True, exist_ok=True)
    for name, content in [('history.json', serialized), ('index.html', template.replace('__HISTORY_DATA__', safe))]:
        target = output / name
        temporary = target.with_suffix(target.suffix + '.tmp')
        temporary.write_text(content, encoding='utf-8')
        temporary.replace(target)
    return output / 'index.html'


def update_batch(batch, output=DEFAULT_OUTPUT):
    with catalog_write(output) as payload:
        add_batch(payload, batch)
        entry = next(b for b in payload['batches'] if b['id'] == str(Path(batch).resolve()))
        for item in entry['items']:
            title = (item.get('work_name') or item.get('title') or '').strip()
            if title and item['status'] == 'accepted' and item['media']:
                register(payload, title, '', item.get('platform') or '', '自动登记视频', '')
    return Path(output) / 'index.html'


def generate(source, output=DEFAULT_OUTPUT, batches=None):
    source, output = Path(source).resolve(), Path(output).resolve()
    records = read_catalog(source)
    with catalog_write(output) as payload:
        payload.update(records=records, source_name=source.name,
                       imported_at=datetime.now(timezone.utc).astimezone().isoformat(timespec='seconds'),
                       input_rows=sum(len(r['source_rows']) for r in records), batch_errors=[])
        for entry in payload.get('additions', []):
            merge_entry(payload, entry)
        apply_record_changes(payload)
        if batches is None:
            batches = [p.parent for p in (paths23.DATA / 'batches').glob('*/results.json')]
        for batch in batches:
            try:
                add_batch(payload, batch)
            except (ValueError, OSError, KeyError) as exc:
                payload['batch_errors'].append(f'{Path(batch).name}: {type(exc).__name__}')
    return output / 'index.html'


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--csv', type=Path, required=True)
    parser.add_argument('--output', type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument('--batch', type=Path, action='append')
    args = parser.parse_args()
    print(generate(args.csv, args.output, args.batch))
