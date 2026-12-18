# -*- coding: utf-8 -*-
"""Run the YouTube crawler pipeline.

Stages:
1. discover: channel tabs or search results -> standard CSV
2. download: CSV -> quality precheck -> optional media download
3. quality: downloaded media -> ffprobe validation report

Examples:
    # Channel branch
    python run_youtube_pipeline.py --source-type channel --discover-only

    # Search branch, only collect URLs
    python run_youtube_pipeline.py --source-type search --keywords "????" --discover-only

    # Search-result URL branch, collect URLs then dry-run download precheck
    python run_youtube_pipeline.py --source-type search --search-url "https://www.youtube.com/results?search_query=????" --dry-run --preview-limit 3
"""

from __future__ import annotations

import argparse
from pathlib import Path

from youtube_discover import DEFAULT_CONFIG, discover_channel, load_config, resolve_path
from youtube_download import download_video_from_csv
from youtube_quality_check import quality_check
from youtube_search_discover import discover_search


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run YouTube discover/download/quality pipeline.")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG), help="Path to youtube_config.json")
    parser.add_argument("--source-type", choices=["channel", "search"], default="channel", help="Discovery source type")
    parser.add_argument("--channel-url", help="Override channel.url in config")
    parser.add_argument("--keywords", help="Search branch: comma/semicolon/newline separated keywords or search URLs")
    parser.add_argument("--keyword", action="append", help="Isolated keyword batch; repeat for multiple keywords")
    parser.add_argument("--check-only", action="store_true", help="Keyword batch: search and precheck without downloading")
    parser.add_argument("--batch-root", help="Keyword batch output root")
    parser.add_argument("--batch-dir", help="Keyword batch: use this exact empty directory")
    parser.add_argument("--max-results", type=int, help="Keyword batch: maximum search results per keyword")
    parser.add_argument("--search-url", help="Search branch: YouTube /results?search_query=... URL")
    parser.add_argument("--search", action="store_true", help="Shortcut for --source-type search")
    parser.add_argument("--search-only", action="store_true", help="Run search discovery only; implies --source-type search --discover-only")
    parser.add_argument("--skip-discover", action="store_true", help="Skip discovery and use download.input_csv")
    parser.add_argument("--skip-download", action="store_true", help="Skip download stage")
    parser.add_argument("--skip-quality", action="store_true", help="Skip quality-check stage")
    parser.add_argument("--discover-only", action="store_true", help="Run discovery only")
    parser.add_argument("--download-only", action="store_true", help="Run download only; implies --skip-discover --skip-quality")
    parser.add_argument("--quality-only", action="store_true", help="Run quality check only; implies --skip-discover --skip-download")
    parser.add_argument("--dry-run", action="store_true", help="Do not download media; quality stage runs as dry-run unless --quality-only")
    parser.add_argument("--discover-dry-run", action="store_true", help="Only print discovery source URLs/searches, no yt-dlp call")
    parser.add_argument("--quality-dry-run", action="store_true", help="Only list quality-check target directory")
    parser.add_argument("--preview-limit", type=int, help="Download stage only processes first N URLs")
    parser.add_argument("--input-csv", help="Override download.input_csv")
    parser.add_argument("--output-dir", help="Override download.output_root / quality input dir")
    parser.add_argument("--move-rejected", action="store_true", help="Move quality-failed media to quality.reject_dir")
    parser.add_argument("--verbose", action="store_true", help="Verbose discovery yt-dlp output")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.search or args.search_only:
        args.source_type = "search"
    if args.search_only:
        args.discover_only = True
    if args.download_only:
        args.skip_discover = True
        args.skip_quality = True
    if args.quality_only:
        args.skip_discover = True
        args.skip_download = True
        args.skip_quality = False

    config = load_config(resolve_path(args.config, Path.cwd()))
    if args.keyword:
        if args.search_url or args.keywords or args.channel_url or args.download_only or args.quality_only or args.skip_discover or args.skip_download or args.skip_quality or args.discover_only or args.search_only or args.source_type != "channel":
            print("[ERROR] --keyword batch mode cannot be combined with legacy stage/source options.")
            return 2
        from youtube_keyword_pipeline import run_keyword_pipeline

        return run_keyword_pipeline(args, config)
    if args.check_only or args.batch_root or args.batch_dir or args.max_results is not None:
        print("[ERROR] --check-only, --batch-root, --batch-dir and --max-results require --keyword.")
        return 2
    if args.channel_url:
        config.setdefault("channel", {})["url"] = args.channel_url

    discovered_csv = None
    if not args.skip_discover:
        if args.source_type == "search":
            discovered_csv, rows, failed_rows = discover_search(
                config,
                keywords=args.keywords,
                search_url=args.search_url,
                dry_run=args.discover_dry_run,
                verbose=args.verbose,
            )
        else:
            discovered_csv, rows, failed_rows = discover_channel(
                config,
                dry_run=args.discover_dry_run,
                verbose=args.verbose,
            )
        if args.discover_dry_run:
            print("[PIPELINE] Discovery dry-run finished; no CSV generated.")
        else:
            config.setdefault("download", {})["input_csv"] = str(discovered_csv)
            print(f"[PIPELINE] Discovery output will be used by download stage: {discovered_csv}")
    else:
        print("[PIPELINE] Skipping discovery stage.")

    output_dir = resolve_path(args.output_dir, Path.cwd()) if args.output_dir else None

    if args.discover_only:
        print("[PIPELINE] discover-only requested; remaining stages skipped.")
        return 0

    if not args.skip_download:
        input_csv = None
        if args.input_csv:
            input_csv = resolve_path(args.input_csv, Path.cwd())
        elif discovered_csv and not args.discover_dry_run:
            input_csv = discovered_csv
        report = download_video_from_csv(
            config,
            input_csv=input_csv,
            output_dir=output_dir,
            dry_run=args.dry_run,
            preview_limit=args.preview_limit,
        )
        print(f"[PIPELINE] Download screening report: {report}")
    else:
        print("[PIPELINE] Skipping download stage.")

    if not args.skip_quality:
        quality_dry_run = args.quality_dry_run or (args.dry_run and not args.quality_only)
        q_report = quality_check(config, input_dir=output_dir, dry_run=quality_dry_run, move_rejected=args.move_rejected)
        print(f"[PIPELINE] Quality report: {q_report}")
    else:
        print("[PIPELINE] Skipping quality stage.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
