"""Stream relay that shifts a Sonos speaker in time relative to Raumfeld.

Raumfeld and Sonos fetch a radio stream independently and buffer it
differently, so they drift apart by a roughly constant amount (typically
~2 s).  Neither device offers a stream delay setting, so the Sonos fetches the
stream through Home Assistant instead, and the relay shifts it:

* negative offset (Sonos *earlier*): most radio servers send a large burst of
  already-played audio on connect (Ö3: ~21 s).  Players start with the oldest
  audio of that burst, so dropping the first N seconds of it moves the Sonos
  N seconds closer to live.
* positive offset (Sonos *later*): hold the stream back for N seconds before
  forwarding it.

Only the raw audio is forwarded (no ICY metadata is requested), so MP3 / AAC
(ADTS) streams pass through unchanged apart from the trimmed start.

Tracks (e.g. the Raumfeld library) are relayed as well, without any shift:
the Raumfeld MediaServer serves them as ``/redirect?uri=…`` with chunked
encoding and no usable range support, which Sonos rejects ("UPnP error 714
Illegal MIME-Type").  The relay offers them under a path with a file
extension, with Content-Length and byte-range support (needed for seeking).

Line-in of a Raumfeld device is relayed from a shared buffer, see line_in.py.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import secrets
from dataclasses import dataclass, field
from urllib.parse import unquote, urlsplit

from aiohttp import ClientError, ClientTimeout, web
from homeassistant.components.ffmpeg import get_ffmpeg_manager
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import DOMAIN
from .line_in import (
    BITRATE,
    MIN_LAG_S,
    ZONE_LAG_S,
    Cursor,
    LineInHub,
    frame_sync,
)

_LOGGER = logging.getLogger(__name__)

RELAY_PATH = f"/api/{DOMAIN}/relay"
# How long to collect the initial burst before deciding how much to drop.
BURST_WINDOW_S = 0.6
# Never trim so far that the Sonos would run dry: keep this much burst.
MIN_KEEP_S = 3.0
DEFAULT_BYTES_PER_S = 16000  # 128 kbit/s, used when the server gives no icy-br
MAX_SESSIONS = 16
_PLAYLIST_TYPES = ("mpegurl", "scpls", "text/", "x-pls", "playlist")
_URL_RE = re.compile(r"(https?://[^\s\"'<>]+)")
_EXT_RE = re.compile(
    r"\.(mp3|flac|m4a|aac|ogg|oga|opus|wav|aiff?|wma)(?![a-z0-9])", re.I
)
_TOTAL_RE = re.compile(r"/(\d+)\s*$")
_RANGE_RE = re.compile(r"bytes=(\d+)-(\d*)")


def audio_extension(url: str) -> str | None:
    """File extension of an audio URL, looking into encoded query strings too."""
    matches = _EXT_RE.findall(unquote(unquote(url)))
    return matches[-1].lower() if matches else None


def has_audio_path(url: str) -> bool:
    """True if the URL *path* ends in an audio file extension (Sonos needs it)."""
    path = urlsplit(url).path
    return bool(_EXT_RE.search(path)) and _EXT_RE.search(path).end() == len(path)


@dataclass
class RelaySession:
    """One relayed stream (one Sonos coordinator)."""

    upstream: str
    offset_s: float
    track: bool = False
    line_in: LineInHub | None = None
    title: str = "Line-in"
    stats: dict = field(default_factory=dict)


class StreamRelay:
    """Registry of relay sessions + the HTTP view serving them."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.sessions: dict[str, RelaySession] = {}
        # Line-in URL -> token of the Raumfeld zone's stream.  Kept across
        # restarts (saved by the bridge), so a zone's URL stays valid.
        self.zone_tokens: dict[str, str] = {}
        self._hubs: dict[str, LineInHub] = {}
        # Line-in token -> its latest listeners, newest last
        self.cursors: dict[str, list[Cursor]] = {}

    def create(self, upstream: str, offset_s: float = 0.0, track: bool = False) -> str:
        """Register a stream (or track), return its relay path."""
        ext = (audio_extension(upstream) if track else None) or "mp3"
        return self._add(RelaySession(upstream, offset_s, track), ext)

    def _add(self, relay: RelaySession, ext: str = "mp3") -> str:
        token = secrets.token_urlsafe(12)
        self.sessions[token] = relay
        while len(self.sessions) > MAX_SESSIONS:
            self.sessions.pop(next(iter(self.sessions)))
        return f"{RELAY_PATH}/{token}.{ext}"

    # --------------------------------------------------------------- line-in

    def line_in_hub(self, upstream: str) -> LineInHub:
        """Return the (running) shared buffer of a line-in."""
        hub = self._hubs.setdefault(upstream, LineInHub(upstream))
        hub.start(get_ffmpeg_manager(self.hass).binary)
        return hub

    def create_line_in(self, upstream: str, offset_s: float) -> str:
        """Relay path for a Sonos, `offset_s` relative to the Raumfeld zone."""
        return self._add(
            RelaySession(upstream, offset_s, line_in=self.line_in_hub(upstream))
        )

    def zone_line_in(self, upstream: str) -> str:
        """Relay path of a line-in for Raumfeld zones."""
        # "line-in" in the URL: the add-on derives the shown source from it.
        token = self.zone_tokens.setdefault(
            upstream, f"line-in-{secrets.token_hex(12)}"
        )
        return f"{RELAY_PATH}/{token}.mp3"

    def line_in_of(self, uri: str) -> str | None:
        """Line-in URL behind a zone's relay URL (None for other URIs)."""
        if f"{RELAY_PATH}/line-in-" not in uri:
            return None
        token = uri.rsplit("/", 1)[-1].split(".", 1)[0]
        for upstream, known in self.zone_tokens.items():
            if known == token:
                return upstream
        return None

    def get_session(self, token: str) -> RelaySession | None:
        """Look up the session of a URL's last path segment."""
        key = token.split(".", 1)[0]
        if key in self.sessions:
            return self.sessions[key]
        for upstream, known in self.zone_tokens.items():
            if known == key:
                return RelaySession(upstream, 0.0, line_in=self.line_in_hub(upstream))
        return None

    def cursor(self, uri: str, before: float | None = None) -> Cursor | None:
        """Latest listener of a line-in URL (that started before a loop time).

        Rooms that join a zone later connect too, but the zone counts its
        position from the first connection on.
        """
        token = uri.rsplit("/", 1)[-1].split(".", 1)[0]
        for cursor in reversed(self.cursors.get(token, [])):
            if cursor.started_at is not None and (
                before is None or cursor.started_at <= before
            ):
                return cursor
        return None

    def stop(self) -> None:
        """Stop all line-in conversions."""
        for hub in self._hubs.values():
            hub.stop()

    async def _resolve(self, url: str):
        """Open the upstream, following playlist files (TuneIn Tune.ashx, pls, m3u)."""
        session = async_get_clientsession(self.hass)
        for _ in range(4):
            resp = await session.get(
                url,
                timeout=ClientTimeout(total=None, connect=10, sock_read=30),
                headers={"User-Agent": "HomeAssistant-Raumfeld-SonosBridge"},
            )
            resp.raise_for_status()
            ctype = resp.headers.get("Content-Type", "").lower()
            if ctype.startswith("audio/") and not any(
                p in ctype for p in _PLAYLIST_TYPES
            ):
                return resp
            # Probably a playlist: small text body with stream URLs.
            body = (await resp.content.read(65536)).decode("utf-8", "ignore")
            resp.release()
            match = _URL_RE.search(body)
            if not match:
                raise ClientError(f"no stream URL in {ctype or 'response'} from {url}")
            url = match.group(1)
        raise ClientError("too many playlist redirects")

    async def handle(self, request: web.Request, token: str) -> web.StreamResponse:
        relay = self.get_session(token)
        if relay is None:
            raise web.HTTPNotFound
        if relay.track:
            return await self._handle_track(request, relay)
        if relay.line_in:
            return await self._handle_line_in(request, relay, token.split(".", 1)[0])

        try:
            upstream = await self._resolve(relay.upstream)
        except (ClientError, TimeoutError) as err:
            _LOGGER.warning("Sonos relay: cannot open %s: %s", relay.upstream, err)
            raise web.HTTPBadGateway from err

        try:
            br = int(upstream.headers.get("icy-br", "0").split(",")[0] or 0)
        except ValueError:
            br = 0
        bps = br * 125 if br else DEFAULT_BYTES_PER_S

        response = web.StreamResponse(
            headers={
                "Content-Type": upstream.headers.get("Content-Type", "audio/mpeg"),
                "Cache-Control": "no-cache",
                **({"icy-br": str(br)} if br else {}),
            }
        )
        await response.prepare(request)
        loop = asyncio.get_running_loop()

        try:
            # 1. Collect the initial burst.  The Sonos starts playing when the
            # data arrives, so time spent here delays it too: it is accounted
            # for in step 2.
            t0 = loop.time()
            buf = bytearray()
            deadline = t0 + BURST_WINDOW_S
            while loop.time() < deadline:
                try:
                    chunk = await asyncio.wait_for(
                        upstream.content.readany(), deadline - loop.time()
                    )
                except TimeoutError:
                    break
                if not chunk:
                    break
                buf += chunk
            burst_s = len(buf) / bps

            # 2. Shift.
            dropped = 0.0
            if relay.offset_s < 0:
                want = -relay.offset_s + (loop.time() - t0)
                dropped = max(0.0, min(want, burst_s - MIN_KEEP_S))
                cut = frame_sync(buf, int(dropped * bps))
                del buf[:cut]
                dropped = cut / bps
                if dropped + 0.05 < want:
                    _LOGGER.info(
                        "Sonos relay: burst only %.1fs, advanced %.1fs of %.1fs",
                        burst_s,
                        dropped,
                        want,
                    )
            elif relay.offset_s > 0:
                # Hold back: keep reading (so the upstream doesn't stall) and
                # forward everything after the delay.
                hold_until = t0 + relay.offset_s
                while loop.time() < hold_until:
                    try:
                        chunk = await asyncio.wait_for(
                            upstream.content.readany(), hold_until - loop.time()
                        )
                    except TimeoutError:
                        break
                    if not chunk:
                        break
                    buf += chunk

            relay.stats = {
                "burst_s": round(burst_s, 1),
                "advanced_s": round(dropped, 2),
                "kbit": br or None,
            }
            _LOGGER.info(
                "Sonos relay: %s burst=%.1fs offset=%+.1fs advanced=%.2fs (%s kbit/s)",
                relay.upstream[:60],
                burst_s,
                relay.offset_s,
                dropped,
                br or "?",
            )

            # 3. Pass through.
            await response.write(bytes(buf))
            while chunk := await upstream.content.readany():
                await response.write(chunk)
        except (ConnectionResetError, asyncio.CancelledError, ClientError):
            # Sonos hung up (stop / track change) or upstream ended.
            pass
        finally:
            upstream.release()
        return response

    async def _handle_line_in(
        self, request: web.Request, relay: RelaySession, token: str
    ) -> web.StreamResponse:
        """Serve a line-in from its shared buffer."""
        response = web.StreamResponse(
            headers={
                "Content-Type": "audio/mpeg",
                "Cache-Control": "no-cache",
                "icy-br": str(BITRATE),
                "icy-name": relay.title,
            }
        )
        await response.prepare(request)
        if request.method == "HEAD":
            return response
        lag = max(MIN_LAG_S, ZONE_LAG_S + relay.offset_s)
        _LOGGER.info(
            "Line-in %s: %s starts %.1fs behind live",
            relay.upstream,
            request.remote,
            lag,
        )
        cursor = Cursor()
        cursors = self.cursors.pop(token, [])
        self.cursors[token] = [*cursors[-7:], cursor]
        while len(self.cursors) > 2 * MAX_SESSIONS:
            self.cursors.pop(next(iter(self.cursors)))
        try:
            async with contextlib.aclosing(relay.line_in.listen(lag, cursor)) as audio:
                async for chunk in audio:
                    await response.write(chunk)
        except ConnectionError:
            pass  # The player hung up (stop / other source).
        return response

    async def _handle_track(
        self, request: web.Request, relay: RelaySession
    ) -> web.StreamResponse:
        """Serve a finite file with Content-Length and byte ranges."""
        try:
            upstream = await self._resolve(relay.upstream)
        except (ClientError, TimeoutError) as err:
            _LOGGER.warning("Sonos relay: cannot open %s: %s", relay.upstream, err)
            raise web.HTTPBadGateway from err

        total: int | None = None
        if match := _TOTAL_RE.search(upstream.headers.get("Content-Range", "")):
            total = int(match.group(1))
        elif upstream.headers.get("Content-Length", "").isdigit():
            total = int(upstream.headers["Content-Length"])

        start, end = 0, (total - 1) if total else None
        if total and (rng := _RANGE_RE.match(request.headers.get("Range", ""))):
            start = int(rng.group(1))
            if rng.group(2):
                end = min(int(rng.group(2)), total - 1)
            if start >= total:
                upstream.release()
                raise web.HTTPRequestRangeNotSatisfiable(
                    headers={"Content-Range": f"bytes */{total}"}
                )

        headers = {
            "Content-Type": upstream.headers.get("Content-Type", "audio/mpeg"),
            "Accept-Ranges": "bytes",
        }
        status = 200
        if total:
            headers["Content-Length"] = str(end - start + 1)
            if start or end != total - 1:
                status = 206
                headers["Content-Range"] = f"bytes {start}-{end}/{total}"
        response = web.StreamResponse(status=status, headers=headers)
        await response.prepare(request)
        if request.method == "HEAD":
            upstream.release()
            return response

        remaining = (end - start + 1) if total else None
        skip = start
        try:
            # The Raumfeld relay ignores Range requests, so skip by reading.
            while chunk := await upstream.content.readany():
                if skip:
                    if len(chunk) <= skip:
                        skip -= len(chunk)
                        continue
                    chunk = chunk[skip:]
                    skip = 0
                if remaining is not None:
                    chunk = chunk[:remaining]
                    remaining -= len(chunk)
                await response.write(chunk)
                if remaining == 0:
                    break
        except (ConnectionResetError, asyncio.CancelledError, ClientError):
            pass
        finally:
            upstream.release()
        return response


class RelayView(HomeAssistantView):
    """Serves relayed streams to Sonos speakers (no HA auth: random token)."""

    url = RELAY_PATH + "/{token}"
    name = f"api:{DOMAIN}:relay"
    requires_auth = False

    def __init__(self, relay: StreamRelay) -> None:
        self._relay = relay

    async def get(self, request: web.Request, token: str) -> web.StreamResponse:
        """Stream the relayed audio."""
        return await self._relay.handle(request, token)

    async def head(self, request: web.Request, token: str) -> web.StreamResponse:
        """Headers only (Sonos probes tracks before playing)."""
        return await self._relay.handle(request, token)
