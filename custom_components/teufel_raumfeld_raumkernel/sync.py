"""Closed-loop position alignment of a Sonos to a Raumfeld zone (tracks).

Measured on real hardware: when the *position counters* of the Raumfeld zone
renderer and the Sonos agree, the two play audibly in sync.  A plain seek is
not good enough for that because Sonos only seeks to whole seconds and the
seek itself takes ~0.2 s.  So this module

1. measures both counters precisely: both report whole seconds, but polling
   them ~30x per second and timing the moment each one ticks gives their
   phase to a few hundredths of a second;
2. seeks the Sonos to a whole second T, fired at the moment the Raumfeld zone
   reaches T (minus the learned seek latency);
3. repeats until the difference is below ALIGN_TOLERANCE_S.

The Raumfeld zone renderer is found through the Raumfeld host's device list
(``http://<host>:47365/listDevices``); the host is the one serving the
track (MediaServer), the renderer is the zone's UDN.  The Sonos is driven
through the SoCo object of HA's own Sonos entity.
"""

from __future__ import annotations

import asyncio
import logging
import re
import statistics
from typing import Any

from aiohttp import ClientError, ClientTimeout
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

_LOGGER = logging.getLogger(__name__)

RAUMFELD_CONFIG_PORT = 47365
ALIGN_TOLERANCE_S = 0.1
LEARN_GAIN = 0.5
MAX_ITERATIONS = 4
POLL_S = 0.03
DEFAULT_SEEK_LATENCY_S = 0.25

_SOAP_BODY = (
    '<?xml version="1.0"?><s:Envelope '
    'xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
    's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
    '<u:GetPositionInfo xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">'
    "<InstanceID>0</InstanceID></u:GetPositionInfo></s:Body></s:Envelope>"
)
_SOAP_HEADERS = {
    "Content-Type": 'text/xml; charset="utf-8"',
    "SOAPACTION": '"urn:schemas-upnp-org:service:AVTransport:1#GetPositionInfo"',
}


def _secs(hms: str) -> int | None:
    try:
        h, m, s = (int(x) for x in hms.split(":"))
    except (ValueError, AttributeError):
        return None
    return h * 3600 + m * 60 + s


