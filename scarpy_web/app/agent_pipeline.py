"""Unified entry point for YouTube, Bilibili, and netdisk download batches."""
from __future__ import annotations

import argparse
import io
import sys
from pathlib import Path

if sys.platform == "win32" and not hasattr(sys.stdout, "reconfigure"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
elif sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from executor import AGENT_DIR, execute_batch, load_json
from llm_fallback import classify_with_llm
from platform_detector import classify_source_type, detect_url
from task_writer import write_batch
from topic_pipeline import run_topic_batch, run_resume_batch, run_doctor
from url_parser import parse_mixed_txt


def load_agent_config(path: Path) -> dict:
    return load_json(path)


def classify(entries: list[dict], agent_cfg: dict) -> list[dict]:
    redirect_cfg = agent_cfg.get("redirect", {})
    timeout = redirect_cfg.get("timeout_seconds", 8)
    user_agent = redirect_cfg.get("user_agent", "Mozilla/5.0")
    detections: list[dict] = []
    unresolved: list[str] = []
    for entry in entries:
        result = detect_url(entry["original_url"], timeout, user_agent)
        detection = {**entry, **result}
        detections.append(detection)
        if result["platform"] is None:
            unresolved.append(entry["original_url"])
    if not unresolved:
        return detections
    llm_results = classify_with_llm(unresolved, agent_cfg.get("llm", {}))
    for detection in detections:
        if detection["platform"] is not None:
            continue
        verdict = llm_results.get(detection["original_url"])
        if verdict and verdict["platform"] != "unknown":
            detection["platform"] = verdict["platform"]
            detection["detect_method"] = "llm"
            detection["confidence"] = verdict["confidence"]
            detection["llm_reason"] = verdict["reason"]
            source_type, note = classify_source_type(detection["resolved_url"], detection["platform"])
            detection["source_type"] = source_type
            detection["note"] = note
        else:
            detection["detect_method"] = "llm" if verdict else detection.get("detect_method", "none")
            detection["note"] = verdict["reason"] if verdict else detection.get("note") or "Could not classify this URL."
    return detections


def cmd_classify(args: argparse.Namespace, agent_cfg: dict) -> int:
    input_path = Path(args.input).expanduser().resolve()
    if not input_path.exists():
        print(f"[ERROR] Input file not found: {input_path}")
        return 1
    try:
        entries, wangpan_blocks = parse_mixed_txt(input_path)
    except UnicodeDecodeError:
        print(f"[ERROR] Input file is not valid UTF-8: {input_path}. Save it as UTF-8 and retry.")
        return 1
    if not entries and not wangpan_blocks:
        print("[ERROR] No URL or aria2c command found in the input file.")
        return 1
    print(f"[OK] Parsed {len(entries)} URLs and {len(wangpan_blocks)} aria2c netdisk commands.")
    batch_dir = write_batch(classify(entries, agent_cfg), input_path, agent_cfg, wangpan_blocks=wangpan_blocks)
    stats = load_json(batch_dir / "run_meta.json")["stats"]
    print(f"[OK] YouTube: {stats['youtube']} items")
    print(f"[OK] Bilibili: {stats['bilibili']} items")
    print(f"[OK] Netdisk: {stats['wangpan']} items")
    print(f"[WARN] Unknown/unsupported: {stats['unknown']} items" if stats["unknown"] else "[OK] Unknown/unsupported: 0")
    print(f"\nBatch directory: {batch_dir}")
    print(f"Review: {batch_dir / 'execution_plan.md'}")
    print("Then run: python agent_pipeline.py --execute --dry-run")
    return 0


def cmd_execute(args: argparse.Namespace, agent_cfg: dict) -> int:
    if args.batch:
        batch_dir = Path(args.batch).expanduser().resolve()
    else:
        pointer = (AGENT_DIR / agent_cfg["paths"]["last_batch_pointer"]).resolve()
        if not pointer.exists():
            print("[ERROR] No latest batch. Run with --input first, or specify --batch.")
            return 1
        batch_dir = Path(pointer.read_text(encoding="utf-8").strip()).resolve()
    if not batch_dir.is_dir():
        print(f"[ERROR] Batch directory not found: {batch_dir}")
        return 1
    print(f"[INFO] Executing batch: {batch_dir}")
    return execute_batch(batch_dir, agent_cfg, dry_run=args.dry_run)


def main() -> int:
    parser = argparse.ArgumentParser(description="Unified YouTube/Bilibili/netdisk batch pipeline")
    parser.add_argument("--input", help="Text file containing URLs and/or aria2c commands")
    parser.add_argument("--url", action="append", help="Direct single-video URL; repeatable, uses resumable pipeline")
    parser.add_argument("--doctor", action="store_true", help="Check local dependencies and configuration")
    parser.add_argument("--open-results", action="store_true", help="Open the local results page after the run")
    parser.add_argument("--resume", help="Continue an exact prechecked topic batch, without searching again")
    parser.add_argument("--retry-failed", action="store_true", help="Resume: retry unsuccessful prechecked items")
    parser.add_argument("--task-config", help="Task JSON: common, bilibili and youtube overrides")
    parser.add_argument("--min-duration", type=float, help="Minimum duration in seconds")
    parser.add_argument("--min-height", type=int)
    parser.add_argument("--max-height", type=int)
    parser.add_argument("--preferred-height", type=int)
    parser.add_argument("--workers", type=int, help="Precheck workers per platform; downloads are sequential per platform")
    parser.add_argument("--title-include", action="append")
    parser.add_argument("--title-exclude", action="append")
    parser.add_argument("--title-logic", choices=("any", "all"))
    parser.add_argument("--use-config-title-filter", action="store_true", help="Explicitly reuse local title filters")
    parser.add_argument("--bilibili-cookies", help="Search cookies; independent of BBDown login")
    parser.add_argument("--youtube-cookies")
    parser.add_argument("--youtube-downloader", choices=("native", "aria2c"))
    parser.add_argument("--language", action="append", help="Accepted spoken language code; repeatable, e.g. zh or en")
    parser.add_argument("--language-model", help="Local faster-whisper model directory")
    parser.add_argument("--unknown-language", choices=("review", "keep", "reject"))
    parser.add_argument("--timeout", type=float, default=1800, help="Whole run time budget in seconds")
    parser.add_argument("--item-timeout", type=float, default=900, help="Single download/quality time budget")
    parser.add_argument("--max-downloads", type=int, help="Maximum attempted downloads per platform in this invocation")
    parser.add_argument("--max-total-mb", type=float, help="Soft batch size limit (polling can overshoot)")
    parser.add_argument("--deduplicate", action="store_true", help="Reuse verified accepted media from the local index")
    parser.add_argument("--keyword", action="append", help="Topic keyword; repeat to search both platforms")
    parser.add_argument("--platform", choices=("both", "bilibili", "youtube"), default="both", help="Keyword mode platforms")
    parser.add_argument("--execute", action="store_true", help="Execute a generated batch")
    parser.add_argument("--batch", help="Batch directory; defaults to the latest batch")
    parser.add_argument("--dry-run", action="store_true", help="Print downstream work without downloading")
    parser.add_argument("--check-only", action="store_true", help="Keyword mode: search and precheck without downloading")
    parser.add_argument("--pages", type=int, default=2, help="Bilibili search pages per keyword")
    parser.add_argument("--max-results", type=int, help="Search candidate limit per keyword, per platform")
    parser.add_argument("--preview-limit", type=int, help="Maximum precheck candidates per platform")
    parser.add_argument("--batch-root", help="Topic batch output root")
    parser.add_argument("--config", default=str(AGENT_DIR / "agent_config.json"), help="Agent config path")
    args = parser.parse_args()
    if args.resume or args.doctor:
        if args.keyword or args.url or args.input or args.execute or args.batch or (args.resume and args.doctor):
            parser.error("--resume/--doctor cannot be combined with other task modes")
        if args.doctor and (args.dry_run or args.retry_failed):
            parser.error("--doctor cannot be combined with --dry-run or --retry-failed")
    elif args.retry_failed:
        parser.error("--retry-failed requires --resume")
    if not (args.keyword or args.url or args.resume or args.doctor):
        modern = (args.task_config, args.min_duration, args.min_height, args.max_height, args.preferred_height,
                  args.workers, args.title_include, args.title_exclude, args.title_logic, args.use_config_title_filter,
                  args.open_results, args.bilibili_cookies, args.youtube_cookies, args.youtube_downloader, args.language,
                  args.language_model, args.unknown_language, args.max_downloads, args.max_total_mb, args.deduplicate)
        if any(v is not None and v is not False for v in modern) or args.timeout != 1800 or args.item_timeout != 900:
            parser.error("New task options require --keyword, --url, --resume or --doctor; legacy mode does not support them")
    if args.keyword or args.url:
        if args.input or args.execute or args.batch:
            parser.error("--keyword cannot be combined with --input, --execute or --batch")
        if args.keyword and args.url:
            parser.error("--keyword and --url are separate input modes")
    elif not (args.resume or args.doctor) and (args.check_only or args.platform != "both" or args.max_results is not None or args.preview_limit is not None or args.batch_root or args.pages != 2):
        parser.error("Topic options require --keyword")
    if args.resume:
        overrides = (args.task_config, args.min_duration, args.min_height, args.max_height,
                     args.preferred_height, args.workers, args.title_include, args.title_exclude,
                     args.title_logic, args.bilibili_cookies, args.youtube_cookies, args.youtube_downloader,
                     args.language, args.language_model, args.unknown_language, args.use_config_title_filter,
                     args.max_results, args.preview_limit, args.batch_root, args.check_only)
        if any(value is not None and value is not False for value in overrides) or args.pages != 2:
            parser.error("Resume uses sealed configuration; new filtering/configuration requires a new precheck")
        return run_resume_batch(args)
    try:
        agent_cfg = load_agent_config(Path(args.config).expanduser().resolve())
    except (OSError, ValueError) as exc:
        parser.error(f"Cannot load agent config: {exc}")
    if args.keyword or args.url:
        return run_topic_batch(args, agent_cfg)
    if args.doctor:
        return run_doctor(args, agent_cfg)
    if args.input and not args.execute:
        return cmd_classify(args, agent_cfg)
    if args.execute:
        return cmd_execute(args, agent_cfg)
    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
