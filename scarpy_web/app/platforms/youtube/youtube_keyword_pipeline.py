"""Isolated keyword -> search -> precheck -> download -> quality batch."""
from __future__ import annotations

import csv
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys
import time
from typing import Any

from youtube_download import (
    build_download_format_selector,
    build_download_options,
    build_probe_options,
    choose_video_format,
    clear_proxy_environment,
    duration_passes,
    numeric_value,
    read_video_urls_from_csv,
)
from youtube_quality_check import quality_check
from youtube_search_discover import discover_search

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))
from batch_contract import build_platform_report, prepare_batch_dir, write_json_atomic

DEFAULT_BATCH_ROOT = PROJECT_ROOT / "pipeline_output" / "youtube_batches"
PRECHECK_FIELDS = [
    "index", "url", "video_id", "title", "duration_seconds",
    "max_available_height", "chosen_height", "chosen_fps", "chosen_format_id",
    "format_selector", "action", "reason",
]
DOWNLOAD_FIELDS = PRECHECK_FIELDS + ["media_path"]


def write_csv(path: Path, rows: list[dict[str, Any]], fields: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    temporary.replace(path)


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8-sig") as handle:
        return list(csv.DictReader(handle))


def fps_compatible(value: Any, preferred: float, tolerance: float) -> bool:
    try:
        fps = float(value)
    except (TypeError, ValueError):
        return True  # Unknown FPS is resolved by the final ffprobe check.
    return fps <= 0 or abs(fps - preferred) <= tolerance


def precheck_one(index: int, url: str, config: dict[str, Any]) -> dict[str, Any]:
    """Apply the existing metadata, duration and format-selection rules."""
    quality = config.get("quality", {})
    minimum = int(quality.get("min_duration_seconds", 300))
    strict = bool(quality.get("strict_greater_than_min_duration", False))
    row: dict[str, Any] = {"index": index, "url": url}
    try:
        import yt_dlp

        with yt_dlp.YoutubeDL(build_probe_options(config)) as ydl:
            info = ydl.extract_info(url, download=False)
        if not info:
            raise ValueError("empty extract_info result")
        duration = numeric_value(info.get("duration"), 0)
        row.update({
            "video_id": info.get("id") or "",
            "title": info.get("title") or "",
            "duration_seconds": duration,
        })
        if not duration_passes(duration, minimum, strict):
            op = ">" if strict else ">="
            row.update({"action": "skipped_duration", "reason": f"duration {duration} does not satisfy {op} {minimum}"})
            return row
        selected, reason, max_height = choose_video_format(info, quality)
        row["max_available_height"] = max_height
        if selected is None:
            row.update({"action": "skipped_resolution", "reason": reason})
            return row
        preferred_fps = float(quality.get("preferred_fps", 25))
        fps_tolerance = float(quality.get("fps_tolerance", 1))
        if quality.get("enforce_fps", True) and preferred_fps > 0 and fps_tolerance >= 0:
            # Unknown format FPS remains eligible; ffprobe makes the final call.
            compatible = [fmt for fmt in info.get("formats") or [] if isinstance(fmt, dict)
                          and fps_compatible(fmt.get("fps"), preferred_fps, fps_tolerance)]
            selected, fps_reason, _ = choose_video_format({**info, "formats": compatible}, quality)
            if selected is None:
                row.update({"action": "skipped_fps", "reason": f"no eligible format within {preferred_fps} +/- {fps_tolerance} fps; {fps_reason}"})
                return row
        row.update({
            "chosen_height": numeric_value(selected.get("height"), 0),
            "chosen_fps": selected.get("fps") or "",
            "chosen_format_id": selected.get("format_id") or "",
            "format_selector": build_download_format_selector(selected, quality.get("min_height")),
            "action": "passed",
            "reason": "ok",
        })
    except Exception as exc:
        row.update({"action": "failed_metadata", "reason": f"{type(exc).__name__}: {exc}"})
    return row


def precheck_csv(config: dict[str, Any], source: Path, target: Path, preview_limit: int | None = None) -> dict[str, Any]:
    dl = config.get("download", {})
    if dl.get("clear_proxy_environment", True):
        clear_proxy_environment()
    urls, _ = read_video_urls_from_csv(source, dl.get("url_columns", ["video_url", "url", "link"]))
    if preview_limit is not None and preview_limit > 0:
        urls = urls[:preview_limit]
    workers = max(1, int(dl.get("max_workers", 1)))
    rows: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(precheck_one, index, url, config) for index, url in enumerate(urls, 1)]
        for future in as_completed(futures):
            rows.append(future.result())
    rows.sort(key=lambda row: int(row["index"]))
    passed = [row for row in rows if row["action"] == "passed"]
    excluded = [row for row in rows if row["action"] != "passed"]
    passed_path = target / "passed.csv"
    excluded_path = target / "excluded.csv"
    write_csv(passed_path, passed, PRECHECK_FIELDS)
    write_csv(excluded_path, excluded, PRECHECK_FIELDS)
    return {
        "passed_csv": str(passed_path.resolve()),
        "excluded_csv": str(excluded_path.resolve()),
        "counts": {
            "checked": len(rows),
            "passed": len(passed),
            "excluded": len(excluded),
            "errors": sum(row["action"] == "failed_metadata" for row in excluded),
        },
    }


