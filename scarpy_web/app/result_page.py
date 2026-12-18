"""Build an offline, escaped gallery from persisted batch evidence (no web calls)."""
from __future__ import annotations

import argparse
import csv
from datetime import datetime
import hashlib
import html
import json
import os
from pathlib import Path
import release_paths as paths23
import subprocess
import time
from urllib.parse import quote

from batch_contract import write_json_atomic
from checkpoints import load_checkpoint, contained
from url_precheck import normalize_url

LABELS = {'accepted': '已通过', 'needs_review': '待审核', 'pending': '未下载',
          'running': '未完成', 'download_failed': '下载失败', 'failed': '失败',
          'quality_failed': '质检未通过', 'language_rejected': '语言不符合',
          'excluded': '预检排除', 'missing': '文件已移走', 'timeout': '超时',
          'size_limit': '达到容量限制', 'completed': '流程完成', 'checked': '预检完成',
          'partial_failure': '部分流程未完成', 'limit_reached': '达到本次数量限制',
          'interrupted': '已中断', 'no_candidates': '没有候选', 'no_downloads': '没有下载',
          'completed_with_errors': '有未通过项', 'disk_full': '空间不足'}
EXTENSIONS = {'.mp4', '.webm', '.mkv', '.mov', '.flv', '.m4v'}
REASONS = {'no_target_quality': '没有符合画质要求的可下载格式', 'too_short': '时长不足',
           'duration_too_short': '时长不足', 'title_filter': '标题不符合筛选要求'}


def read_json(path, default=None):
    return json.loads(path.read_text(encoding='utf-8-sig')) if path.is_file() else (default or {})


def file_link(path: Path, batch: Path) -> str:
    path = path.resolve()
    if path.is_relative_to(batch):
        return quote(path.relative_to(batch).as_posix(), safe='/')
    return path.as_uri()  # Cross-batch reuse keeps its original file.


def source_link(value):
    try:
        return normalize_url(value)[1]
    except ValueError:
        return ''


def _read_rows(path):
    with path.open(encoding='utf-8-sig', newline='') as handle:
        return list(csv.DictReader(handle))


def collect(batch):
    report = read_json(batch / 'run_report.json')
    if report.get('type') != 'topic_batch':
        raise ValueError('Choose a topic batch containing run_report.json')
    rows, warnings = [], []
    for platform in ('bilibili', 'youtube', 'greenvideo', 'bugpk', 'wanyi', 'direct'):
        entry = report.get('platforms', {}).get(platform)
        if not entry:
            continue
        if entry.get('error'):
            warnings.append(f'{platform}: {entry["error"]}')
        child = batch / platform
        state = read_json(child / 'execution_state.json')
        candidates = {}
        checkpoint = None
        if (child / 'checkpoint.json').is_file():
            try:
                checkpoint = load_checkpoint(child)
                from batch_worker import candidate_key
                for row in _read_rows(contained(child, checkpoint['files']['passed_csv']['path'])):
                    candidates[candidate_key(platform, row)] = row
                excluded = checkpoint['files'].get('excluded_csv')
                if excluded:
                    for i, row in enumerate(_read_rows(contained(child, excluded['path']))):
                        rows.append({'id': f'{platform}_excluded_{i}', 'platform': platform,
                                     'title': row.get('title') or row.get('url') or '预检未通过的候选',
                                     'url': source_link(row.get('url', '')), 'status': 'excluded',
                                     'reason': row.get('reason') or row.get('error') or row.get('status', ''),
                                     'media': [], 'reused': False})
            except (ValueError, OSError, KeyError) as exc:
                warnings.append(f'{platform}: cannot read sealed candidates: {exc}')
        for key in dict.fromkeys([*candidates, *state.get('items', {})]):
            candidate = candidates.get(key, {})
            item = state.get('items', {}).get(key, {})
            media = []
            for m in item.get('media', []):
                path = Path(m['path']).resolve()
                if path.suffix.lower() not in EXTENSIONS or (not item.get('reused') and not path.is_relative_to(child.resolve())):
                    warnings.append(f'{key}: media path outside expected directory')
                    continue
                exists = path.is_file() and path.stat().st_size == m.get('bytes')
                media.append({**m, 'exists': exists, 'href': file_link(path, batch) if exists else ''})
            status = item.get('status', 'pending')
            if status == 'accepted' and (not media or not all(m['exists'] for m in media)):
                status = 'missing'
            title = candidate.get('title') or item.get('title') or (Path(media[0]['path']).stem if media else key)
            origin = platform
            link = source_link(candidate.get('url') or item.get('url', ''))
            provider = {}
            if platform == 'direct':
                origin = item.get('source') or '视频直链'
                link = ''
                provider = dict(provider='direct', method='direct')
            if platform in ('greenvideo', 'bugpk', 'wanyi'):
                from green_video import original, platform as source_platform, Problem
                try:
                    link = original(item.get('url', ''))
                    origin = source_platform(link)
                except Problem:
                    link = ''
                provider = dict(provider=platform, method=item.get('method'))
            rows.append({'id': key, 'platform': origin, 'title': title, **provider,
                         'url': link, 'status': status,
                         'reason': item.get('error', '') or '; '.join(m.get('quality', {}).get('reason', '') for m in media if m.get('quality', {}).get('status') != 'pass'),
                         'media': media, 'reused': bool(item.get('reused'))})
    order = {'accepted': 0, 'needs_review': 1, 'pending': 3, 'running': 3, 'excluded': 4}
    rows.sort(key=lambda r: order.get(r['status'], 2))
    return report, rows, warnings


