"""API Client for Teufel Raumfeld (Raumkernel Addon)."""

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import aiohttp

_LOGGER = logging.getLogger(__name__)


class RaumfeldCommandError(Exception):
    """Raised when the Raumkernel Addon returns a command failure."""


class RaumfeldApiClient:
    """Teufel Raumfeld API Client."""

    def __init__(
        self,
        host: str,
        port: int = 3000,
        session: aiohttp.ClientSession = None,
    ) -> None:
        """Initialize."""
        self._host = host
        self._port = port
        self._session = session
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._listeners: list[Callable[[dict[str, Any]], None]] = []
        self._connect_callbacks: list[Callable[[], Awaitable[None]]] = []
        self._loop = asyncio.get_running_loop()
        self._supports_command_ack: bool = False
        self._request_seq: int = 0
        self._pending_commands: dict[str, asyncio.Future[None]] = {}

    @property
    def connected(self) -> bool:
        """Return True if connected."""
        return self._ws is not None and not self._ws.closed

    async def connect(self) -> None:
        """Connect to the WebSocket and maintain connection."""
        if self._session is None:
            self._session = aiohttp.ClientSession()

        url = f"ws://{self._host}:{self._port}"

        while True:
            try:
                _LOGGER.debug("Connecting to %s", url)
                self._ws = await self._session.ws_connect(url)
                _LOGGER.info(
                    "Connected to Teufel Raumfeld (Raumkernel Addon) at %s", url
                )

                try:
                    for callback in self._connect_callbacks:
                        try:
                            await callback()
                        except Exception as err:  # pylint: disable=broad-except
                            _LOGGER.error("Error in connect callback: %s", err)

                    # Fetch initial state
                    await self.get_zones()
                    await self.get_state()

                    # Listen for messages - this blocks until connection is closed
                    await self._listen()
                finally:
                    self._fail_pending_commands(
                        "Disconnected from Teufel Raumfeld (Raumkernel Addon)"
                    )
                    self._supports_command_ack = False

                _LOGGER.warning(
                    "Disconnected from Teufel Raumfeld (Raumkernel Addon). "
                    "Reconnecting in 5s..."
                )

            except asyncio.CancelledError:
                _LOGGER.debug("Connection task cancelled")
                raise
            except (aiohttp.ClientError, OSError) as err:
                _LOGGER.warning(
                    "Failed to connect to Teufel Raumfeld (Raumkernel Addon) at "
                    "%s: %s. Retrying in 5s...",
                    url,
                    str(err) or type(err).__name__,
                )
            except Exception as err:
                _LOGGER.error("Unexpected error in connection loop: %s", err)

            # Reset ws to ensure connected property returns False
            if self._ws and not self._ws.closed:
                await self._ws.close()
            self._ws = None

            # Wait before retrying
            await asyncio.sleep(5)

    def _fail_pending_commands(self, message: str) -> None:
        """Fail all pending command acknowledgement futures."""
        for future in self._pending_commands.values():
            if not future.done():
                future.set_exception(ConnectionError(message))
        self._pending_commands.clear()

    async def close(self) -> None:
        """Close the client."""
        self._fail_pending_commands("Connection closed")
        self._supports_command_ack = False
        if self._ws and not self._ws.closed:
            await self._ws.close()
        if self._session and not self._session.closed:
            await self._session.close()

    async def _listen(self) -> None:
        """Listen for messages."""
        if not self._ws:
            return

        async for msg in self._ws:
            if msg.type == aiohttp.WSMsgType.TEXT:
                try:
                    data = json.loads(msg.data)
                    self._dispatch_event(data)
                except json.JSONDecodeError:
                    _LOGGER.error("Received invalid JSON: %s", msg.data)
            elif msg.type == aiohttp.WSMsgType.ERROR:
                _LOGGER.error(
                    "WebSocket connection closed with exception %s",
                    self._ws.exception(),
                )
                break

    def _dispatch_event(self, data: dict[str, Any]) -> None:
        """Dispatch events to listeners."""
        msg_type = data.get("type")
        if msg_type == "fullStateUpdate" and data.get("supportsCommandAck"):
            self._supports_command_ack = True
        elif msg_type == "commandResult":
            req_id = data.get("requestId")
            future = self._pending_commands.pop(req_id, None) if req_id else None
            if future and not future.done():
                if data.get("ok"):
                    future.set_result(None)
                else:
                    future.set_exception(
                        RaumfeldCommandError(data.get("error") or "Command failed")
                    )
            return
        elif msg_type == "error":
            _LOGGER.error("Raumkernel Addon error: %s", data.get("error"))
            return

        for listener in self._listeners:
            try:
                listener(data)
            except Exception as err:
                _LOGGER.error("Error in listener: %s", err)

    def register_listener(self, listener: Callable[[dict[str, Any]], None]) -> None:
        """Register a message listener."""
        self._listeners.append(listener)

    def unregister_listener(self, listener: Callable[[dict[str, Any]], None]) -> None:
        """Unregister a message listener."""
        if listener in self._listeners:
            self._listeners.remove(listener)

    def register_connect_callback(
        self, callback: Callable[[], Awaitable[None]]
    ) -> None:
        """Register a coroutine to run after every (re)connect to the add-on."""
        self._connect_callbacks.append(callback)

    async def _send_ws_json(
        self, ws: aiohttp.ClientWebSocketResponse, command: str, msg: dict[str, Any]
    ) -> None:
        """Send JSON over WebSocket, converting transport failures."""
        try:
            await ws.send_json(msg)
        except aiohttp.ClientError as err:
            raise ConnectionError(f"Failed to send command {command}: {err}") from err

    async def send_command(
        self,
        command: str,
        payload: dict[str, Any],
        wait_for_ack: bool = False,
        timeout: float = 25.0,
    ) -> None:
        """Send a command, optionally awaiting an add-on acknowledgement."""
        if not self._ws or self._ws.closed:
            _LOGGER.error(
                "Not connected to Teufel Raumfeld (Raumkernel Addon) (ws=%s)", self._ws
            )
            raise ConnectionError("Not connected to Teufel Raumfeld (Raumkernel Addon)")

        ws = self._ws
        _LOGGER.info("Sending command %s with payload %s", command, payload)
        msg: dict[str, Any] = {"command": command, "payload": payload}

        if not (wait_for_ack and self._supports_command_ack):
            await self._send_ws_json(ws, command, msg)
            return

        self._request_seq += 1
        req_id = str(self._request_seq)
        msg["requestId"] = req_id
        future: asyncio.Future[None] = self._loop.create_future()
        self._pending_commands[req_id] = future

        try:
            await self._send_ws_json(ws, command, msg)
            await asyncio.wait_for(future, timeout=timeout)
        except TimeoutError as err:
            raise RaumfeldCommandError(
                f"Timed out waiting for {command} result after {timeout}s"
            ) from err
        finally:
            self._pending_commands.pop(req_id, None)

    async def get_zones(self) -> None:
        """Request zones."""
        await self.send_command("getZones", {})

    async def get_state(self) -> None:
        """Request complete state."""
        await self.send_command("getState", {})

    async def play(self, room_udn: str, stream_url: str | None = None) -> None:
        """Play."""
        await self.send_command(
            "play",
            {"roomUdn": room_udn, "streamUrl": stream_url},
            wait_for_ack=True,
            timeout=30.0,
        )

    async def pause(self, room_udn: str) -> None:
        """Pause."""
        await self.send_command("pause", {"roomUdn": room_udn})

    async def stop(self, room_udn: str) -> None:
        """Stop."""
        await self.send_command("stop", {"roomUdn": room_udn})

    async def seek(self, room_udn: str, position: float) -> None:
        """Seek to position in seconds."""
        # Add-on handles seconds directly
        await self.send_command("seek", {"roomUdn": room_udn, "value": position})

    async def next(self, room_udn: str) -> None:
        """Next track."""
        await self.send_command("next", {"roomUdn": room_udn})

    async def prev(self, room_udn: str) -> None:
        """Previous track."""
        await self.send_command("prev", {"roomUdn": room_udn})

    async def set_volume(self, room_udn: str, volume: int) -> None:
        """Set volume."""
        await self.send_command("setVolume", {"roomUdn": room_udn, "volume": volume})

    async def set_mute(self, room_udn: str, mute: bool) -> None:
        """Set mute."""
        await self.send_command("setMute", {"roomUdn": room_udn, "mute": mute})

    async def browse(self, object_id: str) -> list[dict[str, Any]]:
        """Browse media."""
        future = self._loop.create_future()

        def _response_handler(data: dict[str, Any]) -> None:
            if (
                data.get("type") == "browseResult"
                and data.get("payload", {}).get("objectId") == object_id
            ):
                if not future.done():
                    future.set_result(data["payload"]["items"])

        self.register_listener(_response_handler)

        try:
            await self.send_command("browse", {"objectId": object_id})
            return await asyncio.wait_for(future, timeout=10.0)
        except TimeoutError:
            _LOGGER.error("Timeout waiting for browse result for %s", object_id)
            return []
        finally:
            if _response_handler in self._listeners:
                self._listeners.remove(_response_handler)

    async def load_container(self, room_udn: str, container_id: str) -> None:
        """Load container."""
        await self.send_command(
            "loadContainer",
            {"roomUdn": room_udn, "containerId": container_id},
            wait_for_ack=True,
            timeout=30.0,
        )

    async def load_single(self, room_udn: str, item_id: str) -> None:
        """Load single item."""
        await self.send_command(
            "loadSingle",
            {"roomUdn": room_udn, "itemId": item_id},
            wait_for_ack=True,
            timeout=30.0,
        )

    async def load_uri(self, room_udn: str, uri: str) -> None:
        """Load URI."""
        await self.send_command(
            "load",
            {"roomUdn": room_udn, "url": uri},
            wait_for_ack=True,
            timeout=35.0,
        )

    async def enter_standby(self, room_udn: str) -> None:
        """Enter standby."""
        await self.send_command("enterStandby", {"roomUdn": room_udn})

    async def enter_eco_standby(self, room_udn: str) -> None:
        """Enter eco/automatic standby."""
        await self.send_command("enterEcoStandby", {"roomUdn": room_udn})

    async def leave_standby(self, room_udn: str) -> None:
        """Wake a room from standby."""
        await self.send_command("leaveStandby", {"roomUdn": room_udn})

    async def play_system_sound(self, room_udn: str, sound_id: str) -> None:
        """Play system sound."""
        await self.send_command(
            "playSystemSound", {"roomUdn": room_udn, "soundId": sound_id}
        )

    async def reboot(self, room_udn: str) -> None:
        """Reboot device."""
        await self.send_command("reboot", {"roomUdn": room_udn})

    async def join_group(self, room_udn: str, zone_udn: str) -> None:
        """Join a room to a zone."""
        await self.send_command(
            "joinGroup",
            {"roomUdn": room_udn, "zoneUdn": zone_udn},
            wait_for_ack=True,
            timeout=40.0,
        )

    async def leave_group(self, room_udn: str) -> None:
        """Leave a zone (become standalone)."""
        await self.send_command(
            "leaveGroup",
            {"roomUdn": room_udn},
            wait_for_ack=True,
            timeout=30.0,
        )

    async def set_shuffle(self, room_udn: str, shuffle: bool) -> None:
        """Enable or disable shuffle."""
        await self.send_command("setShuffle", {"roomUdn": room_udn, "shuffle": shuffle})

    async def set_repeat(self, room_udn: str, repeat: str) -> None:
        """Set repeat mode ('off', 'one', 'all')."""
        await self.send_command("setRepeat", {"roomUdn": room_udn, "repeat": repeat})

    async def set_spotify_mode(self, multiroom: bool) -> None:
        """Set Spotify multiroom mode."""
        await self.send_command("setSpotifyMode", {"multiroom": multiroom})

    async def set_spotify_primary_room(self, room: str) -> None:
        """Set Spotify multiroom primary room."""
        await self.send_command("setSpotifyPrimaryRoom", {"room": room})

    async def select_source(self, room_udn: str, source: str) -> None:
        """Select input source."""
        await self.send_command("selectSource", {"room": room_udn, "source": source})
