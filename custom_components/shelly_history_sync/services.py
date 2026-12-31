"""Actions of the Shelly History Sync integration."""

from __future__ import annotations

import voluptuous as vol

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv

from .const import ATTR_CONFIG_ENTRY_ID, CONF_DRY_RUN, DOMAIN, SERVICE_SYNC
from .coordinator import HistorySyncConfigEntry
from .shelly_client import ShellyError

SYNC_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Optional(CONF_DRY_RUN): cv.boolean,
    }
)


async def _async_sync(call: ServiceCall) -> ServiceResponse:
    """Run a sync and return the report."""
    entry_id = call.data[ATTR_CONFIG_ENTRY_ID]
    entry: HistorySyncConfigEntry | None = call.hass.config_entries.async_get_entry(
        entry_id
    )
    if (
        entry is None
        or entry.domain != DOMAIN
        or entry.state is not ConfigEntryState.LOADED
    ):
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="entry_not_loaded",
            translation_placeholders={"entry_id": entry_id},
        )
    try:
        report = await entry.runtime_data.async_sync(
            dry_run=call.data.get(CONF_DRY_RUN)
        )
    except (ShellyError, TimeoutError) as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="sync_failed",
            translation_placeholders={"error": str(err) or type(err).__name__},
        ) from err
    return report.as_dict() if call.return_response else None


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the actions."""
    hass.services.async_register(
        DOMAIN,
        SERVICE_SYNC,
        _async_sync,
        schema=SYNC_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
