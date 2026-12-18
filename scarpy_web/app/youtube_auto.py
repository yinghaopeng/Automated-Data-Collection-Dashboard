"""Persisted multi-platform collection jobs. The HTTP process never downloads media."""
from __future__ import annotations

from contextlib import closing, contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import release_paths as paths23
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time

from workspace_tasks import RequestError, read_optional_json
from history_page import normalize_name
from youtube_runtime import ROOT, web_environment, login_hint
from bilibili_tasks import SEARCH, DOWNLOADER, BBDOWN

DATA = paths23.DATA
STATE = DATA / 'youtube_auto'
WORKER = ROOT / 'app' / 'youtube_queue.py'
VID = re.compile(r'[A-Za-z0-9_-]{11}')
BVID = re.compile(r'BV[0-9A-Za-z]{10}')
PART = re.compile(r'(BV[0-9A-Za-z]{10})_p([1-9][0-9]{0,5})')
PLATFORMS = ('youtube', 'bilibili')
JID = re.compile('[0-9a-f]{24}')
LIVE = ('running', 'pausing', 'stopping')
CLOSED = ('cancelled', 'completed', 'exhausted')
SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS jobs(
 id TEXT PRIMARY KEY, created REAL NOT NULL, status TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
 target INTEGER NOT NULL, min_duration INTEGER NOT NULL, min_height INTEGER NOT NULL,
 budget INTEGER NOT NULL, batch TEXT NOT NULL, updated REAL NOT NULL,
 platforms TEXT NOT NULL DEFAULT '["youtube"]', blocked TEXT NOT NULL DEFAULT '{}');
CREATE UNIQUE INDEX IF NOT EXISTS single_active ON jobs((1))
 WHERE status IN ('running','pausing','stopping','paused');
CREATE TABLE IF NOT EXISTS sources(
 job TEXT NOT NULL, idx INTEGER NOT NULL, term TEXT NOT NULL, fetched INTEGER NOT NULL DEFAULT 0,
 repeats INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT 'open', errors INTEGER NOT NULL DEFAULT 0,
 next_try REAL NOT NULL DEFAULT 0, platform TEXT NOT NULL DEFAULT 'youtube',
 next_page INTEGER NOT NULL DEFAULT 1, PRIMARY KEY(job,idx));
CREATE TABLE IF NOT EXISTS items(
 job TEXT NOT NULL, vid TEXT NOT NULL, idx INTEGER NOT NULL, title TEXT NOT NULL,
 seconds REAL, height INTEGER DEFAULT 0, state TEXT NOT NULL, note TEXT DEFAULT '',
 attempts INTEGER DEFAULT 0, next_try REAL DEFAULT 0, checked INTEGER DEFAULT 0,
 preview TEXT, result TEXT, updated REAL NOT NULL, platform TEXT NOT NULL DEFAULT 'youtube',
 name TEXT NOT NULL DEFAULT '', PRIMARY KEY(job,vid));
CREATE INDEX IF NOT EXISTS item_q ON items(job,state,next_try);
CREATE TABLE IF NOT EXISTS page_log(
 job TEXT NOT NULL, idx INTEGER NOT NULL, page INTEGER NOT NULL, signature TEXT NOT NULL,
 repeated INTEGER NOT NULL, PRIMARY KEY(job,idx,page));
CREATE INDEX IF NOT EXISTS page_check ON page_log(job,idx,signature);
CREATE TABLE IF NOT EXISTS history_names(
 platform TEXT NOT NULL, name TEXT NOT NULL, PRIMARY KEY(platform,name));
