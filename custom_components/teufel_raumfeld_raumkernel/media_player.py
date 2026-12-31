"""Media Player for Teufel Raumfeld."""

import logging
from typing import Any

import voluptuous as vol
from homeassistant.components import media_source
from homeassistant.components.media_player import (
    BrowseMedia,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    RepeatMode,
    async_process_play_media_url,
)
from homeassistant.components.media_player.const import MediaClass, MediaType
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_platform
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api import RaumfeldApiClient, RaumfeldCommandError
from .bridge import SonosBridgeManager, SonosBridgePlayer
from .const import ATTR_BRIDGE_TARGET, DOMAIN

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Teufel Raumfeld media player."""
    client: RaumfeldApiClient = hass.data[DOMAIN][entry.entry_id]
    bridge: SonosBridgeManager = hass.data[f"{DOMAIN}_bridge"][entry.entry_id]

    platform = entity_platform.async_get_current_platform()

    # Sonos speakers exposed as Raumfeld-groupable proxy players.
    if bridge.targets:
        async_add_entities([SonosBridgePlayer(bridge, t) for t in bridge.targets])

    platform.async_register_entity_service(
        "play_system_sound",
        {
            vol.Required("sound_id"): cv.string,
        },
        "async_play_system_sound",
    )

    known_udns = set()

    @callback
    def handle_message(data: dict[str, Any]) -> None:
        if data.get("type") in ("zones", "zoneStateChanged"):
            rooms = data.get("payload", [])
            new_entities = []
            for room in rooms:
                if room["udn"] not in known_udns:
                    known_udns.add(room["udn"])
                    new_entities.append(RaumfeldMediaPlayer(client, room, bridge))

            if new_entities:
                async_add_entities(new_entities)

        elif data.get("type") == "fullStateUpdate":
            rooms = data.get("payload", {}).get("availableRooms", [])
            new_entities = []
            for room in rooms:
                if room["udn"] not in known_udns:
                    known_udns.add(room["udn"])
                    new_entities.append(RaumfeldMediaPlayer(client, room, bridge))
            if new_entities:
                async_add_entities(new_entities)

    client.register_listener(handle_message)

    # Trigger initial fetch if already connected
    if client.connected:
        hass.async_create_task(client.get_zones())


class RaumfeldMediaPlayer(MediaPlayerEntity):
    """Teufel Raumfeld Media Player Entity."""

    def __init__(
        self,
        client: RaumfeldApiClient,
        room_data: dict[str, Any],
        bridge: SonosBridgeManager | None = None,
    ) -> None:
        """Initialize."""
        self._client = client
        self._bridge = bridge
        self._udn = room_data["udn"]
        self._attr_name = room_data.get("name")
        self._attr_unique_id = self._udn
        self._attr_icon = "mdi:speaker-multiple"
        self._upnp_class = ""
        self._attr_media_content_id = None
        self.update_state(room_data)

    @property
    def device_info(self):
        """Return device info."""
        return {
            "identifiers": {(DOMAIN, self._udn)},
            "name": self.name,
            "manufacturer": "Teufel",
            "model": "Raumfeld Room",
        }

    # Read-only accessors used by the Sonos bridge.
    @property
    def room_udn(self) -> str:
        """Return the room UDN."""
        return self._udn

    @property
    def zone_member_udns(self) -> list[str]:
        """Return the room UDNs of this room's zone."""
        return self._zone_members

    @property
    def current_zone_udn(self) -> str | None:
        """Return the zone UDN."""
        return self._current_zone_udn

    @property
    def upnp_class(self) -> str:
        """Return the UPnP class of the current item."""
        return self._upnp_class

    async def async_added_to_hass(self) -> None:
        """Run when this Entity has been added to HA."""
        self._client.register_listener(self._handle_event)
        if self._bridge:
            self._bridge.register_room(self)

    async def async_will_remove_from_hass(self) -> None:
        """Run when this Entity is being removed from HA."""
        self._client.unregister_listener(self._handle_event)
        if self._bridge:
            self._bridge.unregister_room(self)

    @callback
    def _handle_event(self, data: dict[str, Any]) -> None:
        """Handle incoming events."""
        if data.get("type") in ("zones", "zoneStateChanged"):
            rooms = data.get("payload", [])
            for room in rooms:
                if room["udn"] == self._udn:
                    self.update_state(room)
                    self.async_write_ha_state()
                    if self._bridge:
                        self._bridge.room_updated(self._udn)
                    break
        elif data.get("type") == "fullStateUpdate":
            rooms = data.get("payload", {}).get("availableRooms", [])
            for room in rooms:
                if room["udn"] == self._udn:
                    self.update_state(room)
                    self.async_write_ha_state()
                    if self._bridge:
                        self._bridge.room_updated(self._udn)
                    break

    def update_state(self, room_data: dict[str, Any]) -> None:
        """Update state from data."""
        self._attr_available = True

        now_playing = room_data.get("nowPlaying", {})

        # Check power state:
        # MANUAL_STANDBY: Device was explicitly turned off -> MediaPlayerState.OFF.
        # AUTOMATIC_STANDBY: Device is in ECO mode (sleeping after inactivity).
        # We treat ECO mode as PAUSED/IDLE so track metadata and cover art remain
        # visible in the UI (matching the Teufel app) without HA deprecation warnings.
        power_state = now_playing.get("powerState", "ACTIVE")
        self._power_state = power_state

        if power_state == "AUTOMATIC_STANDBY":
            self._attr_state = (
                MediaPlayerState.PAUSED
                if now_playing.get("track")
                else MediaPlayerState.IDLE
            )
        elif "STANDBY" in power_state:
            self._attr_state = MediaPlayerState.OFF
        elif now_playing.get("isPlaying") or now_playing.get("isLoading"):
            # Treat TRANSITIONING (isLoading) as PLAYING to avoid UI flicker
            self._attr_state = MediaPlayerState.PLAYING
        elif now_playing.get("track"):
            self._attr_state = MediaPlayerState.PAUSED
        else:
            self._attr_state = MediaPlayerState.IDLE

        self._attr_volume_level = (now_playing.get("volume", 0) or 0) / 100.0
        self._attr_is_volume_muted = now_playing.get("isMuted", False)

        self._attr_media_title = now_playing.get("track")
        self._attr_media_artist = now_playing.get("artist")
        self._attr_media_album_name = now_playing.get("album")
        self._attr_media_image_url = now_playing.get("image")
        self._attr_media_content_id = now_playing.get("uri")

        # When there's no album art (e.g. Line-in, Optical, TV), show an icon
        # and the source name instead of a blank media player.
        current_source = now_playing.get("currentSource", "Raumfeld")
        source_icon = self._SOURCE_ICONS.get(current_source)
        if not self._attr_media_image_url and source_icon:
            self._attr_icon = source_icon
            if not self._attr_media_title and self._bridge:
                self._attr_media_title = self._bridge.zone_receiver(
                    self._attr_media_content_id or ""
                )
            if not self._attr_media_title:
                self._attr_media_title = self._SOURCE_RAW_TO_DISPLAY.get(
                    current_source, current_source
                )
        else:
            self._attr_icon = "mdi:speaker-multiple"

        # Store UPnP class for media_content_type property
        self._upnp_class = now_playing.get("classString", "")

        # Radio/broadcast streams have no seekable duration. Suppress
        # duration/position so HA's media-player card never renders the
        # seekbar for radio stations.
        _is_broadcast = (
            "audiobroadcast" in (self._upnp_class or "").lower()
            or "radio" in (self._upnp_class or "").lower()
            or current_source == "Radio"
        )

        if _is_broadcast:
            self._attr_media_duration = None
            self._attr_media_position = None
            self._attr_media_position_updated_at = None
        else:
            # Parse duration and position for seek functionality
            # Add-on provides seconds directly as integer
            self._attr_media_duration = now_playing.get("durationSeconds") or None
            self._attr_media_position = now_playing.get("positionSeconds") or None

            # Update position timestamp so HA can interpolate position during playback
            if now_playing.get("isPlaying"):
                from homeassistant.util import dt as dt_util

                self._attr_media_position_updated_at = dt_util.utcnow()

        self._attr_shuffle = now_playing.get("shuffle", False)
        try:
            self._attr_repeat = RepeatMode(now_playing.get("repeat", "off"))
        except ValueError:
            self._attr_repeat = RepeatMode.OFF

        # Store zone info for extra state attributes
        self._zone_name = room_data.get("zoneName")
        self._zone_members = room_data.get("zoneMembers", [])
        self._current_zone_udn = room_data.get("currentZoneUdn")

        # Capabilities
        # Default to False if not present (older add-on versions)
        self._source_switching_supported = room_data.get(
            "sourceSwitchingSupported", False
        )
        self._line_in_supported = room_data.get("lineInSupported", False)

        # Supported features
        features = (
            MediaPlayerEntityFeature.PLAY
            | MediaPlayerEntityFeature.PAUSE
            | MediaPlayerEntityFeature.STOP
            | MediaPlayerEntityFeature.VOLUME_SET
            | MediaPlayerEntityFeature.VOLUME_MUTE
            | MediaPlayerEntityFeature.PLAY_MEDIA
            | MediaPlayerEntityFeature.BROWSE_MEDIA
            | MediaPlayerEntityFeature.TURN_OFF
            | MediaPlayerEntityFeature.TURN_ON
        )

        # Seek is only meaningful for content with a finite duration (not radio/streams)
        if not _is_broadcast:
            features |= MediaPlayerEntityFeature.SEEK

        if (
            self._source_switching_supported
            or self._line_in_supported
            or self._receivers
        ):
            features |= MediaPlayerEntityFeature.SELECT_SOURCE

        if now_playing.get("canPlayNext"):
            features |= MediaPlayerEntityFeature.NEXT_TRACK

        if now_playing.get("canPlayPrev"):
            features |= MediaPlayerEntityFeature.PREVIOUS_TRACK

        # Play mode can be set regardless of the current content (e.g. repeat one
        # on a single track), so don't gate these on canPlayNext.
        features |= MediaPlayerEntityFeature.SHUFFLE_SET
        features |= MediaPlayerEntityFeature.REPEAT_SET

        features |= MediaPlayerEntityFeature.GROUPING

        self._attr_supported_features = features

    @property
    def media_content_type(self) -> str | None:
        """Return the content type of currently playing media."""
        upnp_class = (self._upnp_class or "").lower()

        if not upnp_class:
            return None

        # Music tracks
        if "musictrack" in upnp_class:
            return MediaType.MUSIC

        # Radio/broadcasts (TuneIn, Line-In, etc.)
        if "audiobroadcast" in upnp_class:
            return MediaType.CHANNEL

        # Albums
        if "musicalbum" in upnp_class or "albumcontainer" in upnp_class:
            return MediaType.ALBUM

        # Artists/Composers
        if "musicartist" in upnp_class or "musiccomposer" in upnp_class:
            return MediaType.ARTIST

        # Playlists and queues
        if "playlistcontainer" in upnp_class or "favoritescontainer" in upnp_class:
            return MediaType.PLAYLIST

        # Genres
        if "musicgenre" in upnp_class:
            return MediaType.GENRE

        # Folders
        if "storagefolder" in upnp_class or upnp_class == "object.container":
            return MediaType.APP

        # Default for audio items
        if "audioitem" in upnp_class:
            return MediaType.MUSIC

        return None

    # Friendly display names for the raw "Source Select" values reported/accepted
    # by Soundbars and Sounddecks.
    _SOURCE_DISPLAY_TO_RAW = {
        "Streaming": "Raumfeld",
        "Line-in": "LineIn",
        "Optical": "OpticalIn",
        "TV": "TV_ARC",
    }
    _SOURCE_RAW_TO_DISPLAY = {v: k for k, v in _SOURCE_DISPLAY_TO_RAW.items()}

    # Icons shown in place of album art when no media image is available
    # (e.g. external inputs without track metadata).
    _SOURCE_ICONS = {
        "LineIn": "mdi:audio-input-rca",
        "OpticalIn": "mdi:toslink",
        "TV_ARC": "mdi:hdmi-port",
    }

    @property
    def source_list(self) -> list[str] | None:
        """Return the list of available input sources."""
        if getattr(self, "_source_switching_supported", False):
            # Hardcoded superset of sources. Add-on handles support checks.
            return ["Streaming", "Line-in", "Optical", "TV", *self._receivers]
        if getattr(self, "_line_in_supported", False):
            return ["Line-in", *self._receivers]
        return self._receivers or None

    @property
    def _receivers(self) -> list[str]:
        """Names of the network line-ins."""
        return list(self._bridge.receivers) if self._bridge else []

    async def async_select_source(self, source: str) -> None:
        """Select input source."""
        if source in self._receivers:
            try:
                await self._bridge.async_play_receiver(self._udn, source)
            except (RaumfeldCommandError, ConnectionError) as err:
                raise HomeAssistantError(f"Failed to play {source}: {err}") from err
            return
        if getattr(self, "_source_switching_supported", False):
            source = self._SOURCE_DISPLAY_TO_RAW.get(source, source)
        await self._client.select_source(self._udn, source)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return extra state attributes."""
        power_state = getattr(self, "_power_state", "ACTIVE")
        if power_state == "AUTOMATIC_STANDBY":
            power_status = "ECO mode"
        elif "STANDBY" in power_state:
            power_status = "Off"
        else:
            power_status = "On"

        return {
            "room_udn": self._udn,
            "zone_name": self._zone_name,
            "current_zone_udn": self._current_zone_udn,
            "zone_members": self._zone_members,
            "power_state": power_state,
            "power_status": power_status,
        }

    @property
    def group_members(self) -> list[str] | None:
        """Return a list of entity IDs that are in the same group."""
        bridged = (
            self._bridge.proxies_in_zone_of(self) if self._bridge and self.hass else []
        )
        if (not self._zone_members or len(self._zone_members) <= 1) and not bridged:
            return None

        # Resolve UDNs to Entity IDs
        members = []
        if not self._zone_members and self.entity_id:
            members.append(self.entity_id)

        # Get all media_player entities
        all_states = self.hass.states.async_all("media_player")

        _LOGGER.debug(
            "[group_members] Entity %s: zone_members=%s, checking %d states",
            self.entity_id,
            self._zone_members,
            len(all_states),
        )

        for state in all_states:
            room_udn = state.attributes.get("room_udn")
            if room_udn:
                _LOGGER.debug(
                    "[group_members] Checking %s: room_udn=%s, in_members=%s",
                    state.entity_id,
                    room_udn,
                    room_udn in self._zone_members,
                )
            if room_udn in self._zone_members:
                members.append(state.entity_id)

        # Sonos proxies attached to this zone (Sonos bridge).
        members.extend(m for m in bridged if m not in members)

        _LOGGER.debug(
            "[group_members] Entity %s: resolved members=%s",
            self.entity_id,
            members,
        )
        return members if len(members) > 1 else None

    async def async_media_play(self) -> None:
        """Play."""
        _LOGGER.debug("Calling async_media_play for %s", self._udn)
        try:
            await self._client.play(self._udn)
        except (RaumfeldCommandError, ConnectionError) as err:
            raise HomeAssistantError(f"Failed to start playback: {err}") from err

    async def async_media_pause(self) -> None:
        """Pause."""
        _LOGGER.debug("Calling async_media_pause for %s", self._udn)
        await self._client.pause(self._udn)

    async def async_media_stop(self) -> None:
        """Stop."""
        _LOGGER.debug("Calling async_media_stop for %s", self._udn)
        await self._client.stop(self._udn)

    async def async_media_seek(self, position: float) -> None:
        """Seek to position."""
        _LOGGER.debug("Calling async_media_seek for %s to %s", self._udn, position)
        await self._client.seek(self._udn, position)
        # Add-on handles position updates for all zone members and broadcasts state

    async def async_turn_off(self) -> None:
        """Turn off the device."""
        _LOGGER.info("Turning off %s (%s)", self.name, self._udn)

        # First pause/stop playback if standalone (multi-room zone stop is handled
        # by the add-on only when no other active room remains in the zone).
        is_standalone = len(self._zone_members) <= 1
        if is_standalone and self._attr_state == MediaPlayerState.PLAYING:
            try:
                await self.async_media_pause()
            except Exception as err:
                _LOGGER.warning(
                    "Failed to pause %s before turn off: %s", self.name, err
                )

        # Then attempt standby
        try:
            await self._client.enter_standby(self._udn)
        except Exception as err:
            _LOGGER.warning("Failed to enter standby for %s: %s", self.name, err)

    async def async_turn_on(self) -> None:
        """Turn on the device (wake from standby)."""
        _LOGGER.info("Waking up %s (%s)", self.name, self._udn)

        try:
            await self._client.leave_standby(self._udn)
        except Exception as err:
            _LOGGER.warning("Failed to wake %s: %s", self.name, err)

    async def async_set_volume_level(self, volume: float) -> None:
        """Set volume level, range 0..1."""
        await self._client.set_volume(self._udn, int(volume * 100))

    async def async_mute_volume(self, mute: bool) -> None:
        """Mute the volume."""
        await self._client.set_mute(self._udn, mute)

    async def async_media_next_track(self) -> None:
        """Send next track command."""
        _LOGGER.debug("Calling async_media_next_track for %s", self._udn)
        try:
            await self._client.next(self._udn)
        except Exception as err:
            _LOGGER.error("Failed to skip next %s: %s", self._udn, err)
            raise

    async def async_media_previous_track(self) -> None:
        """Send previous track command."""
        _LOGGER.debug("Calling async_media_previous_track for %s", self._udn)
        try:
            await self._client.prev(self._udn)
        except Exception as err:
            _LOGGER.error("Failed to skip previous %s: %s", self._udn, err)
            raise

    async def async_set_shuffle(self, shuffle: bool) -> None:
        """Enable or disable shuffle."""
        _LOGGER.debug("Calling async_set_shuffle for %s: %s", self._udn, shuffle)
        await self._client.set_shuffle(self._udn, shuffle)

    async def async_set_repeat(self, repeat: RepeatMode) -> None:
        """Set repeat mode."""
        _LOGGER.debug("Calling async_set_repeat for %s: %s", self._udn, repeat)
        await self._client.set_repeat(self._udn, RepeatMode(repeat).value)

    async def async_join_players(self, group_members: list[str]) -> None:
        """Join `group_members` to the current entity (master).

        In Home Assistant's grouping semantics:
        - self = the master/target entity (where you want to group TO)
        - group_members = entities that should join the master
        """
        _LOGGER.debug(
            "Grouping players. Master: %s (%s), Members to join: %s",
            self.name,
            self._udn,
            group_members,
        )

        # The master's zone UDN is where members will be joined TO
        master_zone_udn = self._current_zone_udn
        if not master_zone_udn:
            # Fallback: If current_zone_udn is missing (e.g., Spotify Connect mode),
            # use the room's UDN. The addon's joinGroup will handle the mode transition.
            _LOGGER.debug(
                "Master %s has no zone_udn (Spotify mode?), using room_udn", self.name
            )
            master_zone_udn = self._udn

        # Join each member TO the master's zone
        for member_entity_id in group_members:
            state = self.hass.states.get(member_entity_id)
            if not state:
                _LOGGER.warning("Could not find state for member %s", member_entity_id)
                continue

            if bridge_target := state.attributes.get(ATTR_BRIDGE_TARGET):
                # Sonos proxy: mirror this room's zone onto the Sonos speaker.
                # An idle room first takes over what the Sonos plays (if it
                # is a track from a share the Raumfeld library has too).
                if self._bridge:
                    if self.state not in (
                        MediaPlayerState.PLAYING,
                        MediaPlayerState.PAUSED,
                    ):
                        await self._bridge.async_handover(bridge_target, self)
                    await self._bridge.async_attach(bridge_target, self._udn)
                continue

            member_room_udn = state.attributes.get("room_udn")
            if not member_room_udn:
                _LOGGER.warning("Member %s has no room_udn attribute", member_entity_id)
                continue
            if member_room_udn == self._udn:
                continue

            _LOGGER.debug(
                "Joining member %s (%s) TO master zone %s",
                member_entity_id,
                member_room_udn,
                master_zone_udn,
            )
            try:
                await self._client.join_group(member_room_udn, master_zone_udn)
            except (RaumfeldCommandError, ConnectionError) as err:
                raise HomeAssistantError(
                    f"Failed to join {member_entity_id} to group: {err}"
                ) from err

    async def async_unjoin_player(self) -> None:
        """Remove this player from any group."""
        _LOGGER.info("Unjoining %s (%s)", self.name, self._udn)
        try:
            if self._bridge and await self._bridge.async_drop_room(self):
                return
            await self._client.leave_group(self._udn)
        except (RaumfeldCommandError, ConnectionError) as err:
            raise HomeAssistantError(f"Failed to leave group: {err}") from err

    async def async_play_media(
        self, media_type: MediaType | str, media_id: str, **kwargs: Any
    ) -> None:
        """Play a piece of media."""
        try:
            if media_source.is_media_source_id(media_id):
                play_item = await media_source.async_resolve_media(
                    self.hass, media_id, self.entity_id
                )
                media_id = async_process_play_media_url(self.hass, play_item.url)
                media_type = MediaType.URL

            # Check if media_id is a URL or something else.
            if (
                media_type == MediaType.URL
                or media_id.startswith("http")
                or media_id.startswith("raumfeld-line-in")
            ):
                await self._client.load_uri(self._udn, media_id)
            elif media_type in (
                MediaType.PLAYLIST,
                MediaType.ALBUM,
                MediaType.ARTIST,
                "container",
            ):
                await self._client.load_container(self._udn, media_id)
            elif media_type in (MediaType.TRACK, MediaType.MUSIC, "item"):
                await self._client.load_single(self._udn, media_id)
            else:
                await self._client.load_container(self._udn, media_id)
        except (RaumfeldCommandError, ConnectionError) as err:
            raise HomeAssistantError(f"Failed to play media: {err}") from err

    async def async_play_system_sound(self, sound_id: str) -> None:
        """Play a system sound on the speaker."""
        await self._client.play_system_sound(self._udn, sound_id)

    async def async_browse_media(
        self,
        media_content_type: str | None = None,
        media_content_id: str | None = None,
    ) -> BrowseMedia:
        """Browse media."""
        if media_content_id is None:
            media_content_id = "0/Favorites"

        # Helper to map UPNP class to HA MediaClass
        def _get_media_class(upnp_class: str) -> str:
            if not upnp_class:
                return MediaClass.DIRECTORY
            if upnp_class.startswith("object.container.playlistContainer"):
                return MediaClass.PLAYLIST
            if upnp_class.startswith("object.container.album.musicAlbum"):
                return MediaClass.ALBUM
            if upnp_class.startswith("object.container.person.musicArtist"):
                return MediaClass.ARTIST
            if upnp_class.startswith("object.item.audioItem.musicTrack"):
                return MediaClass.TRACK
            if "radio" in upnp_class.lower() or "broadcast" in upnp_class.lower():
                return MediaClass.CHANNEL
            if upnp_class.startswith("object.container"):
                return MediaClass.DIRECTORY
            return MediaClass.MUSIC

        items = await self._client.browse(media_content_id)

        children = []
        for item in items:
            media_class = _get_media_class(item.get("class"))
            is_container = item.get("isContainer", False)
            can_play = item.get("playable", False)

            # If it's a container, we generally can browse it.
            # If it's an item, we can't browse (expand) it.
            can_expand = is_container

            children.append(
                BrowseMedia(
                    title=item.get("title", "Unknown"),
                    media_class=media_class,
                    media_content_id=item.get("id"),
                    media_content_type="container" if is_container else "item",
                    can_play=can_play,
                    can_expand=can_expand,
                    thumbnail=item.get("image"),
                )
            )

        # We assume the root or current level is a directory for now
        # Ideally we would get info about the parent from the API,
        # but for now we construct a generic parent.
        return BrowseMedia(
            title="Teufel Raumfeld",
            media_class=MediaClass.DIRECTORY,
            media_content_id=media_content_id,
            media_content_type="container",
            can_play=False,
            can_expand=True,
            children=children,
        )
