"""Stage 2: 平台判定。域名规则 -> 短链重定向解析 -> 交给 LLM 兜底。"""
from __future__ import annotations

import re
import urllib.error
import urllib.request
from urllib.parse import urlparse

RULES = [
    (("youtube.com", "youtu.be"), "youtube"),
    (("bilibili.com", "b23.tv"), "bilibili"),
]
SHORTLINK_DOMAINS = {"b23.tv"}


def domain_of(url: str) -> str:
    host = urlparse(url).netloc.lower().split("@")[-1].split(":")[0]
    return host[4:] if host.startswith("www.") else host


def detect_by_rule(url: str) -> str | None:
    host = domain_of(url)
    for suffixes, platform in RULES:
        if any(host == s or host.endswith("." + s) for s in suffixes):
            return platform
    return None


def resolve_final_url(url: str, timeout: int = 8, user_agent: str = "Mozilla/5.0") -> str | None:
    """跟随重定向，返回最终 URL；失败返回 None。HEAD 失败时回退 GET。"""
    for method in ("HEAD", "GET"):
        try:
            req = urllib.request.Request(url, method=method, headers={"User-Agent": user_agent})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if method == "GET":
                    resp.read(512)
                return resp.geturl()
        except (urllib.error.URLError, OSError, ValueError):
            continue
    return None


def classify_source_type(url: str, platform: str) -> tuple[str, str]:
    """返回 (source_type, note)。第一版仅支持单视频/列表直链。"""
    path = urlparse(url).path
    query = urlparse(url).query
    if platform == "youtube":
        if "list=" in query or "/playlist" in path:
            return "unsupported", "YouTube playlist 第一版不支持，请改用频道/搜索发现流程"
        if path.startswith(("/@", "/channel/", "/c/", "/user/")):
            return "unsupported", "YouTube 频道页第一版不支持，请用 run_youtube_pipeline.py 的 channel 分支"
        if "v=" in query or urlparse(url).netloc.lower().startswith("youtu.be") or path.startswith(("/shorts/", "/live/", "/embed/")):
            return "video", ""
        return "unsupported", "无法识别的 YouTube 链接类型"
    if platform == "bilibili":
        if "/video/" in path or re.search(r"BV[0-9A-Za-z]{10}", path):
            return "video", ""
        if "/list/" in path:
            return "list", ""
        return "unsupported", "Bilibili 仅支持 /video/ 与 /list/，其他路由请用专门脚本"
    return "unknown", ""


def detect_url(url: str, redirect_timeout: int = 8, user_agent: str = "Mozilla/5.0") -> dict:
    """返回 {platform, resolved_url, detect_method, source_type, note}。

    platform 为 None 表示规则层未判定，需交给 LLM。
    """
    platform = detect_by_rule(url)
    resolved_url = url
    detect_method = "rule"

    if platform is None:
        final = resolve_final_url(url, timeout=redirect_timeout, user_agent=user_agent)
        if final and final != url:
            resolved_url = final
            platform = detect_by_rule(final)
            detect_method = "redirect"
    elif domain_of(url) in SHORTLINK_DOMAINS:
        final = resolve_final_url(url, timeout=redirect_timeout, user_agent=user_agent)
        if final and final != url:
            resolved_url = final

    if platform is None:
        return {
            "platform": None,
            "resolved_url": resolved_url,
            "detect_method": detect_method if detect_method == "redirect" else "none",
            "source_type": "unknown",
            "note": "",
        }

    source_type, note = classify_source_type(resolved_url, platform)
    return {
        "platform": platform,
        "resolved_url": resolved_url,
        "detect_method": detect_method,
        "source_type": source_type,
        "note": note,
    }
