"""Sonos bridge: let Sonos speakers join Raumfeld zones.

Raumfeld and Sonos cannot share a native group (each ecosystem only syncs its
own renderers), and Home Assistant's join dialog only offers players of the
same integration.  This module therefore exposes every configured Sonos
media_player as a *proxy* player of this integration.  When a proxy joins a
Raumfeld zone ("attaches" to an anchor room), the bridge mirrors the zone onto
the Sonos speaker:

* the zone's current stream/track URI is played on the Sonos (via HA's Sonos
  integration), re-sent whenever the zone changes track or station;
* play / pause / stop of the zone is mirrored;
* for regular tracks the Sonos is seeked to the zone's position;
* several Sonos proxies attached to the same zone are put into one native
  Sonos group, so they are perfectly in sync with each other.

Sync between Raumfeld and Sonos is approximate (two independent streams with
different buffers).  Only sources with a plain HTTP URL (TuneIn/radio, the
Raumfeld library, URLs, line-in) can be mirrored; Spotify Connect cannot.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from homeassistant.components.media_player import (
    BrowseMedia,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_ENTITY_ID, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import ATTR_BRIDGE_TARGET, CONF_LINE_INS, CONF_SONOS_ENTITIES, DOMAIN
from .handover import ShareHandover
from .line_in import ZONE_LAG_S, parse_receiver
from .relay import StreamRelay, has_audio_path
from .sync import DEFAULT_SEEK_LATENCY_S, TrackAligner

if TYPE_CHECKING:
    from .api import RaumfeldApiClient

_LOGGER = logging.getLogger(__name__)

MP_DOMAIN = "media_player"
STORAGE_VERSION = 1
# Raumfeld zones pass through short TRANSITIONING / empty-URI phases on every
# track or station change; wait for them to settle before mirroring.
SYNC_DEBOUNCE_S = 1.0
# A new track/station URI while playing is acted on almost immediately.
FAST_SYNC_S = 0.3
# A non-HTTP source must still be there this much later to count.
UNSUPPORTED_CONFIRM_S = 2.0
# A zone position this far off its expected value means someone seeked.
POSITION_JUMP_S = 3.0
# After we start a stream on a Sonos, ignore "foreign content" detection for a
# while (the Sonos reports intermediate states while buffering).
FOREIGN_GRACE_S = 20.0

# How long to wait for a line-in to fill its buffer.
LINE_IN_FILL_TIMEOUT_S = 12.0
# The Sonos needs longer than Raumfeld to start a stream: how much closer to live
# it starts at first.  The rest (it differs from start to start) is measured.
LINE_IN_START_S = -1.4
# A zone that is back on its plain line-in this soon after we switched it to the
# buffered one does not accept that: mirror it without delaying the zone.
LINE_IN_SWITCH_GRACE_S = 20.0
# When to measure how far the Sonos is off after it was started, then regularly
# (the clocks of the two systems differ a little).
LINE_IN_MEASURE_AT_S = (3.0, 20.0, 60.0)
LINE_IN_MEASURE_EVERY_S = 300.0
# Smaller errors are not worth a (barely audible) jump, larger ones not credible.
LINE_IN_TOLERANCE_S = 0.08
LINE_IN_MAX_ERROR_S = 3.0

STATUS_IDLE = "idle"
STATUS_MIRRORING = "mirroring"
STATUS_UNSUPPORTED = "unsupported_source"
STATUS_ERROR = "error"


_SONOS_RADIO_SCHEMES = (
    "x-rincon-mp3radio:",
    "x-sonosapi-stream:",
    "x-sonosapi-hls:",
    "hls-radio:",
    "aac:",
)


def _is_radio(upnp_class: str | None) -> bool:
    return "audiobroadcast" in (upnp_class or "").lower()


def _is_line_in(upnp_class: str | None) -> bool:
    """Line-in of a Raumfeld device (a subclass of audioBroadcast)."""
    return "audiobroadcast.linein" in (upnp_class or "").lower()


def _is_line_in_url(uri: str) -> bool:
    """Stream address of a line-in (Raumfeld device or a compatible receiver)."""
    return uri.startswith("http://") and uri.endswith(":8888/stream.flac")


def _is_sonos_radio(attributes: Mapping[str, Any]) -> bool:
    """Whether a Sonos plays a live station, which has no tracks to skip.

    Services with skippable stations (e.g. Pandora) report a track duration.
    """
    if attributes.get("media_duration"):
        return False
    uri = str(attributes.get("media_content_id") or "")
    return bool(attributes.get("media_channel")) or uri.startswith(_SONOS_RADIO_SCHEMES)


def _uri_core(uri: str) -> str:
    """Host + path of a URI, used to recognise our stream on the Sonos."""
    if "://" not in uri:
        return uri
    parts = urlsplit("http://" + uri.split("://", 1)[1])
    return f"{parts.netloc}{parts.path}"


def _sonos_uri(uri: str, radio: bool) -> str:
    """Translate a Raumfeld stream URI into something Sonos plays nicely."""
    if radio and uri.startswith("http://"):
        # Tell Sonos it is an endless radio stream (same as SoCo force_radio).
        return "x-rincon-mp3radio://" + uri[len("http://") :]
    return uri


def bridge_identity(hass: HomeAssistant, target: str) -> tuple[str, str]:
    """Stable unique id part and display name for a bridged Sonos."""
    reg_entry = er.async_get(hass).async_get(target)
    base_name = None
    if reg_entry:
        base_name = reg_entry.name or reg_entry.original_name
    if not base_name and (st := hass.states.get(target)):
        base_name = st.name
    base_name = base_name or target.split(".", 1)[-1]
    uid = reg_entry.unique_id if reg_entry else target
    return uid, base_name


def bridge_device_info(hass: HomeAssistant, target: str) -> dict[str, Any]:
    """Device info shared by the proxy player and its offset slider."""
    uid, base_name = bridge_identity(hass, target)
    return {
        "identifiers": {(DOMAIN, f"sonos_bridge_{uid}")},
        "name": f"{base_name} (Raumfeld)",
        "manufacturer": "Sonos",
        "model": "Raumfeld zone bridge",
    }


class SonosBridgeManager:
    """Keeps attached Sonos proxies in step with their Raumfeld anchor room."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, client: RaumfeldApiClient
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.client = client
        self.relay = StreamRelay(hass)
        # sonos entity_id -> sync offset in seconds (negative = Sonos earlier)
        self.offsets: dict[str, float] = {}
        # Line-ins are synced by measuring; this is what the user adds to it.
        self.line_in_offsets: dict[str, float] = {}
        # sonos entity_id -> start value (see LINE_IN_START_S) that fitted last
        self._line_in_start: dict[str, float] = {}
        # sonos entity_id -> callback: there is a new measurement
        self.line_in_listeners: dict[str, Callable[[], None]] = {}
        # Tracks: desired Sonos-vs-Raumfeld offset (negative = Sonos earlier)
        # and the learned latency of a Sonos seek.
        # anchor UDN -> time its zone was switched to the buffered line-in
        self._line_in_switched: dict[str, float] = {}
        # sonos entity_id -> (line-in URL, relay path) it plays without a zone
        self._own_line_in: dict[str, tuple[str, str]] = {}
        # line-in URL -> title, to find it again in the Raumfeld library
        self._line_in_titles: dict[str, str] = {}
        self.track_offsets: dict[str, float] = {}
        self.seek_latency: dict[str, float] = {}
        self.aligner = TrackAligner(hass)
        self.handover = ShareHandover(hass, client, self.aligner)
        self._align_tasks: dict[str, asyncio.Task] = {}
        # Sonos coordinators we muted for alignment (to restore afterwards).
        self._muted_by_us: set[str] = set()
        self.targets: list[str] = list(entry.options.get(CONF_SONOS_ENTITIES, []))
        # Selectable network line-ins: name -> stream URL
        self.receivers: dict[str, str] = dict(
            parse_receiver(line) for line in entry.options.get(CONF_LINE_INS, [])
        )
        # sonos entity_id -> relay path of the line-in it was started with
        self._line_in_paths: dict[str, str] = {}
        self._measure_tasks: dict[str, asyncio.Task] = {}
        # Latest measurements of how far a Sonos is ahead of its zone
        self.line_in_measured: list[dict[str, Any]] = []
        self._store: Store = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.sonos_bridge.{entry.entry_id}"
        )
        # sonos entity_id -> anchor room UDN (insertion order = attach order)
        self._attached: dict[str, str] = {}
        # room UDN -> RaumfeldMediaPlayer
        self.rooms: dict[str, Any] = {}
        # sonos entity_id -> SonosBridgePlayer
        self.proxies: dict[str, SonosBridgePlayer] = {}
        # coordinator sonos entity_id -> URI we last started on it
        self._sent: dict[str, str] = {}
        self._sent_at: dict[str, float] = {}
        # coordinator -> content id the Sonos reported for our stream.  Sonos
        # resolves redirects / playlists (e.g. TuneIn Tune.ashx → real stream
        # URL), so this often differs from what we sent.
        self._observed: dict[str, str] = {}
        # anchor UDN -> (state, uri) seen at the last sync
        self._anchor_seen: dict[str, tuple[str | None, str]] = {}
        # sonos entities we put into a native Sonos group ourselves
        self._bridge_grouped: set[str] = set()
        self._pending: dict[str, Callable[[], None]] = {}
        self._pending_at: dict[str, float] = {}
        # anchor -> non-HTTP URI seen once (confirmed on the next sync)
        self._unsupported_seen: dict[str, str] = {}
        # anchor -> ((uri, state), position, time) for seek detection
        self._pos_seen: dict[str, tuple] = {}
        self._seek_ignore: set[str] = set()
        self._locks: dict[str, asyncio.Lock] = {}
        self.status: dict[str, str] = {}

    # ------------------------------------------------------------------ setup

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        for sonos, anchor in data.get("attached", {}).items():
            if sonos in self.targets:
                self._attached[sonos] = anchor
        for key, target in (
            ("offsets", self.offsets),
            ("line_in_trim", self.line_in_offsets),
            ("line_in_start", self._line_in_start),
            ("track_offsets", self.track_offsets),
            ("seek_latency", self.seek_latency),
        ):
            target.update(
                {s: float(v) for s, v in data.get(key, {}).items() if s in self.targets}
            )
        self.line_in_measured = data.get("line_in_measured", [])
        self.handover.rf_host = data.get("rf_host")
        self.relay.zone_tokens.update(data.get("line_in_tokens", {}))
        self._line_in_titles.update(data.get("line_in_titles", {}))

    def _save(self) -> None:
        self._store.async_delay_save(
            lambda: {
                "attached": dict(self._attached),
                "offsets": dict(self.offsets),
                "line_in_trim": dict(self.line_in_offsets),
                "line_in_start": dict(self._line_in_start),
                "line_in_measured": list(self.line_in_measured),
                "track_offsets": dict(self.track_offsets),
                "seek_latency": dict(self.seek_latency),
                "rf_host": self.handover.rf_host,
                "line_in_tokens": dict(self.relay.zone_tokens),
                "line_in_titles": dict(self._line_in_titles),
            },
            1.0,
        )

    @callback
    def set_track_offset(self, sonos: str, offset_s: float) -> None:
        """Change the track offset; re-align if a track is mirrored."""
        self.track_offsets[sonos] = offset_s
        self._save()
        anchor = self.anchor_room(sonos)
        targets = self.attached_to(anchor.room_udn) if anchor else []
        if anchor and targets and not _is_radio(anchor.upnp_class):
            self._schedule_align(targets[0], anchor)

    @callback
    def set_offset(self, sonos: str, offset_s: float) -> None:
        """Change the sync offset; re-start the stream so it takes effect."""
        self.offsets[sonos] = offset_s
        self._save()
        if anchor := self._attached.get(sonos):
            targets = self.attached_to(anchor)
            if targets:
                self._sent.pop(targets[0], None)
            self.schedule_sync(anchor, delay=0.5)

    @callback
    def set_line_in_offset(self, sonos: str, offset_s: float) -> None:
        """Change the line-in offset; takes effect in the running stream."""
        change = offset_s - self.line_in_offsets.get(sonos, 0.0)
        self.line_in_offsets[sonos] = offset_s
        self._save()
        if sonos in self._measure_tasks and (
            cursor := self.relay.cursor(self._line_in_paths[sonos])
        ):
            cursor.move_s -= change

    @callback
    def async_unload(self) -> None:
        for cancel in self._pending.values():
            cancel()
        self._pending.clear()
        for task in self._align_tasks.values():
            task.cancel()
        self._align_tasks.clear()
        for task in self._measure_tasks.values():
            task.cancel()
        self._measure_tasks.clear()
        self.relay.stop()

    # ------------------------------------------------------------ registries

    @callback
    def register_room(self, room: Any) -> None:
        self.rooms[room.room_udn] = room

    @callback
    def unregister_room(self, room: Any) -> None:
        if self.rooms.get(room.room_udn) is room:
            self.rooms.pop(room.room_udn)

    @callback
    def register_proxy(self, proxy: SonosBridgePlayer) -> None:
        self.proxies[proxy.target] = proxy

    @callback
    def unregister_proxy(self, proxy: SonosBridgePlayer) -> None:
        if self.proxies.get(proxy.target) is proxy:
            self.proxies.pop(proxy.target)

    # --------------------------------------------------------------- queries

    def anchor_of(self, sonos: str) -> str | None:
        return self._attached.get(sonos)

    def anchor_room(self, sonos: str) -> Any | None:
        anchor = self._attached.get(sonos)
        return self.rooms.get(anchor) if anchor else None

    def attached_to(self, anchor_udn: str) -> list[str]:
        return [s for s, a in self._attached.items() if a == anchor_udn]

    def _zone_udns(self, room: Any) -> set[str]:
        return set(room.zone_member_udns or []) | {room.room_udn}

    def proxies_in_zone_of(self, room: Any) -> list[str]:
        """Proxy entity_ids attached to any room of `room`'s zone."""
        udns = self._zone_udns(room)
        result = []
        for sonos, anchor in self._attached.items():
            proxy = self.proxies.get(sonos)
            if anchor in udns and proxy and proxy.entity_id:
                result.append(proxy.entity_id)
        return result

    def proxy_entity_for(self, sonos: str) -> str | None:
        proxy = self.proxies.get(sonos)
        return proxy.entity_id if proxy else None

    # ------------------------------------------------------- attach / detach

    async def async_attach(self, sonos: str, anchor_udn: str) -> None:
        if sonos not in self.targets:
            _LOGGER.warning("%s is not configured for the Sonos bridge", sonos)
            return
        old = self._attached.get(sonos)
        if old == anchor_udn:
            return
        if old:
            await self.async_detach(sonos, stop=False)
        _LOGGER.info(
            "Sonos bridge: attaching %s to Raumfeld room %s", sonos, anchor_udn
        )
        self._attached[sonos] = anchor_udn
        self._save()
        # Force a fresh mirror on the next sync.
        self._anchor_seen.pop(anchor_udn, None)
        for s in self.attached_to(anchor_udn):
            self._sent.pop(s, None)
        self._refresh_entities(anchor_udn)
        self.schedule_sync(anchor_udn, delay=0.1)

    async def async_handover(self, sonos: str, room: Any) -> bool:
        """Let ``room`` take over the share track ``sonos`` is playing.

        Used when the Sonos is the group's master: the Raumfeld zone starts
        the same file (and its folder) at the Sonos' position; the Sonos is
        then attached and follows the zone.  Best effort: on any failure the
        Sonos simply follows whatever the zone plays.
        """
        if sonos not in self.targets:
            return False
        if upstream := self._playing_line_in(sonos):
            try:
                await self._load_buffered(room.room_udn, upstream)
            except Exception as err:  # pylint: disable=broad-except
                _LOGGER.warning("Sonos bridge: cannot share line-in: %s", err)
                return False
            return True
        hosts = []
        for player in self.rooms.values():
            for url in (player.media_content_id, player.media_image_url):
                if url and url.startswith("http"):
                    hosts.append(urlsplit(url).hostname)
        known = self.handover.rf_host
        try:
            done = await self.handover.async_handover(sonos, room, hosts)
        except Exception:  # noqa: BLE001 - never break grouping over this
            _LOGGER.exception("Sonos bridge: handover of %s failed", sonos)
            return False
        if self.handover.rf_host != known:
            self._save()
        return done

    async def async_drop_room(self, room: Any) -> bool:
        """Take a Raumfeld room the Sonos follow out of the group.

        Other rooms of the zone take its place.  Without any, the Sonos go on
        alone and the room stops; returns True then (nothing left to do).
        """
        udn = room.room_udn
        targets = self.attached_to(udn)
        if not targets:
            return False
        others = [u for u in self._zone_udns(room) if u != udn and u in self.rooms]
        if others:
            for sonos in targets:
                self._attached[sonos] = others[0]
            self._anchor_seen.pop(udn, None)
            self._save()
            self._refresh_entities(others[0])
            self.schedule_sync(others[0])
            return False
        coordinator, *followers = targets
        upstream = self._line_in_source(room)
        path = self._line_in_paths.get(coordinator)
        for sonos in targets:
            await self.async_detach(sonos, stop=False, restore=False)
        if upstream and path:
            # Its stream does not depend on the zone and simply goes on.
            self._own_line_in[coordinator] = (upstream, path)
        if followers:
            await self._call("join", coordinator, group_members=followers)
        await self.client.stop(udn)
        return True

    async def async_detach(
        self, sonos: str, stop: bool = True, restore: bool = True
    ) -> None:
        anchor = self._attached.pop(sonos, None)
        if anchor is None:
            return
        _LOGGER.info("Sonos bridge: detaching %s from Raumfeld room %s", sonos, anchor)
        self._save()
        self._sent.pop(sonos, None)
        self._observed.pop(sonos, None)
        if task := self._align_tasks.pop(sonos, None):
            task.cancel()
        if task := self._measure_tasks.pop(sonos, None):
            task.cancel()
        await self._unmute_after_align(sonos)
        self.status[sonos] = STATUS_IDLE
        if sonos in self._bridge_grouped:
            self._bridge_grouped.discard(sonos)
            await self._call("unjoin", sonos)
        elif stop:
            await self._call("media_stop", sonos)
        # Remaining Sonos of that anchor: re-elect coordinator & re-mirror.
        remaining = self.attached_to(anchor)
        if remaining:
            self._sent.pop(remaining[0], None)
            self._anchor_seen.pop(anchor, None)
            self.schedule_sync(anchor)
        elif restore:
            self.hass.async_create_task(self._restore_line_in(anchor))
        self._refresh_entities(anchor)
        proxy = self.proxies.get(sonos)
        if proxy and proxy.hass:
            proxy.async_write_ha_state()

    @callback
    def _refresh_entities(self, anchor_udn: str) -> None:
        """Re-publish group_members of every entity in the anchor's zone."""
        anchor = self.rooms.get(anchor_udn)
        udns = self._zone_udns(anchor) if anchor else {anchor_udn}
        for udn in udns:
            room = self.rooms.get(udn)
            if room and room.hass and room.entity_id:
                room.async_write_ha_state()
        for proxy in self.proxies.values():
            if proxy.hass and proxy.entity_id:
                proxy.async_write_ha_state()

    # ------------------------------------------------------------------ sync

    @callback
    def room_updated(self, room_udn: str) -> None:
        """Called by a Raumfeld room entity after each state update."""
        # The update may concern any room of a zone; anchors in it must follow.
        room = self.rooms.get(room_udn)
        udns = self._zone_udns(room) if room else {room_udn}
        for anchor_udn in {a for a in self._attached.values() if a in udns}:
            self._check_position_jump(anchor_udn)
        for sonos, anchor_udn in list(self._attached.items()):
            if anchor_udn not in udns:
                continue
            self.schedule_sync(anchor_udn, delay=self._sync_delay(anchor_udn))
            # Title, artwork and buttons of the proxy follow the zone.
            proxy = self.proxies.get(sonos)
            if proxy and proxy.hass and proxy.entity_id:
                proxy.async_write_ha_state()

    def _sync_delay(self, anchor_udn: str) -> float:
        """React fast to a new track/station, debounce everything else."""
        anchor = self.rooms.get(anchor_udn)
        targets = self.attached_to(anchor_udn)
        if anchor is None or not targets:
            return SYNC_DEBOUNCE_S
        uri = anchor.media_content_id or ""
        if (
            anchor.state == MediaPlayerState.PLAYING
            and uri.startswith(("http://", "https://"))
            and self._sent.get(targets[0]) != uri
        ):
            return FAST_SYNC_S
        return SYNC_DEBOUNCE_S

    @callback
    def zone_seeked(self, anchor_udn: str) -> None:
        """The zone jumped to another position: re-align its Sonos."""
        anchor = self.rooms.get(anchor_udn)
        targets = self.attached_to(anchor_udn)
        if anchor is None or not targets or _is_radio(anchor.upnp_class):
            return
        coordinator = targets[0]
        if self._sent.get(coordinator) != (anchor.media_content_id or ""):
            return
        # The jump will also show up in the zone's position updates.
        self._seek_ignore.add(anchor_udn)
        async_call_later(
            self.hass, 4.0, lambda _now: self._seek_ignore.discard(anchor_udn)
        )

        async def _realign() -> None:
            await self._mute_for_align(coordinator)
            await asyncio.sleep(0.8)  # let the zone settle at the new position
            self._schedule_align(coordinator, anchor)

        self.hass.async_create_task(_realign())

    def _check_position_jump(self, anchor_udn: str) -> None:
        """Detect seeks done elsewhere (Raumfeld app, the room's own player)."""
        anchor = self.rooms.get(anchor_udn)
        if anchor is None:
            return
        pos = anchor.media_position
        now = dt_util.utcnow()
        key = (anchor.media_content_id or "", anchor.state)
        prev = self._pos_seen.get(anchor_udn)
        self._pos_seen[anchor_udn] = (key, pos, now)
        if (
            prev is None
            or pos is None
            or prev[1] is None
            or prev[0] != key
            or anchor.state != MediaPlayerState.PLAYING
            or anchor_udn in self._seek_ignore
        ):
            return
        expected = prev[1] + (now - prev[2]).total_seconds()
        if abs(pos - expected) > POSITION_JUMP_S:
            _LOGGER.info(
                "Sonos bridge: zone %s jumped %.0fs → %.0fs, re-aligning",
                anchor.name,
                expected,
                pos,
            )
            self.zone_seeked(anchor_udn)

    @callback
    def schedule_sync(self, anchor_udn: str, delay: float = SYNC_DEBOUNCE_S) -> None:
        """Schedule a sync; a pending one is never pushed further out."""
        loop_time = self.hass.loop.time()
        pending = self._pending.get(anchor_udn)
        if pending and self._pending_at.get(anchor_udn, 0) <= loop_time + delay:
            return
        if pending:
            pending()

        @callback
        def _fire(_now: Any) -> None:
            self._pending.pop(anchor_udn, None)
            self._pending_at.pop(anchor_udn, None)
            self.hass.async_create_task(self._async_sync(anchor_udn))

        self._pending[anchor_udn] = async_call_later(self.hass, delay, _fire)
        self._pending_at[anchor_udn] = loop_time + delay

    async def _async_sync(self, anchor_udn: str) -> None:
        lock = self._locks.setdefault(anchor_udn, asyncio.Lock())
        async with lock:
            try:
                await self._async_sync_locked(anchor_udn)
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Sonos bridge: sync for %s failed", anchor_udn)

    async def _async_sync_locked(self, anchor_udn: str) -> None:
        targets = [
            s
            for s in self.attached_to(anchor_udn)
            if (st := self.hass.states.get(s)) and st.state != STATE_UNAVAILABLE
        ]
        anchor = self.rooms.get(anchor_udn)
        if not targets or anchor is None:
            return
        coordinator = targets[0]
        await self._ensure_native_group(coordinator, targets[1:])

        state = anchor.state
        uri = anchor.media_content_id or ""
        radio = _is_radio(anchor.upnp_class)
        prev = self._anchor_seen.get(anchor_udn)
        self._anchor_seen[anchor_udn] = (state, uri)
        sonos_state = self.hass.states.get(coordinator)
        sonos_playing = bool(
            sonos_state and sonos_state.state == MediaPlayerState.PLAYING
        )

        if state == MediaPlayerState.PLAYING:
            if not uri.startswith(("http://", "https://")):
                # Track changes pass through empty / container URIs: only an
                # unsupported source that persists counts (Spotify Connect).
                if self._unsupported_seen.get(anchor_udn) != uri:
                    self._unsupported_seen[anchor_udn] = uri
                    if prev:
                        self._anchor_seen[anchor_udn] = prev
                    else:
                        self._anchor_seen.pop(anchor_udn, None)
                    self.schedule_sync(anchor_udn, delay=UNSUPPORTED_CONFIRM_S)
                    return
                _LOGGER.info(
                    "Sonos bridge: zone of %s plays %r which cannot be mirrored "
                    "(no HTTP stream, e.g. Spotify Connect)",
                    anchor.name,
                    uri[:80],
                )
                self._set_status(targets, STATUS_UNSUPPORTED)
                if sonos_playing and coordinator in self._sent:
                    await self._call("media_stop", coordinator)
                    self._sent.pop(coordinator, None)
                return

            self._unsupported_seen.pop(anchor_udn, None)
            if self._line_in_source(anchor) and await self._buffer_line_in(anchor):
                return
            if self._sent.get(coordinator) != uri:
                # New track / station (or freshly attached).
                await self._start(coordinator, anchor, uri, radio)
            elif prev is None or prev[0] != MediaPlayerState.PLAYING:
                # Zone resumed with the same content.
                sonos_paused = bool(
                    sonos_state and sonos_state.state == MediaPlayerState.PAUSED
                )
                if radio or not sonos_paused:
                    # Live streams restart at the live edge.
                    await self._start(coordinator, anchor, uri, radio)
                else:
                    await self._mute_for_align(coordinator)
                    await self._call("media_play", coordinator)
                    self._schedule_align(coordinator, anchor)
            self._set_status(targets, STATUS_MIRRORING)
        else:
            # Zone paused / stopped / standby → follow.
            if sonos_playing and (prev is None or prev[0] == MediaPlayerState.PLAYING):
                service = "media_stop" if radio else "media_pause"
                await self._call(service, coordinator)
            self._set_status(targets, STATUS_IDLE)

    def _relayed_uri(self, coordinator: str, uri: str) -> str | None:
        """Relay URL (on HA) applying the coordinator's sync offset, if any."""
        offset = self.offsets.get(coordinator, 0.0)
        if not offset:
            return None
        try:
            base = get_url(
                self.hass, allow_external=False, allow_cloud=False, allow_ip=True
            )
        except NoURLAvailableError:
            _LOGGER.warning("Sonos bridge: no internal HA URL, offset not applied")
            return None
        return base.rstrip("/") + self.relay.create(uri, offset)

    # --------------------------------------------------------------- line-in

    def _line_in_source(self, anchor: Any) -> str | None:
        """Device URL of the line-in the zone plays (plain or buffered)."""
        uri = anchor.media_content_id or ""
        if _is_line_in_url(uri) or (
            _is_line_in(anchor.upnp_class) and uri.startswith("http://")
        ):
            return uri
        return self.relay.line_in_of(uri)

    def _internal_url(self, path: str) -> str | None:
        try:
            base = get_url(
                self.hass, allow_external=False, allow_cloud=False, allow_ip=True
            )
        except NoURLAvailableError:
            _LOGGER.warning("Sonos bridge: no internal HA URL, cannot mirror line-in")
            return None
        return base.rstrip("/") + path

    async def async_play_line_in(self, sonos: str, upstream: str) -> None:
        """Play a line-in on a Sonos that is not in a Raumfeld zone."""
        # Nothing to be in sync with: as close to live as possible.
        path = self.relay.create_line_in(upstream, -ZONE_LAG_S)
        url = self._internal_url(path)
        if url is None or not await self._call(
            "play_media",
            sonos,
            media_content_id=_sonos_uri(url, radio=True),
            media_content_type="music",
        ):
            raise HomeAssistantError(f"Cannot play line-in {upstream} on {sonos}")
        self._own_line_in[sonos] = (upstream, path)

    async def async_play_receiver(self, room_udn: str, name: str) -> None:
        """Play a network line-in in a Raumfeld zone (from the shared buffer)."""
        await self._load_buffered(room_udn, self.receivers[name])

    async def _load_buffered(self, room_udn: str, upstream: str) -> None:
        """Load a line-in's shared buffer into a zone, once it is filled.

        A zone that has to wait for its first audio starts with another delay
        than one that gets it at once, and the sync offset would not fit.
        """
        url = self._internal_url(self.relay.zone_line_in(upstream))
        if url is None:
            raise HomeAssistantError("Home Assistant has no internal URL")
        hub = self.relay.line_in_hub(upstream)
        deadline = self.hass.loop.time() + LINE_IN_FILL_TIMEOUT_S
        while hub.buffered_s < ZONE_LAG_S:
            if self.hass.loop.time() > deadline:
                raise HomeAssistantError(f"No audio from {upstream}")
            await asyncio.sleep(0.1)
        await self.client.load_uri(room_udn, url)

    def receiver_name(self, upstream: str | None) -> str | None:
        """Name of a network line-in, None if `upstream` is not one."""
        for name, url in self.receivers.items():
            if url == upstream:
                return name
        return None

    def zone_receiver(self, uri: str) -> str | None:
        """Name of the network line-in a zone plays."""
        return self.receiver_name(self.relay.line_in_of(uri) or uri)

    def sonos_receiver(self, sonos: str) -> str | None:
        """Name of the network line-in a Sonos plays on its own."""
        return self.receiver_name(self._playing_line_in(sonos))

    def _playing_line_in(self, sonos: str) -> str | None:
        """Line-in URL a Sonos plays on its own right now."""
        upstream, path = self._own_line_in.get(sonos, (None, ""))
        st = self.hass.states.get(sonos)
        if (
            upstream
            and st
            and st.state == MediaPlayerState.PLAYING
            and path in (st.attributes.get("media_content_id") or "")
        ):
            return upstream
        return None

    async def _buffer_line_in(self, anchor: Any) -> bool:
        """Move a zone from its plain line-in to the buffered copy.

        Returns True if the zone is (about to be) switched, i.e. the Sonos must
        not be started yet.
        """
        uri = anchor.media_content_id or ""
        udn = anchor.room_udn
        if self.relay.line_in_of(uri):
            return False
        now = self.hass.loop.time()
        switched = self._line_in_switched.get(udn)
        if switched is not None and now - switched < LINE_IN_SWITCH_GRACE_S:
            return False
        url = self._internal_url(self.relay.zone_line_in(uri))
        if url is None:
            return False
        # The zone keeps playing the plain line-in until the buffer is filled.
        hub = self.relay.line_in_hub(uri)
        missing = ZONE_LAG_S - hub.buffered_s
        if missing > 0:
            self.schedule_sync(udn, delay=max(0.3, missing))
            return True
        self._line_in_switched[udn] = now
        self._line_in_titles[uri] = anchor.media_title or ""
        self._save()
        _LOGGER.info("Sonos bridge: %s → buffered line-in %s", anchor.name, uri)
        try:
            await self.client.load_uri(udn, url)
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.warning("Sonos bridge: cannot buffer line-in: %s", err)
            return False
        # Normally the zone's update gets here first.
        self.schedule_sync(udn, delay=3.0)
        return True

    async def _restore_line_in(self, anchor_udn: str) -> None:
        """Put a zone back on its plain line-in once no Sonos follows it."""
        anchor = self.rooms.get(anchor_udn)
        if anchor is None or anchor.state != MediaPlayerState.PLAYING:
            return
        upstream = self.relay.line_in_of(anchor.media_content_id or "")
        if upstream is None:
            return
        self._line_in_switched.pop(anchor_udn, None)
        title = self._line_in_titles.get(upstream)
        # Other receivers are not in the library: the zone keeps the buffered copy.
        try:
            for item in await self.client.browse("0/Line In"):
                if title and item.get("title") == title:
                    await self.client.load_single(anchor_udn, item["id"])
                    return
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.warning("Sonos bridge: cannot restore line-in: %s", err)

    def _track_uri(self, uri: str) -> str | None:
        """Relay URL for tracks whose URL Sonos would reject (no file extension)."""
        if has_audio_path(uri):
            return None
        try:
            base = get_url(
                self.hass, allow_external=False, allow_cloud=False, allow_ip=True
            )
        except NoURLAvailableError:
            return None
        return base.rstrip("/") + self.relay.create(uri, track=True)

    async def _start(
        self, coordinator: str, anchor: Any, uri: str, radio: bool
    ) -> None:
        if line_in := self._line_in_source(anchor):
            offset = self._line_in_start.get(
                coordinator, LINE_IN_START_S
            ) + self.line_in_offsets.get(coordinator, 0.0)
            if not self.relay.line_in_of(uri):
                # The zone plays its direct line-in: get as close as possible.
                offset = -ZONE_LAG_S
            path = self.relay.create_line_in(line_in, offset)
            play_uri = self._internal_url(path) or uri
            self._line_in_paths[coordinator] = path
        elif radio:
            play_uri = self._relayed_uri(coordinator, uri) or uri
        else:
            play_uri = self._track_uri(uri) or uri
            # Silent until aligned: start + correction seeks are audible.
            await self._mute_for_align(coordinator)
        sonos_uri = _sonos_uri(play_uri, radio)
        _LOGGER.info("Sonos bridge: %s ← %s (%s)", coordinator, sonos_uri, anchor.name)
        self._sent[coordinator] = uri
        self._sent_at[coordinator] = self.hass.loop.time()
        self._observed.pop(coordinator, None)
        ok = await self._call(
            "play_media",
            coordinator,
            media_content_id=sonos_uri,
            media_content_type="music",
        )
        if not ok:
            # Keep _sent: the same URI is not retried on every zone update
            # (only on the next track/station change or play press).
            self._set_status([coordinator], STATUS_ERROR)
            await self._unmute_after_align(coordinator)
            return
        if not radio:
            self._schedule_align(coordinator, anchor)
        elif line_in and self.relay.line_in_of(uri):
            self._schedule_measure(coordinator, anchor, line_in)

    @callback
    def _schedule_measure(self, coordinator: str, anchor: Any, line_in: str) -> None:
        """Keep a started line-in in sync with the zone (background)."""
        if task := self._measure_tasks.pop(coordinator, None):
            task.cancel()
        uri = anchor.media_content_id
        path = self._line_in_paths[coordinator]

        async def _run() -> None:
            waited = 0.0
            first = True
            while self._sent.get(coordinator) == uri:
                at = next(
                    (t for t in LINE_IN_MEASURE_AT_S if t > waited),
                    waited + LINE_IN_MEASURE_EVERY_S,
                )
                await asyncio.sleep(at - waited)
                waited = at
                try:
                    ahead = await self._measure_line_in(coordinator, anchor, uri, path)
                except Exception:  # pylint: disable=broad-except
                    _LOGGER.exception("Sonos bridge: measuring line-in failed")
                    continue
                if ahead is None:
                    continue
                # Negative offset = Sonos earlier, i.e. ahead of the zone.
                error = ahead + self.line_in_offsets.get(coordinator, 0.0)
                fix = LINE_IN_TOLERANCE_S < abs(error) < LINE_IN_MAX_ERROR_S
                if fix and (cursor := self.relay.cursor(path)):
                    cursor.move_s -= error
                    if first:
                        self._line_in_start[coordinator] = round(
                            self._line_in_start.get(coordinator, LINE_IN_START_S)
                            + error,
                            2,
                        )
                first = False
                self.line_in_measured.append(
                    {
                        "time": dt_util.now().isoformat(timespec="seconds"),
                        "line_in": line_in,
                        "after_s": at,
                        "sonos_ahead_s": round(ahead, 2),
                        "corrected": fix,
                    }
                )
                del self.line_in_measured[:-30]
                self._save()
                if listener := self.line_in_listeners.get(coordinator):
                    listener()

        self._measure_tasks[coordinator] = self.hass.async_create_background_task(
            _run(), f"sonos_bridge_measure_{coordinator}"
        )

    async def _measure_line_in(
        self, coordinator: str, anchor: Any, zone_uri: str, path: str
    ) -> float | None:
        """Seconds the Sonos is ahead of the zone, None if unknown.

        Both play from the same buffer: what a player is at is the buffer
        position it started from plus the time it has been playing.
        """
        host = self.handover.rf_host
        if not host:
            return None
        phases = await self.aligner.async_stream_phases(
            coordinator, host, anchor.current_zone_udn or anchor.room_udn
        )
        if phases is None:
            return None
        zone_phase, sonos_phase = phases
        zone = self.relay.cursor(zone_uri, before=zone_phase + 0.5)
        sonos = self.relay.cursor(path)
        if zone is None or sonos is None:
            return None
        return (sonos.origin_s - sonos_phase) - (zone.origin_s - zone_phase)

    async def _mute_for_align(self, coordinator: str) -> None:
        """Mute the Sonos, remembering whether the user had it muted."""
        if coordinator in self._muted_by_us:
            return
        previous = await self.aligner.async_mute(coordinator, True)
        if previous is False:
            self._muted_by_us.add(coordinator)

    async def _unmute_after_align(self, coordinator: str) -> None:
        if coordinator in self._muted_by_us:
            self._muted_by_us.discard(coordinator)
            await self.aligner.async_mute(coordinator, False)

    @callback
    def _schedule_align(self, coordinator: str, anchor: Any) -> None:
        """Fine-align the Sonos to the zone by position counter (background)."""
        if task := self._align_tasks.pop(coordinator, None):
            task.cancel()
        uri = anchor.media_content_id or ""
        host = urlsplit(uri).hostname
        if not host:
            self.hass.async_create_task(self._unmute_after_align(coordinator))
            return

        async def _run() -> None:
            try:
                if self._sent.get(coordinator) != uri:
                    return
                latency = await self.aligner.async_align(
                    coordinator,
                    host,
                    anchor.current_zone_udn or anchor.room_udn,
                    -self.track_offsets.get(coordinator, 0.0),
                    self.seek_latency.get(coordinator, DEFAULT_SEEK_LATENCY_S),
                    anchor.media_duration,
                    on_aligned=lambda: self._unmute_after_align(coordinator),
                    early_unmute=self.aligner.first_try_ok.get(coordinator, False),
                )
                if latency is None:
                    # No fine sync possible: fall back to a plain seek.
                    await self._seek_to_anchor(coordinator, anchor)
                else:
                    self.seek_latency[coordinator] = round(latency, 3)
                    self._save()
            except asyncio.CancelledError:
                raise
            except Exception as err:  # pylint: disable=broad-except
                # Fine sync is best effort: fall back to a plain seek.
                _LOGGER.warning("Sonos bridge: fine sync failed: %s", err)
                await self._seek_to_anchor(coordinator, anchor)
            finally:
                # Give the sound back, unless a newer alignment took over
                # (it keeps the Sonos muted until it is done itself).
                if self._align_tasks.get(coordinator) is asyncio.current_task():
                    self._align_tasks.pop(coordinator, None)
                    await self._unmute_after_align(coordinator)

        self._align_tasks[coordinator] = self.hass.async_create_background_task(
            _run(), f"sonos_bridge_align_{coordinator}"
        )

    async def _seek_to_anchor(self, sonos: str, anchor: Any) -> None:
        # Wait for the Sonos to actually start before seeking.
        for _ in range(32):
            st = self.hass.states.get(sonos)
            if st and st.state == MediaPlayerState.PLAYING:
                break
            await asyncio.sleep(0.25)
        position = anchor.media_position or 0
        updated = anchor.media_position_updated_at
        if anchor.state == MediaPlayerState.PLAYING and updated:
            position += (dt_util.utcnow() - updated).total_seconds()
        # Rough seek (whole seconds); the aligner does the fine part.
        position -= self.track_offsets.get(sonos, 0.0)
        duration = anchor.media_duration or 0
        if position < 2 or (duration and position > duration - 2):
            return
        await self._call("media_seek", sonos, seek_position=round(position, 1))

    async def _ensure_native_group(
        self, coordinator: str, followers: list[str]
    ) -> None:
        if not followers:
            return
        st = self.hass.states.get(coordinator)
        members = (st.attributes.get("group_members") or []) if st else []
        missing = [f for f in followers if f not in members]
        if missing:
            _LOGGER.info("Sonos bridge: grouping %s under %s", missing, coordinator)
            if await self._call("join", coordinator, group_members=missing):
                self._bridge_grouped.update(missing)

    def _set_status(self, targets: list[str], status: str) -> None:
        for sonos in targets:
            if self.status.get(sonos) != status:
                self.status[sonos] = status
                proxy = self.proxies.get(sonos)
                if proxy and proxy.hass and proxy.entity_id:
                    proxy.async_write_ha_state()

    @callback
    def sonos_state_changed(self, sonos: str) -> None:
        """Detach if someone started different content on the Sonos itself."""
        if sonos not in self._attached or sonos not in self._sent:
            return
        st = self.hass.states.get(sonos)
        if not st or st.state != MediaPlayerState.PLAYING:
            return
        content = st.attributes.get("media_content_id") or ""
        if not content:
            return
        in_grace = self.hass.loop.time() - self._sent_at.get(sonos, 0) < FOREIGN_GRACE_S
        observed = self._observed.get(sonos)
        if in_grace or observed is None:
            # Whatever the Sonos plays right after our start is our stream.
            self._observed[sonos] = content
            return
        if content == observed or _uri_core(self._sent[sonos]) in content:
            return
        _LOGGER.info(
            "Sonos bridge: %s switched to other content (%s), leaving Raumfeld zone",
            sonos,
            content[:80],
        )
        self.hass.async_create_task(self.async_detach(sonos, stop=False))

    # --------------------------------------------------------------- helpers

    async def _call(self, service: str, entity_id: str, **data: Any) -> bool:
        try:
            await self.hass.services.async_call(
                MP_DOMAIN,
                service,
                {ATTR_ENTITY_ID: entity_id, **data},
                blocking=True,
            )
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.warning(
                "Sonos bridge: %s on %s failed: %s", service, entity_id, err
            )
            return False
        return True


