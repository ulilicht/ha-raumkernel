"""Number entities: sync offset of Sonos speakers bridged into Raumfeld zones."""

from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .bridge import SonosBridgeManager, bridge_device_info, bridge_identity
from .const import DOMAIN


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up one sync-offset entity per bridged Sonos."""
    bridge: SonosBridgeManager = hass.data[f"{DOMAIN}_bridge"][entry.entry_id]
    if bridge.targets:
        async_add_entities([SonosSyncOffset(bridge, t) for t in bridge.targets])


class SonosSyncOffset(NumberEntity):
    """Time shift of a bridged Sonos relative to its Raumfeld zone.

    Negative = Sonos plays earlier (use when the Sonos lags behind Raumfeld).
    """

    _attr_native_min_value = -10.0
    _attr_native_max_value = 10.0
    _attr_native_step = 0.1
    _attr_native_unit_of_measurement = "s"
    _attr_mode = NumberMode.BOX
    _attr_icon = "mdi:timer-sync-outline"
    _attr_has_entity_name = True
    _attr_name = "Sync offset"

    def __init__(self, bridge: SonosBridgeManager, target: str) -> None:
        """Initialize."""
        self._bridge = bridge
        self._target = target
        uid, _ = bridge_identity(bridge.hass, target)
        self._attr_unique_id = f"sonos_bridge_{uid}_sync_offset"
        self._attr_device_info = bridge_device_info(bridge.hass, target)

    @property
    def native_value(self) -> float:
        """Return the offset."""
        return self._bridge.offsets.get(self._target, 0.0)

    async def async_set_native_value(self, value: float) -> None:
        """Set the offset (re-starts the Sonos stream if it is mirroring)."""
        self._bridge.set_offset(self._target, round(value, 1))
        self.async_write_ha_state()
