"""Unit tests for RaumfeldMediaPlayer.async_play_media (#85)."""

from __future__ import annotations

import importlib
import sys
import types
import unittest
from enum import StrEnum
from types import SimpleNamespace
from unittest.mock import AsyncMock


class _HomeAssistantError(Exception):
    """Stub for homeassistant.exceptions.HomeAssistantError."""


class _Unresolvable(_HomeAssistantError):
    """Stub for homeassistant.components.media_source.Unresolvable."""


class _NoURLAvailableError(_HomeAssistantError):
    """Stub for homeassistant.helpers.network.NoURLAvailableError."""


class _RepeatMode(StrEnum):
    """Stub for homeassistant.components.media_player.RepeatMode."""

    OFF = "off"
    ONE = "one"
    ALL = "all"


class _MediaType(StrEnum):
    """Stub for homeassistant.components.media_player.const.MediaType."""

    URL = "url"
    PLAYLIST = "playlist"
    ALBUM = "album"
    ARTIST = "artist"
    TRACK = "track"
    MUSIC = "music"


def _install_ha_stubs() -> tuple[types.ModuleType, AsyncMock]:
    """Install minimal Home Assistant module stubs for local unittest runs."""
    mock_resolve = AsyncMock()

    ha = types.ModuleType("homeassistant")
    components = types.ModuleType("homeassistant.components")
    media_source = types.ModuleType("homeassistant.components.media_source")
    media_source.Unresolvable = _Unresolvable
    media_source.is_media_source_id = lambda value: isinstance(
        value, str
    ) and value.startswith("media-source://")
    media_source.async_resolve_media = mock_resolve

    media_player = types.ModuleType("homeassistant.components.media_player")
    media_player.BrowseMedia = object
    media_player.MediaPlayerEntity = object
    media_player.MediaPlayerEntityFeature = SimpleNamespace(
        PAUSE=1,
        SEEK=2,
        VOLUME_SET=4,
        VOLUME_MUTE=8,
        PREVIOUS_TRACK=16,
        NEXT_TRACK=32,
        TURN_ON=64,
        TURN_OFF=128,
        PLAY_MEDIA=256,
        STOP=512,
        BROWSE_MEDIA=1024,
        PLAY=2048,
        GROUPING=4096,
        SELECT_SOURCE=8192,
        SHUFFLE_SET=16384,
        REPEAT_SET=32768,
    )
    media_player.MediaPlayerState = SimpleNamespace(
        OFF="off",
        IDLE="idle",
        PLAYING="playing",
        PAUSED="paused",
    )
    media_player.RepeatMode = _RepeatMode
    media_player.async_process_play_media_url = lambda _hass, url: url

    media_player_const = types.ModuleType("homeassistant.components.media_player.const")
    media_player_const.MediaClass = SimpleNamespace(
        DIRECTORY="directory",
        PLAYLIST="playlist",
        ALBUM="album",
        ARTIST="artist",
        TRACK="track",
        CHANNEL="channel",
        MUSIC="music",
    )
    media_player_const.MediaType = _MediaType

    config_entries = types.ModuleType("homeassistant.config_entries")
    config_entries.ConfigEntry = object

    const = types.ModuleType("homeassistant.const")
    const.CONF_HOST = "host"
    const.CONF_PORT = "port"
    const.Platform = SimpleNamespace(
        MEDIA_PLAYER="media_player",
        SELECT="select",
        SWITCH="switch",
        SENSOR="sensor",
        BUTTON="button",
        NUMBER="number",
        BINARY_SENSOR="binary_sensor",
    )

    core = types.ModuleType("homeassistant.core")
    core.HomeAssistant = object
    core.callback = lambda fn: fn

    exceptions = types.ModuleType("homeassistant.exceptions")
    exceptions.HomeAssistantError = _HomeAssistantError

    helpers = types.ModuleType("homeassistant.helpers")
    helpers_cv = types.ModuleType("homeassistant.helpers.config_validation")
    helpers_cv.string = str
    helpers_ep = types.ModuleType("homeassistant.helpers.entity_platform")
    helpers_ep.AddEntitiesCallback = object
    helpers_ep.async_get_current_platform = lambda: None
    helpers_ir = types.ModuleType("homeassistant.helpers.issue_registry")
    helpers_ir.IssueSeverity = SimpleNamespace(WARNING="warning")
    helpers_ir.async_create_issue = lambda *args, **kwargs: None
    helpers_ir.async_delete_issue = lambda *args, **kwargs: None
    helpers.issue_registry = helpers_ir

    loader = types.ModuleType("homeassistant.loader")
    loader.async_get_integration = AsyncMock()

    voluptuous = types.ModuleType("voluptuous")
    voluptuous.Required = lambda value: value

    aiohttp = types.ModuleType("aiohttp")
    aiohttp.ClientSession = object
    aiohttp.ClientWebSocketResponse = object
    aiohttp.WSMsgType = SimpleNamespace(TEXT="text", ERROR="error")
    aiohttp.web = SimpleNamespace(HTTPNotFound=Exception)

    # The Sonos bridge has its own tests; here it only has to be importable.
    package = "custom_components.teufel_raumfeld_raumkernel"
    bridge = types.ModuleType(f"{package}.bridge")
    bridge.SonosBridgeManager = object
    bridge.SonosBridgePlayer = object
    relay = types.ModuleType(f"{package}.relay")
    relay.RelayView = object

    components.media_source = media_source
    ha.components = components

    modules = {
        "homeassistant": ha,
        "homeassistant.components": components,
        "homeassistant.components.media_source": media_source,
        "homeassistant.components.media_player": media_player,
        "homeassistant.components.media_player.const": media_player_const,
        "homeassistant.config_entries": config_entries,
        "homeassistant.const": const,
        "homeassistant.core": core,
        "homeassistant.exceptions": exceptions,
        "homeassistant.helpers": helpers,
        "homeassistant.helpers.config_validation": helpers_cv,
        "homeassistant.helpers.entity_platform": helpers_ep,
        "homeassistant.helpers.issue_registry": helpers_ir,
        "homeassistant.loader": loader,
        "voluptuous": voluptuous,
        "aiohttp": aiohttp,
        bridge.__name__: bridge,
        relay.__name__: relay,
    }
    sys.modules.update(modules)
    return media_player_const, mock_resolve