_PROXY_PASSTHROUGH = (
    MediaPlayerEntityFeature.PLAY
    | MediaPlayerEntityFeature.PAUSE
    | MediaPlayerEntityFeature.STOP
    | MediaPlayerEntityFeature.NEXT_TRACK
    | MediaPlayerEntityFeature.PREVIOUS_TRACK
    | MediaPlayerEntityFeature.SEEK
    | MediaPlayerEntityFeature.VOLUME_SET
    | MediaPlayerEntityFeature.VOLUME_MUTE
    | MediaPlayerEntityFeature.VOLUME_STEP
    | MediaPlayerEntityFeature.SHUFFLE_SET
    | MediaPlayerEntityFeature.REPEAT_SET
    | MediaPlayerEntityFeature.PLAY_MEDIA
    | MediaPlayerEntityFeature.BROWSE_MEDIA
    | MediaPlayerEntityFeature.SELECT_SOURCE
    | MediaPlayerEntityFeature.MEDIA_ENQUEUE
    | MediaPlayerEntityFeature.CLEAR_PLAYLIST
)

# While attached, transport buttons follow the Raumfeld zone (e.g. live radio
# offers Stop but no Pause); volume etc. stay with the Sonos.
_ZONE_TRANSPORT = (
    MediaPlayerEntityFeature.PLAY
    | MediaPlayerEntityFeature.PAUSE
    | MediaPlayerEntityFeature.STOP
    | MediaPlayerEntityFeature.NEXT_TRACK
    | MediaPlayerEntityFeature.PREVIOUS_TRACK
    | MediaPlayerEntityFeature.SEEK
)
_PROXY_ATTACHED = (
    MediaPlayerEntityFeature.VOLUME_SET
    | MediaPlayerEntityFeature.VOLUME_MUTE
    | MediaPlayerEntityFeature.VOLUME_STEP
    | MediaPlayerEntityFeature.PLAY_MEDIA
    | MediaPlayerEntityFeature.BROWSE_MEDIA
    | MediaPlayerEntityFeature.GROUPING
)


