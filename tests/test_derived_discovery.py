"""Tests for finding group and template sensors that depend on a meter."""

from __future__ import annotations

from typing import Any

import pytest

from custom_components.shelly_history_sync.derived_discovery import (
    Discovery,
    async_discover,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from .common import MockConfigEntry

MAC = "AABBCCDDEEFF"
OTHER_MAC = "A0B1C2D3E4F5"
POWER = {"device_class": "power", "unit_of_measurement": "W"}
METERS = {"sensor.m1_power": MAC, "sensor.m2_power": OTHER_MAC}
BOTH = "{{ states('sensor.m1_power') | float + states('sensor.m2_power') | float }}"


@pytest.fixture(autouse=True)
async def states(hass: HomeAssistant) -> None:
    """Two meters and a few other things."""
    await async_setup_component(hass, "sensor", {})
    attributes = {**POWER, "state_class": "measurement"}
    hass.states.async_set("sensor.m1_power", "100", attributes)
    hass.states.async_set("sensor.m2_power", "50", attributes)
    hass.states.async_set("sensor.outside_power", "7", attributes)
    hass.states.async_set("switch.heater", "off")
    hass.states.async_set("input_number.fuse", "25", {"unit_of_measurement": "A"})


async def helper(hass: HomeAssistant, domain: str, title: str, **options: Any) -> None:
    """Set up a helper like the UI does."""
    if domain == "group":
        options = {"group_type": "sensor", "hide_members": False, **options}
    elif domain == "template":
        options = {"template_type": "sensor", "name": title, **options}
    entry = MockConfigEntry(domain=domain, title=title, options=options)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def group(
    hass: HomeAssistant, title: str, *members: str, kind: str = "sum"
) -> None:
    """Set up a sensor group."""
    await helper(
        hass, "group", title, entities=[*members], type=kind, ignore_non_numeric=False
    )


async def template(hass: HomeAssistant, title: str, state: str, **options: Any) -> None:
    """Set up a template sensor."""
    options = {**POWER, "state_class": "measurement", **options}
    options = {key: value for key, value in options.items() if value is not None}
    await helper(hass, "template", title, state=state, **options)
    assert hass.states.get(f"sensor.{title.lower().replace(' ', '_')}")


async def test_all_kinds_are_found(hass: HomeAssistant) -> None:
    """Groups and templates are found, whether they are from the UI or from YAML."""
    assert await async_setup_component(
        hass,
        "template",
        {
            "template": {
                "sensor": {
                    "name": "YAML template",
                    "state": BOTH,
                    "availability": "{{ has_value('sensor.m1_power') }}",
                    **POWER,
                }
            }
        },
    )
    await hass.async_block_till_done()
    await group(hass, "UI group", *METERS)
    await helper(
        hass,
        "min_max",
        "UI combined",
        entity_ids=[*METERS],
        type="mean",
        round_digits=1.0,
    )
    await template(hass, "UI template", BOTH)
    # Has nothing to do with a meter.
    await group(hass, "Outside", "sensor.outside_power")
    await template(hass, "Fuse", "{{ states('input_number.fuse') }}")

    found = async_discover(hass, METERS)
    assert found.skipped == {}
    assert found.sensors.keys() == {
        "sensor.ui_group",
        "sensor.ui_combined",
        "sensor.ui_template",
        "sensor.yaml_template",
    }
    for sensor in found.sensors.values():
        assert sensor.level == 1
        assert sensor.sources == ("sensor.m1_power", "sensor.m2_power")
        assert sensor.meters == {MAC, OTHER_MAC}
        assert sensor.state_unit == "W"
    assert "has_value" in found.sensors["sensor.yaml_template"].formula.availability


async def test_groups_from_yaml(hass: HomeAssistant) -> None:
    """Groups without a config entry are read from the running entity."""
    hass.config.components.remove("sensor")
    assert await async_setup_component(
        hass,
        "sensor",
        {
            "sensor": [
                {
                    "platform": "group",
                    "name": "YAML group",
                    "entities": [*METERS],
                    "type": "max",
                },
                {
                    "platform": "min_max",
                    "name": "YAML combined",
                    "entity_ids": [*METERS],
                    "type": "sum",
                    "round_digits": 0,
                },
            ]
        },
    )
    await hass.async_block_till_done()
    found = async_discover(hass, METERS)
    assert found.sensors["sensor.yaml_group"].formula.kind == "max"
    assert found.sensors["sensor.yaml_combined"].formula.digits == 0


async def test_order_of_dependencies(hass: HomeAssistant) -> None:
    """Every sensor comes after what it depends on, whatever the order of setup."""
    await group(hass, "A sum", *METERS)
    await template(hass, "B left", "{{ 25 - states('sensor.a_sum') | float / 230 }}")
    await template(
        hass,
        "C share",
        "{{ states('sensor.b_left') | float / states('input_number.fuse') | float }}",
    )
    found = async_discover(hass, METERS)
    assert [(name, item.level) for name, item in found.sensors.items()] == [
        ("sensor.a_sum", 1),
        ("sensor.b_left", 2),
        ("sensor.c_share", 3),
    ]
    share = found.sensors["sensor.c_share"]
    assert share.sources == ("sensor.b_left",)
    assert share.constants == ("input_number.fuse",)
    assert share.meter_entities == set(METERS)
    assert share.meters == {MAC, OTHER_MAC}


async def test_renamed_member(hass: HomeAssistant) -> None:
    """Groups can refer to entities by their registry ID."""
    entry = er.async_get(hass).async_get_or_create(
        "sensor", "shelly", "x", suggested_object_id="m3_power"
    )
    hass.states.async_set("sensor.m3_power", "5", POWER)
    await group(hass, "Sum", entry.id, "sensor.m1_power")
    found = async_discover(hass, METERS | {"sensor.m3_power": MAC})
    assert found.sensors["sensor.sum"].formula.members == (
        "sensor.m3_power",
        "sensor.m1_power",
    )


def reason(found: Discovery, entity_id: str) -> str:
    """Return the reason why a sensor was skipped."""
    assert entity_id not in found.sensors
    return found.skipped[entity_id].reason


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ("{{ states('sensor.m1_power') | float * now().hour }}", "now()"),
        ("{{ states('sensor.m1_power') | float * utcnow().hour }}", "utcnow()"),
        (
            "{{ states('sensor.m1_power') if as_timestamp("
            "states.sensor.m1_power.last_changed) > 0 }}",
            "last_changed",
        ),
        ("{{ states('sensor.m1_power') | float + this.state | float(0) }}", "(this)"),
        (
            "{{ states('sensor.m1_power') if is_state('switch.heater', 'off') }}",
            "uses switch.heater",
        ),
        # The branch with the switch is not used at the moment.
        (
            "{% if states('sensor.m1_power') | float > 0 %}1"
            "{% else %}{{ states.switch.heater.state }}{% endif %}",
            "uses switch.heater",
        ),
        (
            "{{ states('sensor.m1_power') | float + states('sensor.gone') | float(0) }}",
            "sensor.gone, which doesn't exist",
        ),
        (
            "{{ states('sensor.m1_power') | float"
            " + states('sensor.outside_' ~ 'power') | float }}",
            "uses sensor.outside_power",
        ),
        (
            "{{ states('sensor.m1_power') | float"
            " + states.sensor | map(attribute='state') | map('float', 0) | sum }}",
            "all entities",
        ),
        (
            "{{ expand('sensor.m1_power') | map(attribute='state') | sum }}",
            "expand()",
        ),
        ("{{ state_attr('sensor.m1_power', 'voltage') }}", "attribute voltage"),
        ("{{ [states('sensor.m1_power'), 1] | random }}", "random"),
    ],
)
async def test_unsupported_templates(
    hass: HomeAssistant, state: str, expected: str
) -> None:
    """Templates that need more than the meters know are skipped with a reason."""
    await template(hass, "Test", state)
    found = async_discover(hass, METERS)
    assert found.sensors == {}
    assert expected in reason(found, "sensor.test")
    assert found.skipped["sensor.test"].meters == {MAC}


