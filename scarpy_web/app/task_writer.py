"""Stage 3: write isolated batch files and an execution plan."""
from __future__ import annotations

import csv
import datetime
import json
import re
import subprocess
from pathlib import Path

from executor import AGENT_DIR, bilibili_commands, sha256_of, wangpan_command, youtube_command

ALL_COLUMNS = ["task_id", "original_url", "resolved_url", "platform", "source_type", "detect_method", "confidence", "title", "recommended_script", "status", "note"]
INVALID_CHARS = re.compile(r'[\\/:*?"<>|\s]+')
URL_RE = re.compile(r"https?://[^\s\"'<>，。；]+")


def sanitize_title(title: str) -> str:
    title = INVALID_CHARS.sub("_", title).strip("_")
    return re.sub(r"(?i)filter", "", title) or "untitled"


def derive_bilibili_title(url: str, given_title: str | None, seq: int) -> str:
    if given_title:
        return sanitize_title(given_title)
    match = re.search(r"(?:/video/|/)(BV[0-9A-Za-z]{10,12})", url)
    if match:
        return f"bili_{match.group(1)}"
    match = re.search(r"/list/(\d+)", url)
    return f"bili_list_{match.group(1)}" if match else f"bili_{seq:03d}"


def unique_title(base: str, used: set[str]) -> str:
    title, number = base, 2
    while title in used:
        title, number = f"{base}_{number}", number + 1
    used.add(title)
    return title


def write_csv(path: Path, columns: list[str], rows: list[dict]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)


def build_tasks(detections: list[dict]) -> tuple[list[dict], list[dict], list[dict], list[dict]]:
    all_rows: list[dict] = []
    youtube_rows: list[dict] = []
    bilibili_rows: list[dict] = []
    unknown_rows: list[dict] = []
    used_titles: set[str] = set()
    for seq, det in enumerate(detections, 1):
        platform = det.get("platform")
        source_type = det.get("source_type", "unknown")
        supported = platform in ("youtube", "bilibili") and source_type in ("video", "list")
        row = {"task_id": f"task_{seq:06d}", "original_url": det["original_url"], "resolved_url": det.get("resolved_url", det["original_url"]), "platform": platform or "unknown", "source_type": source_type, "detect_method": det.get("detect_method", "none"), "confidence": det.get("confidence", "high" if det.get("detect_method") == "rule" else "medium"), "title": "", "recommended_script": "", "status": "pending" if supported else "manual_review", "note": det.get("note", "")}
        if platform == "youtube" and supported:
            row["recommended_script"] = "platforms/youtube/run_youtube_pipeline.py --skip-discover --input-csv"
            youtube_rows.append({"title": det.get("title") or "", "link": det["original_url"]})
        elif platform == "bilibili" and supported:
            title = unique_title(derive_bilibili_title(row["resolved_url"], det.get("title"), seq), used_titles)
            row["title"] = title
            row["recommended_script"] = "platforms/bilibili/main_task.py -> bilibili_download.py -> bilibili_quality_check.py"
            bilibili_rows.append({"title": title, "url": det["original_url"]})
        else:
            if platform in ("youtube", "bilibili") and not supported:
                row["status"] = "unsupported"
                row["note"] = row["note"] or "This URL type is not supported by the batch downloader."
            elif det.get("llm_reason"):
                row["note"] = f"LLM: {det['llm_reason']}"
            row["recommended_script"] = "manual_review"
            unknown_rows.append(row)
        all_rows.append(row)
    return all_rows, youtube_rows, bilibili_rows, unknown_rows


def add_wangpan_rows(all_rows: list[dict], blocks: list[str]) -> None:
    start = len(all_rows) + 1
    for offset, block in enumerate(blocks):
        url = URL_RE.search(block)
        source_url = url.group(0).rstrip(",;)，。；") if url else "(aria2c command)"
        all_rows.append({"task_id": f"task_{start + offset:06d}", "original_url": source_url, "resolved_url": source_url, "platform": "wangpan", "source_type": "aria2c", "detect_method": "command", "confidence": "high", "title": f"wangpan_{offset + 1:03d}", "recommended_script": "platforms/wangpan/quark_aria2_batch.py", "status": "pending", "note": "Raw aria2c command is preserved in wangpan_tasks.txt; cookies are not stored in this CSV."})


