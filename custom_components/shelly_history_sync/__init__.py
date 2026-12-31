"""Fill gaps in Home Assistant's statistics from the history of a Shelly Pro 3EM."""

from __future__ import annotations

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN
from .coordinator import HistorySyncConfigEntry, HistorySyncCoordinator
from .derived_sync import DATA_DERIVED, DerivedSync
from .services import async_setup_services

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
PLATFORMS = [Platform.BUTTON]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up what is shared by all meters."""
    hass.data[DATA_DERIVED] = DerivedSync(hass)
    async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: HistorySyncConfigEntry) -> bool:
    """Set up one meter."""
    entry.runtime_data = HistorySyncCoordinator(hass, entry)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.runtime_data.async_start()
    return True


async def async_unload_entry(
    hass: HomeAssistant, entry: HistorySyncConfigEntry
) -> bool:
    """Unload one meter."""
    if unloaded := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        hass.data[DATA_DERIVED].async_remove_meter(entry.runtime_data.mac)
    return unloaded