def _media_for_video(directory: Path, extensions: list[str]) -> Path | None:
    allowed = {extension.lower() for extension in extensions}
    matches = [path for path in directory.iterdir() if path.is_file() and path.suffix.lower() in allowed and path.stat().st_size > 0]
    return max(matches, key=lambda path: path.stat().st_mtime) if matches else None


def download_one(row: dict[str, str], config: dict[str, Any], output_root: Path,
                 *, report_progress=None) -> dict[str, Any]:
    result: dict[str, Any] = dict(row)
    dl = config.get("download", {})
    video_id = str(row.get("video_id") or "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        result.update({"action": "failed_download", "reason": "invalid video_id in passed.csv"})
        return result
    item_dir = output_root / video_id
    item_dir.mkdir(parents=True, exist_ok=True)
    # Each worker gets an archive file of its own; concurrent yt-dlp writes cannot race.
    item_config = {**config, "download": {**dl, "archive_file": str(item_dir / "archive.txt")}}
    selector = row.get("format_selector") or ""
    if not selector:
        result.update({"action": "failed_download", "reason": "missing format_selector in passed.csv"})
        return result
    attempts = max(1, int(dl.get("max_download_retries", 1)))
    last_error = ""
    transfer_started = False
    transfer = None

    def progress_hook(status: dict[str, Any]) -> None:
        nonlocal transfer_started
        if status.get("status") == "downloading":
            transfer_started = True
        if transfer is not None:
            transfer.on_download(status)

    for attempt in range(1, attempts + 1):
        try:
            import yt_dlp

            options = build_download_options(item_config, item_dir, selector, progress_hook)
            options["noprogress"] = True
            if report_progress is not None:
                from youtube_transfer import PrepareTransferPP, YouTubeTransfer

                report_progress({'status': 'preparing'})
                transfer = YouTubeTransfer(report_progress)
                options["postprocessor_hooks"] = [transfer.on_postprocess]
            with yt_dlp.YoutubeDL(options) as ydl:
                if transfer is not None:
                    ydl.add_post_processor(PrepareTransferPP(transfer), when='before_dl')
                code = ydl.download([row["url"]])
            if code:
                raise RuntimeError(f"yt-dlp exited with code {code}")
            media = _media_for_video(item_dir, config.get("quality", {}).get("media_extensions", [".mp4", ".mkv", ".webm", ".mov", ".m4v"]))
            if media is None:
                raise RuntimeError("yt-dlp returned success but no media file exists")
            result.update({"action": "downloaded", "reason": "ok", "media_path": str(media.resolve())})
            sleep_min = float(dl.get("anti_bot_sleep_min_seconds", 0) or 0)
            sleep_max = float(dl.get("anti_bot_sleep_max_seconds", 0) or 0)
            if transfer_started and sleep_max > 0:
                import random

                time.sleep(random.uniform(sleep_min, max(sleep_min, sleep_max)))
            return result
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            print(f"[DOWNLOAD] {video_id} attempt {attempt}/{attempts} failed: {last_error}", flush=True)
            if attempt < attempts:
                time.sleep(2 * attempt)
    result.update({"action": "failed_download", "reason": last_error})
    return result


def download_passed_csv(config: dict[str, Any], passed_csv: Path, output_root: Path, report_path: Path) -> dict[str, Any]:
    rows = read_csv(passed_csv)
    workers = max(1, int(config.get("download", {}).get("max_workers", 1)))
    results: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(download_one, row, config, output_root) for row in rows]
        for future in as_completed(futures):
            results.append(future.result())
    results.sort(key=lambda row: int(row["index"]))
    write_csv(report_path, results, DOWNLOAD_FIELDS)
    return {
        "report_csv": str(report_path.resolve()),
        "counts": {
            "attempted": len(results),
            "downloaded": sum(row["action"] == "downloaded" for row in results),
            "failed": sum(row["action"] != "downloaded" for row in results),
        },
        "media_files": [Path(row["media_path"]) for row in results if row["action"] == "downloaded"],
    }


