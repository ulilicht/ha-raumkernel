"""Tests how the Sonos bridge moves a zone between plain and buffered line-in."""

from __future__ import annotations

import asyncio
import importlib
import sys
import types
import unittest
from enum import IntFlag, StrEnum
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

SRC = Path(__file__).parent.parent / "custom_components" / "teufel_raumfeld_raumkernel"
RAW = "http://192.0.2.1:8888/stream.flac"
SONOS = "media_player.sonos"
LINE_IN = "object.item.audioItem.audioBroadcast.lineIn"
RADIO = "object.item.audioItem.audioBroadcast.radio"


class _State(StrEnum):
    PLAYING = "playing"
    PAUSED = "paused"
    IDLE = "idle"


def _load_bridge():
    names = (
        "",
        ".components",
        ".components.ffmpeg",
        ".components.http",
        ".components.media_player",
        ".config_entries",
        ".const",
        ".core",
        ".exceptions",
        ".helpers",
        ".helpers.aiohttp_client",
        ".helpers.entity_registry",
        ".helpers.event",
        ".helpers.network",
        ".helpers.storage",
        ".util",
        ".util.dt",
    )
    modules = {f"homeassistant{n}": MagicMock() for n in names}
    modules["homeassistant.components.http"].HomeAssistantView = object
    player = modules["homeassistant.components.media_player"]
    player.MediaPlayerEntity = object
    player.MediaPlayerState = _State
    modules["homeassistant.core"].callback = lambda func: func
    network = modules["homeassistant.helpers.network"]
    network.NoURLAvailableError = type("NoURL", (Exception,), {})
    network.get_url = lambda *a, **k: "http://ha:8123"
    pkg = types.ModuleType("_rkb")
    pkg.__path__ = [str(SRC)]
    modules["_rkb"] = pkg
    with patch.dict(sys.modules, modules):
        bridge = importlib.import_module("_rkb.bridge")
        return bridge, sys.modules["_rkb.line_in"]


bridge_mod, line_in_mod = _load_bridge()


