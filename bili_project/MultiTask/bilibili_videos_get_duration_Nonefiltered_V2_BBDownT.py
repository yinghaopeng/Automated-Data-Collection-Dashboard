#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
功能（在原脚本基础上做最小改动）：
1. 逐个读取 CSV 的 URL 列；
2. 先用 BBDownT URL --only-show-info 获取视频时长与可用清晰度；
3. 仅当总时长严格超过 7 分钟时才下载；
4. 清晰度优先级：720P 高清 -> 1080P 高清 -> 1080P 高码率；
5. 编码优先 AVC(H.264)，其次 HEVC；
6. 下载命令保持原脚本的关键顺序：BBDownT URL [其他参数]。

说明：
- 本脚本不直接调用 ffmpeg，也不添加归档、封面/字幕跳过等额外参数。
- BBDownT 若需要混流，会调用配置的 ffmpeg；这与时长筛选无关。
"""

import os
import re
import selectors
import shutil
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import pandas as pd


# ================= 配置区域 =================

# 1. BBDownT 可执行文件的绝对路径
_RELEASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
BBDOWN_PATH = os.path.join(_RELEASE, "runtime", "bbdown", "BBDownT_linux-x64")

FFMPEG_PATH = os.path.join(_RELEASE, "runtime", "bili-media", "bin", "ffmpeg")

# 2. 在这里管理 CSV 文件列表
CSV_FILES = []

# 3. 只下载严格超过 10 分钟的视频。单位：秒
MIN_DURATION_SECONDS = 10 * 60

# 4. 下载并发。先用 1 排查卡住原因；网络稳定后可改回 2 或 3。
MAX_WORKERS = 1

# 5. 信息解析与下载失败重试次数
INFO_RETRY_TIMES = 2
DOWNLOAD_RETRY_TIMES = 4
RETRY_WAIT_SECONDS = 5

# 单个 BBDownT 下载任务最长允许运行时间。超过后会终止并重试。
DOWNLOAD_TIMEOUT_SECONDS = 30 * 60

# 如果 BBDownT 长时间没有任何输出，认为卡住并跳过。
# 1080P 大文件在 CDN 限速时静默期较长，放宽到 10 分钟避免误杀。
NO_OUTPUT_STALL_SECONDS = 10 * 60

# 如果 BBDownT 输出中的下载百分比长时间不变化，认为卡住并跳过。
PROGRESS_STALL_SECONDS = 5 * 60

# 下载卡住或失败的问题 URL 报告文件。
PROBLEM_DOWNLOAD_REPORT = "bbdownt_problem_downloads.log"

# 6. 画质优先级：1080P 高清优先，其次 720P，最后 1080P 高码率。
#    不会选择 2K、4K 或 8K。
QUALITY_PRIORITY = [
    "1080P 高清",
    "720P 高清",
    "1080P 高码率",
]

# 7. 稳定性优先：视频优先 AVC(H.264)，其次 HEVC；音频优先 M4A。
#    BBDownT 的 -e 同时管理视频和音频编码，因此这里也列出音频编码。
ENCODING_PRIORITY = "avc,hevc,m4a,flac,eac3"

# =================================================

PRINT_LOCK = threading.Lock()
REPORT_LOCK = threading.Lock()

# 示例：P1: [31731355292] [[EP18] 大模型和游戏] [01h45m27s]
DURATION_RE = re.compile(
    r"\bP\d+:.*?\[(?P<duration>(?:\d+h)?(?:\d+m)?\d+s)\]",
    re.IGNORECASE,
)

# 示例：0. [720P 高清] [1280x720] [AVC] [30.000] [202 kbps] [~156.01 MB]
STREAM_RE = re.compile(
    r"^\s*\d+\.\s+\[(?P<quality>[^\]]+)\]\s+\[\d+x\d+\]\s+\[(?P<codec>[^\]]+)\]",
    re.MULTILINE | re.IGNORECASE,
)

# 示例：- 开始解析P1: 116790344621612... (1 of 1)
# BBDownT 下载时用这个 avid 作为中间文件目录名。
AVID_RE = re.compile(r"开始解析P1[:：]\s*(\d+)", re.IGNORECASE)

PROGRESS_RE = re.compile(r"(?P<percent>\d{1,3})%")


def safe_print(message):
    """避免多线程下载时终端日志混在同一行。"""
    with PRINT_LOCK:
        print(message, flush=True)


def get_folder_name(file_name):
    """从输入文件名提取输出子目录名。"""
    name_without_ext = os.path.splitext(os.path.basename(file_name))[0]
    prefix = "bilibili_video_"
    if prefix in name_without_ext:
        return name_without_ext.split(prefix, 1)[1]
    return name_without_ext


def read_csv_safely(file_path):
    """兼容 UTF-8/UTF-8-SIG/GBK 等常见 CSV 编码。"""
    last_error = None
    for encoding in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
        try:
            return pd.read_csv(file_path, encoding=encoding)
        except Exception as exc:
            last_error = exc
    raise RuntimeError(f"无法读取 CSV：{last_error}")


def get_urls_from_csv(file_path):
    """自动找到列名中含 url 或 链接 的列，并去重。"""
    try:
        df = read_csv_safely(file_path)
    except Exception as exc:
        safe_print(f"[读取失败] {file_path}: {exc}")
        return []

    target_col = next(
        (col for col in df.columns if "url" in str(col).lower() or "链接" in str(col)),
        None,
    )
    if target_col is None:
        safe_print(f"[跳过 CSV] {file_path}: 未找到 url/链接 列。")
        return []

    urls = []
    seen = set()
    for value in df[target_col].dropna().tolist():
        url = str(value).strip()
        if not url or url.lower() == "nan" or url in seen:
            continue
        seen.add(url)
        urls.append(url)
    return urls


def duration_to_seconds(duration_text):
    """将 01h45m27s、07m03s、55s 转换为秒。"""
    hours = re.search(r"(\d+)h", duration_text)
    minutes = re.search(r"(\d+)m", duration_text)
    seconds = re.search(r"(\d+)s", duration_text)
    return (
        (int(hours.group(1)) if hours else 0) * 3600
        + (int(minutes.group(1)) if minutes else 0) * 60
        + (int(seconds.group(1)) if seconds else 0)
    )


def format_hms(total_seconds):
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def compact_tail(text, lines=8):
    """把 BBDownT 末尾错误压缩成一行，便于终端查看。"""
    nonempty = [line.strip() for line in text.splitlines() if line.strip()]
    return " | ".join(nonempty[-lines:])


def run_info(url):
    """仅解析信息，不下载。成功时返回 (True, 完整输出)。"""
    # 使用 BBDownT 2.0.4 已验证的调用顺序：BBDownT URL --only-show-info
    command = [
        BBDOWN_PATH,
        url,
        "--only-show-info",
        "--ffmpeg-path",
        FFMPEG_PATH,
    ]
    last_error = ""

    for attempt in range(1, INFO_RETRY_TIMES + 1):
        try:
            result = subprocess.run(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=120,
            )
        except subprocess.TimeoutExpired:
            last_error = "BBDownT --only-show-info 超时（超过 120 秒）"
        except Exception as exc:
            last_error = str(exc)
        else:
            if result.returncode == 0:
                return True, result.stdout
            last_error = f"返回码 {result.returncode}: {compact_tail(result.stdout)}"

        if attempt < INFO_RETRY_TIMES:
            safe_print(f"[信息重试 {attempt}/{INFO_RETRY_TIMES}] {url}")
            time.sleep(RETRY_WAIT_SECONDS)

    return False, last_error


def parse_total_duration(info_text):
    """
    普通单 P 视频只匹配到一个时长；多 P 视频则相加，
    与 BBDownT 默认下载 ALL 分 P 的行为一致。
    """
    durations = DURATION_RE.findall(info_text)
    if not durations:
        return None
    return sum(duration_to_seconds(item) for item in durations)


def choose_quality(info_text):
    """从实际可用视频流里严格选择 720P -> 1080P。"""
    available = []
    for match in STREAM_RE.finditer(info_text):
        quality = match.group("quality").strip()
        if quality not in available:
            available.append(quality)

    for preferred in QUALITY_PRIORITY:
        if preferred in available:
            return preferred

    return None


def inspect_url(url):
    """返回 (duration_seconds, selected_quality, avid, error_message)。"""
    ok, output_or_error = run_info(url)
    if not ok:
        return None, None, None, output_or_error

    duration_seconds = parse_total_duration(output_or_error)
    if duration_seconds is None:
        return None, None, None, "未能从 BBDownT --only-show-info 输出解析出视频时长。"

    quality = choose_quality(output_or_error)
    avid_match = AVID_RE.search(output_or_error)
    avid = avid_match.group(1) if avid_match else None
    return duration_seconds, quality, avid, ""


def build_download_command(url, save_dir, selected_quality):
    """
    最关键：URL 必须紧跟在 BBDownT 后面。
    使用完整参数名和“--参数=值”形式，避免 BBDownT/System.CommandLine
    把逗号分隔的编码优先级误判为独立参数：
        BBDownT URL --work-dir 目录 --dfn-priority=清晰度
        --encoding-priority=avc,hevc,m4a,flac,eac3
    """
    return [
        BBDOWN_PATH,
        url,                    # URL 放在此处，不能追加到所有参数的末尾
        "--work-dir",
        save_dir,
        "--skip-ai",
        f"--dfn-priority={selected_quality}",
        f"--encoding-priority={ENCODING_PRIORITY}",
        "--ffmpeg-path",
        FFMPEG_PATH,
    ]


def kill_process_group(process):
    """终止 BBDownT 及其拉起的子进程。"""
    try:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=10)
    except Exception:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except Exception:
            pass


def write_problem_report(url, reason, selected_quality, duration_seconds):
    """把有问题的视频记录到文件，便于后续排查或重跑。"""
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    line = (
        f"[{timestamp}] {reason} | {url} | "
        f"时长={format_hms(duration_seconds)} | 画质={selected_quality}\n"
    )
    with REPORT_LOCK:
        with open(PROBLEM_DOWNLOAD_REPORT, "a", encoding="utf-8") as file_obj:
            file_obj.write(line)


def run_download_with_monitor(command):
    """运行 BBDownT；发现无输出、进度不变或总超时后终止并返回卡住原因。"""
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
        bufsize=0,
    )
    selector = selectors.DefaultSelector()
    selector.register(process.stdout, selectors.EVENT_READ)

    start_time = time.monotonic()
    last_output_time = start_time
    last_progress_time = start_time
    last_percent = None
    progress_buffer = ""

    try:
        while True:
            now = time.monotonic()
            returncode = process.poll()
            if returncode is not None:
                for key, _ in selector.select(timeout=0):
                    chunk = os.read(key.fd, 4096)
                    if chunk:
                        sys.stdout.buffer.write(chunk)
                        sys.stdout.buffer.flush()
                return returncode, "", False

            if now - start_time > DOWNLOAD_TIMEOUT_SECONDS:
                kill_process_group(process)
                return None, f"BBDownT 下载总超时（超过 {DOWNLOAD_TIMEOUT_SECONDS} 秒）", True

            if now - last_output_time > NO_OUTPUT_STALL_SECONDS:
                kill_process_group(process)
                return None, f"BBDownT 长时间无输出（超过 {NO_OUTPUT_STALL_SECONDS} 秒）", True

            if last_percent is not None and now - last_progress_time > PROGRESS_STALL_SECONDS:
                kill_process_group(process)
                return (
                    None,
                    f"BBDownT 下载进度长时间停在 {last_percent}%"
                    f"（超过 {PROGRESS_STALL_SECONDS} 秒）",
                    True,
                )

            for key, _ in selector.select(timeout=1):
                chunk = os.read(key.fd, 4096)
                if not chunk:
                    continue

                sys.stdout.buffer.write(chunk)
                sys.stdout.buffer.flush()

                now = time.monotonic()
                last_output_time = now
                text = chunk.decode("utf-8", errors="replace")
                progress_buffer = (progress_buffer + text)[-2000:]

                matches = list(PROGRESS_RE.finditer(progress_buffer))
                if matches:
                    percent = int(matches[-1].group("percent"))
                    if 0 <= percent <= 100 and percent != last_percent:
                        last_percent = percent
                        last_progress_time = now
    finally:
        try:
            selector.unregister(process.stdout)
        except Exception:
            pass
        selector.close()
        if process.stdout:
            process.stdout.close()


def download_task(task):
    """下载一个已通过时长和清晰度筛选的视频。"""
    url, save_dir, selected_quality, duration_seconds, avid = task
    os.makedirs(save_dir, exist_ok=True)
    command = build_download_command(url, save_dir, selected_quality)

    def cleanup_intermediates():
        """删除 BBDownT 为该视频留下的中间目录（按 avid 命名），避免残留半成品。"""
        if not avid:
            return
        target = os.path.join(save_dir, avid)
        if os.path.isdir(target):
            shutil.rmtree(target, ignore_errors=True)
            safe_print(f"[清理中间文件] {target}")

    safe_print(
        f"[下载开始] {url} | 时长 {format_hms(duration_seconds)} | "
        f"画质 {selected_quality} | 保存到 {save_dir}"
    )

    last_error = ""
    for attempt in range(1, DOWNLOAD_RETRY_TIMES + 1):
        try:
            returncode, stall_error, should_skip = run_download_with_monitor(command)
        except Exception as exc:
            last_error = str(exc)
        else:
            if returncode == 0:
                safe_print(f"[下载完成] {url}")
                return True
            last_error = stall_error or f"BBDownT 返回码：{returncode}"

            if should_skip:
                safe_print(f"[跳过-下载卡住] {url} | {last_error}")
                write_problem_report(url, last_error, selected_quality, duration_seconds)
                cleanup_intermediates()
                return False

        if attempt < DOWNLOAD_RETRY_TIMES:
            safe_print(f"[下载重试 {attempt}/{DOWNLOAD_RETRY_TIMES}] {url} | {last_error}")
            time.sleep(RETRY_WAIT_SECONDS)

    safe_print(f"[下载失败] {url} | {last_error}")
    write_problem_report(url, last_error, selected_quality, duration_seconds)
    cleanup_intermediates()
    return False


def process_one_csv(csv_file):
    """先筛选当前 CSV，再低并发下载当前 CSV 中符合条件的视频。"""
    if not os.path.exists(csv_file):
        safe_print(f"[跳过] CSV 不存在：{csv_file}")
        return

    folder_name = get_folder_name(csv_file)
    urls = get_urls_from_csv(csv_file)
    if not urls:
        safe_print(f"[跳过] {csv_file} 没有有效 URL。")
        return

    safe_print(f"\n[开始处理 CSV] {csv_file} | 共 {len(urls)} 条 URL")
    download_tasks = []

    # 阶段一：逐条读取时长与可用清晰度，只有合格视频进入下载队列。
    for index, url in enumerate(urls, start=1):
        safe_print(f"[解析 {index}/{len(urls)}] {url}")
        duration_seconds, quality, avid, error = inspect_url(url)

        if duration_seconds is None:
            safe_print(f"[跳过-解析失败] {url} | {error}")
            continue

        if duration_seconds <= MIN_DURATION_SECONDS:
            safe_print(
                f"[跳过-时长不足] {url} | {format_hms(duration_seconds)} "
                f"<= {format_hms(MIN_DURATION_SECONDS)}"
            )
            continue

        if quality is None:
            safe_print(
                f"[跳过-无目标画质] {url} | 时长 {format_hms(duration_seconds)} | "
                "未找到 720P 高清、1080P 高清或 1080P 高码率。"
            )
            continue

        safe_print(
            f"[加入下载队列] {url} | 时长 {format_hms(duration_seconds)} | 选择 {quality}"
        )
        download_tasks.append((url, folder_name, quality, duration_seconds, avid))

    if not download_tasks:
        safe_print(f"[CSV 完成] {csv_file} 没有满足条件的视频。")
        return

    # 阶段二：只对筛选合格的视频下载。
    safe_print(
        f"[开始下载] {csv_file} | 合格 {len(download_tasks)} 条 | 并发={MAX_WORKERS}"
    )
    success_count = 0
    fail_count = 0

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = [executor.submit(download_task, task) for task in download_tasks]
        for future in as_completed(futures):
            try:
                if future.result():
                    success_count += 1
                else:
                    fail_count += 1
            except Exception as exc:
                fail_count += 1
                safe_print(f"[线程异常] {exc}")

    safe_print(f"[CSV 完成] {csv_file} | 成功 {success_count} | 失败 {fail_count}")


def main():
    if not os.path.isfile(BBDOWN_PATH):
        safe_print(f"错误：在路径 {BBDOWN_PATH} 未找到 BBDownT 程序，请检查路径。")
        return

    if not os.access(BBDOWN_PATH, os.X_OK):
        safe_print(f"错误：BBDownT 没有可执行权限：{BBDOWN_PATH}")
        safe_print(f"请先执行：chmod +x {BBDOWN_PATH}")
        return

    if not os.path.isfile(FFMPEG_PATH) or not os.access(FFMPEG_PATH, os.X_OK):
        safe_print(f"错误：ffmpeg 不存在或没有可执行权限：{FFMPEG_PATH}")
        return

    for csv_file in CSV_FILES:
        process_one_csv(csv_file)

    safe_print("\n全部 CSV 处理完毕。")


if __name__ == "__main__":
    main()
