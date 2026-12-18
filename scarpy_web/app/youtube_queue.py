"""Bounded, independent platform workers. One scheduler owns all task state."""
from __future__ import annotations

from argparse import Namespace
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from contextlib import closing, ExitStack
from datetime import datetime, timezone
import hashlib
import itertools
import json
import math
import os
from pathlib import Path
import release_paths as paths23
import shutil
import subprocess
import sys
import threading
import time
import traceback

from batch_contract import write_json_atomic
from history_page import catalog_write, add_batch, register, normalize_name
from process_control import run_managed, ExecutionStopped
from result_page import generate
from task_config import effective_config
import youtube_auto as api
import bilibili_auto as bili
from youtube_auto import DATA, STATE, ROOT, VID, BVID, PART, connect, write, get_job, update_job, seed_history, video_url
from youtube_runtime import error_type
from workspace_tasks import read_optional_json

sys.path.insert(0,str(ROOT/'app/platforms/youtube'))
try:
    from youtube_keyword_pipeline import precheck_one
    from youtube_search_discover import make_ydl_options, entry_to_row
    from yt_dlp import YoutubeDL
except ImportError:
    # The Bilibili-only worker does not require YouTube dependencies.
    precheck_one = make_ydl_options = entry_to_row = YoutubeDL = None

YT, BILI = 'youtube', 'bilibili'
BILI_INTERVAL = 1.0
PAGE_INTERVAL = {YT:1.5, BILI:2.0}
PROBES = 2
TRANSFERS = 2
RESERVE = 5 * 1024**3
ATTEMPTS = 3
MESSAGES = {
    'login_required':'YouTube 要求登录，请更新服务器上的登录文件后继续。',
    'check_limited':'YouTube 暂时限制请求，请稍后继续。',
    'runtime_error':'YouTube 无法解析画质，请检查运行环境后继续。',
    'disk_full':'磁盘可用空间不足 5 GiB，请释放空间后继续。',
    'skipped_duration':'时长不足', 'skipped_resolution':'画质不符',
    'skipped_fps':'帧率不符', 'failed_metadata':'暂时无法读取视频信息',
    'quality_failed':'文件未通过质检', 'timeout':'处理超时',
    'download_failed':'下载失败', 'failed':'处理失败', 'search_error':'搜索暂时不可用',
}
BLOCKERS = {'login_required','check_limited','runtime_error','disk_full'}
BILI_MESSAGES = {
    'login_required':'Bilibili 登录失效，请检查 BBDownT 登录后继续。',
    'check_limited':'Bilibili 暂时限制请求，请稍后继续。',
    'runtime_error':'Bilibili 运行环境异常，请检查检索程序和 BBDownT。',
}
ACTIVE_NAMES = "('queued','probing','ready','downloading','retry','accepted')"


def url(vid):
    return 'https://www.youtube.com/watch?v='+vid


class SearchStreams:
    """A single in-flight fetch keeps one lazy ytsearch iterator per keyword."""
    def __init__(self, config, budget):
        self.interrupted = lambda: False
        self.config, self.budget = config,budget
        self.stack = ExitStack()
        self.iters = {}

    def close(self):
        self.stack.close()

    def page(self, source, count):
        idx, term = source['idx'],source['term']
        found = []
        try:
            if idx not in self.iters:
                options = make_ydl_options(self.config)
                options.update(ignoreerrors=False, extract_flat=True, skip_download=True,
                               lazy_playlist=True, quiet=True, socket_timeout=15, retries=2)
                client = self.stack.enter_context(YoutubeDL(options))
                result = client.extract_info(f'ytsearch{self.budget}:{term}', download=False, process=False)
                seq = iter(result['entries'])
                self.iters[idx] = seq
                # Native continuations are live only. On recovery replay the prefix,
                # using persisted IDs to catch overlap after ranking changes.
                for _ in itertools.islice(seq, source['fetched']):
                    if self.interrupted():
                        self.iters.pop(idx,None)
                        return [], 'ok'
            iterator = self.iters[idx]
            for entry in itertools.islice(iterator,count):
                if self.interrupted():
                    # The pending entry was fetched but not counted. Replay from the
                    # saved prefix on resume instead of marking this keyword exhausted.
                    self.iters.pop(idx,None)
                    return found, 'ok'
                row = entry_to_row(entry,source={'keyword':term},source_index=idx,
                                   video_index=source['fetched']+len(found)+1) if isinstance(entry,dict) else None
                found.append(row)
            return found, 'end' if len(found)<count else 'ok'
        except Exception as exc:
            self.iters.pop(idx,None)
            return found, error_type(exc) or 'search_error'