def thumbnail(media, batch, ffmpeg):
    path = Path(media['path'])
    name = hashlib.sha256(f'{path}|{path.stat().st_mtime_ns}|{media["bytes"]}'.encode()).hexdigest()[:20] + '.jpg'
    target = batch / 'previews' / name
    if not target.is_file():
        target.parent.mkdir(exist_ok=True)
        temp = target.with_suffix('.tmp.jpg')
        try:
            result = subprocess.run([str(ffmpeg), '-hide_banner', '-loglevel', 'error', '-y',
                                     '-ss', '0', '-i', str(path), '-frames:v', '1',
                                     '-vf', 'scale=480:-2', str(temp)], capture_output=True, timeout=8)
            if result.returncode == 0 and temp.is_file() and temp.stat().st_size:
                temp.replace(target)
        except (OSError, subprocess.TimeoutExpired):
            pass
        finally:
            temp.unlink(missing_ok=True)
    return file_link(target, batch) if target.is_file() else ''


def csv_value(value):
    value = str(value)
    return "'" + value if value.lstrip().startswith(('=', '+', '-', '@')) else value


def generate(batch: Path, *, thumbnails=True):
    batch = batch.resolve()
    report, rows, warnings = collect(batch)
    deadline = time.monotonic() + 30
    tools = {}
    for platform in ('bilibili', 'youtube'):
        tools[platform] = read_json(batch / 'config' / f'{platform}.json').get('tools', {}).get('ffmpeg', 'ffmpeg')
    for row in rows:
        for m in row['media']:
            if thumbnails and m['exists'] and time.monotonic() < deadline:
                m['poster'] = thumbnail(m, batch, tools.get(row['platform'], 'ffmpeg'))
    counts = {name: sum(r['status'] == name for r in rows) for name in LABELS}
    counts['files'] = sum(m['exists'] for r in rows if r['status'] == 'accepted' for m in r['media'])
    payload = {'schema_version': 1, 'batch_dir': str(batch), 'status': report.get('status'),
               'counts': counts, 'items': rows, 'warnings': warnings}
    write_json_atomic(batch / 'results.json', payload)
    csv_path = batch / 'results.csv'
    with csv_path.with_suffix('.tmp').open('w', encoding='utf-8-sig', newline='') as handle:
        writer = csv.writer(handle)
        writer.writerow(['platform', 'title', 'status', 'reason', 'source_url', 'file_path', 'duration_seconds', 'width', 'height', 'language'])
        for row in rows:
            for m in row['media'] or [{}]:
                q = m.get('quality', {})
                writer.writerow([csv_value(v) for v in [row['platform'], row['title'], row['status'], row['reason'], row['url'],
                    m.get('path', ''), q.get('duration_seconds', ''), q.get('width', ''), q.get('height', ''), m.get('language', {}).get('status', '')]])
    csv_path.with_suffix('.tmp').replace(csv_path)
    esc = lambda v: html.escape(str(v), quote=True)
    cards = []
    for row in rows:
        content = []
        for m in row['media']:
            q = m.get('quality', {})
            if m['exists']:
                content.append(f'<video controls preload="none" poster="{esc(m.get("poster", ""))}" src="{esc(m["href"])}"></video>')
                content.append(f'<a class="file" href="{esc(m["href"])}">打开视频文件 ↗</a>')
            content.append(f'<p class="meta">{esc(q.get("duration_seconds", "?"))} 秒 · {esc(q.get("width", "?"))} × {esc(q.get("height", "?"))} · {m.get("bytes", 0)/1024/1024:.1f} MB</p>')
            lang = m.get('language', {})
            content.append(f'<p class="meta">语言筛选：{esc({"disabled": "未启用", "unknown": "无法可靠判断", "match": "抽样匹配", "mismatch": "抽样不匹配"}.get(lang.get("status"), lang.get("status", "未检查")))}</p>')
        status = row['status']
        reason = f'<p class="reason">{esc(REASONS.get(row["reason"], row["reason"]))}</p>' if row['reason'] else ''
        source = f'<a href="{esc(row["url"])}" target="_blank" rel="noreferrer">查看来源 ↗</a>' if row['url'] else ''
        reused = '<p class="meta">复用历史文件，文件仍保存在原批次。</p>' if row['reused'] else ''
        cards.append(f'<article class="card" data-status="{esc(status)}" data-platform="{esc(row["platform"])}"><div class="card-head"><span>{esc(row["platform"])}</span><b class="badge {esc(status)}">{esc(LABELS.get(status,status))}</b></div><h2>{esc(row["title"])}</h2>{"".join(content)}{reason}{reused}{source}</article>')
    platform_lines = ''.join(f'<li>{esc(p)}：{esc(LABELS.get(e.get("status"), e.get("status", "未知")))}</li>' for p, e in report.get('platforms', {}).items())
    problems = ''.join(f'<li>{esc(w)}</li>' for w in warnings)
    title = ' · '.join(report.get('keywords', [])) or '单视频采集'
    failures = sum(r['status'] not in ('accepted', 'pending', 'running', 'needs_review', 'excluded') for r in rows)
    document = '''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>视频采集结果</title><style>
    :root{font-family:Segoe UI,Microsoft YaHei,sans-serif;color:#172b3a;background:#f1f5f5}*{box-sizing:border-box}body{margin:0}main{max-width:1240px;margin:auto;padding:40px 28px}header{background:#123d3a;color:white;padding:32px;border-radius:20px}header small{letter-spacing:3px;color:#9ed8c7}h1{font-size:30px;margin:14px 0}header p{color:#cde3df;overflow-wrap:anywhere}nav{display:flex;gap:12px;flex-wrap:wrap;margin-top:24px}a{color:#146c61;text-decoration:none}nav a{background:white;padding:10px 15px;border-radius:8px}a:hover{text-decoration:underline}.stats{display:grid;grid-template-columns:repeat(4,1fr);gap:16px;margin:24px 0}.stat{padding:20px;background:white;border-radius:12px}.stat strong{display:block;font-size:32px;margin-bottom:4px}.stat span,.meta{color:#627679;font-size:14px}.toolbar{display:flex;gap:12px;margin:24px 0}input,select{font:inherit;padding:12px;border:1px solid #c8d7d5;border-radius:8px;background:white}input{flex:1;min-width:100px}.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(310px,1fr));gap:20px}.card{background:white;padding:20px;border-radius:14px;overflow:hidden;border:1px solid #e1e9e7}.card-head{display:flex;align-items:center;justify-content:space-between;color:#6b7c80;font-size:13px}.badge{background:#edf0f1;padding:5px 10px;border-radius:99px;font-size:12px}.badge.accepted{color:#176546;background:#d9f1e5}.badge.needs_review{color:#875700;background:#fff0cd}h2{font-size:18px;line-height:1.55;overflow-wrap:anywhere}video{width:100%;aspect-ratio:16/9;background:#122526;border-radius:8px}.file{display:inline-block;margin-top:12px}.reason{color:#a04b2d;font-size:14px;overflow-wrap:anywhere}.notice{line-height:1.8;color:#556b70;font-size:14px}.empty{padding:40px;text-align:center;color:#627679}details{margin:24px 0;overflow-wrap:anywhere}footer{margin:36px 0;color:#738486;font-size:13px}[hidden]{display:none!important}@media(max-width:650px){main{padding:18px}.stats{grid-template-columns:repeat(2,1fr)}.toolbar{flex-wrap:wrap}.grid{grid-template-columns:1fr}header{padding:24px}}
    </style></head><body><main>'''
    finished = report.get('finished_at') or '尚未结束'
    try:
        finished = datetime.fromisoformat(finished).astimezone().strftime('%Y-%m-%d %H:%M:%S %Z')
    except ValueError:
        pass
    document += f'<header><small>VIDEO COLLECTION / 本地采集结果</small><h1>{esc(title)}</h1><p>{esc(LABELS.get(report.get("status"), report.get("status", "未知")))} · {esc(finished)}</p><p>{esc(batch)}</p><nav><a href="results.csv">下载结果清单 CSV</a><a href="results.json">详细结果 JSON</a><a href="run_report.json">运行报告</a><a href="./">批次文件夹</a></nav></header>'
    history_page = paths23.HISTORY / 'index.html'
    if history_page.is_file():
        document += f'<nav aria-label="历史目录"><a href="{esc(history_page.as_uri())}">历史记录 · 跨平台名称查询 ↗</a></nav>'
    document += '<section class="stats">' + ''.join(f'<div class="stat"><strong>{n}</strong><span>{label}</span></div>' for n,label in [(counts['accepted'],'通过项 / 可用素材'),(counts['needs_review'],'待审核项'),(failures,'失败或未通过项'),(counts['pending']+counts['running'],'尚未下载或未完成项')]) + '</section>'
    document += f'<p class="notice">可用视频文件 {counts["files"]} 个 · 预检排除 {counts["excluded"]} 项。只有“已通过”计入可用素材。语言筛选为抽样判断；未启用时不代表已确认语言。<br>本页是本次运行的结果快照。浏览器不支持某种视频编码时，请点击“打开视频文件”用本机播放器查看。续跑后刷新本页。</p>'
    choices = ''.join(f'<option>{esc(site)}</option>' for site in sorted({r['platform'] for r in rows}))
    document += '<div class="toolbar"><input id="query" aria-label="搜索视频标题" placeholder="搜索标题或原因…"><select id="status" aria-label="筛选状态"><option value="">全部状态</option>' + ''.join(f'<option value="{k}">{v}</option>' for k,v in LABELS.items() if counts[k]) + '</select><select id="platform" aria-label="筛选平台"><option value="">全部平台</option>' + choices + '</select></div>'
    document += '<section class="grid">' + ''.join(cards) + '</section><p id="empty" class="empty" hidden>没有符合筛选条件的结果。</p>'
    document += f'<details><summary>平台状态与诊断</summary><ul>{platform_lines}{problems}</ul></details><footer>文件保存在本机。分享本页不会自动包含视频；分享整个批次前请移除配置、日志等私人信息。</footer></main>'
    document += '''<script>const query=document.getElementById('query'), status=document.getElementById('status'), platform=document.getElementById('platform');function filter(){let n=0;for(const c of document.querySelectorAll('.card')){c.hidden=!!((status.value&&c.dataset.status!==status.value)||(platform.value&&c.dataset.platform!==platform.value)||!c.textContent.toLowerCase().includes(query.value.toLowerCase()));if(!c.hidden)n++;}document.getElementById('empty').hidden=n>0;}for(const e of [query,status,platform])e.addEventListener('input',filter);filter();</script></body></html>'''
    target = batch / 'results.html'
    temp = target.with_suffix('.tmp')
    temp.write_text(document, encoding='utf-8')
    temp.replace(target)
    return target


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--batch', type=Path, required=True)
    parser.add_argument('--no-thumbnails', action='store_true')
    args = parser.parse_args()
    print(generate(args.batch, thumbnails=not args.no_thumbnails))