class SonosBridgePlayer(MediaPlayerEntity):
    """A Sonos speaker, exposed so it can join Raumfeld zones."""

    _attr_should_poll = False
    _attr_icon = "mdi:speaker-wireless"

    def __init__(self, manager: SonosBridgeManager, target: str) -> None:
        self._manager = manager
        self.target = target
        uid, _name = bridge_identity(manager.hass, target)
        self._attr_has_entity_name = True
        self._attr_name = None  # entity is named after its device
        self._attr_unique_id = f"sonos_bridge_{uid}"
        self._attr_device_info = bridge_device_info(manager.hass, target)

    # -------------------------------------------------------------- lifecycle

    async def async_added_to_hass(self) -> None:
        self._manager.register_proxy(self)

        @callback
        def _changed(_event: Event) -> None:
            self._manager.sonos_state_changed(self.target)
            self.async_write_ha_state()

        self.async_on_remove(
            async_track_state_change_event(self.hass, [self.target], _changed)
        )
        if anchor := self._manager.anchor_of(self.target):
            self._manager.schedule_sync(anchor)

    async def async_will_remove_from_hass(self) -> None:
        self._manager.unregister_proxy(self)

    # ----------------------------------------------------------------- state

    @property
    def _sonos(self):
        return self.hass.states.get(self.target) if self.hass else None

    @property
    def _anchor(self) -> Any | None:
        return self._manager.anchor_room(self.target)

    @property
    def available(self) -> bool:
        st = self._sonos
        return st is not None and st.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN)

    @property
    def state(self) -> MediaPlayerState | None:
        st = self._sonos
        if st is None:
            return None
        try:
            return MediaPlayerState(st.state)
        except ValueError:
            return None

    def _attr(self, key: str) -> Any:
        st = self._sonos
        return st.attributes.get(key) if st else None

    @property
    def supported_features(self) -> MediaPlayerEntityFeature:
        if (anchor := self._anchor) is not None:
            zone = MediaPlayerEntityFeature(anchor.supported_features or 0)
            return (zone & _ZONE_TRANSPORT) | _PROXY_ATTACHED | self._receiver_feature
        features = (
            MediaPlayerEntityFeature(self._attr("supported_features") or 0)
            & _PROXY_PASSTHROUGH
        )
        # The Sonos integration always offers previous/next, even for radio.
        if (st := self._sonos) is not None and _is_sonos_radio(st.attributes):
            features &= ~(
                MediaPlayerEntityFeature.NEXT_TRACK
                | MediaPlayerEntityFeature.PREVIOUS_TRACK
            )
        return features | MediaPlayerEntityFeature.GROUPING | self._receiver_feature

    @property
    def _receiver_feature(self) -> MediaPlayerEntityFeature:
        if self._manager.receivers:
            return MediaPlayerEntityFeature.SELECT_SOURCE
        return MediaPlayerEntityFeature(0)

    @property
    def volume_level(self) -> float | None:
        return self._attr("volume_level")

    @property
    def is_volume_muted(self) -> bool | None:
        return self._attr("is_volume_muted")

    def _meta(self, anchor_attr: str, sonos_attr: str) -> Any:
        if (anchor := self._anchor) is not None:
            return getattr(anchor, anchor_attr)
        return self._attr(sonos_attr)

    @property
    def media_title(self) -> str | None:
        if self._anchor is None and (name := self._manager.sonos_receiver(self.target)):
            return name
        return self._meta("media_title", "media_title")

    @property
    def media_artist(self) -> str | None:
        return self._meta("media_artist", "media_artist")

    @property
    def media_album_name(self) -> str | None:
        return self._meta("media_album_name", "media_album_name")

    @property
    def media_content_id(self) -> str | None:
        return self._attr("media_content_id")

    @property
    def media_content_type(self) -> str | None:
        return self._attr("media_content_type")

    @property
    def media_duration(self) -> int | None:
        # While attached the zone's time line is the one that matters (the
        # Sonos plays a relay URL of the same track, aligned to it).
        return self._meta("media_duration", "media_duration")

    @property
    def media_position(self) -> int | None:
        return self._meta("media_position", "media_position")

    @property
    def media_position_updated_at(self):
        return self._meta("media_position_updated_at", "media_position_updated_at")

    @property
    def media_image_url(self) -> str | None:
        if (anchor := self._anchor) is not None:
            return anchor.media_image_url
        return None

    @property
    def entity_picture(self) -> str | None:
        if self._anchor is not None:
            return super().entity_picture
        return self._attr("entity_picture")

    @property
    def source_list(self) -> list[str] | None:
        own = [] if self._anchor else self._attr("source_list") or []
        return [*self._manager.receivers, *own] or None

    @property
    def source(self) -> str | None:
        if (anchor := self._anchor) is not None:
            return self._manager.zone_receiver(anchor.media_content_id or "")
        return self._manager.sonos_receiver(self.target) or self._attr("source")

    @property
    def shuffle(self) -> bool | None:
        return self._attr("shuffle")

    @property
    def repeat(self):
        return self._attr("repeat")

    @property
    def group_members(self) -> list[str] | None:
        if (anchor := self._anchor) is not None:
            return anchor.group_members
        # Native Sonos group → translate to proxy entity ids.
        members = self._attr("group_members") or []
        mapped = [pid for m in members if (pid := self._manager.proxy_entity_for(m))]
        return mapped if len(mapped) > 1 else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        anchor = self._anchor
        return {
            ATTR_BRIDGE_TARGET: self.target,
            "raumfeld_zone_room": anchor.entity_id if anchor else None,
            "bridge_status": self._manager.status.get(self.target, STATUS_IDLE),
        }

    # -------------------------------------------------------------- commands

    async def _sonos_call(self, service: str, **data: Any) -> None:
        await self.hass.services.async_call(
            MP_DOMAIN, service, {ATTR_ENTITY_ID: self.target, **data}, blocking=True
        )

    async def _zone_or_sonos(self, zone_method: str, sonos_service: str) -> None:
        """Transport commands go to the Raumfeld zone while attached."""
        anchor = self._anchor
        if anchor is not None:
            await getattr(anchor, zone_method)()
        else:
            await self._sonos_call(sonos_service)

    async def async_media_play(self) -> None:
        await self._zone_or_sonos("async_media_play", "media_play")

    async def async_media_pause(self) -> None:
        await self._zone_or_sonos("async_media_pause", "media_pause")

    async def async_media_stop(self) -> None:
        await self._zone_or_sonos("async_media_stop", "media_stop")

    async def async_media_next_track(self) -> None:
        await self._zone_or_sonos("async_media_next_track", "media_next_track")

    async def async_media_previous_track(self) -> None:
        await self._zone_or_sonos("async_media_previous_track", "media_previous_track")

    async def async_media_seek(self, position: float) -> None:
        if (anchor := self._anchor) is not None:
            # Seek the zone; the Sonos is re-aligned to it (muted).
            await anchor.async_media_seek(position)
            self._manager.zone_seeked(anchor.room_udn)
        else:
            await self._sonos_call("media_seek", seek_position=position)

    async def async_set_volume_level(self, volume: float) -> None:
        await self._sonos_call("volume_set", volume_level=volume)

    async def async_volume_up(self) -> None:
        await self._sonos_call("volume_up")

    async def async_volume_down(self) -> None:
        await self._sonos_call("volume_down")

    async def async_mute_volume(self, mute: bool) -> None:
        await self._sonos_call("volume_mute", is_volume_muted=mute)

    async def async_set_shuffle(self, shuffle: bool) -> None:
        await self._sonos_call("shuffle_set", shuffle=shuffle)

    async def async_set_repeat(self, repeat) -> None:
        await self._sonos_call("repeat_set", repeat=repeat)

    async def async_select_source(self, source: str) -> None:
        if (url := self._manager.receivers.get(source)) is None:
            await self._sonos_call("select_source", source=source)
        elif (anchor := self._anchor) is not None:
            await self._manager.async_play_receiver(anchor.room_udn, source)
        else:
            await self._manager.async_play_line_in(self.target, url)

    async def async_clear_playlist(self) -> None:
        await self._sonos_call("clear_playlist")

    async def async_play_media(
        self, media_type: str, media_id: str, **kwargs: Any
    ) -> None:
        # Playing own content means leaving the Raumfeld zone (like Raumfeld does
        # when a room gets its own source).
        await self._manager.async_detach(self.target, stop=False)
        if _is_line_in_url(media_id):
            await self._manager.async_play_line_in(self.target, media_id)
            return
        data: dict[str, Any] = {
            "media_content_id": media_id,
            "media_content_type": media_type,
        }
        if kwargs.get("enqueue"):
            data["enqueue"] = kwargs["enqueue"]
        await self._sonos_call("play_media", **data)

    async def async_browse_media(
        self,
        media_content_type: str | None = None,
        media_content_id: str | None = None,
    ) -> BrowseMedia:
        component = self.hass.data.get(MP_DOMAIN)
        entity = component.get_entity(self.target) if component else None
        if entity is None:
            raise NotImplementedError
        return await entity.async_browse_media(media_content_type, media_content_id)

    async def async_join_players(self, group_members: list[str]) -> None:
        rf_rooms: list[Any] = []
        proxies: list[str] = []
        for eid in group_members:
            st = self.hass.states.get(eid)
            if not st:
                continue
            if target := st.attributes.get(ATTR_BRIDGE_TARGET):
                proxies.append(target)
            elif udn := st.attributes.get("room_udn"):
                if room := self._manager.rooms.get(udn):
                    rf_rooms.append(room)

        anchor = self._anchor
        if anchor is None and rf_rooms:
            # Sonos as "master" of Raumfeld rooms: the first Raumfeld room
            # becomes the zone the others (and this Sonos) join.
            anchor = rf_rooms.pop(0)
            # If the Sonos plays a track from a share Raumfeld indexes too,
            # the zone takes it over; otherwise the Sonos follows the zone.
            await self._manager.async_handover(self.target, anchor)
            await self._manager.async_attach(self.target, anchor.room_udn)

        if anchor is not None:
            zone_udn = anchor.current_zone_udn or anchor.room_udn
            for room in rf_rooms:
                try:
                    await self._manager.client.join_group(room.room_udn, zone_udn)
                except Exception as err:  # RaumfeldCommandError / ConnectionError
                    raise HomeAssistantError(
                        f"Failed to join {room.entity_id} to group: {err}"
                    ) from err
            for target in proxies:
                await self._manager.async_attach(target, anchor.room_udn)
            return

        # Sonos-only group → native Sonos grouping.
        if proxies:
            await self._sonos_call("join", group_members=proxies)

    async def async_unjoin_player(self) -> None:
        if self._manager.anchor_of(self.target):
            await self._manager.async_detach(self.target)
        else:
            await self._sonos_call("unjoin")
