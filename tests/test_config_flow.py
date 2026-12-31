"""Tests for setting up a meter and changing its options."""

from __future__ import annotations

import pytest

from custom_components.shelly_history_sync.const import (
    DOMAIN,
    ENERGY_SENSORS,
    MEASUREMENT_SENSORS,
)
from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er

from .conftest import entity_id
from .fake_meter import MAC, PASSWORD, FakeMeter

SETTINGS = {
    "sensors": [entity_id("emdata:0-total_act"), entity_id("em:0-a_voltage")],
    "dry_run": True,
    "auto_sync": True,
    "startup_delay": 5,
    "phase_netting": False,
    "sync_derived": True,
    "exclude_derived": [],
    "lookback_days": 14,
    "tolerance": 3,
}


async def _select_meter(hass: HomeAssistant) -> dict:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["step_id"] == "user"
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"device": MAC}
    )


async def test_setup_without_password(hass: HomeAssistant, meter: FakeMeter) -> None:
    """The password step is skipped if the meter doesn't need one."""
    result = await _select_meter(hass)
    assert result["step_id"] == "settings"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], SETTINGS)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Meter"
    assert result["data"] == {"mac": MAC}
    # Stored by sensor key, so renaming the entities is no problem.
    assert result["options"] == {
        **SETTINGS,
        "sensors": ["emdata:0-total_act", "em:0-a_voltage"],
    }
    await hass.async_block_till_done()

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "no_meters")


async def test_setup_with_password(hass: HomeAssistant, meter: FakeMeter) -> None:
    """The password is checked before going on."""
    meter.auth = True
    result = await _select_meter(hass)
    assert result["step_id"] == "password"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"password": "wrong"}
    )
    assert result["errors"] == {"base": "invalid_auth"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"password": PASSWORD}
    )
    assert result["step_id"] == "settings"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], SETTINGS)
    assert result["data"] == {"mac": MAC, "password": PASSWORD}
    await hass.async_block_till_done()


async def test_meter_problems(hass: HomeAssistant, meter: FakeMeter) -> None:
    """Problems with the meter are explained."""
    meter.offline = True
    result = await _select_meter(hass)
    assert result["errors"] == {"base": "cannot_connect"}
    meter.offline = False
    meter.mac = "112233445566"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"device": MAC}
    )
    assert result["errors"] == {"base": "wrong_device"}
    meter.mac = MAC
    meter.profile = "monophase"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"device": MAC}
    )
    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "not_triphase")


async def test_nothing_selected(hass: HomeAssistant, meter: FakeMeter) -> None:
    """Something has to be selected, but phase netting alone is enough."""
    result = await _select_meter(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**SETTINGS, "sensors": []}
    )
    assert result["errors"] == {"base": "nothing_selected"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**SETTINGS, "sensors": [], "phase_netting": True}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()


async def test_options(hass: HomeAssistant, meter: FakeMeter, setup_entry) -> None:
    """Options can be changed, also after an entity was renamed or disabled."""
    entry = await setup_entry()
    registry = er.async_get(hass)
    registry.async_update_entity(
        entity_id("emdata:0-total_act"), new_entity_id="sensor.house_energy"
    )
    registry.async_update_entity(
        entity_id("em:0-n_current"), disabled_by=er.RegistryEntryDisabler.USER
    )
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "init"
    (sensors,) = [key for key in result["data_schema"].schema if key == "sensors"]
    suggested = sensors.description["suggested_value"]
    assert "sensor.house_energy" in suggested
    assert len(suggested) == len(ENERGY_SENSORS) + len(MEASUREMENT_SENSORS) - 1

    old = entry.runtime_data
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {**SETTINGS, "sensors": ["sensor.house_energy"], "dry_run": False},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options["sensors"] == ["emdata:0-total_act"]
    assert entry.runtime_data is not old
    assert not entry.runtime_data.dry_run


@pytest.mark.parametrize("language", ["en", "sl"])
async def test_translations_are_complete(hass: HomeAssistant, language: str) -> None:
    """Both languages have the same texts."""
    import json
    from pathlib import Path

    def flatten(data: dict, prefix: str = "") -> set[str]:
        keys = set()
        for key, value in data.items():
            if isinstance(value, dict):
                keys |= flatten(value, f"{prefix}{key}.")
            else:
                assert value.strip()
                keys.add(prefix + key)
        return keys

    folder = Path(__file__).parents[1] / "custom_components" / DOMAIN / "translations"
    texts = await hass.async_add_executor_job(
        lambda: {
            name: json.loads((folder / f"{name}.json").read_text(encoding="utf-8"))
            for name in ("en", language)
        }
    )
    assert flatten(texts[language]) == flatten(texts["en"])