def probe(vid, cfg):
    result = precheck_one(1,url(vid),cfg)
    if result['action']=='passed' and (result['video_id'] != vid or not result['format_selector']):
        return {'action':'failed_metadata'}
    return result


def download(folder, vid, preview, cfg, cancel):
    item = folder/'items'/vid
    item.mkdir(parents=True,exist_ok=True)
    path = item/'result.json'
    active = folder/'downloads'/vid
    active.mkdir(parents=True,exist_ok=True)
    # Use a unique working directory for each video. Partial streams can resume.
    prev = read_optional_json(path)
    if prev.get('status')=='accepted':
        # A process can die between media_item writing its result and the DB commit.
        # Recheck the file and hash instead of trusting the stale status.
        intact = bool(prev.get('media'))
        for m in prev.get('media', []):
            p=Path(m['path']).resolve()
            if not (p.is_relative_to(active.resolve()) and p.is_file() and
                    m.get('quality',{}).get('status')=='pass' and p.stat().st_size==m['bytes']):
                intact=False
                break
            with p.open('rb') as handle:
                actual=hashlib.file_digest(handle,'sha256').hexdigest()
            if m.get('sha256',actual)!=actual:
                intact=False
                break
            m['sha256']=actual
        if intact:
            return prev
        prev={'status':'quality_failed'}
    if prev.get('status')=='quality_failed':
        # Keep the previous diagnostic output but never feed a bad file to QC again.
        active.rename(active.with_name(vid+'.failed.'+str(time.time_ns())))
        active.mkdir()
    req = item/'request.json'
    write_json_atomic(req,{'platform':'youtube','row':preview,'config':cfg,'directory':str(active)})
    path.unlink(missing_ok=True)
    write_json_atomic(item/'progress.json',{'status':'preparing'})
    cmd = [sys.executable,'-B',str(ROOT/'app/media_item.py'),'--request',str(req),
           '--result',str(path),'--progress',str(item/'progress.json')]
    try:
        with (item/'media.log').open('ab') as log:
            run_managed(cmd, cwd=ROOT, timeout=3600, cancel=cancel,
                        stdout=log,stderr=subprocess.STDOUT, monitor_root=active,minimum_free_bytes=RESERVE)
    except ExecutionStopped as exc:
        if not path.exists():
            return {'status':exc.status}
    result = read_optional_json(path)
    if result.get('status')=='accepted':
        if not result.get('media'):
            return {'status':'quality_failed'}
        for media in result['media']:
            p = Path(media['path']).resolve()
            if not p.is_relative_to(active.resolve()) or media['quality']['status']!='pass' or p.stat().st_size!=media['bytes']:
                return {'status':'quality_failed'}
            with p.open('rb') as fp:
                media['sha256'] = hashlib.file_digest(fp,'sha256').hexdigest()
        write_json_atomic(path,result)
    return result


def totals(db, key):
    return Counter(dict(db.execute('SELECT state,count(*) FROM items WHERE job=? GROUP BY state',(key,))))