async def test_unsupported_sources(hass: HomeAssistant) -> None:
    """A sensor is skipped if anything it depends on can't be calculated."""
    await group(hass, "Mixed", "sensor.m1_power", "sensor.outside_power")
    await group(hass, "Newest", *METERS, kind="last")
    await template(
        hass, "Clock", "{{ states('sensor.m1_power') | float * now().hour }}"
    )
    await template(hass, "Next", "{{ states('sensor.clock') | float }}")
    one = "{{ states('sensor.two') | float(0) + states('sensor.m1_power') | float }}"
    await template(hass, "One", one)
    await template(hass, "Two", "{{ states('sensor.one') | float(0) }}")
    found = async_discover(hass, METERS)
    assert found.sensors == {}
    assert "sensor.outside_power, which is not" in reason(found, "sensor.mixed")
    assert 'the type "last"' in reason(found, "sensor.newest")
    assert "sensor.clock, which depends on the time" in reason(found, "sensor.next")
    assert "depends on itself" in reason(found, "sensor.two")


async def test_triggers_and_variables(hass: HomeAssistant) -> None:
    """Sensors from YAML can have more options than those from the UI."""
    assert await async_setup_component(
        hass,
        "template",
        {
            "template": [
                {
                    "triggers": {"trigger": "event", "event_type": "test"},
                    "sensor": {"name": "Triggered", "state": BOTH, **POWER},
                },
                {
                    "variables": {"factor": 2},
                    "sensor": {
                        "name": "Variable",
                        "state": "{{ factor * states('sensor.m1_power') | float }}",
                        **POWER,
                    },
                },
            ]
        },
    )
    await hass.async_block_till_done()
    found = async_discover(hass, METERS)
    assert found.sensors == {}
    assert "trigger" in reason(found, "sensor.triggered")
    assert "variables" in reason(found, "sensor.variable")


async def test_changed_internals(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Sensors from the UI still work if those from YAML can't be read any more."""
    await group(hass, "Sum", *METERS)
    del hass.data["entity_components"]["sensor"]
    assert async_discover(hass, METERS).sensors.keys() == {"sensor.sum"}
    assert "from YAML" in caplog.text
