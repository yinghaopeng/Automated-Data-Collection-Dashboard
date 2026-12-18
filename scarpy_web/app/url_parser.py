"""Stage 1: parse regular URLs and plugin-exported aria2c commands."""
from __future__ import annotations

import re
from pathlib import Path

URL_RE = re.compile(r"https?://[^\s\"'<>，。；]+")


def parse_text(text: str) -> list[dict]:
    """Parse normal URL lines, preserving an optional tab-separated title."""
    entries: list[dict] = []
    seen: set[str] = set()
    for line_no, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        urls = [url.rstrip(",;)，。；") for url in URL_RE.findall(line)]
        if not urls:
            continue
        title = None
        if "\t" in line and len(urls) == 1:
            head = line.split("\t", 1)[0].strip()
            if head and not URL_RE.fullmatch(head):
                title = head
        for url in urls:
            if url not in seen:
                seen.add(url)
                entries.append({"original_url": url, "title": title, "line_no": line_no})
    return entries


def split_mixed_input(text: str) -> tuple[str, list[str]]:
    """Separate normal URL text from complete aria2c command blocks."""
    plain_lines: list[str] = []
    aria2_blocks: list[str] = []
    lines = text.replace("\ufeff", "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    index = 0
    while index < len(lines):
        line = lines[index]
        if not line.strip().startswith("aria2c"):
            plain_lines.append(line)
            index += 1
            continue
        block = [line]
        while block[-1].rstrip().endswith("\\") and index + 1 < len(lines):
            index += 1
            block.append(lines[index])
        aria2_blocks.append("\n".join(block).strip())
        index += 1
    return "\n".join(plain_lines), aria2_blocks


def parse_txt(path: str | Path) -> list[dict]:
    """Parse only normal URL entries from a text file."""
    text = Path(path).read_text(encoding="utf-8-sig")
    plain_text, _ = split_mixed_input(text)
    return parse_text(plain_text)


def parse_mixed_txt(path: str | Path) -> tuple[list[dict], list[str]]:
    """Return (normal URL entries, raw aria2c command blocks)."""
    text = Path(path).read_text(encoding="utf-8-sig")
    plain_text, aria2_blocks = split_mixed_input(text)
    return parse_text(plain_text), aria2_blocks


if __name__ == "__main__":
    import sys
    urls, commands = parse_mixed_txt(sys.argv[1])
    for entry in urls:
        print(entry)
    print(f"aria2c commands: {len(commands)}")