"""

def connect():
    db = sqlite3.connect(STATE / 'queue.sqlite3', isolation_level=None, timeout=12)
    db.row_factory = sqlite3.Row
    return db


@contextmanager
def write(db):
    db.execute('BEGIN IMMEDIATE')
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def update_job(db, job, status, note=''):
    db.execute('UPDATE jobs SET status=?,note=?,updated=? WHERE id=?', (status, note, time.time(), job))


def init_schema(db):
    # Existing job IDs, states, and batch URLs remain intact. Keep the legacy
    # accepted-ID table for rollback; only platform + title drive future matches.
    db.executescript(SCHEMA)
    additions = {
        'jobs': {'platforms': """TEXT NOT NULL DEFAULT '["youtube"]'""",
                 'blocked': "TEXT NOT NULL DEFAULT '{}'"},
        'sources': {'platform': "TEXT NOT NULL DEFAULT 'youtube'",
                    'next_page': 'INTEGER NOT NULL DEFAULT 1'},
        'items': {'platform': "TEXT NOT NULL DEFAULT 'youtube'", 'name': "TEXT NOT NULL DEFAULT ''"},
    }
    with write(db):
        for table, cols in additions.items():
            current = {r[1] for r in db.execute(f'PRAGMA table_info({table})')}
            for col, spec in cols.items():
                if col not in current:
                    db.execute(f'ALTER TABLE {table} ADD COLUMN {col} {spec}')
        db.create_function('title_key', 1, normalize_name)
        db.execute("UPDATE items SET name=title_key(title) WHERE name='' AND title!='' AND platform='youtube'")
        db.execute('CREATE INDEX IF NOT EXISTS item_names ON items(job,platform,name,state)')
        db.execute('CREATE INDEX IF NOT EXISTS item_work ON items(job,platform,state,next_try)')
        db.execute('CREATE INDEX IF NOT EXISTS item_sources ON items(job,idx,state)')


def history_names(*, include_external=False, verified_links=None):
    """Optionally index original links from verified batches during the same pass."""
    history = read_optional_json(DATA / 'history/history.json')
    names = set()
    aliases = {'youtube':'youtube', 'bilibili':'bilibili', 'b站':'bilibili', '哔哩哔哩':'bilibili'}
    for row in history.get('records', []):
        title = normalize_name(row.get('name') or '')
        for source in row.get('sources', []):
            key = normalize_name(source)
            platform = aliases.get(key, key if include_external else None)
            if title and platform:
                names.add((platform, title))
    # A changed manual name should not suppress a later verified download.
    # Batch titles are immutable evidence independent of manual aliases.
    for batch in history.get('batches', []):
        for row in batch.get('items', []):
            site, title = row.get('platform'), normalize_name(row.get('title') or '')
            if ((site in PLATFORMS or (include_external and site)) and title and row.get('status') == 'accepted' and row.get('media')
                    and all(m.get('quality', {}).get('status') == 'pass' for m in row['media'])):
                names.add((normalize_name(site), title))
                if verified_links is not None and row.get('url'):
                    verified_links[(row.get('provider'), normalize_name(site), row['url'])] = row['title']
                elif verified_links is not None and row.get('provider') == 'direct' and row.get('id'):
                    # The batch ID of a direct item includes the digest, never the signed URL.
                    verified_links[('direct', normalize_name(site), row['id'])] = row['title']
    return names


def seed_history(db):
    names = history_names()
    # Rebuild the derived lookup on start/resume so catalogue edits and deletions
    # take effect. Keep any not-yet-published files of an interrupted job.
    db.execute('DELETE FROM history_names')
    db.executemany('INSERT OR IGNORE INTO history_names(platform,name) VALUES(?,?)', names)
    db.execute("""INSERT OR IGNORE INTO history_names
                  SELECT i.platform,i.name FROM items i JOIN jobs j ON i.job=j.id
                  WHERE i.state='accepted' AND j.status IN ('running','paused','pausing','stopping')""")


def platform_issue(platform):
    if platform == 'youtube':
        try:
            web_environment()
        except (OSError, RuntimeError):
            return 'YouTube 运行环境或登录文件不可用。'
        return login_hint()
    if not (DOWNLOADER.is_file() and all(p.is_file() and os.access(p,os.X_OK) for p in (SEARCH,BBDOWN))):
        return 'Bilibili 检索或下载程序不可用。'
    return ''


def worker_environment(platforms):
    if 'youtube' in platforms:
        try:
            return web_environment(require_session=False)
        except (OSError, RuntimeError):
            pass  # Allow the Bilibili worker to run independently.
    return dict(os.environ, PYTHONDONTWRITEBYTECODE='1',
                PATH=str(Path(sys.executable).parent)+os.pathsep+os.environ.get('PATH',''))


def selected_platforms(payload):
    platforms = payload.get('platforms', ['youtube'])
    if (not isinstance(platforms,list) or not 1 <= len(platforms) <= len(PLATFORMS)
            or any(s not in PLATFORMS for s in platforms) or len(set(platforms)) != len(platforms)):
        raise RequestError('请选择一个或两个不同的采集平台。')
    return platforms


def video_url(platform, vid):
    if platform == 'youtube':
        return 'https://www.youtube.com/watch?v='+vid
    part = PART.fullmatch(vid)
    return 'https://www.bilibili.com/video/'+(part[1]+'?p='+part[2] if part else vid)


def parameters(payload):
    words = payload.get('keywords')
    if not isinstance(words, list) or not 1 <= len(words) <= 30:
        raise RequestError('请输入 1 至 30 个关键词。')
    terms, seen = [], set()
    for term in words:
        if not isinstance(term, str) or not 0 < len(term.strip()) <= 100 or not term.isprintable():
            raise RequestError('每个关键词需为 1 至 100 个可见字符。')
        term = term.strip()
        if term.casefold() not in seen:
            terms.append(term)
            seen.add(term.casefold())
    if sum(len(s.encode()) for s in terms) > 6000:
        raise RequestError('关键词总长度过长，请分批提交。')
    n, seconds, height = (payload.get(k) for k in ('target', 'min_duration', 'min_height'))
    if type(n) is not int or not 1 <= n <= 10000:
        raise RequestError('目标数量需为 1 至 10000 的整数。')
    if type(seconds) is not int or seconds not in (0, 300, 600) or type(height) is not int or height not in (0, 720, 1080):
        raise RequestError('时长或画质选项无效。')
    return terms, n, seconds, height


def get_job(db, job):
    if not isinstance(job, str) or not JID.fullmatch(job):
        raise RequestError('无效的任务编号。')
    row = db.execute('SELECT * FROM jobs WHERE id=?', (job,)).fetchone()
    if not row:
        raise LookupError('找不到此任务。')
    data = dict(row)
    data['platforms'] = json.loads(data['platforms'])
    data['blocked'] = json.loads(data['blocked'])
    return data


def apply(db, payload):
    action = payload.get('action')
    now = time.time()
    if action == 'start':
        terms, n, seconds, height = parameters(payload)
        if db.execute("SELECT 1 FROM jobs WHERE status IN ('running','paused','pausing','stopping')").fetchone():
            raise RequestError('已有自动任务，请先完成或终止当前任务。')
        platforms = selected_platforms(payload)
        seed_history(db)
        key = secrets.token_hex(12)
        batch = time.strftime('batch_%Y%m%d_%H%M%S') + '_auto_' + key[:8]
        db.execute("""INSERT INTO jobs(id,created,status,target,min_duration,min_height,budget,batch,updated,platforms)
                      VALUES(?,?,'running',?,?,?,?,?,?,?)""",
                   (key,now,n,seconds,height,max(250,len(terms)*50,10*n),batch,now,json.dumps(platforms)))
        entries = [(s,term) for s in platforms for term in terms]
        db.executemany("INSERT INTO sources(job,idx,platform,term) VALUES(?,?,?,?)",
                       [(key,idx,s,word) for idx,(s,word) in enumerate(entries)])
        return key
    job = get_job(db, payload.get('job_id'))
    key, state = job['id'], job['status']
    if action == 'pause' and state == 'running':
        update_job(db, key, 'pausing', '正在保存进度，等待当前操作结束。')
    elif ((action == 'resume' and state == 'paused') or
          (action == 'resume_channels' and state == 'running' and job['blocked'])):
        seed_history(db)
        db.execute("UPDATE sources SET next_try=0,errors=0,state='open' WHERE job=? AND state IN ('open','error')", (key,))
        db.execute("UPDATE jobs SET blocked='{}' WHERE id=?", (key,))
        update_job(db, key, 'running')
    elif action == 'stop' and state in ('running','paused','pausing'):
        update_job(db, key, 'stopping', '正在终止任务，已完成的视频会保留。')
    elif action in ('retry','skip') and state not in ('pausing','stopping'):
        vid = payload.get('video_id','')
        if not isinstance(vid, str) or (vid and not any(rx.fullmatch(vid) for rx in (VID,BVID,PART))):
            raise RequestError('视频编号无效。')
        if action == 'retry':
            if state not in ('running','paused','exhausted'):
                raise RequestError('任务已结束，不能继续下载。')
            if state == 'exhausted' and db.execute("SELECT 1 FROM jobs WHERE status IN ('running','paused','pausing','stopping')").fetchone():
                raise RequestError('已有其他自动任务。')
            sql = """UPDATE items SET state=CASE WHEN platform='bilibili' AND length(vid)=12
                      THEN 'group' ELSE 'queued' END,attempts=0,next_try=0,note='',updated=?"""
        else:
            sql = "UPDATE items SET state='skipped',note='已放弃',updated=?"
        changed = db.execute(sql+" WHERE job=? AND state='review' AND (?='' OR vid=?)", (now,key,vid,vid))
        if not changed.rowcount:
            raise RequestError('当前没有对应的待处理项。')
        if state == 'exhausted' and action == 'retry':
            seed_history(db)
            update_job(db, key, 'running')
    else:
        raise RequestError('任务状态已改变，请刷新后重试。')
    return key


def snapshot(db, params, available=PLATFORMS):
    tasks = [dict(r) for r in db.execute("""
        SELECT id,created,status,target,platforms,(SELECT term FROM sources WHERE job=id AND idx=0) AS first_term,
        (SELECT count(*) FROM items WHERE job=id AND state='accepted') AS done
        FROM jobs ORDER BY (status IN ('running','pausing','stopping','paused')) DESC,created DESC LIMIT 50""")]
    for item in tasks:
        item['platforms'] = json.loads(item['platforms'])
    warnings = {site:reason for site in available if (reason:=platform_issue(site))}
    res = {'jobs': tasks, 'task': None, 'warning': warnings.get('youtube',''),
           'available_platforms':list(available), 'warnings':warnings}
    if not tasks:
        return res
    key = params.get('job_id',[tasks[0]['id']])[0]
    job = get_job(db, key)
    batch_name = job.pop('batch')
    job['sources'] = [dict(r) for r in db.execute("""
        SELECT idx,term,fetched,repeats,state,platform,
        (SELECT count(*) FROM items i WHERE i.job=s.job AND i.idx=s.idx AND i.state='accepted') AS done
        FROM sources s WHERE job=? ORDER BY idx""",(key,))]
    job['counts'] = {r[0]:r[1] for r in db.execute("SELECT state,count(*) FROM items WHERE job=? GROUP BY state",(key,))}
    job['checked'] = db.execute('SELECT count(*) FROM items WHERE job=? AND checked=1',(key,)).fetchone()[0]
    job['raw'] = sum(s['fetched'] for s in job['sources'])
    job['repeats'] = sum(s['repeats'] for s in job['sources'])+job['counts'].get('duplicate',0)
    batch = DATA/'batches'/key/batch_name
    if (batch/'results.json').exists():
        job['token'] = hashlib.sha256(str(batch.resolve()).encode()).hexdigest()
    fields = 'vid,title,idx,seconds,height,state,note,attempts,platform'
    filters = {'all':"state!='expanded'",'active':"state IN ('probing','downloading','ready','retry','expanding')",
               'review':"state='review'",'accepted':"state='accepted'",
               'filtered':"state IN ('history','filtered','skipped','duplicate')"}
    filt = filters.get(params.get('filter',['all'])[0])
    if not filt:
        raise RequestError('无效的筛选条件。')
    job['total'] = db.execute('SELECT count(*) FROM items WHERE job=? AND '+filt,(key,)).fetchone()[0]
    job['page'] = max(1,min(int(params.get('page',[1])[0]),(job['total']+19)//20))
    job['items'] = [dict(r) for r in db.execute(
        f'SELECT {fields} FROM items WHERE job=? AND {filt} ORDER BY rowid LIMIT 20 OFFSET ?',
        (key,(job['page']-1)*20))]
    for item in job['items']:
        item['url'] = video_url(item['platform'],item['vid'])
    streams = []
    for row in db.execute(f"SELECT {fields} FROM items WHERE job=? AND state IN ('probing','downloading','expanding') ORDER BY state",(key,)):
        item = dict(row)
        item['url'] = video_url(item['platform'],item['vid'])
        if row['state']=='downloading':
            if row['platform']=='bilibili':
                from bilibili_auto import progress
                item['progress'] = progress(batch/'bilibili',row['vid'])
            else:
                item['progress'] = read_optional_json(batch/'youtube/items'/row['vid']/'progress.json')
        streams.append(item)
    job['streams'] = streams
    res['task'] = job
    return res


class AutoService:
    def __init__(self, available=PLATFORMS):
        self.available = tuple(available)
        STATE.mkdir(parents=True, mode=0o700, exist_ok=True)
        with closing(connect()) as db:
            init_schema(db)
            with write(db):
                seed_history(db)
        self.guard = threading.Lock()
        self.last_spawn = 0
        self.ensure_worker()

    def ensure_worker(self):
        with self.guard, closing(connect()) as db:
            if time.monotonic()-self.last_spawn < 2:
                return
            job = db.execute("SELECT id,platforms FROM jobs WHERE status IN ('running','stopping','pausing')").fetchone()
            if not job:
                return
            with (STATE/'manager.lock').open('a') as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return
                try:
                    # Inherit the lock before other HTTP threads can launch another scheduler.
                    with (STATE/'worker.log').open('ab') as log:
                        p = subprocess.Popen([sys.executable,'-B',str(WORKER),str(lock.fileno())],
                            cwd=ROOT, env=worker_environment(json.loads(job[1])), pass_fds=(lock.fileno(),),
                            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
                    self.last_spawn = time.monotonic()
                except (OSError, RuntimeError):
                    update_job(db, job[0], 'paused', '无法启动任务，请检查服务器运行环境。')
                    return
            def reap():
                code = p.wait()
                if code:
                    with closing(connect()) as db:
                        db.execute("UPDATE jobs SET status='paused',note=? WHERE id=? AND status IN ('running','pausing')",
                                   ('工作进程已中断，已保存进度。',job[0]))
                time.sleep(2.1)
                self.ensure_worker()
            threading.Thread(target=reap, daemon=True).start()

    def submit(self, payload):
        if payload.get('action')=='start' and any(p not in self.available for p in selected_platforms(payload)):
            raise RequestError('所选渠道未在当前服务器启用。')
        with closing(connect()) as db, write(db):
            key = apply(db,payload)
        self.ensure_worker()
        return {'id':key}

    def state(self, params):
        self.ensure_worker()
        with closing(connect()) as db:
            db.execute('BEGIN')
            return snapshot(db,params,self.available)
