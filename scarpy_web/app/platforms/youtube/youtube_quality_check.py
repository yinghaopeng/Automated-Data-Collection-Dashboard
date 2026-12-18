# -*- coding: utf-8 -*-
"""Post-download quality check for YouTube media files.

Uses ffprobe to validate downloaded media files against youtube_config.json:
minimum duration, minimum height, preferred FPS tolerance, and audio/video
presence. The script writes quality_report.csv.
"""

from __future__ import annotations

import argparse
import csv
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG = SCRIPT_DIR / "youtube_config.json"
REPORT_FIELDS = [
    "file_path",
    "status",
    "reason",
    "duration_seconds",
    "width",
    "height",
    "fps",
    "has_video",
    "has_audio",
]


def load_config(config_path: Path) -> Dict[str, Any]:
    with config_path.open("r", encoding="utf-8-sig") as f:
        return json.load(f)


def resolve_path(value: str | Path, base_dir: Path = SCRIPT_DIR) -> Path:
    path = Path(value)
    if not path.is_absolute():
        path = (base_dir / path).resolve()
    return path


def parse_fraction(value: str) -> float:
    try:
        if not value or value == "0/0":
            return 0.0
        if "/" in value:
            a, b = value.split("/", 1)
            return float(a) / float(b) if float(b) else 0.0
        return float(value)
    except Exception:
        return 0.0


