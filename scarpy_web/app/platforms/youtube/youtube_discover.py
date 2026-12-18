# -*- coding: utf-8 -*-
"""YouTube channel discovery stage.

This script reads a channel URL from youtube_config.json, expands it to the
configured channel tabs (/videos, /streams, /shorts), extracts video metadata
with yt-dlp in flat mode, de-duplicates rows by video_id, and writes a standard
CSV for the download stage.

It does not download media files.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlparse, urlunparse


SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG = SCRIPT_DIR / "youtube_config.json"
EXTRA_TRAILING_PUNCTUATION = ",.;\"'<>[]()" + "".join(chr(c) for c in (0xFF0C, 0x3002, 0xFF1B, 0x3001))
YOUTUBE_WATCH_PREFIX = "https://www.youtube.com/watch?v="
DEFAULT_VIDEO_FIELDS = [
    "source_channel_url",
    "source_tab",
    "source_url_used",
    "source_title",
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
]
FAILED_FIELDS = ["source_index", "source_url", "error"]


def load_config(config_path: Path) -> Dict[str, Any]:
    with config_path.open("r", encoding="utf-8-sig") as f:
        return json.load(f)


def resolve_path(value: str | Path, base_dir: Path = SCRIPT_DIR) -> Path:
    path = Path(value)
    if not path.is_absolute():
        path = (base_dir / path).resolve()
    return path


def clean_channel_url(url: str) -> str:
    """Normalize user-provided YouTube channel URL.

    This removes common trailing punctuation accidentally copied from text, and
    strips known channel tab suffixes so we can append configured tabs safely.
    """
    cleaned = str(url or "").strip().strip(EXTRA_TRAILING_PUNCTUATION)
    if not cleaned:
        raise ValueError("channel url is empty")
    if not cleaned.startswith(("http://", "https://")):
        cleaned = "https://" + cleaned

    parsed = urlparse(cleaned)
    path = parsed.path.rstrip("/")
    for suffix in ("/videos", "/streams", "/shorts", "/featured", "/playlists", "/community"):
        if path.endswith(suffix):
            path = path[: -len(suffix)]
            break
    return urlunparse((parsed.scheme or "https", parsed.netloc or "www.youtube.com", path, "", "", ""))


def build_source_urls(channel_url: str, tabs: Iterable[str]) -> List[Tuple[str, str]]:
    base_url = clean_channel_url(channel_url)
    result: List[Tuple[str, str]] = []
    for tab in tabs:
        tab_name = str(tab).strip().strip("/")
        if not tab_name:
            continue
        if tab_name in ("home", "root"):
            result.append((tab_name, base_url))
        elif tab_name.startswith("http://") or tab_name.startswith("https://"):
            result.append((tab_name, tab_name))
        else:
            result.append((tab_name, f"{base_url}/{tab_name}"))
    return result


def make_ydl_options(config: Dict[str, Any], verbose: bool = False) -> Dict[str, Any]:
    discover_cfg = config.get("discover", {})
    opts = dict(discover_cfg.get("yt_dlp", {}))
    opts.setdefault("extract_flat", True)
    opts.setdefault("skip_download", True)
    opts.setdefault("ignoreerrors", True)
    opts.setdefault("quiet", not verbose)
    opts.setdefault("no_warnings", not verbose)
    opts.setdefault("yesplaylist", True)

    download_cfg = config.get("download", {})
    if download_cfg.get("use_proxy") and download_cfg.get("proxy"):
        opts["proxy"] = download_cfg["proxy"]
    if download_cfg.get("use_cookies") and download_cfg.get("cookies_file"):
        cookie_file = resolve_path(download_cfg["cookies_file"])
        if cookie_file.exists():
            opts["cookiefile"] = str(cookie_file)
        else:
            print(f"[WARN] cookies_file not found, ignored: {cookie_file}")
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


def iter_entries(info: Dict[str, Any]) -> Iterable[Dict[str, Any]]:
    entries = info.get("entries") or []
    for item in entries:
        if not item:
            continue
        if isinstance(item, dict):
            # yt-dlp can return nested playlist objects for channels.
            nested = item.get("entries")
            if nested:
                for child in nested:
                    if isinstance(child, dict):
                        yield child
            else:
                yield item


def entry_to_row(
    entry: Dict[str, Any],
    *,
    channel_url: str,
    source_tab: str,
    source_url_used: str,
    source_title: str,
    source_index: int,
    video_index: int,
) -> Optional[Dict[str, Any]]:
    video_id = extract_video_id(entry)
    if not video_id:
        return None
    video_url = f"{YOUTUBE_WATCH_PREFIX}{video_id}"
    return {
        "source_channel_url": channel_url,
        "source_tab": source_tab,
        "source_url_used": source_url_used,
        "source_title": source_title,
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
        "video_url": video_url,
    }


def write_csv(path: Path, rows: List[Dict[str, Any]], fieldnames: List[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def discover_channel(config: Dict[str, Any], *, dry_run: bool = False, verbose: bool = False) -> Tuple[Path, List[Dict[str, Any]], List[Dict[str, Any]]]:
    channel_cfg = config.get("channel", {})
    discover_cfg = config.get("discover", {})
    channel_url = clean_channel_url(channel_cfg.get("url", ""))
    tabs = channel_cfg.get("tabs") or ["videos", "streams", "shorts"]
    source_urls = build_source_urls(channel_url, tabs)
    output_dir = resolve_path(discover_cfg.get("output_dir", "../pipeline_output/youtube_discovered"))
    output_csv = output_dir / discover_cfg.get("output_csv", "youtube_all_videos.csv")
    failed_csv = output_dir / discover_cfg.get("failed_csv", "failed_source_urls.csv")
    sleep_seconds = float(discover_cfg.get("sleep_between_sources_seconds", 0) or 0)

    print(f"[DISCOVER] Channel: {channel_url}")
    print(f"[DISCOVER] Sources: {len(source_urls)}")
    for tab, source in source_urls:
        print(f"  - {tab}: {source}")
    if dry_run:
        print(f"[DRY-RUN] Would write: {output_csv}")
        return output_csv, [], []

    rows_by_id: Dict[str, Dict[str, Any]] = {}
    failed_rows: List[Dict[str, Any]] = []
    opts = make_ydl_options(config, verbose=verbose)

    for source_index, (source_tab, source_url) in enumerate(source_urls, start=1):
        print(f"[DISCOVER] Extracting {source_index}/{len(source_urls)}: {source_url}")
        try:
            import yt_dlp
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(source_url, download=False)
        except Exception as exc:  # yt-dlp raises many extractor-specific exceptions
            print(f"[WARN] Failed source: {source_url} ({exc})")
            failed_rows.append({"source_index": source_index, "source_url": source_url, "error": str(exc)})
            continue

        if not info:
            failed_rows.append({"source_index": source_index, "source_url": source_url, "error": "empty extract_info result"})
            continue

        source_title = info.get("title") or ""
        count = 0
        for video_index, entry in enumerate(iter_entries(info), start=1):
            row = entry_to_row(
                entry,
                channel_url=channel_url,
                source_tab=source_tab,
                source_url_used=source_url,
                source_title=source_title,
                source_index=source_index,
                video_index=video_index,
            )
            if not row:
                continue
            video_id = row["video_id"]
            if video_id not in rows_by_id:
                rows_by_id[video_id] = row
                count += 1
        print(f"[DISCOVER] New unique videos from {source_tab}: {count}")
        if sleep_seconds and source_index < len(source_urls):
            time.sleep(sleep_seconds)

    rows = list(rows_by_id.values())
    write_csv(output_csv, rows, DEFAULT_VIDEO_FIELDS)
    if failed_rows:
        write_csv(failed_csv, failed_rows, FAILED_FIELDS)

    print(f"[DISCOVER] Unique videos: {len(rows)}")
    print(f"[DISCOVER] Output CSV: {output_csv}")
    if failed_rows:
        print(f"[DISCOVER] Failed sources CSV: {failed_csv}")
    return output_csv, rows, failed_rows


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Discover all videos from a YouTube channel.")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG), help="Path to youtube_config.json")
    parser.add_argument("--channel-url", help="Override channel.url in config")
    parser.add_argument("--dry-run", action="store_true", help="Print source URLs without calling yt-dlp")
    parser.add_argument("--verbose", action="store_true", help="Enable verbose yt-dlp output")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    config = load_config(resolve_path(args.config, Path.cwd()))
    if args.channel_url:
        config.setdefault("channel", {})["url"] = args.channel_url
    discover_channel(config, dry_run=args.dry_run, verbose=args.verbose)


if __name__ == "__main__":
    main()