class TestBridgeLineIn(unittest.IsolatedAsyncioTestCase):
    """The zone is delayed while a Sonos follows it."""

    async def asyncSetUp(self) -> None:
        self.hass = MagicMock()
        self.hass.loop = asyncio.get_running_loop()
        self.hass.services.async_call = AsyncMock()
        self.hass.states.get.return_value = SimpleNamespace(state="idle", attributes={})
        self.tasks = []
        self.hass.async_create_task = lambda c: self.tasks.append(
            asyncio.ensure_future(c)
        )
        self.client = MagicMock()
        self.client.load_uri = AsyncMock()
        self.client.load_single = AsyncMock()
        self.client.browse = AsyncMock(
            return_value=[{"id": "0/Line In/a", "title": "Connector"}]
        )
        entry = SimpleNamespace(
            options={
                bridge_mod.CONF_SONOS_ENTITIES: [SONOS],
                bridge_mod.CONF_LINE_INS: ["Bluetooth = 192.0.2.1"],
            },
            entry_id="e",
        )
        self.bridge = bridge_mod.SonosBridgeManager(self.hass, entry, self.client)
        self.hub = SimpleNamespace(buffered_s=0.0)
        self.bridge.relay.line_in_hub = lambda upstream: self.hub
        self.bridge.schedule_sync = MagicMock()
        self.room = SimpleNamespace(
            room_udn="room",
            name="Room",
            state=_State.PLAYING,
            media_content_id=RAW,
            media_title="Connector",
            media_image_url=None,
            upnp_class=LINE_IN,
            zone_member_udns=[],
            hass=None,
            entity_id=None,
        )
        self.bridge.rooms["room"] = self.room
        self.bridge._attached[SONOS] = "room"

    async def _sync(self) -> None:
        await self.bridge._async_sync_locked("room")

    def _played(self) -> list[str]:
        return [
            c.args[2]["media_content_id"]
            for c in self.hass.services.async_call.await_args_list
            if c.args[1] == "play_media"
        ]

    async def _switch(self) -> None:
        self.hub.buffered_s = 5.0
        await self._sync()
        url = self.client.load_uri.await_args.args[1]
        self.room.media_content_id = url
        self.room.upnp_class = RADIO

    async def test_zone_keeps_playing_until_buffer_is_filled(self) -> None:
        self.hub.buffered_s = 2.0
        await self._sync()
        self.client.load_uri.assert_not_awaited()
        self.assertEqual(self._played(), [])
        self.assertAlmostEqual(self.bridge.schedule_sync.call_args.kwargs["delay"], 3.0)

    async def test_zone_then_sonos_play_the_buffer(self) -> None:
        await self._switch()
        self.assertIn("/relay/line-in-", self.room.media_content_id)
        self.assertEqual(self._played(), [])
        await self._sync()
        self.assertEqual(self.client.load_uri.await_count, 1)
        (played,) = self._played()
        self.assertTrue(played.startswith("x-rincon-mp3radio://ha:8123/"), played)
        token = played.rsplit("/", 1)[-1]
        self.assertEqual(self.bridge.relay.get_session(token).offset_s, -1.4)
        await self._sync()
        self.assertEqual(len(self._played()), 1)

    async def test_offset_moves_the_running_stream(self) -> None:
        await self._switch()
        await self._sync()
        path = self.bridge._line_in_paths[SONOS]
        cursor = line_in_mod.Cursor(started_at=0.0)
        token = path.rsplit("/", 1)[-1].split(".")[0]
        self.bridge.relay.cursors[token] = [cursor]
        self.bridge.set_line_in_offset(SONOS, -0.5)
        self.assertEqual(cursor.move_s, 0.5)  # earlier = skip ahead
        self.bridge.set_line_in_offset(SONOS, 0.0)
        self.assertEqual(cursor.move_s, 0.0)
        self.assertEqual(len(self._played()), 1)

    async def test_measured_error_is_corrected_and_learned(self) -> None:
        coros = []
        self.hass.async_create_background_task = lambda c, _n: coros.append(c)
        await self._switch()
        await self._sync()
        path = self.bridge._line_in_paths[SONOS]
        cursor = line_in_mod.Cursor(started_at=0.0)
        token = path.rsplit("/", 1)[-1].split(".")[0]
        self.bridge.relay.cursors[token] = [cursor]
        results = iter([-0.43, 0.02, 9.0, None])

        async def measure(*_args):
            value = next(results)
            if value is None:
                self.bridge._sent.clear()
            return value

        self.bridge._measure_line_in = measure
        with patch.object(bridge_mod.asyncio, "sleep", AsyncMock()):
            await coros[-1]
        # Only the real error is corrected: not noise, not nonsense.
        self.assertAlmostEqual(cursor.move_s, 0.43)
        self.assertEqual(
            [m["corrected"] for m in self.bridge.line_in_measured],
            [True, False, False],
        )
        start = self.bridge._line_in_start[SONOS]
        self.assertAlmostEqual(start, bridge_mod.LINE_IN_START_S - 0.43)

    async def test_dropping_the_only_room_keeps_the_sonos_playing(self) -> None:
        self.client.stop = AsyncMock()
        await self._switch()
        await self._sync()
        self.assertTrue(await self.bridge.async_drop_room(self.room))
        await asyncio.gather(*self.tasks)
        self.client.stop.assert_awaited_once_with("room")
        self.client.load_single.assert_not_awaited()
        self.assertEqual(self.bridge._attached, {})
        services = [c.args[1] for c in self.hass.services.async_call.await_args_list]
        self.assertNotIn("media_stop", services)
        self._sonos_plays(self._played()[0])
        self.assertEqual(self._proxy().source, "Bluetooth")

    async def test_dropping_one_of_two_rooms_moves_the_sonos(self) -> None:
        self.room.zone_member_udns = ["room", "room2"]
        self.bridge.rooms["room2"] = SimpleNamespace(
            room_udn="room2", zone_member_udns=["room", "room2"], hass=None
        )
        self.assertFalse(await self.bridge.async_drop_room(self.room))
        self.assertEqual(self.bridge._attached, {SONOS: "room2"})

    async def test_measured_offset(self) -> None:
        self.bridge.handover.rf_host = "192.0.2.3"
        # Zone: heard from 100 s on since t=50 (another room connected later).
        # Sonos: heard from 104 s on since t=53.
        self.bridge.relay.cursors = {
            "line-in-1": [
                line_in_mod.Cursor(100.0, started_at=49.0),
                line_in_mod.Cursor(130.0, started_at=80.0),
            ],
            "abc": [line_in_mod.Cursor(104.0, started_at=51.0)],
        }
        self.bridge.aligner.async_stream_phases = AsyncMock(return_value=(50.0, 53.0))
        self.room.current_zone_udn = "zone"
        self.assertAlmostEqual(
            await self.bridge._measure_line_in(
                SONOS, self.room, "http://ha/relay/line-in-1.mp3", "/relay/abc.mp3"
            ),
            1.0,
        )

    async def test_rejected_buffer_does_not_loop(self) -> None:
        self.hub.buffered_s = 5.0
        await self._sync()
        await self._sync()  # the zone still reports the plain line-in
        self.assertEqual(self.client.load_uri.await_count, 1)
        self.assertEqual(len(self._played()), 1)

    async def test_plain_line_in_returns_after_last_sonos_left(self) -> None:
        await self._switch()
        await self._sync()
        await self.bridge.async_detach(SONOS)
        await asyncio.gather(*self.tasks)
        self.client.load_single.assert_awaited_once_with("room", "0/Line In/a")

    async def test_other_content_is_left_alone_on_detach(self) -> None:
        self.room.media_content_id = "http://radio/x.mp3"
        self.room.upnp_class = RADIO
        await self.bridge.async_detach(SONOS)
        await asyncio.gather(*self.tasks)
        self.client.load_single.assert_not_awaited()
        self.client.load_uri.assert_not_awaited()

    def _proxy(self):
        proxy = bridge_mod.SonosBridgePlayer.__new__(bridge_mod.SonosBridgePlayer)
        proxy._manager, proxy.target, proxy.hass = self.bridge, SONOS, self.hass
        return proxy

    async def test_receiver_is_a_source_of_the_sonos(self) -> None:
        self.bridge._attached.clear()
        proxy = self._proxy()
        self.assertEqual(proxy.source_list, ["Bluetooth"])
        await proxy.async_select_source("Bluetooth")
        self._sonos_plays(self._played()[0])
        self.assertEqual(proxy.source, "Bluetooth")
        self.assertEqual(proxy.media_title, "Bluetooth")

    async def test_receiver_in_a_group_goes_to_the_zone(self) -> None:
        proxy = self._proxy()
        task = asyncio.create_task(proxy.async_select_source("Bluetooth"))
        await asyncio.sleep(0.25)
        self.client.load_uri.assert_not_awaited()  # buffer still empty
        self.hub.buffered_s = 5.0
        await task
        self.assertEqual(self._played(), [])
        self.room.media_content_id = self.client.load_uri.await_args.args[1]
        self.assertEqual(proxy.source, "Bluetooth")

    async def test_other_sources_go_to_the_sonos(self) -> None:
        self.bridge._attached.clear()
        await self._proxy().async_select_source("Radio")
        self.assertEqual(
            self.hass.services.async_call.await_args.args[1], "select_source"
        )

    async def test_radio_on_the_sonos_has_no_track_buttons(self) -> None:
        self.bridge._attached.clear()
        feature = IntFlag("Feature", "NEXT_TRACK PREVIOUS_TRACK STOP GROUPING")
        skip = feature.NEXT_TRACK | feature.PREVIOUS_TRACK
        cases = (
            ({"media_content_id": "x-rincon-mp3radio://radio/live"}, False),
            ({"media_content_id": "x-sonosapi-stream:s1?sid=254"}, False),
            ({"media_content_id": "http://radio/a", "media_channel": "A"}, False),
            ({"media_content_id": "x-file-cifs://nas/a.mp3"}, True),
            (
                {
                    "media_content_id": "x-sonosapi-radio:1",
                    "media_channel": "A",
                    "media_duration": 200,
                },
                True,
            ),
            ({}, True),
        )
        with (
            patch.object(bridge_mod, "MediaPlayerEntityFeature", feature),
            patch.object(bridge_mod, "_PROXY_PASSTHROUGH", skip | feature.STOP),
            patch.object(bridge_mod.SonosBridgePlayer, "_receiver_feature", feature(0)),
        ):
            for attributes, can_skip in cases:
                with self.subTest(attributes):
                    self.hass.states.get.return_value = SimpleNamespace(
                        state=_State.PLAYING,
                        attributes={"supported_features": 7, **attributes},
                    )
                    features = self._proxy().supported_features
                    self.assertEqual(features & skip, skip if can_skip else 0)
                    self.assertIn(feature.STOP, features)

    async def _play_alone(self) -> None:
        self.bridge._attached.clear()
        proxy = self._proxy()
        await proxy.async_play_media("music", RAW)

    def _sonos_plays(self, content: str) -> None:
        self.hass.states.get.return_value = SimpleNamespace(
            state=_State.PLAYING, attributes={"media_content_id": content}
        )

    async def test_sonos_plays_line_in_without_a_zone(self) -> None:
        await self._play_alone()
        (played,) = self._played()
        self.assertTrue(played.startswith("x-rincon-mp3radio://ha:8123/"), played)
        self.client.load_uri.assert_not_awaited()

    async def test_line_in_is_shared_when_a_room_joins(self) -> None:
        await self._play_alone()
        self._sonos_plays(self._played()[0])
        self.hub.buffered_s = 5.0
        self.assertTrue(await self.bridge.async_handover(SONOS, self.room))
        self.client.load_uri.assert_awaited_once()
        url = self.client.load_uri.await_args.args[1]
        self.assertEqual(self.bridge.relay.line_in_of(url), RAW)

    async def test_line_in_is_not_shared_after_other_content(self) -> None:
        await self._play_alone()
        self._sonos_plays("x-rincon-mp3radio://radio/live")
        self.bridge.handover.async_handover = AsyncMock(return_value=False)
        self.assertFalse(await self.bridge.async_handover(SONOS, self.room))
        self.client.load_uri.assert_not_awaited()

    async def test_unknown_receiver_keeps_buffer_on_detach(self) -> None:
        await self._switch()
        await self._sync()
        self.client.browse.return_value = []
        self.client.load_uri.reset_mock()
        await self.bridge.async_detach(SONOS)
        await asyncio.gather(*self.tasks)
        self.client.load_uri.assert_not_awaited()
        self.client.load_single.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
