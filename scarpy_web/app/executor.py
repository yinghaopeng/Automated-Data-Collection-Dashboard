"""Stage 4: execute the isolated Bilibili, YouTube, and netdisk batches."""
from __future__ import annotations

import csv
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
import glob
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse

AGENT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = AGENT_DIR
PLATFORMS_DIR = PROJECT_ROOT / "platforms"
BILIBILI_DIR = PLATFORMS_DIR / "bilibili"
YOUTUBE_DIR = PLATFORMS_DIR / "youtube"
WANGPAN_DIR = PLATFORMS_DIR / "wangpan"


def load_json(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def sha256_of(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def count_data_rows(csv_path: Path) -> int:
    if not csv_path.exists():
        return 0
    with csv_path.open(encoding="utf-8-sig", newline="") as fh:
        return max(0, len(list(csv.reader(fh))) - 1)


def count_wangpan_tasks(path: Path) -> int:
    if not path.exists():
        return 0
    return sum(1 for line in path.read_text(encoding="utf-8", errors="replace").splitlines()
               if line.strip().startswith("aria2c"))


def bilibili_commands(batch_dir: Path, bilibili_cfg: Path) -> dict[str, list[str]]:
    cfg, py = str(bilibili_cfg), sys.executable
    return {
        "discover": [py, str(BILIBILI_DIR / "main_task.py"), "--config", cfg, "--input", str(batch_dir / "bilibili_tasks.csv"), "--output-dir", str(batch_dir / "bilibili_discovered")],
        "download": [py, str(BILIBILI_DIR / "bilibili_download.py"), "--config", cfg, "--csv", str(batch_dir / "bilibili_discovered" / "*.csv"), "--output-root", str(batch_dir / "bilibili_downloads")],
        "quality": [py, str(BILIBILI_DIR / "bilibili_quality_check.py"), "--config", cfg, "--input-root", str(batch_dir / "bilibili_downloads")],
    }


def prepare_youtube_config(batch_dir: Path, youtube_cfg: Path) -> Path:
    cfg = load_json(youtube_cfg)
    cfg.setdefault("download", {})["archive_file"] = str(batch_dir / "youtube_archive.txt")
    cfg["download"]["output_root"] = str(batch_dir / "youtube_downloads")
    out = batch_dir / "youtube_config_batch.json"
    out.write_text(json.dumps(cfg, ensure_ascii=False, indent=4), encoding="utf-8")
    return out


def youtube_command(batch_dir: Path, youtube_cfg_copy: Path) -> list[str]:
    return [sys.executable, str(YOUTUBE_DIR / "run_youtube_pipeline.py"), "--skip-discover", "--input-csv", str(batch_dir / "youtube_tasks.csv"), "--output-dir", str(batch_dir / "youtube_downloads"), "--config", str(youtube_cfg_copy)]


def wangpan_command(batch_dir: Path, agent_cfg: dict) -> list[str]:
    cfg = agent_cfg.get("wangpan", {})
    script = (AGENT_DIR / cfg.get("script", "../platforms/wangpan/quark_aria2_batch.py")).resolve()
    command = [sys.executable, str(script), "--input", str(batch_dir / "wangpan_tasks.txt"), "--dir", str(batch_dir / "wangpan_downloads"), "--connections", str(cfg.get("connections", 4)), "--jobs", str(cfg.get("jobs", 1)), "--min-split-size", str(cfg.get("min_split_size", "1M")), "--aria2c", str(cfg.get("aria2c", "aria2c"))]
    if cfg.get("user_agent"):
        command.extend(["--user-agent", str(cfg["user_agent"])])
    if cfg.get("referer"):
        command.extend(["--referer", str(cfg["referer"])])
    return command


def precheck(
    bilibili_cfg: Path,
    youtube_cfg: Path,
    agent_cfg: dict,
    needs_bilibili: bool,
    needs_youtube: bool,
    needs_wangpan: bool,
    dry_run: bool = False,
) -> list[str]:
    issues: list[str] = []
    if needs_bilibili:
        try:
            bili = load_json(bilibili_cfg)
            if not dry_run:
                bbdown = bili.get("download", {}).get("bbdown", "")
                if bbdown and not (Path(bbdown).expanduser().exists() or shutil.which(bbdown)):
                    issues.append(f"BBDown not found: {bbdown}")
                ffprobe = bili.get("tools", {}).get("ffprobe", "ffprobe")
                if ffprobe and not (Path(ffprobe).expanduser().exists() or shutil.which(ffprobe)):
                    issues.append(f"ffprobe unavailable: {ffprobe}")
        except (OSError, json.JSONDecodeError) as exc:
            issues.append(f"Cannot read Bilibili config: {exc}")
    if needs_youtube:
        try:
            dl = load_json(youtube_cfg).get("download", {})
            if not dry_run and dl.get("use_proxy"):
                proxy = urlparse(dl.get("proxy", ""))
                with socket.create_connection((proxy.hostname or "127.0.0.1", proxy.port or 7892), timeout=5):
                    pass
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            issues.append(f"YouTube proxy/config check failed: {exc}")
    if needs_wangpan:
        script = (AGENT_DIR / agent_cfg.get("wangpan", {}).get("script", "../platforms/wangpan/quark_aria2_batch.py")).resolve()
        if not dry_run and not script.is_file():
            issues.append(f"Netdisk downloader script not found: {script}")
    return issues


def archive_youtube_reports(youtube_cfg: Path, batch_dir: Path) -> None:
    try:
        report_dir = (youtube_cfg.parent / load_json(youtube_cfg).get("reports", {}).get("report_dir", "")).resolve()
    except (OSError, json.JSONDecodeError):
        return
    for name in ("screening_report.csv", "quality_report.csv"):
        source = report_dir / name
        if source.exists():
            shutil.copy2(source, batch_dir / f"youtube_{name}")


def verify_batch_input(batch_dir: Path) -> str | None:
    meta_path = batch_dir / "run_meta.json"
    if not meta_path.exists():
        return "Batch is missing run_meta.json"
    meta = load_json(meta_path)
    input_path, expected = Path(meta.get("input_path", "")), meta.get("input_sha256")
    if not input_path.exists():
        return f"Original input no longer exists: {input_path}; executing the batch artifacts."
    if expected and sha256_of(input_path) != expected:
        return f"Input changed since classification: {input_path}. Re-run --input first."
    return None


def run_command(
    cmd: list[str],
    dry_run: bool,
    cwd: Path | None = None,
    allow_failure: bool = False,
    log_path: Path | None = None,
) -> int:
    """Run a command and optionally append its output to a platform log."""
    command_text = subprocess.list2cmdline(cmd)
    started_at = datetime.now().astimezone().isoformat(timespec="seconds")
    print("\n" + "=" * 78)
    print(f"[EXECUTOR] {command_text}")
    print("=" * 78)

    log_file = None
    if log_path:
        log_path = Path(log_path)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_file = log_path.open("a", encoding="utf-8")
        log_file.write("\n" + "=" * 78 + "\n")
        log_file.write(f"[START {started_at}] {command_text}\n")
        log_file.write("=" * 78 + "\n")
        log_file.flush()

    if dry_run:
        if log_file:
            log_file.write("[DRY-RUN] Command was not started.\n")
            log_file.write(f"[END {datetime.now().astimezone().isoformat(timespec='seconds')}] exit_code=0\n")
            log_file.close()
        return 0

    try:
        completed = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            stdout=log_file if log_file else None,
            stderr=subprocess.STDOUT if log_file else None,
        )
    except OSError as exc:
        if log_file:
            log_file.write(f"[ERROR] Could not start command: {exc}\n")
            log_file.write(f"[END {datetime.now().astimezone().isoformat(timespec='seconds')}] exit_code=1\n")
            log_file.close()
        raise

    if completed.returncode != 0:
        print(f"{'[WARN]' if allow_failure else '[ERROR]'} stage exit code: {completed.returncode}")
    if log_file:
        log_file.write(f"[END {datetime.now().astimezone().isoformat(timespec='seconds')}] exit_code={completed.returncode}\n")
        log_file.close()
    return completed.returncode


def run_bilibili_stage(batch_dir: Path, bilibili_cfg: Path, dry_run: bool) -> dict[str, int]:
    """Run Bilibili's dependent stages in order within its own worker."""
    commands = bilibili_commands(batch_dir, bilibili_cfg)
    log_path = batch_dir / "logs" / "bilibili.log"
    result: dict[str, int] = {}
    if dry_run:
        for name, command in commands.items():
            result[f"bilibili_{name}_dry"] = run_command(command, True, log_path=log_path)
        return result

    result["bilibili_discover"] = run_command(commands["discover"], False, allow_failure=True, log_path=log_path)
    if glob.glob(str(batch_dir / "bilibili_discovered" / "*.csv")):
        result["bilibili_download"] = run_command(commands["download"], False, allow_failure=True, log_path=log_path)
        result["bilibili_quality"] = run_command(commands["quality"], False, allow_failure=True, log_path=log_path)
    else:
        print("[WARN] Bilibili discovery produced no CSV; skipping download and quality.")
        result["bilibili_download"] = -1
    return result


def run_youtube_stage(batch_dir: Path, youtube_cfg: Path, dry_run: bool) -> dict[str, int]:
    """Prepare and run the independent YouTube stage."""
    cfg_copy = batch_dir / "youtube_config_batch.json" if dry_run else prepare_youtube_config(batch_dir, youtube_cfg)
    result = {"youtube": run_command(youtube_command(batch_dir, cfg_copy), dry_run, cwd=YOUTUBE_DIR, log_path=batch_dir / "logs" / "youtube.log")}
    if not dry_run:
        archive_youtube_reports(youtube_cfg, batch_dir)
    return result


def run_wangpan_stage(batch_dir: Path, agent_cfg: dict, dry_run: bool) -> dict[str, int]:
    """Run the independent aria2c/netdisk stage."""
    command = wangpan_command(batch_dir, agent_cfg)
    if dry_run:
        command.append("--dry-run")
    return {"wangpan": run_command(command, False, cwd=WANGPAN_DIR, log_path=batch_dir / "logs" / "wangpan.log")}


def execute_batch(batch_dir: Path, agent_cfg: dict, dry_run: bool = False) -> int:
    batch_dir = Path(batch_dir).resolve()
    paths_cfg = agent_cfg["paths"]
    bilibili_cfg = (AGENT_DIR / paths_cfg["bilibili_config"]).resolve()
    youtube_cfg = (AGENT_DIR / paths_cfg["youtube_config"]).resolve()
    needs_bilibili = count_data_rows(batch_dir / "bilibili_tasks.csv") > 0
    needs_youtube = count_data_rows(batch_dir / "youtube_tasks.csv") > 0
    needs_wangpan = count_wangpan_tasks(batch_dir / "wangpan_tasks.txt") > 0
    warning = verify_batch_input(batch_dir)
    if warning:
        print(f"[WARN] {warning}")
        if "changed since classification" in warning:
            return 2
    issues = precheck(bilibili_cfg, youtube_cfg, agent_cfg, needs_bilibili, needs_youtube, needs_wangpan, dry_run=dry_run)
    if issues:
        for issue in issues:
            print(f"[FAIL-PRECHECK] {issue}")
        return 3
    print("[OK] Precheck passed")
    result: dict[str, int] = {}

    jobs = {}
    if needs_bilibili:
        jobs["bilibili"] = lambda: run_bilibili_stage(batch_dir, bilibili_cfg, dry_run)
    else:
        print("[INFO] No Bilibili tasks")
    if needs_youtube:
        jobs["youtube"] = lambda: run_youtube_stage(batch_dir, youtube_cfg, dry_run)
    else:
        print("[INFO] No YouTube tasks")
    if needs_wangpan:
        jobs["wangpan"] = lambda: run_wangpan_stage(batch_dir, agent_cfg, dry_run)
    else:
        print("[INFO] No netdisk tasks")

    # Platforms are independent, but each platform's internal stages remain ordered.
    if jobs:
        with ThreadPoolExecutor(max_workers=len(jobs), thread_name_prefix="platform") as pool:
            futures = {pool.submit(job): name for name, job in jobs.items()}
            for future in as_completed(futures):
                platform = futures[future]
                try:
                    result.update(future.result())
                except Exception as exc:
                    print(f"[ERROR] {platform} stage crashed: {exc}")
                    result[platform] = 1
    (batch_dir / "execution_result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    failed = {name: code for name, code in result.items() if code not in (0, -1)}
    if failed:
        print(f"\n[EXECUTOR] Finished with failed stages: {failed}")
        return 1
    print("\n[EXECUTOR] All stages finished")
    return 0