class TrackAligner:
    """Aligns Sonos speakers to Raumfeld zones by position counter."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        # zone UDN -> AVTransport control URL of the zone renderer
        self._control_urls: dict[str, str] = {}
        # sonos entity -> did the last alignment hit on the first seek?
        self.first_try_ok: dict[str, bool] = {}

    # ------------------------------------------------------------- Raumfeld

    async def _zone_control_url(self, host: str, zone_udn: str) -> str | None:
        if url := self._control_urls.get(zone_udn):
            return url
        session = async_get_clientsession(self.hass)
        timeout = ClientTimeout(total=8)
        try:
            async with session.get(
                f"http://{host}:{RAUMFELD_CONFIG_PORT}/listDevices", timeout=timeout
            ) as resp:
                devices = await resp.text()
            match = re.search(
                rf"udn=['\"]{re.escape(zone_udn)}['\"][^>]*location=['\"]([^'\"]+)",
                devices,
                re.I,
            )
            if not match:
                _LOGGER.debug("Zone renderer %s not in Raumfeld device list", zone_udn)
                return None
            location = match.group(1)
            async with session.get(location, timeout=timeout) as resp:
                desc = (await resp.text()).replace("\n", "")
        except (ClientError, TimeoutError) as err:
            _LOGGER.debug("Raumfeld device lookup failed: %s", err)
            return None
        ctrl = re.search(
            r"AVTransport:1</serviceType>.*?<controlURL>([^<]+)</controlURL>", desc
        )
        if not ctrl:
            return None
        base = re.match(r"https?://[^/]+", location).group(0)
        url = ctrl.group(1)
        url = url if url.startswith("http") else base + "/" + url.lstrip("/")
        self._control_urls[zone_udn] = url
        return url

    async def _rf_position(self, url: str) -> int | None:
        session = async_get_clientsession(self.hass)
        try:
            async with session.post(
                url,
                data=_SOAP_BODY,
                headers=_SOAP_HEADERS,
                timeout=ClientTimeout(total=2),
            ) as resp:
                text = await resp.text()
        except (ClientError, TimeoutError):
            return None
        match = re.search(r"<RelTime>([^<]+)</RelTime>", text)
        return _secs(match.group(1)) if match else None

    # ---------------------------------------------------------------- Sonos

    def _soco(self, sonos_entity_id: str) -> Any | None:
        component = self.hass.data.get("media_player")
        entity = component.get_entity(sonos_entity_id) if component else None
        speaker = getattr(entity, "speaker", None)
        coordinator = getattr(speaker, "coordinator", None) or speaker
        return getattr(coordinator, "soco", None) or getattr(entity, "soco", None)

    async def async_mute(self, sonos_entity_id: str, mute: bool) -> bool | None:
        """Mute/unmute the Sonos group; return the previous mute state."""
        soco = self._soco(sonos_entity_id)
        if soco is None:
            return None

        def _set() -> bool | None:
            try:
                group = soco.group
                previous = bool(group.mute)
                group.mute = mute
            except Exception:  # pylint: disable=broad-except
                return None
            return previous

        return await self.hass.async_add_executor_job(_set)

    async def _sonos_position(self, soco: Any) -> int | None:
        def _get() -> int | None:
            try:
                return _secs(soco.get_current_track_info().get("position"))
            except Exception:  # pylint: disable=broad-except
                return None

        return await self.hass.async_add_executor_job(_get)

    # -------------------------------------------------------------- measure

    async def _phase(self, poll, max_s: float, ticks: int) -> float | None:
        """Monotonic time at which the counter showed 0 (pos(t) = t - phase).

        Stops as soon as `ticks` second-ticks were seen (one tick already
        gives ~0.03 s precision; more only smooth the jitter).
        """
        loop = asyncio.get_running_loop()
        seen: list[float] = []
        last = None
        end = loop.time() + max_s
        while loop.time() < end and len(seen) < ticks:
            now = loop.time()
            pos = await poll()
            if pos is not None and last is not None and pos == last + 1:
                seen.append(now - pos)
            last = pos
            await asyncio.sleep(POLL_S)
        return statistics.median(seen) if seen else None

    async def async_stream_phases(
        self, sonos_entity_id: str, rf_host: str, zone_udn: str
    ) -> tuple[float, float] | None:
        """Loop times at which the zone and the Sonos started counting."""
        soco = self._soco(sonos_entity_id)
        rf_url = await self._zone_control_url(rf_host, zone_udn)
        if soco is None or rf_url is None:
            return None
        rf_phase, sonos_phase = await asyncio.gather(
            self._phase(lambda: self._rf_position(rf_url), 6.0, 4),
            self._phase(lambda: self._sonos_position(soco), 6.0, 4),
        )
        if rf_phase is None:
            # Zone renderers change their port: look it up again next time.
            self._control_urls.pop(zone_udn, None)
        if rf_phase is None or sonos_phase is None:
            return None
        return rf_phase, sonos_phase

    async def _wait_playing(self, soco: Any, max_s: float = 8.0) -> bool:
        def _state() -> str:
            try:
                return soco.get_current_transport_info()["current_transport_state"]
            except Exception:  # pylint: disable=broad-except
                return ""

        loop = asyncio.get_running_loop()
        end = loop.time() + max_s
        while loop.time() < end:
            if await self.hass.async_add_executor_job(_state) == "PLAYING":
                return True
            await asyncio.sleep(0.1)
        return False

    async def _timed_seek(
        self, soco: Any, rf_phase: float, target_s: float, latency_s: float
    ) -> bool:
        """Seek the Sonos to a whole second, timed against the zone's counter."""
        loop = asyncio.get_running_loop()
        rf_now = loop.time() - rf_phase
        # Next whole second that leaves enough time to fire (latency + margin).
        seek_to = int(rf_now + target_s + latency_s + 0.3) + 1
        fire_at = rf_phase + (seek_to - target_s) - latency_s
        await asyncio.sleep(max(0.0, fire_at - loop.time()))
        hms = f"{seek_to // 3600}:{seek_to % 3600 // 60:02d}:{seek_to % 60:02d}"
        try:
            await self.hass.async_add_executor_job(soco.seek, hms)
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.warning("Sonos bridge: seek failed: %s", err)
            return False
        return True

    # ---------------------------------------------------------------- align

    async def async_align(
        self,
        sonos_entity_id: str,
        rf_host: str,
        zone_udn: str,
        target_s: float,
        latency_s: float,
        duration_s: float | None,
        on_aligned=None,
        early_unmute: bool = False,
    ) -> float | None:
        """Align; return the (re-)learned seek latency, None if not possible.

        `on_aligned` is awaited when alignment is finished (used to unmute),
        so correction seeks happen while the Sonos is still muted.  With
        `early_unmute` (the last alignment hit on the first try) it is awaited
        right after the first seek instead, and the check runs while playing.
        """
        rf_url = await self._zone_control_url(rf_host, zone_udn)
        soco = self._soco(sonos_entity_id)
        if not rf_url or soco is None:
            _LOGGER.info(
                "Sonos bridge: fine sync unavailable (raumfeld=%s, sonos=%s)",
                bool(rf_url),
                soco is not None,
            )
            return None
        # The zone plays steadily: its counter phase is measured once.
        rf_phase, playing = await asyncio.gather(
            self._phase(lambda: self._rf_position(rf_url), 2.5, 1),
            self._wait_playing(soco),
        )
        if rf_phase is None or not playing:
            return None
        loop = asyncio.get_running_loop()
        if duration_s and loop.time() - rf_phase > duration_s - 4:
            return latency_s

        try:
            for attempt in range(MAX_ITERATIONS):
                if not await self._timed_seek(soco, rf_phase, target_s, latency_s):
                    return None
                if attempt == 0 and early_unmute and on_aligned is not None:
                    await asyncio.sleep(0.35)  # seek glitch passes while muted
                    await on_aligned()
                else:
                    await asyncio.sleep(0.3)
                so_phase = await self._phase(lambda: self._sonos_position(soco), 2.0, 1)
                if so_phase is None:
                    return latency_s
                residual = (rf_phase - so_phase) - target_s
                # Seek latency jitters by ~0.1 s: learn it with half gain.
                # Sonos still behind (residual < 0) → fire earlier next time.
                latency_s = min(1.5, max(0.0, latency_s - residual * LEARN_GAIN))
                _LOGGER.info(
                    "Sonos bridge: aligned %s, residual %+.2fs (latency %.2fs, try %d)",
                    sonos_entity_id,
                    residual,
                    latency_s,
                    attempt + 1,
                )
                if attempt == 0:
                    self.first_try_ok[sonos_entity_id] = (
                        abs(residual) < ALIGN_TOLERANCE_S
                    )
                if abs(residual) < ALIGN_TOLERANCE_S:
                    return latency_s
                if duration_s and loop.time() - rf_phase > duration_s - 4:
                    break
            return latency_s
        finally:
            # Sound back only when done: correction seeks stay inaudible.
            if on_aligned is not None:
                await on_aligned()
