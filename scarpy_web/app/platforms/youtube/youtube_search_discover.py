# -*- coding: utf-8 -*-
"""YouTube search discovery stage.

Supports:
1. Multiple keywords configured in youtube_config.json
2. CLI-provided keywords, e.g. --keywords "kw1;kw2;kw3"
3. YouTube search result URLs, e.g.
   https://www.youtube.com/results?search_query=%E5%A4%9A%E4%BA%BA%E8%AE%A8%E8%AE%BA

The script converts searches into yt-dlp ytsearch queries, extracts candidate
video URLs, applies configurable title/duration filters, de-duplicates by
video_id, writes a standard CSV for youtube_download.py, and optionally writes a
full filter report for debugging keyword quality.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import parse_qs, unquote_plus, urlparse

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG = SCRIPT_DIR / "youtube_config.json"
EXTRA_TRAILING_PUNCTUATION = ",.;\"'<>[]()" + "".join(chr(c) for c in (0xFF0C, 0x3002, 0xFF1B, 0x3001))
YOUTUBE_WATCH_PREFIX = "https://www.youtube.com/watch?v="
SEARCH_FIELDS = [
    "source_type",
    "source_keyword",
    "matched_keywords",
    "source_search_url",
    "source_query",
    "source_index",
    "video_index_in_source",
    "video_id",
    "title",
    "channel",
    "uploader",
    "duration_seconds",
    "view_count",
    "upload_date",
    "live_status",
    "availability",
    "video_url",
    "filter_status",
    "filter_reason",
]
FILTER_REPORT_FIELDS = [
    "source_keyword",
    "source_query",
    "source_index",
    "video_index_in_source",
    "video_id",
    "title",
    "duration_seconds",
    "video_url",
    "filter_status",
    "filter_reason",
]
FAILED_FIELDS = ["source_index", "source_query", "error"]


def load_config(config_path: Path) -> Dict[str, Any]:
    with config_path.open("r", encoding="utf-8-sig") as f:
        return json.load(f)


def resolve_path(value: str | Path, base_dir: Path = SCRIPT_DIR) -> Path:
    path = Path(value)
    if not path.is_absolute():
        path = (base_dir / path).resolve()
    return path


def clean_input(value: str) -> str:
    return str(value or "").strip().strip(EXTRA_TRAILING_PUNCTUATION)


def is_youtube_search_url(value: str) -> bool:
    try:
        parsed = urlparse(value)
    except Exception:
        return False
    host = parsed.netloc.lower()
    return "youtube.com" in host and parsed.path == "/results" and "search_query" in parse_qs(parsed.query)


def query_from_search_url(url: str) -> str:
    parsed = urlparse(clean_input(url))
    values = parse_qs(parsed.query).get("search_query") or []
    return unquote_plus(values[0]).strip() if values else ""


def split_cli_keywords(value: str) -> List[str]:
    # Keep Chinese/space-containing terms; split only on separators usually used
    # between independent keywords.
    return [part.strip() for part in re.split(r"[;,;|\n]+", value) if part.strip()]


def normalize_search_inputs(config: Dict[str, Any], cli_keywords: Optional[str], cli_search_url: Optional[str]) -> List[Dict[str, str]]:
    search_cfg = config.get("search", {})
    inputs: List[Dict[str, str]] = []

    def add_keyword(keyword: str, source_url: str = "") -> None:
        keyword = clean_input(keyword)
        if keyword:
            inputs.append({"keyword": keyword, "search_url": source_url, "source_query": keyword})

    def add_url_or_keyword(value: str) -> None:
        value = clean_input(value)
        if not value:
            return
        if is_youtube_search_url(value):
            keyword = query_from_search_url(value)
            if keyword:
                inputs.append({"keyword": keyword, "search_url": value, "source_query": value})
            else:
                inputs.append({"keyword": value, "search_url": value, "source_query": value})
        else:
            add_keyword(value)

    if cli_keywords:
        for part in split_cli_keywords(cli_keywords):
            add_url_or_keyword(part)
    if cli_search_url:
        add_url_or_keyword(cli_search_url)

    if not inputs:
        for url in search_cfg.get("search_urls") or []:
            add_url_or_keyword(str(url))
        for keyword in search_cfg.get("queries") or search_cfg.get("keywords") or []:
            add_url_or_keyword(str(keyword))

    unique: List[Dict[str, str]] = []
    seen = set()
    for item in inputs:
        key = item["keyword"].lower()
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique


def make_ydl_options(config: Dict[str, Any], verbose: bool = False) -> Dict[str, Any]:
    search_cfg = config.get("search", {})
    opts = dict(search_cfg.get("yt_dlp", {}))
    opts.setdefault("extract_flat", True)
    opts.setdefault("skip_download", True)
    opts.setdefault("ignoreerrors", True)
    opts.setdefault("quiet", not verbose)
    opts.setdefault("no_warnings", not verbose)

    download_cfg = config.get("download", {})
    if download_cfg.get("use_proxy") and download_cfg.get("proxy"):
        opts["proxy"] = download_cfg["proxy"]
    else:
        opts.setdefault("proxy", "")
    if download_cfg.get("use_cookies") and download_cfg.get("cookies_file"):
        cookie_file = resolve_path(download_cfg["cookies_file"])
        if cookie_file.exists():
            opts["cookiefile"] = str(cookie_file)
        else:
            print(f"[WARN] cookies_file not found, ignored: {cookie_file}")
    if os.environ.get('SCARPY_YOUTUBE_WEB') == '1':
        from youtube_runtime import with_session
        return with_session(opts)
    return opts


def extract_video_id(entry: Dict[str, Any]) -> Optional[str]:
    for key in ("id", "url"):
        value = entry.get(key)
        if isinstance(value, str):
            value = value.strip()
            if re.fullmatch(r"[A-Za-z0-9_-]{11}", value):
                return value
    for key in ("webpage_url", "original_url"):
        value = entry.get(key)
        if not isinstance(value, str):
            continue
        match = re.search(r"(?:v=|youtu\.be/|/shorts/)([A-Za-z0-9_-]{11})", value)
        if match:
            return match.group(1)
    return None


def title_filter_config(search_cfg: Dict[str, Any]) -> Tuple[bool, List[str], List[str], bool]:
    tf = search_cfg.get("title_filter") or {}
    if tf:
        enabled = bool(tf.get("enabled", True))
        must_have = list(tf.get("must_have") or tf.get("include") or [])
        exclude = list(tf.get("exclude") or [])
        case_sensitive = bool(tf.get("case_sensitive", search_cfg.get("case_sensitive", False)))
        return enabled, must_have, exclude, case_sensitive
    return (
        True,
        list(search_cfg.get("include_keywords") or []),
        list(search_cfg.get("exclude_keywords") or []),
        bool(search_cfg.get("case_sensitive", False)),
    )


def title_matches(title: str, must_have: Iterable[str], exclude: Iterable[str], case_sensitive: bool, logic: str = "any") -> Tuple[bool, str]:
    if logic not in ("any", "all", "must_have_any_and_exclude_all"):
        raise ValueError("Unsupported title_filter.logic")
    source = title if case_sensitive else title.lower()
    required = [str(kw).strip() for kw in must_have if str(kw).strip()]
    blocked = [str(kw).strip() for kw in exclude if str(kw).strip()]
    if required:
        hits = [(kw if case_sensitive else kw.lower()) in source for kw in required]
        if not (all(hits) if logic == "all" else any(hits)):
            return False, "title_missing_must_have_keyword"
    for kw in blocked:
        needle = kw if case_sensitive else kw.lower()
        if needle in source:
            return False, f"title_contains_exclude_keyword:{kw}"
    return True, "ok"


def entry_to_row(entry: Dict[str, Any], *, source: Dict[str, str], source_index: int, video_index: int) -> Optional[Dict[str, Any]]:
    video_id = extract_video_id(entry)
    if not video_id:
        return None
    return {
        "source_type": "search",
        "source_keyword": source.get("keyword", ""),
        "matched_keywords": source.get("keyword", ""),
        "source_search_url": source.get("search_url", ""),
        "source_query": source.get("source_query", ""),
        "source_index": source_index,
        "video_index_in_source": video_index,
        "video_id": video_id,
        "title": entry.get("title") or "",
        "channel": entry.get("channel") or entry.get("uploader") or "",
        "uploader": entry.get("uploader") or entry.get("channel") or "",
        "duration_seconds": entry.get("duration") or "",
        "view_count": entry.get("view_count") or "",
        "upload_date": entry.get("upload_date") or "",
        "live_status": entry.get("live_status") or "",
        "availability": entry.get("availability") or "",
        "video_url": f"{YOUTUBE_WATCH_PREFIX}{video_id}",
        "filter_status": "pass",
        "filter_reason": "ok",
    }


def write_csv(path: Path, rows: List[Dict[str, Any]], fieldnames: List[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow({field: row.get(field, "") for field in fieldnames})


def append_matched_keyword(existing: Dict[str, Any], keyword: str) -> None:
    old = str(existing.get("matched_keywords") or "").strip()
    parts = [p.strip() for p in old.split(";") if p.strip()]
    if keyword and keyword not in parts:
        parts.append(keyword)
    existing["matched_keywords"] = ";".join(parts)


def discover_search(
    config: Dict[str, Any],
    *,
    keywords: Optional[str] = None,
    search_url: Optional[str] = None,
    dry_run: bool = False,
    verbose: bool = False,
) -> Tuple[Path, List[Dict[str, Any]], List[Dict[str, Any]]]:
    search_cfg = config.get("search", {})
    sources = normalize_search_inputs(config, keywords, search_url)
    output_dir = resolve_path(search_cfg.get("output_dir", "../pipeline_output/youtube_discovered"))
    output_csv = output_dir / search_cfg.get("output_csv", "youtube_search_results.csv")
    failed_csv = output_dir / search_cfg.get("failed_csv", "failed_search_queries.csv")
    filter_report_cfg = search_cfg.get("filter_report") or {}
    filter_report_enabled = bool(filter_report_cfg.get("enabled", True))
    filter_report_dir = resolve_path(filter_report_cfg.get("report_dir", "../pipeline_output/reports/youtube"))
    filter_report_csv = filter_report_dir / filter_report_cfg.get("report_csv", "youtube_search_filter_report.csv")

    max_results = int(search_cfg.get("max_results_per_query", 50))
    min_duration = int(search_cfg.get("min_duration_seconds", 0) or 0)
    title_filter_enabled, must_have, exclude, case_sensitive = title_filter_config(search_cfg)
    sleep_seconds = float(search_cfg.get("sleep_between_queries_seconds", 0) or 0)

    print(f"[SEARCH] Mode: {search_cfg.get('mode', 'multi_keyword')}")
    print(f"[SEARCH] Sources: {len(sources)}; max_results_per_query={max_results}")
    print(f"[SEARCH] Title filter: enabled={title_filter_enabled}; must_have={len(must_have)}; exclude={len(exclude)}")
    print(f"[SEARCH] Min duration: {min_duration}s")
    for item in sources:
        print(f"  - {item['keyword']}")
    if dry_run:
        print(f"[DRY-RUN] Would write passed CSV: {output_csv}")
        if filter_report_enabled:
            print(f"[DRY-RUN] Would write filter report: {filter_report_csv}")
        return output_csv, [], []

    if not sources:
        raise ValueError("No search keywords or search URLs were provided.")

    import yt_dlp
    opts = make_ydl_options(config, verbose=verbose)
    rows_by_id: Dict[str, Dict[str, Any]] = {}
    failed_rows: List[Dict[str, Any]] = []
    filter_report_rows: List[Dict[str, Any]] = []

    for source_index, source in enumerate(sources, start=1):
        keyword = source["keyword"]
        yt_query = f"ytsearch{max_results}:{keyword}"
        print(f"[SEARCH] Extracting {source_index}/{len(sources)}: {yt_query}")
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(yt_query, download=False)
        except Exception as exc:
            print(f"[WARN] Failed query: {keyword} ({exc})")
            failed_rows.append({"source_index": source_index, "source_query": source.get("source_query", keyword), "error": str(exc)})
            continue

        if info is None:
            failed_rows.append({"source_index": source_index, "source_query": source.get("source_query", keyword), "error": "empty extraction response"})
            continue

        entries = (info or {}).get("entries") or []
        new_count = 0
        duplicate_count = 0
        filtered_count = 0
        for video_index, entry in enumerate(entries, start=1):
            if not isinstance(entry, dict):
                continue
            row = entry_to_row(entry, source=source, source_index=source_index, video_index=video_index)
            if not row:
                filtered_count += 1
                continue

            status = "pass"
            reason = "ok"
            if title_filter_enabled:
                title_ok, title_reason = title_matches(row.get("title", ""), must_have, exclude, case_sensitive,
                                                       (search_cfg.get("title_filter") or {}).get("logic", "any"))
                if not title_ok:
                    status = "skipped"
                    reason = title_reason
            if status == "pass" and min_duration:
                duration = row.get("duration_seconds")
                try:
                    duration_int = int(float(duration)) if duration not in (None, "") else 0
                except Exception:
                    duration_int = 0
                # Keep unknown duration, similar to the old script's playlist/unknown-duration tolerance.
                if duration_int and duration_int < min_duration:
                    status = "skipped"
                    reason = f"duration_below_min:{duration_int}<{min_duration}"

            row["filter_status"] = status
            row["filter_reason"] = reason
            if filter_report_enabled:
                filter_report_rows.append(row.copy())
            if status != "pass":
                filtered_count += 1
                continue

            video_id = row["video_id"]
            if video_id not in rows_by_id:
                rows_by_id[video_id] = row
                new_count += 1
            else:
                duplicate_count += 1
                append_matched_keyword(rows_by_id[video_id], keyword)
        print(
            f"[SEARCH] Raw entries: {len(entries)}; new unique: {new_count}; "
            f"duplicates: {duplicate_count}; filtered: {filtered_count}"
        )
        if sleep_seconds and source_index < len(sources):
            time.sleep(sleep_seconds)

    rows = list(rows_by_id.values())
    write_csv(output_csv, rows, SEARCH_FIELDS)
    if filter_report_enabled:
        write_csv(filter_report_csv, filter_report_rows, FILTER_REPORT_FIELDS)
    if failed_rows:
        write_csv(failed_csv, failed_rows, FAILED_FIELDS)
    print(f"[SEARCH] Unique passed videos: {len(rows)}")
    print(f"[SEARCH] Output CSV: {output_csv}")
    if filter_report_enabled:
        print(f"[SEARCH] Filter report: {filter_report_csv}")
    if failed_rows:
        print(f"[SEARCH] Failed queries CSV: {failed_csv}")
    return output_csv, rows, failed_rows


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Discover YouTube videos by multiple keywords or YouTube search result URLs.")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG), help="Path to youtube_config.json")
    parser.add_argument("--keywords", help="Comma/semicolon/newline separated keywords or search URLs")
    parser.add_argument("--search-url", help="A YouTube /results?search_query=... URL")
    parser.add_argument("--dry-run", action="store_true", help="Print search inputs without calling yt-dlp")
    parser.add_argument("--verbose", action="store_true", help="Enable verbose yt-dlp output")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    config = load_config(resolve_path(args.config, Path.cwd()))
    discover_search(config, keywords=args.keywords, search_url=args.search_url, dry_run=args.dry_run, verbose=args.verbose)


if __name__ == "__main__":
    main()