class TestAsyncPlayMedia(unittest.IsolatedAsyncioTestCase):
    """Tests for media-source resolution and existing play_media routing."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.media_const, cls.mock_resolve = _install_ha_stubs()
        cls.mp_mod = importlib.import_module(
            "custom_components.teufel_raumfeld_raumkernel.media_player"
        )
        cls.api_mod = importlib.import_module(
            "custom_components.teufel_raumfeld_raumkernel.api"
        )

    def _sync_process_url(self, hass: object, url: str) -> str:
        """Record url processing calls and return the configured stub URL."""
        self._processed_calls.append((hass, url))
        return self._processed_return

    def setUp(self) -> None:
        self.mock_resolve.reset_mock(side_effect=True, return_value=True)
        # async_process_play_media_url is synchronous in Home Assistant.
        self._processed_calls: list[tuple[object, str]] = []
        self._processed_return = ""
        self.mp_mod.async_process_play_media_url = self._sync_process_url

        self.client = SimpleNamespace(
            load_uri=AsyncMock(),
            load_container=AsyncMock(),
            load_single=AsyncMock(),
        )
        self.entity = self.mp_mod.RaumfeldMediaPlayer(
            self.client,
            {"udn": "uuid:room-1", "name": "Lounge"},
        )
        self.entity.hass = object()
        self.entity.entity_id = "media_player.lounge"

    async def test_resolves_tts_media_source_to_load_uri(self) -> None:
        source_id = "media-source://tts/tts.google_ai_tts?message=Hallo"
        self.mock_resolve.return_value = SimpleNamespace(
            url="/api/tts_proxy/abc123.mp3"
        )
        self._processed_return = "http://192.0.2.10:8123/api/tts_proxy/abc123.mp3"

        await self.entity.async_play_media(
            self.media_const.MediaType.MUSIC,
            source_id,
            announce=True,
        )

        self.mock_resolve.assert_awaited_once_with(
            self.entity.hass, source_id, "media_player.lounge"
        )
        self.assertEqual(
            self._processed_calls, [(self.entity.hass, "/api/tts_proxy/abc123.mp3")]
        )
        self.client.load_uri.assert_awaited_once_with(
            "uuid:room-1",
            "http://192.0.2.10:8123/api/tts_proxy/abc123.mp3",
        )
        self.client.load_single.assert_not_awaited()
        self.client.load_container.assert_not_awaited()

    async def test_resolves_local_media_source_with_auth_query(self) -> None:
        source_id = "media-source://media_source/local/clip.mp3"
        self.mock_resolve.return_value = SimpleNamespace(url="/media/local/clip.mp3")
        signed_url = "http://192.0.2.10:8123/media/local/clip.mp3?authSig=xyz&a=1"
        self._processed_return = signed_url

        await self.entity.async_play_media("music", source_id)

        self.client.load_uri.assert_awaited_once_with("uuid:room-1", signed_url)

    async def test_unresolvable_raises_without_calling_load_uri(self) -> None:
        self.mock_resolve.side_effect = _Unresolvable("unknown source")

        with self.assertRaises(_HomeAssistantError):
            await self.entity.async_play_media(
                "music", "media-source://tts/missing?message=Hi"
            )

        self.client.load_uri.assert_not_awaited()

    async def test_no_url_available_raises_without_calling_load_uri(self) -> None:
        self.mock_resolve.return_value = SimpleNamespace(url="/api/tts_proxy/x.mp3")

        def _raise_no_url(_hass: object, _url: str) -> str:
            raise _NoURLAvailableError("no url configured")

        self.mp_mod.async_process_play_media_url = _raise_no_url

        with self.assertRaises(_HomeAssistantError):
            await self.entity.async_play_media(
                "music", "media-source://tts/test?message=Hi"
            )

        self.client.load_uri.assert_not_awaited()

    async def test_existing_media_types_unchanged(self) -> None:
        await self.entity.async_play_media("music", "http://example.com/stream.mp3")
        self.client.load_uri.assert_awaited_with(
            "uuid:room-1", "http://example.com/stream.mp3"
        )

        self.client.load_uri.reset_mock()
        await self.entity.async_play_media("music", "raumfeld-line-in://host")
        self.client.load_uri.assert_awaited_with(
            "uuid:room-1", "raumfeld-line-in://host"
        )

        await self.entity.async_play_media("playlist", "0/Playlists/pl1")
        self.client.load_container.assert_awaited_with("uuid:room-1", "0/Playlists/pl1")

        await self.entity.async_play_media("music", "0/Favorites/item1")
        self.client.load_single.assert_awaited_with("uuid:room-1", "0/Favorites/item1")

        self.client.load_single.side_effect = self.api_mod.RaumfeldCommandError("boom")
        with self.assertRaises(_HomeAssistantError):
            await self.entity.async_play_media("music", "0/Favorites/bad")

        self.client.load_uri.side_effect = ConnectionError("offline")
        with self.assertRaises(_HomeAssistantError):
            await self.entity.async_play_media("url", "http://example.com/x.mp3")


if __name__ == "__main__":
    unittest.main()
