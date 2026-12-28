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
ALIGN_TOLERANCE_S = 0.08
MAX_ITERATIONS = 4
MEASURE_S = 3.2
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

    async def _phase(self, poll) -> float | None:
        """Monotonic time at which the counter showed 0 (pos(t) = t - phase)."""
        loop = asyncio.get_running_loop()
        ticks: list[float] = []
        last = None
        end = loop.time() + MEASURE_S
        while loop.time() < end:
            now = loop.time()
            pos = await poll()
            if pos is not None and last is not None and pos == last + 1:
                ticks.append(now - pos)
            last = pos
            await asyncio.sleep(POLL_S)
        return statistics.median(ticks) if ticks else None

    async def _delta(self, rf_url: str, soco: Any) -> tuple[float, float] | None:
        """(rf phase, sonos_counter - rf_counter)."""
        rf_phase, so_phase = await asyncio.gather(
            self._phase(lambda: self._rf_position(rf_url)),
            self._phase(lambda: self._sonos_position(soco)),
        )
        if rf_phase is None or so_phase is None:
            return None
        return rf_phase, rf_phase - so_phase

    # ---------------------------------------------------------------- align

    async def async_align(
        self,
        sonos_entity_id: str,
        rf_host: str,
        zone_udn: str,
        target_s: float,
        latency_s: float,
        duration_s: float | None,
    ) -> float | None:
        """Align; return the (re-)learned seek latency, None if not possible."""
        rf_url = await self._zone_control_url(rf_host, zone_udn)
        soco = self._soco(sonos_entity_id)
        if not rf_url or soco is None:
            _LOGGER.info(
                "Sonos bridge: fine sync unavailable (raumfeld=%s, sonos=%s)",
                bool(rf_url),
                soco is not None,
            )
            return None
        loop = asyncio.get_running_loop()
        for iteration in range(MAX_ITERATIONS):
            measured = await self._delta(rf_url, soco)
            if measured is None:
                return None
            rf_phase, delta = measured
            error = delta - target_s
            _LOGGER.info(
                "Sonos bridge: %s offset to Raumfeld %+.2fs (target %+.2fs)",
                sonos_entity_id,
                delta,
                target_s,
            )
            if abs(error) < ALIGN_TOLERANCE_S:
                return latency_s
            # Whole second T a few seconds ahead, fired when the zone is at
            # T - target, minus the time the seek takes.
            rf_now = loop.time() - rf_phase
            seek_to = int(rf_now + target_s) + 3
            if duration_s and seek_to > duration_s - 3:
                return latency_s
            fire_at = rf_phase + (seek_to - target_s) - latency_s
            await asyncio.sleep(max(0.0, fire_at - loop.time()))
            hms = f"{seek_to // 3600}:{seek_to % 3600 // 60:02d}:{seek_to % 60:02d}"
            try:
                await self.hass.async_add_executor_job(soco.seek, hms)
            except Exception as err:  # pylint: disable=broad-except
                _LOGGER.warning("Sonos bridge: seek failed: %s", err)
                return None
            await asyncio.sleep(1.0)
            after = await self._delta(rf_url, soco)
            if after is None:
                return None
            residual = after[1] - target_s
            # Sonos still behind (residual < 0) → fire earlier next time.
            latency_s = min(1.5, max(0.0, latency_s - residual))
            _LOGGER.info(
                "Sonos bridge: aligned %s, residual %+.2fs (latency %.2fs, try %d)",
                sonos_entity_id,
                residual,
                latency_s,
                iteration + 1,
            )
            if abs(residual) < ALIGN_TOLERANCE_S:
                return latency_s
        return latency_s
