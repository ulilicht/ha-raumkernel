"""Hand a track the Sonos plays from a network share over to a Raumfeld zone.

Sonos and Raumfeld can index the same SMB share.  Sonos names a track
``x-file-cifs://<host>/<share path>/<file>``; the Raumfeld library lists the
share under ``0/My Music/ByFolder`` as "<folder> on <host>" and names the
track ``<folder id>/<file>``.  So the file path below the share's folder maps
one to one, and the Raumfeld zone can start that folder *at that track*
(``dlna-playcontainer://…&fii=<index>``) and continue with the next tracks
of the folder.

Used when a Sonos that plays such a track becomes the master of a group with
Raumfeld rooms: the Raumfeld zone takes over the track at the Sonos'
position, then the Sonos is attached to the zone and follows it as usual.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, unquote, urlsplit

from aiohttp import ClientError, ClientTimeout
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

if TYPE_CHECKING:
    from .api import RaumfeldApiClient
    from .sync import TrackAligner

_LOGGER = logging.getLogger(__name__)

CIFS_SCHEME = "x-file-cifs://"
FOLDER_ROOT = "0/My Music/ByFolder"
CONTENT_DIRECTORY_SID = "urn:upnp-org:serviceId:ContentDirectory"
RAUMFELD_CONFIG_PORT = 47365
MEDIA_SERVER_TYPE = "urn:schemas-upnp-org:device:MediaServer:1"
BROWSE_CACHE_S = 120.0
START_TIMEOUT_S = 12.0
# Seek the zone a bit ahead: the seek itself takes a moment.
SEEK_LEAD_S = 1.0
# Not worth seeking right at the start of a track.
MIN_SEEK_S = 3.0

# "<folder> on <host>" (the word in between may be localised)
_FOLDER_TITLE = re.compile(r"^(?P<folder>.+)\s+\S+\s+(?P<host>\S+)$")


@dataclass
class SonosTrack:
    """What a Sonos coordinator is playing."""

    uri: str
    position: float
    state: str
    at: float


@dataclass
class RaumfeldTrack:
    """A Raumfeld library track inside a folder container."""

    container_id: str
    index: int
    item_id: str
    file_name: str


def container_uri(media_server_udn: str, container_id: str, index: int) -> str:
    """AVTransport URI that plays a container starting at track ``index``."""
    return (
        "dlna-playcontainer://"
        + quote(media_server_udn, safe="")
        + "?sid="
        + quote(CONTENT_DIRECTORY_SID, safe="")
        + "&cid="
        + quote(container_id, safe="")
        + "&md=0&fii="
        + str(index)
    )


def split_cifs(uri: str) -> tuple[str, list[str]] | None:
    """``x-file-cifs://host/a/b/c.mp3`` → ("host", ["a", "b", "c.mp3"])."""
    if not uri or not uri.lower().startswith(CIFS_SCHEME):
        return None
    parts = [unquote(p) for p in uri[len(CIFS_SCHEME) :].split("/") if p]
    if len(parts) < 2:
        return None
    return parts[0], parts[1:]


def _same(a: str, b: str) -> bool:
    return a.casefold() == b.casefold()


def _tail(item_id: str) -> str:
    return unquote(item_id.rsplit("/", 1)[-1])


def _secs(hms: str | None) -> float | None:
    try:
        h, m, s = (int(x) for x in (hms or "").split(":"))
    except ValueError:
        return None
    return float(h * 3600 + m * 60 + s)