def run_keyword_pipeline(args, config: dict[str, Any]) -> int:
    if getattr(args, "batch_dir", None) and args.batch_root:
        print("[ERROR] --batch-dir and --batch-root cannot be combined.")
        return 2
    keywords = list(dict.fromkeys(keyword.strip() for keyword in args.keyword if keyword.strip()))
    if not keywords or (args.preview_limit is not None and args.preview_limit < 1) or (args.max_results is not None and args.max_results < 1):
        print("[ERROR] Provide nonempty keywords and positive limits.")
        return 2
    if args.dry_run:
        print(f"[DRY-RUN] keywords={keywords}; stages=search,precheck" + ("" if args.check_only else ",download,quality"))
        return 0

    root = Path(args.batch_root).expanduser().resolve() if args.batch_root else DEFAULT_BATCH_ROOT
    try:
        batch = prepare_batch_dir(getattr(args, "batch_dir", None), root)
    except (OSError, ValueError) as exc:
        print(f"[ERROR] Cannot create batch directory: {exc}")
        return 2
    config = json.loads(json.dumps(config))
    search = config.setdefault("search", {})
    search["queries"] = keywords
    search["search_urls"] = []
    search["output_dir"] = str(batch / "search")
    search["output_csv"] = "youtube_search_results.csv"
    search["failed_csv"] = "failed_search_queries.csv"
    # A network/API error must become a failed query, not an empty successful search.
    search.setdefault("yt_dlp", {})["ignoreerrors"] = False
    search.setdefault("filter_report", {})["report_dir"] = str(batch / "search")
    search["filter_report"]["report_csv"] = "filter_report.csv"
    if args.max_results is not None:
        search["max_results_per_query"] = args.max_results
    dl = config.setdefault("download", {})
    dl["output_root"] = str(batch / "downloads")
    dl["input_csv"] = str(batch / "search" / "youtube_search_results.csv")
    dl["archive_file"] = str(batch / "downloads" / "archive.txt")
    quality = config.setdefault("quality", {})
    quality["report_dir"] = str(batch / "quality")
    quality["reject_dir"] = str(batch / "rejected")
    reports = config.setdefault("reports", {})
    reports["report_dir"] = str(batch / "quality")
    reports["quality_report"] = "quality_report.csv"
    snapshot = batch / "config.json"
    snapshot.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")

    report: dict[str, Any] = {
        "status": "running", "keywords": keywords, "batch_dir": str(batch),
        "started_at": datetime.now(timezone.utc).isoformat(), "stages": {},
    }
    report_path = batch / "run_report.json"

    def save() -> None:
        write_json_atomic(report_path, report)
        write_json_atomic(batch / "platform_report.json", build_platform_report(
            "youtube", batch, report, check_only=args.check_only))

    print(f"[PIPELINE] Batch: {batch}", flush=True)
    save()
    try:
        report["active_stage"] = "search"
        save()
        source, candidates, failed_queries = discover_search(config)
        if not source.is_file() or not source.resolve().is_relative_to((batch / "search").resolve()):
            raise ValueError("Search did not produce a current-batch CSV")
        filter_path = batch / "search" / "filter_report.csv"
        filter_rows = read_csv(filter_path) if filter_path.is_file() else []
        report["stages"]["search"] = {
            "raw_results": len(filter_rows), "candidates": len(candidates),
            "filtered": sum(row.get("filter_status") != "pass" for row in filter_rows),
            "failed_queries": len(failed_queries), "csv": str(source),
            "filter_report_csv": str(filter_path) if filter_path.is_file() else None,
        }
        report.pop("active_stage", None)
        save()
        if not candidates:
            report["status"] = "search_failed" if failed_queries else "no_candidates"
            return 1 if failed_queries else 0

        report["active_stage"] = "precheck"
        save()
        precheck = precheck_csv(config, source, batch / "precheck", args.preview_limit)
        report["stages"]["precheck"] = precheck
        report.pop("active_stage", None)
        save()
        if args.check_only:
            report["status"] = "checked_with_errors" if failed_queries or precheck["counts"]["errors"] else "checked"
            return 1 if report["status"] == "checked_with_errors" else 0

        report["active_stage"] = "download"
        save()
        downloads = download_passed_csv(config, Path(precheck["passed_csv"]), batch / "downloads", batch / "downloads" / "download_results.csv")
        report["stages"]["download"] = {"report_csv": downloads["report_csv"], "counts": downloads["counts"]}
        report.pop("active_stage", None)
        save()
        report["active_stage"] = "quality"
        save()
        q_report = quality_check(config, input_dir=batch / "downloads", media_files=downloads["media_files"])
        q_rows = read_csv(q_report)
        report["stages"]["quality"] = {
            "report_csv": str(q_report),
            "counts": {"checked": len(q_rows), "passed": sum(row["status"] == "pass" for row in q_rows), "failed": sum(row["status"] != "pass" for row in q_rows)},
        }
        report.pop("active_stage", None)
        errors = bool(failed_queries or precheck["counts"]["errors"] or downloads["counts"]["failed"] or report["stages"]["quality"]["counts"]["failed"])
        report["status"] = "completed_with_errors" if errors else "completed" if downloads["counts"]["downloaded"] else "no_downloads"
        return 1 if errors else 0
    except KeyboardInterrupt:
        report["status"] = "interrupted"
        return 130
    except Exception as exc:
        report["status"] = "failed"
        report["error"] = f"{type(exc).__name__}: {exc}"
        print(f"[ERROR] {report['error']}", flush=True)
        return 1
    finally:
        report["finished_at"] = datetime.now(timezone.utc).isoformat()
        save()
        print(f"[PIPELINE] status={report['status']}; report={report_path}", flush=True)
