"""Stage 2 兜底：用 OpenAI 兼容接口判定规则无法识别的 URL。"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request

VALID_PLATFORMS = {"youtube", "bilibili", "unknown"}

SYSTEM_PROMPT = (
    "你是一个视频平台识别助手。给定一批 URL，判断每条属于哪个视频平台。"
    "只输出 JSON 数组，不要任何多余文字。每个元素格式："
    '{"url": "...", "platform": "youtube|bilibili|unknown", "confidence": "high|medium|low", "reason": "简短理由"}。'
    "无法确定时 platform 必须填 unknown。"
)


def classify_with_llm(urls: list[str], llm_cfg: dict) -> dict[str, dict]:
    """返回 {url: {platform, confidence, reason}}。未启用/失败时返回空 dict。"""
    if not urls:
        return {}
    if not llm_cfg.get("enabled") or not llm_cfg.get("api_key"):
        return {}

    endpoint = llm_cfg["base_url"].rstrip("/") + "/chat/completions"
    payload = {
        "model": llm_cfg.get("model", "deepseek-chat"),
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": "\n".join(urls)},
        ],
        "temperature": 0,
    }
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {llm_cfg['api_key']}",
            "User-Agent": "Mozilla/5.0 (Windows NT 10; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=llm_cfg.get("timeout_seconds", 60)) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        content = body["choices"][0]["message"]["content"]
    except (urllib.error.URLError, OSError, ValueError, KeyError, IndexError, json.JSONDecodeError) as exc:
        print(f"[WARN] LLM 兜底调用失败，相关 URL 将归入 unknown：{exc}")
        return {}

    match = re.search(r"\[.*\]", content, re.DOTALL)
    if not match:
        print("[WARN] LLM 返回内容无法解析为 JSON，相关 URL 将归入 unknown")
        return {}
    try:
        items = json.loads(match.group(0))
    except json.JSONDecodeError:
        print("[WARN] LLM 返回 JSON 解析失败，相关 URL 将归入 unknown")
        return {}

    results: dict[str, dict] = {}
    url_set = set(urls)
    for item in items:
        if not isinstance(item, dict):
            continue
        url = item.get("url")
        platform = item.get("platform")
        if url in url_set and platform in VALID_PLATFORMS:
            results[url] = {
                "platform": platform,
                "confidence": item.get("confidence", "low"),
                "reason": str(item.get("reason", ""))[:200],
            }
    return results
