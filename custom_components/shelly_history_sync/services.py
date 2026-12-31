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

from .const import (
    ATTR_CONFIG_ENTRY_ID,
    CONF_DRY_RUN,
    DOMAIN,
    LOGGER,
    SERVICE_SYNC,
    SERVICE_SYNC_ALL,
)
from .coordinator import HistorySyncConfigEntry
from .derived_sync import DATA_DERIVED
from .shelly_client import ShellyError

SYNC_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Optional(CONF_DRY_RUN): cv.boolean,
    }
)
SYNC_ALL_SCHEMA = vol.Schema({vol.Optional(CONF_DRY_RUN): cv.boolean})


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


async def _async_sync_all(call: ServiceCall) -> ServiceResponse:
    """Sync all meters, then the sensors that combine them."""
    derived = call.hass.data[DATA_DERIVED]
    if not (coordinators := derived.async_get_coordinators()):
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="no_meters_loaded"
        )
    dry_run = call.data.get(CONF_DRY_RUN)
    meters = []
    errors: dict[str, str] = {}
    for coordinator in coordinators.values():
        try:
            report = await coordinator.async_sync(dry_run=dry_run, derived=False)
        except (ShellyError, HomeAssistantError, TimeoutError) as err:
            # The other meters can be repaired anyway.
            LOGGER.warning("%s was not synced: %s", coordinator.name, err)
            errors[coordinator.name] = str(err) or type(err).__name__
        else:
            meters.append(report.as_dict())
    if not meters:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="sync_failed",
            translation_placeholders={
                "error": "; ".join(f"{name}: {err}" for name, err in errors.items())
            },
        )
    report = await derived.async_run(dry_run=dry_run)
    report.errors = errors | report.errors
    derived.async_notify(report)
    if not call.return_response:
        return None
    return {"meters": meters, "derived": report.as_dict()}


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
    hass.services.async_register(
        DOMAIN,
        SERVICE_SYNC_ALL,
        _async_sync_all,
        schema=SYNC_ALL_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
