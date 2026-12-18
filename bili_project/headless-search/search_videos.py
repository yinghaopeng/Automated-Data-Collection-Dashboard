"""Search Bilibili through its browser page; export real results, never download."""
from __future__ import annotations

import argparse
import asyncio
import csv
from datetime import datetime, timezone
from html import unescape
import json
from pathlib import Path
import re
import time
from urllib.parse import parse_qs, urlencode, urlparse


DEFAULT_OUTPUT = Path(__file__).resolve().parents[2] / "pipeline_output" / "bilibili_search"
CSV_FIELDS = ["title", "url", "bvid", "author", "author_id", "duration_seconds",
              "description", "tags", "published_timestamp", "query", "page", "rank", "source"]

# Restrict extraction to video result cards, not every BV link on the page.
DOM_RESULTS_SCRIPT = r"""() => {
    const visible = el => !!(el && el.getClientRects().length);
    const cards = [...document.querySelectorAll('.bili-video-card, .video-item')].filter(visible);
    const items = [];
    for (const card of cards) {
        const links = [...card.querySelectorAll('a[href]')];
        const link = links.find(a => /\/video\/BV[0-9A-Za-z]{10}(?:[/?#]|$)/.test(a.href));
        if (!link) continue;
        const title = card.querySelector('.bili-video-card__info--tit, h3, a.title');
        if (!title) continue;
        const author = card.querySelector('.bili-video-card__info--author, .up-name');
        const authorLink = links.find(a => a.href.includes('space.bilibili.com/'));
        const duration = card.querySelector('.bili-video-card__stats__duration, .so-imgTag_rb');
        items.push({url: link.href, title: title.getAttribute('title') || title.textContent,
                    author: author ? author.textContent : '',
                    author_id: authorLink ? (authorLink.href.match(/space\.bilibili\.com\/(\d+)/) || [])[1] : null,
                    duration: duration ? duration.textContent.trim() : null});
    }
    const next = [...document.querySelectorAll('button, a')].find(el =>
        visible(el) && el.textContent.trim() === '下一页');
    const disabled = next && (next.disabled || next.getAttribute('aria-disabled') === 'true'
        || next.classList.contains('disabled') || next.classList.contains('is-disabled'));
    const active = document.querySelector('.vui_pagenation--btn-active, .be-pager-item-active, [aria-current="page"]');
    return {items, has_more: next ? !disabled : null,
            active_page: active ? active.textContent.trim() : null};
}"""


def load_netscape_cookies(path: Path, now: float | None = None) -> tuple[list[dict], dict]:
    """Parse seven tab-separated fields without exposing cookie values in errors."""
    now = time.time() if now is None else now
    cookies = {}
    stats = {"loaded": 0, "expired": 0, "other_domains": 0}
    for number, raw in enumerate(path.expanduser().read_text(encoding="utf-8-sig").splitlines(), 1):
        http_only = raw.startswith("#HttpOnly_")
        if http_only:
            raw = raw[len("#HttpOnly_"):]
        elif not raw.strip() or raw.lstrip().startswith("#"):
            continue
        fields = raw.split("\t")
        if len(fields) != 7:
            raise ValueError(f"Invalid Netscape cookie at line {number}: expected 7 tab-separated fields")
        domain, subdomains, cookie_path, secure, expiry, name, value = fields
        domain = domain.strip().lower()
        host = domain.lstrip(".")
        if host != "bilibili.com" and not host.endswith(".bilibili.com"):
            stats["other_domains"] += 1
            continue
        if (subdomains not in ("TRUE", "FALSE") or secure not in ("TRUE", "FALSE")
                or not name or not cookie_path.startswith("/")):
            raise ValueError(f"Invalid Netscape cookie attributes at line {number}")
        if expiry and not expiry.isdigit():
            raise ValueError(f"Invalid Netscape cookie expiry at line {number}")
        expires = int(expiry or "0")
        if expires and expires <= now:
            stats["expired"] += 1
            continue
        # Leading dot expresses subdomain scope in Playwright. Zero/blank expiry
        # denotes a session cookie: omit expires instead of importing epoch zero.
        cookie = {"name": name, "value": value,
                  "domain": ("." + host) if subdomains == "TRUE" else host,
                  "path": cookie_path, "secure": secure == "TRUE", "httpOnly": http_only}
        if expires:
            cookie["expires"] = expires
        cookies[(cookie["domain"], cookie_path, name)] = cookie
    stats["loaded"] = len(cookies)
    if not cookies:
        raise ValueError("No unexpired Bilibili cookies found in the supplied file")
    return list(cookies.values()), stats