class ShareHandover:
    """Translates Sonos share tracks into Raumfeld library tracks."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: RaumfeldApiClient,
        aligner: TrackAligner,
    ) -> None:
        self.hass = hass
        self.client = client
        self.aligner = aligner
        self.rf_host: str | None = None
        self._media_server: tuple[str, str] | None = None  # (host, udn)
        self._browse_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        # hosts seen serving Raumfeld media (candidates for the RF host)
        self._candidates: set[str] = set()

    # ---------------------------------------------------------------- Sonos

    async def async_sonos_track(self, sonos_entity_id: str) -> SonosTrack | None:
        soco = self.aligner._soco(sonos_entity_id)  # noqa: SLF001
        if soco is None:
            return None

        def _get() -> SonosTrack | None:
            info = soco.get_current_track_info()
            state = soco.get_current_transport_info()["current_transport_state"]
            pos = _secs(info.get("position"))
            return SonosTrack(
                uri=info.get("uri") or "",
                position=pos or 0.0,
                state=state,
                at=time.monotonic(),
            )

        try:
            return await self.hass.async_add_executor_job(_get)
        except Exception as err:  # noqa: BLE001 - SoCo raises many types
            _LOGGER.debug("Could not read Sonos track of %s: %s", sonos_entity_id, err)
            return None

    # ------------------------------------------------------------- Raumfeld

    async def _browse(self, object_id: str) -> list[dict[str, Any]]:
        now = time.monotonic()
        cached = self._browse_cache.get(object_id)
        if cached and now - cached[0] < BROWSE_CACHE_S:
            return cached[1]
        items = await self.client.browse(object_id)
        if items:
            self._browse_cache[object_id] = (now, items)
        return items

    async def async_locate(self, uri: str) -> RaumfeldTrack | None:
        """Find the Raumfeld library track for a Sonos ``x-file-cifs`` URI."""
        split = split_cifs(uri)
        if split is None:
            return None
        host, path = split
        for folder in await self._browse(FOLDER_ROOT):
            if not folder.get("isContainer"):
                continue
            match = _FOLDER_TITLE.match(folder.get("title") or "")
            if not match or not _same(match["host"], host):
                continue
            name = match["folder"]
            # The folder is somewhere in the share path; the rest is relative.
            for pos in range(len(path) - 1):
                if _same(path[pos], name):
                    found = await self._find_in(folder["id"], path[pos + 1 :])
                    if found:
                        return found
        _LOGGER.debug("No Raumfeld library folder holds %s", uri)
        return None

    async def _find_in(self, container_id: str, rel: list[str]) -> RaumfeldTrack | None:
        for segment in rel[:-1]:
            children = await self._browse(container_id)
            sub = next(
                (
                    c
                    for c in children
                    if c.get("isContainer")
                    and (
                        _same(c.get("title") or "", segment)
                        or _same(_tail(c.get("id") or ""), segment)
                    )
                ),
                None,
            )
            if sub is None:
                return None
            container_id = sub["id"]
        file_name = rel[-1]
        children = await self._browse(container_id)
        for exact in (True, False):
            for index, child in enumerate(children):
                if child.get("isContainer"):
                    continue
                tail = _tail(child.get("id") or "")
                if tail == file_name if exact else _same(tail, file_name):
                    return RaumfeldTrack(container_id, index, child["id"], file_name)
        return None

    def note_url(self, url: str | None) -> None:
        """Remember a host that served Raumfeld media (candidate RF host)."""
        if url and url.startswith("http") and (host := urlsplit(url).hostname):
            if self._media_server is None and host != self.rf_host:
                self._candidates.add(host)

    async def async_media_server(self, hosts: list[str]) -> tuple[str, str] | None:
        """(host, UDN) of the Raumfeld MediaServer, probing candidate hosts."""
        if self._media_server:
            return self._media_server
        session = async_get_clientsession(self.hass)
        seen: set[str] = set()
        for host in [self.rf_host, *hosts, *self._candidates]:
            if not host or host in seen:
                continue
            seen.add(host)
            try:
                async with session.get(
                    f"http://{host}:{RAUMFELD_CONFIG_PORT}/listDevices",
                    timeout=ClientTimeout(total=4),
                ) as resp:
                    text = await resp.text()
            except (ClientError, TimeoutError, ValueError):
                continue
            for tag in re.findall(r"<device\b[^>]*>[^<]*", text):
                if MEDIA_SERVER_TYPE in tag and "raumfeld" in tag.lower():
                    udn = re.search(r"udn=['\"]([^'\"]+)", tag)
                    if udn:
                        self.rf_host = host
                        self._media_server = (host, udn.group(1))
                        return self._media_server
        return None

    # ------------------------------------------------------------- handover

    async def async_handover(
        self, sonos_entity_id: str, room: Any, hosts: list[str]
    ) -> bool:
        """Start the Sonos' share track on ``room``'s zone at its position.

        Returns True if the Raumfeld zone took over (and is playing it).
        """
        sonos = await self.async_sonos_track(sonos_entity_id)
        if sonos is None or sonos.state != "PLAYING":
            return False
        if split_cifs(sonos.uri) is None:
            _LOGGER.debug(
                "Sonos %s plays %s - not a share track, no handover",
                sonos_entity_id,
                sonos.uri[:80],
            )
            return False
        track = await self.async_locate(sonos.uri)
        if track is None:
            _LOGGER.info(
                "Sonos bridge: %s is not in the Raumfeld library, no handover",
                unquote(sonos.uri),
            )
            return False
        server = await self.async_media_server(hosts)
        if server is None:
            _LOGGER.warning("Sonos bridge: Raumfeld MediaServer not found")
            return False

        for index in dict.fromkeys((track.index, self._track_index(track))):
            if index is None:
                continue
            uri = container_uri(server[1], track.container_id, index)
            _LOGGER.info(
                "Sonos bridge: handing %s over to Raumfeld room %s (track %d)",
                track.file_name,
                room.entity_id,
                index,
            )
            await self.client.load_uri(room.room_udn, uri)
            playing = await self._wait_track(room, track.file_name)
            if playing is None:
                return False
            if playing:
                break
        else:
            _LOGGER.warning("Sonos bridge: Raumfeld did not start %s", track.file_name)
            return False

        target = sonos.position + (time.monotonic() - sonos.at) + SEEK_LEAD_S
        if target >= MIN_SEEK_S:
            await self.client.seek(room.room_udn, target)
        return True

    def _track_index(self, track: RaumfeldTrack) -> int | None:
        """Index among tracks only (in case the zone skips sub-folders)."""
        cached = self._browse_cache.get(track.container_id)
        if not cached:
            return None
        items = [c for c in cached[1] if not c.get("isContainer")]
        for i, child in enumerate(items):
            if child.get("id") == track.item_id:
                return i
        return None

    async def _wait_track(self, room: Any, file_name: str) -> bool | None:
        """Wait for the zone to play our file.

        True: playing it.  False: playing another track (wrong index).
        None: nothing started.
        """
        deadline = time.monotonic() + START_TIMEOUT_S
        other_since: float | None = None
        while time.monotonic() < deadline:
            # Raumfeld track URLs carry the file path encoded twice.
            content = unquote(unquote(room.media_content_id or ""))
            if room.state == "playing":
                if content.endswith("/" + file_name):
                    return True
                # Give the zone a moment: it may still report the old track.
                other_since = other_since or time.monotonic()
                if time.monotonic() - other_since > 3.0:
                    return False
            await asyncio.sleep(0.2)
        return None
