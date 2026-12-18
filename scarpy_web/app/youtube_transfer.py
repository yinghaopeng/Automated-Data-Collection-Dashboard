"""Report the transfer of all selected streams for one YouTube video."""
from __future__ import annotations

from dataclasses import dataclass
import math
from threading import Lock
from time import monotonic

from yt_dlp.postprocessor.common import PostProcessor


def byte_count(value):
    if type(value) in (int, float) and math.isfinite(value) and value > 0:
        return int(value) or None
    return None


@dataclass
class Stream:
    received: int = 0
    total: int | None = None
    estimated: bool = False
    finished: bool = False

    @classmethod
    def from_format(cls, info):
        exact = byte_count(info.get('filesize'))
        estimate = byte_count(info.get('filesize_approx'))
        return cls(total=exact or estimate, estimated=exact is None and estimate is not None)


class YouTubeTransfer:
    def __init__(self, publish):
        self.publish = publish
        self.streams: dict[str, Stream] = {}
        self.lock = Lock()
        self.last_write = float('-inf')

    def prepare(self, info):
        # The per-stream downloader receives a copy without requested_formats.
        # Seed both tracks before the first download callback.
        with self.lock:
            self.streams = {fmt.get('format_id', ''): Stream.from_format(fmt)
                            for fmt in info.get('requested_formats') or [info]}

    def on_download(self, event):
        status = event.get('status')
        if status not in ('downloading', 'finished'):
            return
        info = event.get('info_dict') or {}
        stream_id = info.get('format_id', '')
        with self.lock:
            if stream_id not in self.streams and info.get('requested_formats'):
                # Some downloaders transfer the selected formats as one file.
                self.streams = {stream_id: Stream.from_format(info)}
            if stream_id not in self.streams:
                self.streams[stream_id] = Stream.from_format(info)
            stream = self.streams[stream_id]
            received = byte_count(event.get('downloaded_bytes'))
            total = byte_count(event.get('total_bytes'))
            estimate = byte_count(event.get('total_bytes_estimate'))
            if status == 'finished':
                stream.finished = True
                stream.received = received or total or stream.received
                stream.total = stream.received or stream.total
                stream.estimated = False
            else:
                stream.received = max(stream.received, received or 0)
                if total:
                    stream.total, stream.estimated = total, False
                elif estimate and (stream.estimated or stream.total is None):
                    stream.total, stream.estimated = estimate, True
            now = monotonic()
            if now - self.last_write < 0.5 and status != 'finished':
                return
            self.last_write = now
            received = sum(part.received for part in self.streams.values())
            sizes_known = all(part.total for part in self.streams.values())
            total = sum(max(part.total, part.received) for part in self.streams.values()) if sizes_known else None
            finished = all(part.finished for part in self.streams.values())
            estimated = bool(total and any(part.estimated for part in self.streams.values()))
            percent = 100 if finished else min(99, received * 100 // total) if total else None
            self.publish({'status': 'downloading', 'downloaded_bytes': received, 'total_bytes': total,
                          'estimated': estimated, 'percent': percent})

    def on_postprocess(self, event):
        if event.get('status') == 'started' and event.get('postprocessor') == 'Merger':
            with self.lock:
                self.publish({'status': 'merging', 'percent': 100})


class PrepareTransferPP(PostProcessor):
    def __init__(self, transfer):
        super().__init__()
        self.transfer = transfer

    def run(self, info):
        self.transfer.prepare(info)
        return [], info
