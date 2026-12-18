"""Safely forward Unicode output to consoles with limited encodings."""
import sys


def print_stream(text: str) -> None:
    encoding = getattr(sys.stdout, 'encoding', None) or 'utf-8'
    safe = text.encode(encoding, errors='backslashreplace').decode(encoding)
    print(safe, end='', flush=True)
