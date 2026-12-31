"""Tests for the calculation. Home Assistant's own sensors are the reference."""

from __future__ import annotations

from array import array
from math import isnan, nan
import random

import pytest

from custom_components.shelly_history_sync.derived_discovery import async_discover
from custom_components.shelly_history_sync.derived_evaluator import (
    GROUP_TYPES,
    Calculation,
    Calculator,
)
from homeassistant.core import HomeAssistant

from .test_derived_discovery import (  # noqa: F401
    BOTH,
    MAC,
    METERS,
    POWER,
    group,
    helper,
    states,
    template,
)

M1, M2 = METERS


def calculate(hass: HomeAssistant, m1: list[float], m2: list[float]) -> Calculation:
    """Calculate everything that depends on the two meters."""
    found = async_discover(hass, METERS)
    assert found.skipped == {}
    calculator = Calculator(hass, found.sensors, found.states, found.units)
    known = {M1: array("d", m1), M2: array("d", m2)}
    return calculator.calculate(found.sensors, known, len(m1))


TEMPLATES = [
    BOTH,
    "{{ states('sensor.m1_power') | float(0) - states('sensor.m2_power') | float(0) }}",
    "{{ (states.sensor.m1_power.state | float / 230) | round(2) }}",
    "{{ states['sensor.m1_power'].state | int }}",
    "{{ ['sensor.m1_power', 'sensor.m2_power'] | map('states') | map('float') | sum }}",
    "{{ [states('sensor.m1_power') | float, 0] | max }}",
    "{{ max(0, states('sensor.m1_power') | float, states('sensor.m2_power') | float) }}",
    "{{ states('input_number.fuse') | float - states('sensor.m1_power') | float / 230 }}",
    "{% set p = states('sensor.m1_power') | float %}{{ p if p > 0 else p | abs * 2 }}",
    "{% if has_value('sensor.m1_power') and not is_state('sensor.m2_power', '3.0') %}"
    "{{ states('sensor.m1_power') | float ** 2 | round(1) }}{% else %}-1{% endif %}",
    "{% set ns = namespace(sum=0) %}{% for e in ['sensor.m1_power', 'sensor.m2_power'] %}"
    "{% set ns.sum = ns.sum + states(e) | float %}{% endfor %}{{ ns.sum }}",
    "{{ iif(states('sensor.m1_power') | float > 100, 1, 0) }}",
    "{{ (states('sensor.m1_power') | float / 1000) if"
    " state_attr('sensor.m1_power', 'unit_of_measurement') == 'W' else 0 }}",
    "{{ states('sensor.m1_power') | float * state_attr('input_number.fuse', 'factor') }}",
    "{% if states.sensor.m1_power.attributes.device_class == 'power' %}5{% endif %}",
    "{{ [states('sensor.m1_power'), states('sensor.m2_power')]"
    " | select('is_number') | map('float') | average }}",
    "{{ states('sensor.m1_power') | float | log(10) | round(3) }}",
    "{{ 1 / (states('sensor.m1_power') | float - 3) }}",
]


async def test_same_as_home_assistant(hass: HomeAssistant) -> None:
    """Every formula gives exactly what the live sensor shows for the same values."""
    hass.states.async_set(
        "input_number.fuse", "25", {"unit_of_measurement": "W", "factor": 1.5}
    )
    for kind in GROUP_TYPES:
        await group(hass, f"Group {kind}", M1, M2, "input_number.fuse", kind=kind)
        if kind not in ("first_available", "stdev"):
            await helper(
                hass,
                "min_max",
                f"Combined {kind}",
                entity_ids=[M1, M2],
                type=kind,
                round_digits=1.0,
            )
    for index, state in enumerate(TEMPLATES):
        await template(hass, f"Template {index}", state)
    await template(
        hass,
        "Available",
        BOTH,
        availability="{{ states('sensor.m1_power')|float > 0 }}",
    )
    await template(hass, "Next", "{{ states('sensor.group_mean') | float * 2 }}")
    await group(hass, "Last", "sensor.next", "sensor.template_0", kind="max")

    generator = random.Random(1)
    first = [round(generator.uniform(-400, 3000), 1) for _ in range(40)] + [3.0]
    second = [round(generator.uniform(0, 900), 1) for _ in range(40)] + [3.0]
    live: dict[str, list[float]] = {}
    for m1, m2 in zip(first, second, strict=True):
        hass.states.async_set(M1, str(m1), POWER | {"state_class": "measurement"})
        hass.states.async_set(M2, str(m2), POWER | {"state_class": "measurement"})
        for _ in range(3):
            # Once for every level of sensors.
            await hass.async_block_till_done()
        for state in hass.states.async_all("sensor"):
            try:
                value = float(state.state)
            except ValueError:
                value = nan
            live.setdefault(state.entity_id, []).append(value)

    result = calculate(hass, first, second)
    assert result.unsupported == {}
    assert result.values.keys() == live.keys() - {M1, M2, "sensor.outside_power"}
    for entity_id, values in result.values.items():
        assert values == pytest.approx(live[entity_id], nan_ok=True, abs=1e-6), (
            entity_id
        )
    # The comparison is only worth something if values are there and do change.
    assert len(set(live["sensor.template_15"])) > 30
    assert sum(map(isnan, live["sensor.available"])) not in (0, len(first))


