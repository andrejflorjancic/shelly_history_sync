"""Config flow for the Shelly History Sync integration."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_DEVICE, CONF_PASSWORD
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntityFilterSelectorConfig,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import (
    CONF_AUTO_SYNC,
    CONF_DRY_RUN,
    CONF_EXCLUDE_DERIVED,
    CONF_LOOKBACK_DAYS,
    CONF_MAC,
    CONF_PHASE_NETTING,
    CONF_SENSORS,
    CONF_STARTUP_DELAY,
    CONF_SYNC_DERIVED,
    CONF_TOLERANCE,
    DEFAULT_AUTO_SYNC,
    DEFAULT_DRY_RUN,
    DEFAULT_LOOKBACK_DAYS,
    DEFAULT_PHASE_NETTING,
    DEFAULT_STARTUP_DELAY,
    DEFAULT_SYNC_DERIVED,
    DEFAULT_TOLERANCE,
    DOMAIN,
    LOGGER,
    MAX_LOOKBACK_DAYS,
    PRO_3EM_MODEL_PREFIX,
    SHELLY_DOMAIN,
)
from .coordinator import async_create_client, async_get_sensors
from .derived_discovery import PLATFORMS
from .shelly_client import ShellyAuthError, ShellyError

PASSWORD_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_PASSWORD): TextSelector(
            TextSelectorConfig(
                type=TextSelectorType.PASSWORD, autocomplete="current-password"
            )
        )
    }
)


@callback
def _async_get_meters(hass: HomeAssistant) -> dict[str, str]:
    """Return names of the Pro 3EM meters in the device registry by MAC address."""
    device_registry = dr.async_get(hass)
    meters = {}
    for shelly_entry in hass.config_entries.async_entries(SHELLY_DOMAIN):
        mac = shelly_entry.unique_id
        for device in dr.async_entries_for_config_entry(
            device_registry, shelly_entry.entry_id
        ):
            if mac and (device.model_id or "").startswith(PRO_3EM_MODEL_PREFIX):
                meters[mac] = device.name_by_user or device.name or shelly_entry.title
    return meters


def _number(low: int, high: int, unit: str) -> NumberSelector:
    return NumberSelector(
        NumberSelectorConfig(
            min=low,
            max=high,
            step=1,
            unit_of_measurement=unit,
            mode=NumberSelectorMode.BOX,
        )
    )


def _settings_schema(sensors: Mapping[str, str]) -> vol.Schema:
    """Return the form for all settings. Used for setup and for the options."""
    return vol.Schema(
        {
            vol.Optional(CONF_SENSORS): EntitySelector(
                EntitySelectorConfig(
                    include_entities=list(sensors.values()), multiple=True
                )
            ),
            vol.Required(CONF_DRY_RUN, default=DEFAULT_DRY_RUN): BooleanSelector(),
            vol.Required(CONF_AUTO_SYNC, default=DEFAULT_AUTO_SYNC): BooleanSelector(),
            vol.Required(CONF_STARTUP_DELAY, default=DEFAULT_STARTUP_DELAY): _number(
                0, 120, "min"
            ),
            vol.Required(
                CONF_PHASE_NETTING, default=DEFAULT_PHASE_NETTING
            ): BooleanSelector(),
            vol.Required(
                CONF_SYNC_DERIVED, default=DEFAULT_SYNC_DERIVED
            ): BooleanSelector(),
            vol.Optional(CONF_EXCLUDE_DERIVED): EntitySelector(
                EntitySelectorConfig(
                    filter=[
                        EntityFilterSelectorConfig(integration=name, domain="sensor")
                        for name in PLATFORMS
                    ],
                    multiple=True,
                )
            ),
            vol.Required(CONF_LOOKBACK_DAYS, default=DEFAULT_LOOKBACK_DAYS): _number(
                1, MAX_LOOKBACK_DAYS, "d"
            ),
            vol.Required(CONF_TOLERANCE, default=DEFAULT_TOLERANCE): _number(
                1, 25, "%"
            ),
        }
    )


def _to_options(
    hass: HomeAssistant, user_input: dict[str, Any], sensors: Mapping[str, str]
) -> dict:
    """Convert form data to options.

    Sensors are stored by their key on the meter, and other entities by their ID in
    the registry if they have one, so that renaming an entity doesn't break anything.
    """
    selected = set(user_input.get(CONF_SENSORS, []))
    registry = er.async_get(hass)
    return {
        **user_input,
        CONF_SENSORS: [key for key, name in sensors.items() if name in selected],
        CONF_EXCLUDE_DERIVED: [
            entry.id if (entry := registry.async_get(entity_id)) else entity_id
            for entity_id in user_input.get(CONF_EXCLUDE_DERIVED, [])
        ],
        **{
            key: int(user_input[key])
            for key in (CONF_STARTUP_DELAY, CONF_LOOKBACK_DAYS, CONF_TOLERANCE)
        },
    }


class HistorySyncConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up a meter."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the flow."""
        self._mac = ""
        self._title = ""
        self._password: str | None = None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> HistorySyncOptionsFlow:
        """Return the options flow."""
        return HistorySyncOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Select a meter that is already set up in the Shelly integration."""
        configured = self._async_current_ids()
        meters = {
            mac: name
            for mac, name in _async_get_meters(self.hass).items()
            if mac not in configured
        }
        if not meters:
            return self.async_abort(reason="no_meters")

        errors = {}
        if user_input is not None:
            mac = user_input[CONF_DEVICE]
            await self.async_set_unique_id(mac)
            self._abort_if_unique_id_configured()
            self._mac = mac
            self._title = meters[mac]
            try:
                info = await async_create_client(self.hass, mac, None).async_get_info()
            except ShellyError as err:
                LOGGER.debug("Can't connect to %s: %s", self._title, err)
                errors["base"] = "cannot_connect"
            else:
                if info.mac != mac.upper():
                    errors["base"] = "wrong_device"
                elif info.profile != "triphase" or not async_get_sensors(
                    self.hass, mac
                ):
                    return self.async_abort(reason="not_triphase")
                elif info.auth_enabled:
                    return await self.async_step_password()
                else:
                    return await self.async_step_settings()

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_DEVICE): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=mac, label=name)
                                for mac, name in meters.items()
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    )
                }
            ),
            errors=errors,
        )

    async def _async_check_password(self, mac: str, password: str) -> str | None:
        """Return an error key if the password doesn't work."""
        try:
            await async_create_client(self.hass, mac, password).async_get_time()
        except ShellyAuthError:
            return "invalid_auth"
        except ShellyError as err:
            LOGGER.debug("Can't connect to %s: %s", mac, err)
            return "cannot_connect"
        return None

    async def async_step_password(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the password. Only shown if the meter requires one."""
        errors = {}
        if user_input is not None:
            password = user_input[CONF_PASSWORD]
            if error := await self._async_check_password(self._mac, password):
                errors["base"] = error
            else:
                self._password = password
                return await self.async_step_settings()
        return self.async_show_form(
            step_id="password",
            data_schema=PASSWORD_SCHEMA,
            errors=errors,
            description_placeholders={"name": self._title},
        )

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose entities and settings."""
        sensors = async_get_sensors(self.hass, self._mac)
        errors = {}
        if user_input is not None:
            options = _to_options(self.hass, user_input, sensors)
            if options[CONF_SENSORS] or options[CONF_PHASE_NETTING]:
                data = {CONF_MAC: self._mac}
                if self._password:
                    data[CONF_PASSWORD] = self._password
                return self.async_create_entry(
                    title=self._title, data=data, options=options
                )
            errors["base"] = "nothing_selected"

        return self.async_show_form(
            step_id="settings",
            data_schema=self.add_suggested_values_to_schema(
                _settings_schema(sensors),
                user_input or {CONF_SENSORS: list(sensors.values())},
            ),
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Handle a password that is missing or no longer works."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the new password."""
        entry = self._get_reauth_entry()
        errors = {}
        if user_input is not None:
            password = user_input[CONF_PASSWORD]
            error = await self._async_check_password(entry.data[CONF_MAC], password)
            if not error:
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_PASSWORD: password}
                )
            errors["base"] = error
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=PASSWORD_SCHEMA,
            errors=errors,
            description_placeholders={"name": entry.title},
        )


class HistorySyncOptionsFlow(OptionsFlowWithReload):
    """Change the settings of a meter."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose entities and settings."""
        sensors = async_get_sensors(self.hass, self.config_entry.data[CONF_MAC])
        if not sensors:
            return self.async_abort(reason="no_meters")
        errors = {}
        if user_input is not None:
            options = _to_options(self.hass, user_input, sensors)
            if options[CONF_SENSORS] or options[CONF_PHASE_NETTING]:
                return self.async_create_entry(data=options)
            errors["base"] = "nothing_selected"

        current = dict(self.config_entry.options)
        current[CONF_SENSORS] = [
            sensors[key] for key in current.get(CONF_SENSORS, []) if key in sensors
        ]
        registry = er.async_get(self.hass)
        current[CONF_EXCLUDE_DERIVED] = [
            entity_id
            for item in current.get(CONF_EXCLUDE_DERIVED, [])
            if (entity_id := er.async_resolve_entity_id(registry, item))
        ]
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                _settings_schema(sensors), user_input or current
            ),
            errors=errors,
        )
