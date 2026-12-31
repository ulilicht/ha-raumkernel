"""Shared, slightly delayed copy of a Raumfeld device's line-in.

Line-in is a live, endless 24-bit FLAC stream (``http://<device>:8888/
stream.flac``).  Sonos does not take that as a radio stream, and it always
plays a live source a few seconds late because it fills its buffer first.  The
Sonos cannot be advanced, so Raumfeld has to wait: ffmpeg converts the line-in
to MP3 once, the last seconds are kept here, and *both* systems play from this
buffer, each with its own distance to the live edge.  The difference between
the two distances is the sync offset.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass

_LOGGER = logging.getLogger(__name__)

BITRATE = 320  # kbit/s
BYTES_PER_S = BITRATE * 125
# Distance of the Raumfeld zone to the live edge.
ZONE_LAG_S = 5.0
# The Sonos gets at least this much.
MIN_LAG_S = 0.5
KEEP_S = 20.0
FRAME_BYTES = 1045  # largest MP3 frame at 320 kbit/s, 44.1 kHz
# Keep converting for a while without listeners (track change, reconnect).
IDLE_STOP_S = 30.0


def parse_receiver(text: str) -> tuple[str, str]:
    """Split "Name = address" into name and stream URL (ValueError if invalid).

    The address is a host name / IP or the complete stream URL.
    """
    name, sep, address = (part.strip() for part in text.partition("="))
    if not (name and sep and address) or any(c.isspace() for c in address):
        raise ValueError(text)
    if "://" not in address:
        if "/" in address or ":" in address:
            raise ValueError(text)
        address = f"http://{address}:8888/stream.flac"
    if not (address.startswith("http://") and address.endswith(":8888/stream.flac")):
        raise ValueError(text)
    return name, address


def ffmpeg_args(url: str) -> list[str]:
    """Arguments converting a live FLAC stream to MP3 with little delay."""
    # fmt: off
    return [
        "-hide_banner", "-loglevel", "error", "-nostdin",
        "-fflags", "nobuffer", "-probesize", "32768", "-analyzeduration", "0",
        "-rw_timeout", "10000000",
        "-i", url,
        "-vn", "-ac", "2", "-c:a", "libmp3lame", "-b:a", f"{BITRATE}k",
        "-write_xing", "0", "-id3v2_version", "0",
        "-flush_packets", "1", "-f", "mp3", "pipe:1",
    ]
    # fmt: on


def frame_sync(buf: bytes | bytearray, pos: int) -> int:
    """Move `pos` forward to the next MP3/ADTS frame sync (0xFFE / 0xFFF)."""
    end = min(len(buf) - 1, pos + 8192)
    for i in range(pos, end):
        if buf[i] == 0xFF and buf[i + 1] & 0xE0 == 0xE0:
            return i
    return pos


def mp3_frame(buf: bytes | bytearray, pos: int) -> int:
    """Move `pos` forward to the next frame of our own MP3 stream."""
    for i in range(pos, min(len(buf) - 2, pos + 2 * FRAME_BYTES)):
        if buf[i] == 0xFF and buf[i + 1] & 0xFE == 0xFA and buf[i + 2] >> 4 == 0xE:
            return i
    return pos


@dataclass
class Cursor:
    """Where a listener is in the stream."""

    # Stream position (s) of its first audio, corrected by later moves: what is
    # heard is this plus the time the player has been playing.
    origin_s: float = 0.0
    started_at: float | None = None  # loop time
    move_s: float = 0.0  # requested move, > 0 skips ahead


class LineInHub:
    """Converts one line-in and serves it to any number of listeners."""

    def __init__(self, upstream: str) -> None:
        self.upstream = upstream
        self._buf = bytearray()
        self._start = 0  # stream position of _buf[0]
        self._new_data = asyncio.Event()
        self._listeners = 0
        self._task: asyncio.Task | None = None
        self._idle: asyncio.TimerHandle | None = None

    @property
    def running(self) -> bool:
        """True while the line-in is being converted."""
        return self._task is not None and not self._task.done()

    @property
    def buffered_s(self) -> float:
        """Seconds of audio available."""
        return len(self._buf) / BYTES_PER_S if self.running else 0.0

    def start(self, ffmpeg: str) -> None:
        """Start converting (no-op if running)."""
        if not self.running:
            self._start += len(self._buf)
            self._buf.clear()
            self._task = asyncio.create_task(self._run(ffmpeg))
        self._arm_idle_stop()

    def stop(self) -> None:
        """Stop converting."""
        if self._idle:
            self._idle.cancel()
            self._idle = None
        if self._task:
            self._task.cancel()
            self._task = None

    def _arm_idle_stop(self) -> None:
        if self._idle:
            self._idle.cancel()
            self._idle = None
        if not self._listeners:
            loop = asyncio.get_running_loop()
            self._idle = loop.call_later(IDLE_STOP_S, self.stop)

    def _notify(self) -> None:
        self._new_data.set()
        self._new_data = asyncio.Event()

    async def _run(self, ffmpeg: str) -> None:
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                ffmpeg,
                *ffmpeg_args(self.upstream),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            while chunk := await proc.stdout.read(65536):
                self._buf += chunk
                excess = len(self._buf) - int(KEEP_S * BYTES_PER_S)
                if excess > 0:
                    del self._buf[:excess]
                    self._start += excess
                self._notify()
            _LOGGER.warning("Line-in %s: no more audio", self.upstream)
        except OSError as err:
            _LOGGER.warning("Line-in: cannot start ffmpeg: %s", err)
        finally:
            if proc and proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
            if self._task is asyncio.current_task():
                self._task = None
            self._notify()

    async def listen(
        self, lag_s: float, cursor: Cursor | None = None
    ) -> AsyncIterator[bytes]:
        """Yield audio starting `lag_s` behind the live edge, then live."""
        cursor = cursor or Cursor()
        self._listeners += 1
        self._arm_idle_stop()
        try:
            lag = int(min(lag_s, KEEP_S - 2) * BYTES_PER_S)
            while len(self._buf) < lag and self.running:
                await self._new_data.wait()
            if not self.running:
                return
            pos = self._start + mp3_frame(self._buf, len(self._buf) - lag)
            cursor.origin_s = pos / BYTES_PER_S
            cursor.started_at = asyncio.get_running_loop().time()
            moved_from: int | None = None
            while True:
                if cursor.move_s:
                    # Skipping ahead of the live edge means waiting for it.
                    moved_from = pos if moved_from is None else moved_from
                    pos = max(self._start, pos + int(cursor.move_s * BYTES_PER_S))
                    cursor.move_s = 0.0
                if pos < self._start:  # listener too slow, audio is gone
                    moved_from = pos if moved_from is None else moved_from
                    pos = self._start
                available = len(self._buf) - (pos - self._start)
                if moved_from is not None and available >= 2 * FRAME_BYTES:
                    pos = self._start + mp3_frame(self._buf, pos - self._start)
                    cursor.origin_s += (pos - moved_from) / BYTES_PER_S
                    moved_from = None
                if moved_from is None and available > 0:
                    chunk = bytes(self._buf[pos - self._start :])
                    pos += len(chunk)
                    yield chunk
                elif self.running:
                    await self._new_data.wait()
                else:
                    return
        finally:
            self._listeners -= 1
            if self.running:
                self._arm_idle_stop()
