"""Directory and report contract shared by keyword batches on both platforms."""
from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
from typing import Any


STAGE_NAMES = ("search", "precheck", "download", "quality")


def prepare_batch_dir(batch_dir: str | Path | None, batch_root: str | Path) -> Path:
    """Use an exact empty directory, or create a timestamped standalone batch."""
    if batch_dir is None:
        path = Path(batch_root).expanduser().resolve() / datetime.now().strftime("batch_%Y%m%d_%H%M%S_%f")
        path.mkdir(parents=True, exist_ok=False)
        return path

    path = Path(batch_dir).expanduser().resolve()
    if path.exists():
        if not path.is_dir() or any(path.iterdir()):
            raise ValueError(f"--batch-dir must be absent or an empty directory: {path}")
    else:
        path.mkdir(parents=True)
    return path


def write_json_atomic(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def _artifact(batch: Path, value: str | Path | None) -> str | None:
    if not value:
        return None
    path = Path(value).resolve()
    if not path.is_file() or not path.is_relative_to(batch):
        return None
    return path.relative_to(batch).as_posix()


def _stage(state: str = "pending", counts: dict[str, int] | None = None,
           artifacts: dict[str, str | None] | None = None, error: str | None = None) -> dict[str, Any]:
    result: dict[str, Any] = {"status": state, "counts": counts or {},
                              "artifacts": {key: value for key, value in (artifacts or {}).items() if value}}
    if error:
        result["error"] = error
    return result


def build_platform_report(platform: str, batch_dir: Path, native: dict[str, Any],
                          *, check_only: bool = False, quality_enabled: bool = True) -> dict[str, Any]:
    """Normalize the current platform report without guessing missing artifacts or counts."""
    batch = batch_dir.resolve()
    stages = {name: _stage() for name in STAGE_NAMES}
    status = native["status"]
    recorded = native.get("stages", {})
    if platform == "bilibili":
        if "search" in recorded:
            stages["search"] = _stage(
                "failed" if (recorded["search"] or status == "search_failed" or
                             (status == "failed" and "candidate_count" not in native)) else "completed",
                native.get("search_counts", {"candidates": native["candidate_count"]} if "candidate_count" in native else {}),
                {"csv": _artifact(batch, native.get("search_csv")),
                 "manifest": _artifact(batch, batch / "search_manifest.json")},
            )
        if "precheck" in recorded:
            counts = native.get("filter_counts", {})
            stages["precheck"] = _stage(
                "failed" if (status == "check_failed" or
                             (status == "failed" and not counts)) else "completed",
                {"checked": counts.get("checked", 0), "passed": counts.get("passed", 0),
                 "excluded": counts.get("rejected", 0) + counts.get("errors", 0),
                 "errors": counts.get("errors", 0)} if counts else {},
                {"passed_csv": _artifact(batch, native.get("passed_csv")),
                 "excluded_csv": _artifact(batch, native.get("excluded_csv")),
                 "manifest": _artifact(batch, batch / "precheck_manifest.json")},
            )
        if "download" in recorded:
            counts = native.get("download_counts", {})
            stages["download"] = _stage(
                "failed" if recorded["download"] and not counts else "completed",
                {"attempted": sum(counts.get(key, 0) for key in ("downloaded", "skipped", "failed")),
                 "downloaded": counts.get("downloaded", 0), "skipped": counts.get("skipped", 0),
                 "failed": counts.get("failed", 0)} if counts else {},
                {"results_json": _artifact(batch, batch / "download_results.json")},
            )
        if "quality" in recorded:
            quality = native.get("quality_result", {})
            counts = quality.get("counts", {})
            stages["quality"] = _stage("failed" if recorded["quality"] or counts.get("failed") or quality.get("error") else "completed",
                                       counts, {"report_csv": _artifact(batch, quality.get("report_csv"))})
    elif platform == "youtube":
        if "search" in recorded:
            search = recorded["search"]
            stages["search"] = _stage(
                "failed" if status == "search_failed" else "completed",
                {key: search[key] for key in ("raw_results", "candidates", "filtered", "failed_queries") if key in search},
                {"csv": _artifact(batch, search.get("csv")),
                 "filter_report_csv": _artifact(batch, search.get("filter_report_csv"))},
            )
        if "precheck" in recorded:
            precheck = recorded["precheck"]
            stages["precheck"] = _stage(
                "completed", precheck.get("counts", {}),
                {"passed_csv": _artifact(batch, precheck.get("passed_csv")),
                 "excluded_csv": _artifact(batch, precheck.get("excluded_csv"))},
            )
        if "download" in recorded:
            download = recorded["download"]
            stages["download"] = _stage(
                "completed", download.get("counts", {}),
                {"results_csv": _artifact(batch, download.get("report_csv"))},
            )
        if "quality" in recorded:
            quality = recorded["quality"]
            stages["quality"] = _stage(
                "completed", quality.get("counts", {}),
                {"report_csv": _artifact(batch, quality.get("report_csv"))},
            )
    else:
        raise ValueError(f"Unknown platform: {platform}")

    active = native.get("active_stage")
    if active in stages and stages[active]["status"] == "pending":
        stages[active] = _stage(
            "failed" if status in ("failed", "interrupted") else "running",
            error=native.get("error") if status == "failed" else None)
    if check_only:
        for name in ("download", "quality"):
            if stages[name]["status"] == "pending":
                stages[name]["status"] = "skipped"
    if status in ("no_candidates", "no_downloads"):
        for name in STAGE_NAMES:
            if stages[name]["status"] == "pending":
                stages[name]["status"] = "skipped"
    elif not quality_enabled and stages["quality"]["status"] == "pending":
        stages["quality"]["status"] = "skipped"

    result = {
        "schema_version": 1, "platform": platform, "status": status,
        "keywords": native.get("keywords", []), "batch_dir": str(batch),
        "artifact_base": "batch_dir", "started_at": native.get("started_at"),
        "finished_at": native.get("finished_at"), "stages": stages,
        "native_report": _artifact(batch, batch / "run_report.json"),
    }
    if native.get("error"):
        result["error"] = native["error"]
    return result