async def test_filters_are_not_cached(hass: HomeAssistant) -> None:
    """Jinja calculates filters of a constant only once unless told otherwise."""
    await template(hass, "Test", "{{ 'sensor.m1_power' | states | float * 2 }}")
    result = calculate(hass, [1.0, 2.0], [0.0, 0.0])
    assert list(result.values["sensor.test"]) == [2.0, 4.0]


async def test_units(hass: HomeAssistant) -> None:
    """Members of a group may have different units, and the state may have another."""
    hass.states.async_set(M2, "0.05", POWER | {"unit_of_measurement": "kW"})
    await group(hass, "Sum", M1, M2)
    result = calculate(hass, [100.0], [0.05])
    assert result.values["sensor.sum"][0] == pytest.approx(150)
    assert float(hass.states.get("sensor.sum").state) == pytest.approx(150)


async def test_missing_values(hass: HomeAssistant) -> None:
    """A missing record is not replaced by the default of a filter."""
    await template(
        hass,
        "Careless",
        "{{ states('sensor.m1_power')|float(0) + states('sensor.m2_power')|float(0) }}",
    )
    await template(hass, "Single", "{{ states('sensor.m1_power') | float }}")
    result = calculate(hass, [1.0, nan, 3.0], [1.0, 2.0, nan])
    assert list(result.values["sensor.careless"]) == pytest.approx(
        [2.0, nan, nan], nan_ok=True
    )
    assert list(result.values["sensor.single"]) == pytest.approx(
        [1.0, nan, 3.0], nan_ok=True
    )


async def test_problem_in_an_unused_branch(hass: HomeAssistant) -> None:
    """Something that is not known only shows up with values from the past."""
    await template(
        hass,
        "Test",
        "{% if states('sensor.m1_power') | float > 200 %}"
        "{{ states('sensor.outside_' ~ 'power') }}{% else %}1{% endif %}",
    )
    await template(hass, "Next", "{{ states('sensor.test') | float }}")
    result = calculate(hass, [100.0, 300.0], [1.0, 1.0])
    assert result.values == {}
    assert "sensor.outside_power" in result.unsupported["sensor.test"]
    assert "depends on sensor.test" in result.unsupported["sensor.next"]


async def test_error_is_explained(hass: HomeAssistant) -> None:
    """If a formula never works, the reason is available."""
    await template(hass, "Test", "{{ 1 / (states('sensor.m1_power') | float) }}")
    assert calculate(hass, [0.0, 1.0], [0.0, 0.0]).errors == {}
    assert "division" in calculate(hass, [0.0], [0.0]).errors["sensor.test"]


async def test_nothing_is_read_from_the_state_machine(hass: HomeAssistant) -> None:
    """Calculating in the past neither uses nor changes current states."""
    await template(hass, "Test", BOTH)
    found = async_discover(hass, METERS)
    calculator = Calculator(hass, found.sensors, found.states, found.units)
    for name in hass.states.async_entity_ids():
        hass.states.async_remove(name)
    known = {M1: [1.0], M2: [2.0]}
    result = await hass.async_add_executor_job(
        calculator.calculate, found.sensors, known, 1
    )
    assert list(result.values["sensor.test"]) == [3.0]
    assert found.sensors["sensor.test"].meters >= {MAC}
