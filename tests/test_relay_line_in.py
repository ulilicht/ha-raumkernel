"""Tests for the line-in relay (needs aiohttp, stubs Home Assistant).

Set LINE_IN_URL (and have ffmpeg on PATH) to also test against a real device.
"""

from __future__ import annotations

import asyncio
import importlib
import os
import shutil
import stat
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp import ClientSession, web

SRC = Path(__file__).parent.parent / "custom_components" / "teufel_raumfeld_raumkernel"
FFMPEG = {"binary": ""}


def _load_relay():
    """Load relay.py on its own, with only the HA names it imports stubbed."""
    stubs = {
        "homeassistant": {},
        "homeassistant.components": {},
        "homeassistant.components.ffmpeg": {
            "get_ffmpeg_manager": lambda hass: SimpleNamespace(**FFMPEG)
        },
        "homeassistant.components.http": {"HomeAssistantView": object},
        "homeassistant.core": {"HomeAssistant": object},
        "homeassistant.helpers": {},
        "homeassistant.helpers.aiohttp_client": {"async_get_clientsession": None},
    }
    modules = {}
    for name, attrs in stubs.items():
        modules[name] = types.ModuleType(name)
        modules[name].__dict__.update(attrs)
    pkg = types.ModuleType("_rk")
    pkg.__path__ = [str(SRC)]
    modules["_rk"] = pkg
    with patch.dict(sys.modules, modules):
        module = importlib.import_module("_rk.relay")
        return module, sys.modules["_rk.line_in"]


relay_mod, line_in_mod = _load_relay()