def optional_int(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def height_range_label(quality_cfg: Dict[str, Any]) -> str:
    min_height = optional_int(quality_cfg.get("min_height"))
    max_height = optional_int(quality_cfg.get("max_height"))
    min_exclusive = bool(quality_cfg.get("min_height_exclusive", False))
    max_exclusive = bool(quality_cfg.get("max_height_exclusive", False))

    parts: List[str] = []
    if min_height is not None:
        parts.append(f"height {'>' if min_exclusive else '>='} {min_height}")
    if max_height is not None:
        parts.append(f"height {'<' if max_exclusive else '<='} {max_height}")
    return " and ".join(parts) if parts else "any height"


def height_passes_range(height: int, quality_cfg: Dict[str, Any]) -> bool:
    min_height = optional_int(quality_cfg.get("min_height"))
    max_height = optional_int(quality_cfg.get("max_height"))
    min_exclusive = bool(quality_cfg.get("min_height_exclusive", False))
    max_exclusive = bool(quality_cfg.get("max_height_exclusive", False))

    if height <= 0:
        return False
    if min_height is not None:
        if min_exclusive and height <= min_height:
            return False
        if not min_exclusive and height < min_height:
            return False
    if max_height is not None:
        if max_exclusive and height >= max_height:
            return False
        if not max_exclusive and height > max_height:
            return False
    return True


def iter_media_files(root: Path, extensions: Iterable[str]) -> List[Path]:
    exts = {e.lower() for e in extensions}
    if not root.exists():
        return []
    return sorted(p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in exts)


def run_ffprobe(file_path: Path, ffprobe: str) -> Dict[str, Any]:
    cmd = [
        ffprobe,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(file_path),
    ]
    completed = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8-sig", errors="replace", timeout=60)
    if completed.returncode != 0:
        raise RuntimeError(completed.stderr.strip() or f"ffprobe failed with code {completed.returncode}")
    return json.loads(completed.stdout or "{}")


def analyze_file(file_path: Path, config: Dict[str, Any]) -> Dict[str, Any]:
    quality = config.get("quality", {})
    tools = config.get("tools", {})
    ffprobe = tools.get("ffprobe", "ffprobe")
    min_duration = float(quality.get("min_duration_seconds", 300))
    strict_duration = bool(quality.get("strict_greater_than_min_duration", False))
    preferred_fps = float(quality.get("preferred_fps", 25))
    fps_tolerance = float(quality.get("fps_tolerance", 1))
    require_video = bool(quality.get("require_video", True))
    require_audio = bool(quality.get("require_audio", True))

    row: Dict[str, Any] = {"file_path": str(file_path)}
    try:
        info = run_ffprobe(file_path, ffprobe)
    except Exception as exc:
        row.update({"status": "fail", "reason": f"ffprobe_error: {exc}"})
        return row

    streams = info.get("streams") or []
    video_streams = [s for s in streams if s.get("codec_type") == "video"]
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    video = video_streams[0] if video_streams else {}
    duration = 0.0
    try:
        duration = float((info.get("format") or {}).get("duration") or video.get("duration") or 0)
    except Exception:
        duration = 0.0
    width = int(video.get("width") or 0)
    height = int(video.get("height") or 0)
    fps = parse_fraction(video.get("avg_frame_rate") or video.get("r_frame_rate") or "0/0")
    has_video = bool(video_streams)
    has_audio = bool(audio_streams)

    failures: List[str] = []
    if require_video and not has_video:
        failures.append("missing_video")
    if require_audio and not has_audio:
        failures.append("missing_audio")
    if strict_duration:
        if not duration > min_duration:
            failures.append(f"duration {duration:.2f} <= {min_duration:.2f}")
    elif duration < min_duration:
        failures.append(f"duration {duration:.2f} < {min_duration:.2f}")
    if not height_passes_range(height, quality):
        failures.append(f"height {height} not in range: {height_range_label(quality)}")
    if quality.get("enforce_fps", True) and preferred_fps > 0 and fps_tolerance >= 0:
        if not fps:
            failures.append("missing_fps")
        elif abs(fps - preferred_fps) > fps_tolerance:
            failures.append(f"fps {fps:.3f} outside {preferred_fps} +/- {fps_tolerance}")

    row.update(
        {
            "status": "pass" if not failures else "fail",
            "reason": "; ".join(failures) if failures else "ok",
            "duration_seconds": f"{duration:.3f}",
            "width": width,
            "height": height,
            "fps": f"{fps:.3f}" if fps else "",
            "has_video": has_video,
            "has_audio": has_audio,
        }
    )
    return row


def write_report(path: Path, rows: List[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=REPORT_FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow({field: row.get(field, "") for field in REPORT_FIELDS})


def quality_check(config: Dict[str, Any], *, input_dir: Optional[Path] = None, dry_run: bool = False, move_rejected: bool = False, media_files: Optional[Iterable[Path]] = None) -> Path:
    download_cfg = config.get("download", {})
    quality_cfg = config.get("quality", {})
    reports_cfg = config.get("reports", {})
    root = input_dir or resolve_path(download_cfg.get("output_root", "../pipeline_output/youtube_downloads"))
    report_dir = resolve_path(reports_cfg.get("report_dir") or quality_cfg.get("report_dir", "../pipeline_output/reports/youtube"))
    report_path = report_dir / reports_cfg.get("quality_report", "quality_report.csv")
    extensions = quality_cfg.get("media_extensions", [".mp4", ".mkv", ".webm", ".mov", ".m4v"])
    # Keyword batches pass the exact files recorded by their download manifest.
    # None keeps the historical directory-scanning behavior for older callers.
    files = list(media_files) if media_files is not None else iter_media_files(root, extensions)

    print(f"[QUALITY] Input dir: {root}")
    print(f"[QUALITY] Media files: {len(files)}")
    print(f"[QUALITY] Report: {report_path}")
    if dry_run:
        print("[DRY-RUN] Would run ffprobe for media files.")
        write_report(report_path, [])
        return report_path

    rows: List[Dict[str, Any]] = []
    for idx, file_path in enumerate(files, start=1):
        print(f"[QUALITY] {idx}/{len(files)} {file_path.name}")
        row = analyze_file(file_path, config)
        rows.append(row)
        if move_rejected and row.get("status") == "fail":
            reject_dir = resolve_path(quality_cfg.get("reject_dir", "../pipeline_output/rejected/youtube"))
            target = reject_dir / file_path.name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(file_path), str(target))
            row["file_path"] = str(target)
    write_report(report_path, rows)
    passed = sum(1 for r in rows if r.get("status") == "pass")
    failed = sum(1 for r in rows if r.get("status") == "fail")
    print(f"[QUALITY] Passed: {passed}; Failed: {failed}")
    return report_path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Quality-check downloaded YouTube media files.")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG), help="Path to youtube_config.json")
    parser.add_argument("--input-dir", help="Override download.output_root")
    parser.add_argument("--dry-run", action="store_true", help="Do not run ffprobe; only list intended work")
    parser.add_argument("--move-rejected", action="store_true", help="Move failed media files to quality.reject_dir")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    config = load_config(resolve_path(args.config, Path.cwd()))
    input_dir = resolve_path(args.input_dir, Path.cwd()) if args.input_dir else None
    quality_check(config, input_dir=input_dir, dry_run=args.dry_run, move_rejected=args.move_rejected)


if __name__ == "__main__":
    main()
