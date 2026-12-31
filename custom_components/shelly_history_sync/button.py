"""The Sync now button."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN
from .coordinator import HistorySyncConfigEntry
from .shelly_client import ShellyError


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HistorySyncConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the button."""
    async_add_entities([SyncButton(entry)])


class SyncButton(ButtonEntity):
    """Start a sync with the configured options."""

    _attr_has_entity_name = True
    _attr_translation_key = "sync_now"

    def __init__(self, entry: HistorySyncConfigEntry) -> None:
        """Initialize the button."""
        self._coordinator = entry.runtime_data
        self._attr_unique_id = f"{entry.data['mac']}_sync_now"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.data["mac"])},
            name=f"{entry.title} History Sync",
            entry_type=DeviceEntryType.SERVICE,
        )

    async def async_press(self) -> None:
        """Run a sync."""
        try:
            await self._coordinator.async_sync()
        except (ShellyError, TimeoutError) as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="sync_failed",
                translation_placeholders={"error": str(err) or type(err).__name__},
            ) from err