class TestLineInRelay(unittest.IsolatedAsyncioTestCase):
    """Line-in is converted by a subprocess that must never be left behind."""

    async def asyncSetUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.relay = relay_mod.StreamRelay(None)
        self.addCleanup(self.relay.stop)
        app = web.Application()
        view = relay_mod.RelayView(self.relay)
        app.router.add_route(
            "*",
            relay_mod.RELAY_PATH + "/{token}",
            lambda r: getattr(view, r.method.lower())(r, r.match_info["token"]),
        )
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        self.addAsyncCleanup(runner.cleanup)
        port = site._server.sockets[0].getsockname()[1]
        self.base = f"http://127.0.0.1:{port}"
        self.http = ClientSession()
        self.addAsyncCleanup(self.http.close)

    def _fake_ffmpeg(self, body: str) -> Path:
        pidfile = self.tmp / "pid"
        script = self.tmp / "ffmpeg"
        script.write_text(f"#!/bin/sh\necho $$ > {pidfile}\n{body}\n")
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        FFMPEG["binary"] = str(script)
        return pidfile

    async def _assert_gone(self, pidfile: Path) -> None:
        pid = int(pidfile.read_text())
        for _ in range(50):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            await asyncio.sleep(0.1)
        self.fail("ffmpeg still running")

    def _url(self, upstream: str = "http://x/stream.flac", offset: float = 0) -> str:
        return self.base + self.relay.create_line_in(upstream, offset)

    def _patch(self, **values: float) -> None:
        for name, value in values.items():
            patcher = patch.object(relay_mod, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_no_audio_ends_the_stream(self) -> None:
        self._fake_ffmpeg("exit 1")
        async with self.http.get(self._url()) as resp:
            self.assertEqual(await resp.read(), b"")

    async def test_both_players_share_one_process_at_their_distance(self) -> None:
        # 0.1 s of numbered audio every 0.1 s.
        pidfile = self._fake_ffmpeg(
            "i=100; while :; do printf %04000d $i; i=$((i+1)); sleep 0.1; done"
        )
        self._patch(ZONE_LAG_S=1.0)
        zone_url = self.base + self.relay.zone_line_in("http://x/stream.flac")
        zone = await self.http.get(zone_url)
        zone_first = await zone.content.readexactly(4000)
        pid = pidfile.read_text()
        sonos = await self.http.get(self._url(offset=-0.5))
        sonos_first = await sonos.content.readexactly(4000)
        self.assertEqual(pidfile.read_text(), pid)
        # The zone started at the oldest audio, the Sonos at newer audio.
        self.assertEqual(int(zone_first[:4000]), 100)
        self.assertGreater(int(sonos_first[:4000]), 102)
        # Nothing is lost or repeated afterwards.
        nums = [int(await zone.content.readexactly(4000)) for _ in range(8)]
        self.assertEqual(nums, list(range(101, 109)))
        zone.close()
        sonos.close()

    async def test_receiver_entries(self) -> None:
        url = "http://192.0.2.1:8888/stream.flac"
        for text in ("Bad = 192.0.2.1", f"Bad={url}"):
            self.assertEqual(line_in_mod.parse_receiver(text), ("Bad", url))
        for text in ("", "Bad", "Bad =", "= 192.0.2.1", "Bad = a b", "Bad = h:1"):
            with self.assertRaises(ValueError):
                line_in_mod.parse_receiver(text)

    async def test_moving_within_the_stream(self) -> None:
        self._fake_ffmpeg(
            "i=100; while :; do printf %04000d $i; i=$((i+1)); sleep 0.1; done"
        )
        hub = self.relay.line_in_hub("http://x/stream.flac")
        cursor = line_in_mod.Cursor()
        buf = bytearray()
        origin = move = None
        async with asyncio.timeout(10):
            async for chunk in hub.listen(1.0, cursor):
                buf += chunk
                if origin is None:
                    origin, move = cursor.origin_s, len(buf)
                    cursor.move_s = 0.5
                elif len(buf) >= move + 8000:
                    break
        # 5 blocks (0.5 s) are missing after the first chunk ...
        nums = [int(buf[i : i + 4000]) for i in range(0, len(buf) - 3999, 4000)]
        first = move // 4000
        self.assertEqual(nums[first] - nums[first - 1], 6)
        # ... and the cursor knows.
        self.assertAlmostEqual(cursor.origin_s - origin, 0.5, places=3)

    async def test_zone_url_is_stable_and_known(self) -> None:
        path = self.relay.zone_line_in("http://x/stream.flac")
        self.assertEqual(path, self.relay.zone_line_in("http://x/stream.flac"))
        self.assertEqual(
            self.relay.line_in_of("http://ha:8123" + path), "http://x/stream.flac"
        )
        self.assertIsNone(self.relay.line_in_of("http://radio/line-in-1.mp3"))

    async def test_conversion_stops_when_idle_and_restarts(self) -> None:
        pidfile = self._fake_ffmpeg("exec cat /dev/zero")
        with patch.object(line_in_mod, "IDLE_STOP_S", 0.3):
            resp = await self.http.get(self._url())
            await resp.content.read(1000)
            with self.assertNoLogs("aiohttp.server", "ERROR"):
                resp.close()
                await self._assert_gone(pidfile)
            async with self.http.get(self._url()) as resp:
                self.assertTrue(await resp.content.read(1000))

    @unittest.skipUnless(os.environ.get("LINE_IN_URL"), "LINE_IN_URL not set")
    async def test_real_device(self) -> None:
        FFMPEG["binary"] = shutil.which("ffmpeg")
        t0 = time.monotonic()
        data = bytearray()
        async with self.http.get(self._url(os.environ["LINE_IN_URL"])) as resp:
            first = time.monotonic() - t0
            async for chunk in resp.content.iter_any():
                data += chunk
                if time.monotonic() - t0 > 14:
                    break
        audio_s = len(data) * 8 / 320000
        print(f"\nfirst audio {first:.2f}s, {audio_s:.1f}s audio in 14s")
        if out := os.environ.get("LINE_IN_OUT"):
            Path(out).write_bytes(data)
        self.assertGreater(audio_s, 9)


if __name__ == "__main__":
    unittest.main()