async def import_cookies(context, cookies: list[dict]) -> None:
    try:
        await context.add_cookies(cookies)
    except Exception:
        # Browser validation errors can include input values; do not log them.
        raise RuntimeError("Browser rejected cookies; check the Netscape export format") from None


def clean_text(value) -> str:
    return unescape(re.sub(r"<[^>]+>", "", str(value or ""))).strip()


def parse_duration(value) -> int | None:
    """Search durations use MM:SS (including minutes > 59), or HH:MM:SS."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return int(value) if value >= 0 else None
    parts = str(value).strip().split(":")
    if len(parts) not in (2, 3) or not all(p.isdigit() for p in parts):
        return None
    if any(int(p) >= 60 for p in parts[1:]):
        return None
    total = 0
    for part in parts:
        total = total * 60 + int(part)
    return total


def matches_search_response(url: str, keyword: str, page: int) -> bool:
    parsed = urlparse(url)
    params = parse_qs(parsed.query)
    return (
        parsed.hostname == "api.bilibili.com"
        and parsed.path in ("/x/web-interface/search/type", "/x/web-interface/wbi/search/type")
        and params.get("search_type") == ["video"]
        and params.get("keyword") == [keyword]
        and params.get("page", ["1"]) == [str(page)]
    )


def normalize_payload(payload: dict, keyword: str, page: int) -> tuple[list[dict], bool | None]:
    if not isinstance(payload, dict) or payload.get("code") != 0:
        raise ValueError(f"Search API error: {str(payload)[:400]}")
    data = payload.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("result"), list):
        raise ValueError("Unexpected search response: data.result is not a list")
    rows = []
    raw_items = data["result"]
    for rank, item in enumerate(raw_items, 1):
        if not isinstance(item, dict):
            continue
        bvid = str(item.get("bvid") or "")
        if not re.fullmatch(r"BV[0-9A-Za-z]{10}", bvid):
            continue
        rows.append({
            "title": clean_text(item.get("title")),
            "url": f"https://www.bilibili.com/video/{bvid}",
            "bvid": bvid,
            "author": clean_text(item.get("author")),
            "author_id": item.get("mid"),
            "duration_seconds": parse_duration(item.get("duration")),
            "description": clean_text(item.get("description")),
            "tags": clean_text(item.get("tag")),
            "published_timestamp": item.get("pubdate"),
            "query": keyword, "page": page, "rank": rank,
            "source": "api",
        })
    if raw_items and not rows:
        raise ValueError("Search returned entries but no valid BVIDs; response format may have changed")
    page_count = data.get("numPages")
    has_more = page < int(page_count) if str(page_count).isdigit() else None
    if not raw_items:
        has_more = False
    return rows, has_more


def normalize_dom(snapshot: dict, keyword: str, page_number: int) -> tuple[list[dict], bool | None]:
    active_page = snapshot.get("active_page")
    if active_page and str(active_page).isdigit() and int(active_page) != page_number:
        return [], None  # Do not label stale first-page results as a later page.
    rows, seen = [], set()
    for item in snapshot.get("items", []):
        parsed = urlparse(item.get("url", ""))
        if parsed.hostname not in ("www.bilibili.com", "bilibili.com"):
            continue
        match = re.fullmatch(r"/video/(BV[0-9A-Za-z]{10})/?", parsed.path)
        title = str(item.get("title") or "").strip()
        if not match or not title or match[1] in seen:
            continue
        seen.add(match[1])
        rows.append({
            "title": title, "url": f"https://www.bilibili.com/video/{match[1]}",
            "bvid": match[1], "author": str(item.get("author") or "").strip(),
            "author_id": item.get("author_id"),
            "duration_seconds": parse_duration(item.get("duration")),
            "description": "", "tags": "", "published_timestamp": None,
            "query": keyword, "page": page_number, "rank": len(rows) + 1, "source": "dom",
        })
    return rows, snapshot.get("has_more")


async def search_page(browser_page, keyword: str, page_number: int, order: str, timeout_ms: int):
    url = "https://search.bilibili.com/video?" + urlencode({
        "keyword": keyword, "page": page_number, "order": order,
    })
    # Listen without blocking on a particular request: server-rendered pages may
    # already contain results and never issue the expected browser API request.
    responses = asyncio.Queue()
    observed = []
    warnings = []

    def on_response(response):
        parsed = urlparse(response.url)
        if parsed.hostname == "api.bilibili.com" and "search" in parsed.path:
            observed.append({"path": parsed.path, "status": response.status})
        if matches_search_response(response.url, keyword, page_number):
            responses.put_nowait(response)

    browser_page.on("response", on_response)
    deadline = asyncio.get_running_loop().time() + timeout_ms / 1000
    last_signature, stable = None, 0
    try:
        await browser_page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        while asyncio.get_running_loop().time() < deadline:
            while not responses.empty():
                response = responses.get_nowait()
                try:
                    if response.status != 200:
                        raise ValueError(f"Search HTTP status {response.status}")
                    remaining = max(0.01, deadline - asyncio.get_running_loop().time())
                    payload = await asyncio.wait_for(response.json(), timeout=remaining)
                    rows, has_more = normalize_payload(payload, keyword, page_number)
                    return rows, has_more, {"source": "api", "payload": payload}, url
                except Exception as exc:
                    warnings.append(str(exc)[:400])
            snapshot = await browser_page.evaluate(DOM_RESULTS_SCRIPT)
            rows, has_more = normalize_dom(snapshot, keyword, page_number)
            signature = tuple((r["bvid"], r["title"], r["duration_seconds"]) for r in rows)
            stable = stable + 1 if signature and signature == last_signature else 0
            last_signature = signature
            # Allow cards to finish rendering, then scroll to trigger lazy content.
            if rows and stable >= 2:
                print(f"[SOURCE] dom: extracted {len(rows)} visible result cards")
                return rows, has_more, {"source": "dom", "snapshot": snapshot,
                                       "observed_search_responses": observed[-20:],
                                       "warnings": warnings}, url
            if rows:
                await browser_page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            await asyncio.sleep(0.5)
        raise RuntimeError(
            "No usable search API response or video result cards before timeout. "
            f"Observed search responses: {observed[-10:]}; API errors: {warnings[-3:]}"
        )
    finally:
        browser_page.remove_listener("response", on_response)


def save_outputs(output_dir: Path, rows: list[dict], report: dict) -> tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    csv_path = output_dir / f"bilibili_search_{stamp}.csv"
    json_path = csv_path.with_suffix(".json")
    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    report["items"] = rows
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return csv_path, json_path


async def run(args) -> int:
    cookies = []
    if args.cookies_file:
        try:
            cookies, stats = load_netscape_cookies(args.cookies_file)
        except (OSError, ValueError):
            print("[ERROR] Cookie file cannot be loaded. Check path, UTF-8 Netscape format, and expiry.")
            return 2
        print(f"[COOKIES] loaded={stats['loaded']} expired_skipped={stats['expired']} "
              f"other_domains_skipped={stats['other_domains']} (login validity not verified)")
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        print("[ERROR] Install dependency first: python -m pip install playwright")
        return 2

    keywords = list(dict.fromkeys(k.strip() for k in args.keyword if k.strip()))
    rows, seen = [], set()
    report = {"started_at": datetime.now(timezone.utc).isoformat(),
              "keywords": keywords, "order": args.order, "pages_per_keyword": args.pages,
              "max_results_per_keyword": args.max_results,
              "min_duration_seconds": args.min_duration, "searches": [], "errors": []}
    try:
        async with async_playwright() as playwright:
            launch = {"headless": args.headless}
            if args.channel != "chromium":
                launch["channel"] = args.channel
            browser = await playwright.chromium.launch(**launch)
            try:
                context = await browser.new_context(locale="zh-CN")
                if cookies:
                    await import_cookies(context, cookies)
                page = await context.new_page()
                if args.manual_login:
                    await page.goto("https://www.bilibili.com", wait_until="domcontentloaded")
                    await asyncio.to_thread(input, "请在浏览器中完成登录，然后回到终端按回车继续：")
                for keyword in keywords:
                    keyword_added = 0
                    for number in range(1, args.pages + 1):
                        print(f"[SEARCH] keyword={keyword!r} page={number}")
                        try:
                            batch, has_more, raw, url = await search_page(
                                page, keyword, number, args.order, args.timeout * 1000)
                        except Exception as exc:
                            report["errors"].append({"query": keyword, "page": number,
                                                     "error": f"{type(exc).__name__}: {exc}"})
                            print(f"[ERROR] {type(exc).__name__}: {exc}")
                            # Stop requests on failure rather than continuing to hit a blocked service.
                            raise RuntimeError("Search stopped; see report for partial results") from exc
                        added = 0
                        for item in batch:
                            if args.min_duration is not None and (
                                item["duration_seconds"] is None
                                or item["duration_seconds"] < args.min_duration
                            ):
                                continue
                            if item["bvid"] in seen:
                                continue
                            if args.max_results is not None and keyword_added >= args.max_results:
                                break
                            seen.add(item["bvid"])
                            rows.append(item)
                            added += 1
                            keyword_added += 1
                        report["searches"].append({
                            "query": keyword, "page": number, "url": url,
                            "fetched_at": datetime.now(timezone.utc).isoformat(),
                            "received": len(batch), "added": added, "has_more": has_more,
                            "raw_response": raw,
                        })
                        print(f"[OK] received={len(batch)} added={added} total={len(rows)}")
                        if has_more is False or (args.max_results is not None and keyword_added >= args.max_results):
                            break
                        await asyncio.sleep(args.delay)
                    await asyncio.sleep(args.delay)
            finally:
                await browser.close()
    except Exception as exc:
        if not report["errors"]:
            report["errors"].append({"error": f"{type(exc).__name__}: {exc}"})
        print(f"[STOP] {exc}")
    report["status"] = "failed" if report["errors"] else "ok"
    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    csv_path, json_path = save_outputs(args.output_dir, rows, report)
    if getattr(args, "manifest", None):
        args.manifest.parent.mkdir(parents=True, exist_ok=True)
        args.manifest.write_text(json.dumps({"csv": str(csv_path.resolve()),
            "json": str(json_path.resolve()), "count": len(rows), "status": report["status"]},
            ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[CSV] {csv_path}\n[JSON] {json_path}\n[DONE] videos={len(rows)} status={report['status']}")
    return 1 if report["errors"] else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Search Bilibili keywords and export CSV/JSON. No downloads.")
    parser.add_argument("--keyword", required=True, action="append", help="Repeat for multiple queries.")
    parser.add_argument("--pages", type=int, default=2, help="Maximum pages per keyword (default: 2).")
    parser.add_argument("--max-results", type=int, help="Maximum unique results per keyword.")
    parser.add_argument("--order", choices=["totalrank", "pubdate", "click"], default="totalrank")
    parser.add_argument("--min-duration", type=int, help="Minimum seconds; missing durations are excluded.")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--manifest", type=Path, help="Write exact output paths for pipeline orchestration.")
    parser.add_argument("--channel", choices=["msedge", "chrome", "chromium"], default="msedge")
    parser.add_argument("--headless", action="store_true", help="Hide browser; default is visible.")
    parser.add_argument("--manual-login", action="store_true", help="Pause for manual login before searching.")
    parser.add_argument("--cookies-file", type=Path, help="Netscape cookies.txt; import unexpired Bilibili cookies only.")
    parser.add_argument("--timeout", type=int, default=45, help="Page/response timeout in seconds.")
    parser.add_argument("--delay", type=float, default=2, help="Seconds between searches (minimum 1).")
    args = parser.parse_args()
    if args.pages < 1 or args.timeout < 1 or args.delay < 1:
        parser.error("pages and timeout must be positive; delay must be >= 1")
    if args.min_duration is not None and args.min_duration < 0:
        parser.error("min-duration must be >= 0")
    if args.max_results is not None and args.max_results < 1:
        parser.error("max-results must be >= 1")
    if not all(keyword.strip() for keyword in args.keyword):
        parser.error("keyword cannot be empty")
    if args.manual_login and args.headless:
        parser.error("manual-login requires a visible browser")
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