def render_execution_plan(batch_dir: Path, bilibili_cfg: Path, stats: dict, all_rows: list[dict], agent_cfg: dict) -> str:
    lines = ["# Execution Plan", "", f"- Batch: `{batch_dir}`", f"- Generated: {datetime.datetime.now():%Y-%m-%d %H:%M:%S}", "", "## Summary", "", f"- Total tasks: {stats['total']}", f"- YouTube: {stats['youtube']}", f"- Bilibili: {stats['bilibili']}", f"- Netdisk (aria2c): {stats['wangpan']}", f"- Unknown/unsupported: {stats['unknown']}", "", "## Commands", ""]
    if stats["bilibili"]:
        lines.extend(["### Bilibili", ""])
        for name, command in bilibili_commands(batch_dir, bilibili_cfg).items():
            lines.extend([f"**{name}**", "```", subprocess.list2cmdline(command), "```"])
    if stats["youtube"]:
        lines.extend(["### YouTube", "", "```", subprocess.list2cmdline(youtube_command(batch_dir, batch_dir / "youtube_config_batch.json")), "```", ""])
    if stats["wangpan"]:
        lines.extend(["### Netdisk", "", "```", subprocess.list2cmdline(wangpan_command(batch_dir, agent_cfg)), "```", "", "The raw command file may contain cookies. Do not commit or share `wangpan_tasks.txt`.", ""])
    if not any((stats["bilibili"], stats["youtube"], stats["wangpan"])):
        lines.extend(["No runnable tasks. Review unknown_tasks.csv.", ""])
    return "\n".join(lines)


def write_batch(detections: list[dict], input_path: Path, agent_cfg: dict, wangpan_blocks: list[str] | None = None) -> Path:
    paths_cfg = agent_cfg["paths"]
    batches_root = (AGENT_DIR / paths_cfg["batches_root"]).resolve()
    batches_root.mkdir(parents=True, exist_ok=True)
    batch_dir = batches_root / f"batch_{datetime.datetime.now():%Y%m%d_%H%M%S}"
    batch_dir.mkdir()
    wangpan_blocks = wangpan_blocks or []
    all_rows, youtube_rows, bilibili_rows, unknown_rows = build_tasks(detections)
    add_wangpan_rows(all_rows, wangpan_blocks)
    stats = {"total": len(all_rows), "youtube": len(youtube_rows), "bilibili": len(bilibili_rows), "wangpan": len(wangpan_blocks), "unknown": len(unknown_rows)}
    write_csv(batch_dir / "all_tasks.csv", ALL_COLUMNS, all_rows)
    write_csv(batch_dir / "youtube_tasks.csv", ["title", "link"], youtube_rows)
    write_csv(batch_dir / "bilibili_tasks.csv", ["title", "url"], bilibili_rows)
    write_csv(batch_dir / "unknown_tasks.csv", ALL_COLUMNS, unknown_rows)
    (batch_dir / "wangpan_tasks.txt").write_text("\n\n".join(wangpan_blocks) + ("\n" if wangpan_blocks else ""), encoding="utf-8")
    bilibili_cfg = (AGENT_DIR / paths_cfg["bilibili_config"]).resolve()
    (batch_dir / "execution_plan.md").write_text(render_execution_plan(batch_dir, bilibili_cfg, stats, all_rows, agent_cfg), encoding="utf-8")
    input_path = Path(input_path).resolve()
    meta = {"input_path": str(input_path), "input_sha256": sha256_of(input_path) if input_path.exists() else None, "generated_at": f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S}", "stats": stats, "files": sorted(path.name for path in batch_dir.iterdir())}
    (batch_dir / "run_meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    pointer = (AGENT_DIR / paths_cfg["last_batch_pointer"]).resolve()
    pointer.parent.mkdir(parents=True, exist_ok=True)
    pointer.write_text(str(batch_dir), encoding="utf-8")
    return batch_dir