class Runner:
    def __init__(self, db, job):
        self.db, self.key, self.job = db,job['id'],job
        self.batch = DATA/'batches'/self.key/job['batch']
        self.platforms = job['platforms']
        self.folders = {p:self.batch/p for p in self.platforms}
        for directory in self.folders.values():
            directory.mkdir(parents=True,exist_ok=True)
        self.config = {}
        self.bili_cfg = {k:job[k] for k in ('min_duration','min_height')}
        self.init_errors = {}
        if YT in self.platforms:
            try:
                self.config = effective_config(YT,paths23.YOUTUBE_CONFIG,
                             Namespace(min_duration=job['min_duration'],min_height=job['min_height']))
            except (ValueError, OSError, KeyError):
                self.init_errors[YT] = MESSAGES['runtime_error']
        self.streams = SearchStreams(self.config,job['budget'])
        self.cancel = threading.Event()
        self.suspend = threading.Event()
        self.streams.interrupted = self.suspend.is_set
        self.pending = {}
        self.sources = {s['idx']:s['platform'] for s in db.execute('SELECT idx,platform FROM sources WHERE job=?',(self.key,))}
        self.next_fetch = {p:0 for p in self.platforms}
        self.next_inspect = 0
        self.dirty = False
        self.last_publish = 0
        self.catalogued = set()

    def change(self, vid, **fields):
        fields['updated'] = time.time()
        self.db.execute('UPDATE items SET '+','.join(k+'=?' for k in fields)+' WHERE job=? AND vid=?',
                        (*fields.values(), self.key, vid))

    def block(self, platform, reason):
        message = (BILI_MESSAGES if platform == BILI else {}).get(reason, MESSAGES.get(reason, reason))
        if reason=='disk_full':
            self.db.execute("UPDATE jobs SET status='pausing',note=?,updated=? WHERE id=? AND status='running'",
                            (message,time.time(),self.key))
            return
        # A single locked update protects concurrent 'resume_channels' requests.
        self.db.execute("""UPDATE jobs SET blocked=json_set(blocked, ?, ?),updated=?
                           WHERE id=? AND status IN ('running','pausing')""",
                        ('$.'+platform, message, time.time(), self.key))

    def in_history(self, platform, name):
        return bool(name and self.db.execute('SELECT 1 FROM history_names WHERE platform=? AND name=?',
                                              (platform,name)).fetchone())

    def seen(self, platform, name):
        if not self.in_history(platform,name):
            return None
        already = self.db.execute("""SELECT 1 FROM items WHERE job=? AND platform=? AND name=?
                                     AND state='accepted'""",(self.key,platform,name)).fetchone()
        return ('duplicate','本轮同名') if already else ('history','已采集')

    def add_item(self, idx, row, parent=False):
        platform = self.sources[idx]
        vid = row.get('video_id') or ''
        pattern = VID if platform==YT else BVID if parent else PART
        if not pattern.fullmatch(vid):
            return False
        title = (row.get('title') or vid).strip()[:500] or vid
        name = '' if parent else normalize_name(title)
        dur = float(row.get('duration_seconds') or 0)
        dur = int(dur) if math.isfinite(dur) and dur>0 else 0
        state,note = 'queued',''
        if parent:
            # An album title does not identify any of its individual parts.
            state='group'
        elif previous := self.seen(platform,name):
            state,note = previous
        elif row.get('live_status') in ('is_live','is_upcoming') or row.get('availability') in (
                'private','needs_auth','subscriber_only','premium_only'):
            state,note = 'filtered','非公开或未结束'
        elif 0 < dur < self.job['min_duration']:
            state,note = 'filtered','时长不足'
        elif self.db.execute(f"""SELECT 1 FROM items WHERE job=? AND platform=? AND name=?
                                  AND state IN {ACTIVE_NAMES}""",(self.key,platform,name)).fetchone():
            state,note = 'duplicate','本轮同名'
        inserted = self.db.execute("""INSERT OR IGNORE INTO items
                    (job,vid,idx,title,seconds,state,note,updated,platform,name) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (self.key,vid,idx,title,dur,state,note,time.time(),platform,name))
        return bool(inserted.rowcount)

    def repeated_page(self, idx, entries):
        # Some result pages fall back to an earlier listing. Stop only after
        # two consecutive whole-page repeats for this exact search term.
        ids = sorted({r['video_id'] for r in entries if r and r.get('video_id')})
        if not ids:
            return True
        digest = hashlib.sha256(' '.join(ids).encode()).hexdigest()
        db = self.db
        page = db.execute('SELECT next_page FROM sources WHERE job=? AND idx=?',(self.key,idx)).fetchone()[0]
        known = db.execute('SELECT 1 FROM page_log WHERE job=? AND idx=? AND signature=?',
                           (self.key,idx,digest)).fetchone()
        db.execute('INSERT INTO page_log VALUES(?,?,?,?,?)',(self.key,idx,page,digest,int(bool(known))))
        return bool(known and db.execute("""SELECT 1 FROM page_log WHERE job=? AND idx=? AND page=?
                                           AND repeated=1""",(self.key,idx,page-1)).fetchone())

    def ingest(self, idx, entries, outcome):
        db, key, platform = self.db, self.key, self.sources[idx]
        repeats = 0
        with write(db):
            if platform==BILI and outcome in ('ok','end'):
                if self.repeated_page(idx,entries):
                    outcome='end'
                used=db.execute('SELECT SUM(fetched) FROM sources WHERE job=? AND platform=?',(key,platform)).fetchone()[0]
                entries=entries[:max(0,self.job['budget']-used)]
            for row in entries:
                if row and not self.add_item(idx,row,parent=platform==BILI):
                    repeats += 1
            errors, wake, state = 0,0,('end' if outcome=='end' else 'open')
            if outcome in BLOCKERS:
                self.block(platform,outcome)
            elif outcome=='search_error':
                errors = db.execute('SELECT errors FROM sources WHERE job=? AND idx=?',(key,idx)).fetchone()[0]+1
                if errors>=ATTEMPTS:
                    state='error'
                wake=time.time()+5*errors
            elif not entries and outcome=='ok' and not self.suspend.is_set():
                state='end'
            advance = int(platform==BILI and outcome in ('ok','end'))
            db.execute("""UPDATE sources SET fetched=fetched+?,repeats=repeats+?,state=?,errors=?,next_try=?,
                          next_page=next_page+? WHERE job=? AND idx=?""",
                       (len(entries),repeats,state,errors,wake,advance,key,idx))
        self.next_fetch[platform]=time.monotonic()+PAGE_INTERVAL[platform]

    def failed(self, vid, reason):
        row = self.db.execute('SELECT platform,attempts FROM items WHERE job=? AND vid=?',(self.key,vid)).fetchone()
        platform = row['platform']
        if reason in BLOCKERS or reason=='interrupted':
            message = BILI_MESSAGES.get(reason) if platform==BILI else None
            self.change(vid,state='group' if BVID.fullmatch(vid) else 'queued',
                        note=message or MESSAGES.get(reason,'已中断'),next_try=0)
            if reason in BLOCKERS:
                self.block(platform,reason)
            return
        tries = row['attempts']+1
        retry = tries < ATTEMPTS
        self.change(vid,attempts=tries,state='retry' if retry else 'review',
                    note=MESSAGES.get(reason,'处理失败'), next_try=time.time()+5*tries if retry else 0)

    def finish(self, kind, ident, result):
        if kind=='search':
            self.ingest(ident,*result)
            return
        row=self.db.execute('SELECT * FROM items WHERE job=? AND vid=?',(self.key,ident)).fetchone()
        platform = row['platform']
        if kind=='expand':
            parts, outcome = result
            if outcome!='ok' or not parts:
                self.failed(ident,outcome if outcome!='ok' else 'failed_metadata')
                return
            with write(self.db):
                for part in parts:
                    self.add_item(row['idx'],part)
                self.change(ident,state='expanded',note='')
            return
        reason = error_type(result.get('reason') or result.get('error')) if platform==YT else None
        if kind=='probe':
            state = result['action']
            if state=='passed':
                title = (result.get('title') or row['title']).strip()[:500] or row['title']
                name = normalize_name(title)
                fields = dict(checked=1,height=int(result['chosen_height']),seconds=result.get('duration_seconds'),
                              title=title,name=name)
                if previous := self.seen(platform,name):
                    self.change(ident,state=previous[0],note=previous[1],**fields)
                elif self.db.execute("""SELECT 1 FROM items WHERE job=? AND platform=? AND name=? AND vid!=?
                                         AND state IN ('ready','downloading','accepted')""",
                                     (self.key,platform,name,ident)).fetchone():
                    self.change(ident,state='duplicate',note='本轮同名',**fields)
                else:
                    self.change(ident,state='ready',note='',preview=json.dumps(result,ensure_ascii=False),**fields)
            elif state.startswith('skipped_'):
                self.change(ident,state='filtered',checked=1,note=MESSAGES.get(state,'未通过预检'),
                            height=int(result.get('max_available_height') or 0),seconds=result.get('duration_seconds',0))
            else:
                self.failed(ident, reason or state)
        elif result.get('status')=='accepted':
            files=result.get('media',[])
            if len(files)!=1 or files[0].get('quality',{}).get('status')!='pass':
                self.failed(ident,'quality_failed')
                return
            with write(self.db):
                claimed=self.db.execute('INSERT OR IGNORE INTO history_names(platform,name) VALUES(?,?)',
                                        (platform,row['name']))
                if not claimed.rowcount:
                    self.change(ident,state='history',note='已有合格记录')
                    return
                result.update(title=row['title'],url=video_url(platform,ident))
                self.change(ident,state='accepted',note='质检通过',result=json.dumps(result,ensure_ascii=False))
            self.dirty=True
        else:
            self.failed(ident,reason or result.get('status','failed'))

    def publish(self, status):
        rows = self.db.execute("""SELECT vid,platform,result FROM items WHERE job=? AND state='accepted'
                                  ORDER BY updated""",(self.key,)).fetchall()
        if not rows:
            return
        groups = {site:{} for site in self.platforms}
        for vid,site,value in rows:
            groups[site][site+'_'+vid] = json.loads(value)
        keywords = list(dict.fromkeys(r[0] for r in self.db.execute(
            'SELECT term FROM sources WHERE job=? ORDER BY idx',(self.key,))))
        blocked=get_job(self.db,self.key)['blocked']
        per_site={s:{'status':status,'accepted':len(group)} for s,group in groups.items()}
        for site,message in blocked.items():
            per_site[site].update(status='paused',error=message)
        report = dict(schema_version=2,type='topic_batch',keywords=keywords,
                      platforms=per_site,
                      accepted_items=len(rows),started_at=datetime.fromtimestamp(self.job['created'],timezone.utc).isoformat(),
                      status=status if status in ('running','completed') else 'partial_failure')
        if status in ('completed','cancelled','exhausted'):
            report['finished_at']=datetime.now(timezone.utc).isoformat()
        for site,items in groups.items():
            write_json_atomic(self.folders[site]/'execution_state.json',{'items':items})
        write_json_atomic(self.batch/'run_report.json',report)
        generate(self.batch, thumbnails=False)
        with catalog_write(DATA/'history') as catalog:
            add_batch(catalog,self.batch)
            for vid,site,value in rows:
                if vid not in self.catalogued:
                    register(catalog,json.loads(value)['title'],'',site,'自动登记视频','')
        self.catalogued.update(r[0] for r in rows)
        self.dirty=False
        self.last_publish=time.monotonic()

    def counts_by_platform(self):
        counts={p:Counter() for p in self.platforms}
        for site,state,n in self.db.execute("""SELECT platform,state,count(*) FROM items WHERE job=?
                                              GROUP BY platform,state""",(self.key,)):
            counts[site][state]=n
        return counts

    def launch(self, pool, platform, kind, ident, func, *args):
        self.pending[pool.submit(func,*args)] = (platform,kind,ident)

    def dispatch_probe(self, pool, platform, item):
        vid,title = item['vid'],item['title']
        if BVID.fullmatch(vid):
            self.change(vid,state='expanding',note='')
            self.launch(pool,platform,'expand',vid,bili.expand,vid,title,self.folders[BILI],self.cancel)
        elif previous := self.seen(platform,item['name']):
            self.change(vid,state=previous[0],note=previous[1])
        else:
            self.change(vid,state='probing',note='')
            if platform==BILI:
                self.launch(pool,platform,'probe',vid,bili.probe,vid,title,self.bili_cfg,self.folders[BILI],self.cancel)
            else:
                self.launch(pool,platform,'probe',vid,probe,vid,self.config)

    def collect_page(self, pool, platform, remaining, c):
        if any(site==platform and kind=='search' for site,kind,_ in self.pending.values()):
            return
        if time.monotonic()<self.next_fetch[platform]:
            return
        if sum(c[k] for k in ('queued','probing','ready','retry','group','expanding'))>=min(remaining,24):
            return
        sources=[dict(s) for s in self.db.execute(
            'SELECT * FROM sources WHERE job=? AND platform=? ORDER BY next_page,fetched,idx',(self.key,platform))]
        budget=self.job['budget']-sum(s['fetched'] for s in sources)
        source=next((s for s in sources if s['state']=='open' and s['next_try']<=time.time()),None)
        if not source or budget<=0:
            return
        if platform==BILI:
            self.launch(pool,BILI,'search',source['idx'],bili.search_page,source['term'],
                        source['next_page'],self.folders[BILI],self.cancel)
        else:
            size=min(50,budget,max(1,math.ceil(remaining/len(sources))))
            if source['fetched']>0:
                size=min(budget,50,max(5,size))
            self.launch(pool,YT,'search',source['idx'],self.streams.page,source,size)

    def schedule(self, pool, counts):
        db,key=self.db,self.key
        remaining=self.job['target']-counts['accepted']-counts['downloading']
        if remaining<=0:
            return
        if shutil.disk_usage(self.batch).free < RESERVE:
            self.block(None,'disk_full')
            return
        by_site=self.counts_by_platform()
        blocked=get_job(db,key)['blocked']
        enabled=[s for s in self.platforms if s not in blocked]
        # Give the less represented platform first choice when both have a
        # ready file. Never reserve a fixed quota for an idle/limited platform.
        enabled.sort(key=lambda s:by_site[s]['accepted']+by_site[s]['downloading'])
        for site in enabled:
            c=by_site[site]
            room=min(remaining,(TRANSFERS if site==YT else 1)-c['downloading'])
            ready=db.execute("""SELECT vid,preview,name FROM items WHERE job=? AND platform=?
                                AND state='ready' ORDER BY updated LIMIT ?""",(key,site,max(0,room))).fetchall()
            for vid,preview,name in ready:
                if previous := self.seen(site,name):
                    self.change(vid,state=previous[0],note=previous[1])
                    c['ready']-=1
                    continue
                self.change(vid,state='downloading',note='')
                remaining-=1
                c['ready']-=1
                self.launch(pool,site,'download',vid,download if site==YT else bili.download,
                            self.folders[site],vid,json.loads(preview),
                            self.config if site==YT else self.bili_cfg,self.cancel)
        if not remaining:
            return
        for site in enabled:
            c=by_site[site]
            capacity=min(remaining,10 if site==YT else 3)-c['ready']-c['probing']
            slots=min((PROBES if site==YT else 1)-c['probing']-c['expanding'],capacity)
            if site==BILI and time.monotonic()<self.next_inspect:
                slots=0
            if slots>0:
                rows=db.execute("""SELECT vid,title,name FROM items WHERE job=? AND platform=?
                       AND state='retry' AND next_try<=? ORDER BY next_try,rowid LIMIT ?""",
                       (key,site,time.time(),slots)).fetchall()
                fresh=min(slots-len(rows), max(0,capacity-c['retry']))
                if fresh:
                    rows+=db.execute("""SELECT vid,title,name FROM items WHERE job=? AND platform=?
                              AND state='queued' ORDER BY rowid LIMIT ?""",(key,site,fresh)).fetchall()
                    if not rows and site==BILI:
                        rows=db.execute("""SELECT vid,title,name FROM items WHERE job=? AND platform=?
                              AND state='group' ORDER BY rowid LIMIT 1""",(key,site)).fetchall()
                for item in rows:
                    self.dispatch_probe(pool,site,item)
            self.collect_page(pool,site,remaining,c)

    def harvest(self):
        for future in list(self.pending):
            if not future.done():
                continue
            site, kind, ident=self.pending.pop(future)
            if site==BILI and kind in ('expand','probe'):
                self.next_inspect=time.monotonic()+BILI_INTERVAL
            try:
                result=future.result()
            except Exception as exc:
                # Unexpected errors should quarantine only the affected source.
                print('Worker error',site,kind,type(exc).__name__,file=sys.stderr,flush=True)
                error='disk_full' if isinstance(exc,OSError) and exc.errno==28 else 'runtime_error'
                result=([],error) if kind in ('search','expand') else {'action':error,'status':error}
            self.finish(kind,ident,result)

    def drained(self, job):
        # Ignore pending work on blocked platforms. Another platform remains
        # free to fill the full target until it too is exhausted.
        errors=0
        for site,c in self.counts_by_platform().items():
            if site in job['blocked']:
                continue
            if any(c[k] for k in ('group','queued','ready','retry','downloading','probing','expanding')):
                return None
            fetched,ongoing,failed=self.db.execute("""SELECT SUM(fetched),SUM(state='open'),SUM(state='error')
                            FROM sources WHERE job=? AND platform=?""",(self.key,site)).fetchone()
            if fetched<job['budget'] and ongoing:
                return None
            errors+=failed
        if job['blocked'] or errors:
            note=' '.join(job['blocked'].values()) or '有关键词连续检索失败，继续后将从已保存的位置重试。'
            return 'paused',note
        capped=self.db.execute("""SELECT 1 FROM sources WHERE job=? GROUP BY platform
                                  HAVING SUM(fetched)>=?""",(self.key,job['budget'])).fetchone()
        note='已达到候选上限。' if capped else '所有关键词均已检索完毕。'
        return 'exhausted',note+f" 距目标还差 {job['target']-totals(self.db,self.key)['accepted']} 条。"

    def tick(self, pool):
        db,key=self.db,self.key
        self.harvest()
        job=get_job(db,key)
        counts=totals(db,key)
        if job['status'] in ('stopping','pausing'):
            self.suspend.set()
        if job['status']=='stopping':
            self.cancel.set()
        if self.dirty and (not self.last_publish or time.monotonic()-self.last_publish>=30):
            self.publish('running')
        if job['status']=='running':
            self.schedule(pool,counts)
        if self.pending:
            wait(self.pending,timeout=.35,return_when=FIRST_COMPLETED)
            return True
        if job['status'] in ('pausing','stopping'):
            state='paused' if job['status']=='pausing' else 'cancelled'
            note=job['note'] if state=='paused' and not job['note'].startswith('正在') else ''
        elif job['status']!='running':
            return False
        elif counts['accepted']>=job['target']:
            state,note='completed','本轮已达到目标。'
        else:
            result=self.drained(job)
            if not result:
                time.sleep(.25)
                return True
            state,note=result
        self.publish(state)
        with write(db):
            current=get_job(db,key)
            if current['status']!=job['status'] or current['blocked']!=job['blocked']:
                return True
            if state in ('completed','cancelled'):
                db.execute("""UPDATE items SET state='unused',note=? WHERE job=?
                           AND state IN ('queued','group','expanding','ready','retry','probing','downloading')""",
                           ('目标已达' if state=='completed' else '任务已终止',key))
            if state=='exhausted' and any(totals(db,key)[s] for s in ('queued','group')):
                return True
            update_job(db,key,state,note)
        return False

    def run(self):
        with write(self.db):
            seed_history(self.db)
            self.db.execute("""UPDATE items SET state=CASE WHEN state='expanding' THEN 'group' ELSE 'queued' END,
                            note='' WHERE job=? AND state IN ('probing','downloading','ready','expanding')""",(self.key,))
            self.db.execute("""UPDATE items SET state='duplicate',note='本轮同名' WHERE job=?
                            AND state IN ('queued','retry') AND name!='' AND EXISTS (
                            SELECT 1 FROM items i WHERE i.job=items.job AND i.platform=items.platform
                            AND i.name=items.name AND i.state='accepted')""",(self.key,))
            self.db.execute("""UPDATE items SET state='history',note='已采集' WHERE job=?
                            AND state IN ('queued','retry') AND name!='' AND EXISTS (
                            SELECT 1 FROM history_names h WHERE h.platform=items.platform AND h.name=items.name)""",
                            (self.key,))
        if self.job['status']=='running':
            for site in self.platforms:
                issue=self.init_errors.get(site) or api.platform_issue(site)
                if issue:
                    self.block(site,issue)
        self.dirty=bool(totals(self.db,self.key)['accepted'])
        with self.streams.stack, ThreadPoolExecutor(max_workers=PROBES+TRANSFERS+4) as pool:
            try:
                while self.tick(pool):
                    pass
            finally:
                self.cancel.set()

def main():
    # The HTTP process passes the locked descriptor across exec.
    os.fstat(int(sys.argv[1]))
    os.umask(0o077)
    with closing(connect()) as db:
        job=db.execute("SELECT * FROM jobs WHERE status IN ('running','pausing','stopping')").fetchone()
        if not job:
            return
        try:
            Runner(db,get_job(db,job['id'])).run()
        except Exception:
            traceback.print_exc()
            update_job(db,job['id'],'paused','工作进程异常，已保存进度。请检查日志后继续。')


if __name__=='__main__':
    main()
