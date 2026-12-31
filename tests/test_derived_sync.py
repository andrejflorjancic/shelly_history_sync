"""End-to-end tests for sensors that are calculated from two meters."""

from __future__ import annotations

from collections.abc import Callable
from unittest.mock import patch

import pytest

from custom_components.shelly_history_sync.const import (
    DOMAIN,
    ENERGY_SENSORS,
    MEASUREMENT_SENSORS,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from .common import async_fire_time_changed
from .conftest import DAY, SECOND_MAC, H
from .fake_meter import FakeMeter
from .test_derived_discovery import group, template
from .test_sync import TOTAL, WRITE, read, sync, usage

ENERGY = "sensor.house_energy"
NET = "sensor.house_net_energy"
POWER = "sensor.house_power"
CURRENT = "sensor.phase_a_current"
FUSE = "sensor.fuse_left"
SOLAR = "sensor.solar_power"
SHARE = "sensor.returned_share"
MEASUREMENTS = (POWER, CURRENT, FUSE, SOLAR, SHARE)
ALL = (ENERGY, NET, *MEASUREMENTS)
PRECISION = {CURRENT: 0.05, FUSE: 0.05, SHARE: 0.5}
CURRENTS = {"device_class": "current", "unit_of_measurement": "A"}


@pytest.fixture
async def sensors(
    hass: HomeAssistant, meter: FakeMeter, second_meter: FakeMeter
) -> None:
    """Sensors like they are used on a dashboard."""
    assert await async_setup_component(
        hass, "input_number", {"input_number": {"fuse": {"min": 1, "max": 63}}}
    )
    hass.states.async_set("input_number.fuse", "25", {"unit_of_measurement": "A"})
    await group(hass, "House energy", TOTAL, "sensor.second_total_act")
    await template(
        hass,
        "House net energy",
        "{{ states('sensor.meter_total_act') | float"
        " + states('sensor.second_total_act') | float"
        " - states('sensor.meter_total_act_ret') | float"
        " - states('sensor.second_total_act_ret') | float }}",
        device_class="energy",
        unit_of_measurement="kWh",
        state_class="total",
    )
    await group(
        hass,
        "House power",
        "sensor.meter_total_act_power",
        "sensor.second_total_act_power",
    )
    await template(
        hass,
        "Phase A current",
        "{{ (states('sensor.meter_a_current') | float"
        " + states('sensor.second_a_current') | float) | round(2) }}",
        **CURRENTS,
    )
    await template(
        hass,
        "Fuse left",
        "{{ states('input_number.fuse') | float"
        " - states('sensor.phase_a_current') | float }}",
        **CURRENTS,
    )
    await template(
        hass,
        "Solar power",
        "{{ [0, -(states('sensor.meter_total_act_power') | float(0))] | max }}",
    )
    await template(
        hass,
        "Returned share",
        "{{ states('sensor.meter_total_act_ret') | float"
        " / states('sensor.meter_total_act') | float * 100 }}",
        device_class=None,
        unit_of_measurement="%",
    )


@pytest.fixture
def setup_both(sensors: None, setup_entry) -> Callable:
    """Return a function that sets up the integration for both meters."""

    async def _setup(**options) -> tuple[ConfigEntry, ConfigEntry]:
        return (
            await setup_entry(**options),
            await setup_entry(mac=SECOND_MAC, title="Second", **options),
        )

    return _setup


async def sync_all(hass: HomeAssistant, **data) -> dict:
    """Call the action for all meters."""
    return await hass.services.async_call(
        DOMAIN, "sync_all", data, blocking=True, return_response=True
    )


def by_entity(rows: list[dict]) -> dict[str, dict]:
    """Return rows of a report by entity ID."""
    return {row["entity_id"]: row for row in rows}


def _total(meter: FakeMeter, minute: int) -> float:
    return sum(meter.power(phase, minute) for phase in "abc")


def _amps(meters: list[FakeMeter], minute: int) -> float:
    return sum(abs(meter.power("a", minute)) / 230 for meter in meters)


def expect(meters: list[FakeMeter], entity_id: str, hour: int) -> tuple[float, ...]:
    """Return the true mean, minimum and maximum of an hour."""
    function = {
        POWER: lambda minute: sum(_total(meter, minute) for meter in meters),
        CURRENT: lambda minute: _amps(meters, minute),
        FUSE: lambda minute: 25 - _amps(meters, minute),
        SOLAR: lambda minute: max(0, -_total(meters[0], minute)),
        SHARE: lambda minute: (
            meters[0].counter("total_act_ret", minute + 60)
            / meters[0].counter("total_act", minute + 60)
            * 100
        ),
    }[entity_id]
    values = [function(minute) for minute in range(hour, hour + H, 60)]
    return sum(values) / 60, min(values), max(values)


def net_energy(meters: list[FakeMeter], hour: int) -> float:
    """Return import minus export of both meters in kWh."""
    return (
        sum(
            meter.energy("total_act", hour, hour + H)
            - meter.energy("total_act_ret", hour, hour + H)
            for meter in meters
        )
        / 1000
    )


def check(
    meters: list[FakeMeter], rows: dict, hours: range, names: tuple = MEASUREMENTS
) -> None:
    """Check that all sensors have the true values in these hours."""
    for hour in hours:
        energy = sum(m.energy("total_act", hour, hour + H) for m in meters) / 1000
        assert usage(rows[ENERGY])[hour] == pytest.approx(energy, abs=0.1), hour
        assert usage(rows[NET])[hour] == pytest.approx(
            net_energy(meters, hour), abs=0.15
        ), hour
        for name in names:
            row = rows[name][hour]
            assert (row["mean"], row["min"], row["max"]) == pytest.approx(
                expect(meters, name, hour), abs=PRECISION.get(name, 1)
            ), (name, hour)


@pytest.mark.parametrize("repeat", [True, False])
async def test_outage_is_repaired(
    hass: HomeAssistant, meters, record, setup_both, repeat: bool
) -> None:
    """All sensors get their real values for the hours in which nothing ran.

    The outage starts before sunrise and ends in the middle of the day, so there is
    solar power and the net energy goes down again.
    """
    await record(DAY + 2 * H, DAY + 4 * H + 25 * 60)
    await record(DAY + 11 * H + 40 * 60, DAY + 14 * H, repeat=repeat)
    before = await read(hass)
    missing = range(DAY + 5 * H, DAY + 11 * H, H)
    assert (set(missing) <= before[TOTAL].keys()) is repeat
    await setup_both()

    # Dry run is the default. It shows everything, but changes nothing.
    report = await sync_all(hass)
    assert await read(hass) == before
    derived = report["derived"]
    assert {row["entity_id"]: row["level"] for row in derived["sensors"]} == {
        ENERGY: 1,
        NET: 1,
        POWER: 1,
        CURRENT: 1,
        FUSE: 2,
        SOLAR: 1,
        SHARE: 1,
    }
    assert derived["skipped"] == derived["errors"] == []
    assert derived["constants"] == {"input_number.fuse": "25"}
    preview_energy = by_entity(derived["energy"])
    preview = by_entity(derived["measurements"])
    assert preview_energy.keys() == {ENERGY, NET}
    assert preview.keys() == set(MEASUREMENTS)
    for row in (*derived["energy"], *derived["measurements"]):
        assert row["missing_hours"] == 6
        assert row["written"] is False
        assert row["verified"] is None

    for item in meters:
        item.requests.clear()
    report = await sync_all(hass, dry_run=False)
    derived = report["derived"]
    # What was written is what the dry run promised.
    for row in (*derived["energy"], *derived["measurements"]):
        assert (row["written"], row["verified"]) == (True, True), row["entity_id"]
        old = (preview_energy | preview)[row["entity_id"]]
        assert row["hours"] == old["hours"]
    # Every meter is only asked once for its part of the outage.
    for item in meters:
        starts = [start for start, _ in item.requests]
        assert len(starts) == len(set(starts)) == 2

    after = await read(hass)
    check(meters, after, missing)
    # The hours around the outage were only recorded in part.
    check(meters, after, range(DAY + 4 * H, DAY + 12 * H, H))
    assert min(usage(after[NET]).values()) < -1
    for name in ALL:
        assert after[name].keys() >= set(range(DAY + 2 * H, DAY + 14 * H, H))
        for hour in (DAY + 2 * H, DAY + 3 * H, DAY + 12 * H, DAY + 13 * H):
            assert after[name][hour] == before[name][hour], (name, hour)
    for name in (ENERGY, NET):
        assert after[name][DAY + 11 * H] == before[name][DAY + 11 * H]

    # There is nothing left to do, and Home Assistant carries on without a step.
    report = await sync_all(hass, dry_run=False)
    assert report["derived"]["energy"] == report["derived"]["measurements"] == []
    assert await read(hass) == after
    await record(DAY + 14 * H, DAY + 15 * H)
    assert usage((await read(hass))[NET])[DAY + 14 * H] == pytest.approx(
        net_energy(meters, DAY + 14 * H), abs=0.15
    )


async def test_meters_were_repaired_before(
    hass: HomeAssistant, meters, record, setup_both
) -> None:
    """An outage from the time before this feature is still found."""
    await record(DAY + 2 * H, DAY + 4 * H + 25 * 60)
    await record(DAY + 11 * H + 40 * 60, DAY + 14 * H)
    before = await read(hass)
    entries = await setup_both(sync_derived=False, **WRITE)
    report = await sync_all(hass)
    assert report["derived"]["sensors"] == []
    rows = await read(hass)
    assert rows[TOTAL] != before[TOTAL]
    assert all(rows[name] == before[name] for name in ALL)

    for entry in entries:
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, "sync_derived": True}
        )
    report = await sync_all(hass)
    assert all(row["energy"] == row["measurements"] == [] for row in report["meters"])
    check(meters, await read(hass), range(DAY + 4 * H, DAY + 12 * H, H))


async def test_one_meter_after_the_other(
    hass: HomeAssistant, meters, record, setup_both
) -> None:
    """Syncing a single meter is not the end of it for sensors with two meters."""
    await record(DAY + 2 * H, DAY + 4 * H + 25 * 60)
    await record(DAY + 11 * H + 40 * 60, DAY + 14 * H)
    first, second = await setup_both(**WRITE)
    report = (await sync(hass, first))["derived"]
    # Power comes from the records of both meters, whether they are repaired or not.
    assert {row["available_hours"] for row in report["measurements"]} == {6}
    assert SHARE in by_entity(report["measurements"])
    assert {tuple(row["unrepaired"]) for row in report["energy"]} == {("Second",)}
    report = (await sync(hass, second))["derived"]
    assert {tuple(row["unrepaired"]) for row in report["energy"]} == {()}
    assert report["measurements"] == []
    check(meters, await read(hass), range(DAY + 4 * H, DAY + 12 * H, H))


async def test_only_one_meter_was_offline(
    hass: HomeAssistant, meters, second_meter: FakeMeter, record, setup_both
) -> None:
    """Home Assistant kept running and recorded something wrong or nothing."""
    careless = "sensor.careless_power"
    await template(
        hass,
        "Careless power",
        "{{ states('sensor.meter_total_act_power') | float(0)"
        " + states('sensor.second_total_act_power') | float(0) }}",
    )
    await record(DAY + 2 * H, DAY + 4 * H)
    second_meter.offline = True
    await record(DAY + 4 * H, DAY + 8 * H)
    second_meter.offline = False
    await record(DAY + 8 * H, DAY + 10 * H)
    before = await read(hass)
    missing = range(DAY + 4 * H, DAY + 8 * H, H)
    assert not before[POWER].keys() & set(missing)
    assert before[careless].keys() >= set(missing)

    await setup_both(**WRITE)
    await sync_all(hass)
    after = await read(hass)
    check(meters, after, missing, (POWER, CURRENT, FUSE))
    for hour in missing:
        assert after[careless][hour]["mean"] == pytest.approx(
            expect(meters, POWER, hour)[0], abs=1
        )
        # The first meter was never away.
        assert after[TOTAL][hour] == before[TOTAL][hour]
        assert after[SOLAR][hour] == before[SOLAR][hour]


async def test_standing_still_is_not_an_outage(
    hass: HomeAssistant, meters, record, setup_both
) -> None:
    """There is no solar power at night, and nobody has to ask a meter about it."""
    await template(
        hass, "Always", "{{ 1 if states('sensor.meter_a_current')|float >= 0 else 2 }}"
    )
    await record(DAY, DAY + 5 * H)
    rows = (await read(hass))[SOLAR].values()
    assert {(row["min"], row["max"]) for row in rows} == {(0, 0)}
    await setup_both(**WRITE)
    report = await sync_all(hass)
    assert report["derived"]["energy"] == report["derived"]["measurements"] == []
    assert meters[0].requests == meters[1].requests == []


async def test_options(hass: HomeAssistant, meters, record, setup_both) -> None:
    """Sensors can be excluded, and one careful meter is enough for a dry run."""
    await record(DAY + 2 * H, DAY + 4 * H)
    await record(DAY + 8 * H, DAY + 10 * H)
    before = await read(hass)
    selected = [*MEASUREMENT_SENSORS, *ENERGY_SENSORS]
    selected.remove("emdata:0-total_act_ret")
    first, second = await setup_both(
        exclude_derived=[CURRENT], sensors=selected, **WRITE
    )
    hass.config_entries.async_update_entry(
        second, options={**second.options, "dry_run": True}
    )
    report = await sync_all(hass)
    derived = report["derived"]
    written = {
        row["entity_id"]: row["written"]
        for row in (*derived["energy"], *derived["measurements"])
    }
    # Solar power only depends on the first meter.
    assert written == {ENERGY: False, POWER: False, FUSE: False, SOLAR: True}
    skipped = {row["entity_id"]: row["reason"] for row in derived["skipped"]}
    assert skipped.keys() == {NET, SHARE}
    assert "sensor.meter_total_act_ret, which is not selected" in skipped[NET]
    after = await read(hass)
    assert [name for name in ALL if after[name] != before[name]] == [SOLAR]

    # A meter that doesn't want this is not involved at all.
    hass.config_entries.async_update_entry(
        second, options={**second.options, "sync_derived": False}
    )
    report = (await sync(hass, first))["derived"]
    assert [row["entity_id"] for row in report["sensors"]] == [SOLAR]
    assert (await sync(hass, second))["derived"] is None


async def test_unsupported_sensors_are_reported(
    hass: HomeAssistant, meters, record, setup_both
) -> None:
    """Sensors that can't be repaired are listed with the reason and left alone."""
    hass.states.async_set("switch.heater", "on")
    await template(
        hass,
        "Heater power",
        "{{ states('sensor.meter_a_act_power') | float(0)"
        " if is_state('switch.heater', 'on') else 0 }}",
    )
    # Without a state class there are no statistics, so there is nothing to report.
    await template(
        hass,
        "No statistics",
        "{{ states('sensor.meter_a_act_power') | float * now().hour }}",
        state_class=None,
    )
    await record(DAY + 2 * H, DAY + 4 * H)
    await record(DAY + 8 * H, DAY + 10 * H)
    before = await read(hass)
    first, _ = await setup_both(**WRITE)
    report = (await sync(hass, first))["derived"]
    (skipped,) = report["skipped"]
    assert skipped["entity_id"] == "sensor.heater_power"
    assert "switch.heater" in skipped["reason"]
    after = await read(hass)
    assert after["sensor.heater_power"] == before["sensor.heater_power"]
    message = hass.data["persistent_notification"][f"{DOMAIN}_{first.entry_id}"][
        "message"
    ]
    assert "`sensor.heater_power` uses switch.heater" in message
    assert f"`{POWER}`: 4 of 4 missing hours filled" in message
    assert "`input_number.fuse` (25)" in message
    assert "Not repaired yet: Second" in message


async def test_unreachable_meter(
    hass: HomeAssistant, meters, second_meter: FakeMeter, record, setup_both
) -> None:
    """Sensors that don't need the missing meter are repaired."""
    await record(DAY + 2 * H, DAY + 4 * H)
    await record(DAY + 8 * H, DAY + 10 * H)
    before = await read(hass)
    first, second = await setup_both(**WRITE)
    second_meter.offline = True
    report = await sync_all(hass)
    assert [row["device"] for row in report["meters"]] == ["Meter"]
    derived = report["derived"]
    assert [row["device"] for row in derived["errors"]] == ["Second"]
    measurements = by_entity(derived["measurements"])
    assert measurements[SOLAR]["written"]
    assert not measurements[POWER]["written"]
    assert (await read(hass))[POWER] == before[POWER]

    # As soon as the meter is back, the rest is repaired.
    second_meter.offline = False
    await sync_all(hass)
    check(meters, await read(hass), range(DAY + 4 * H, DAY + 8 * H, H))

    meters[0].offline = second_meter.offline = True
    await record(DAY + 14 * H, DAY + 14 * H + 300)
    assert await hass.config_entries.async_unload(first.entry_id)
    assert await hass.config_entries.async_unload(second.entry_id)
    with pytest.raises(ServiceValidationError):
        await sync_all(hass)


async def test_failure_does_not_affect_the_meter(
    hass: HomeAssistant, meters, record, setup_both
) -> None:
    """If something unexpected happens, the meter is repaired and it is reported."""
    await record(DAY + 2 * H, DAY + 4 * H)
    await record(DAY + 8 * H, DAY + 10 * H)
    first, _ = await setup_both(**WRITE)
    with patch(
        "custom_components.shelly_history_sync.derived_sync.async_discover",
        side_effect=KeyError("changed"),
    ):
        report = await sync(hass, first)
    assert all(row["verified"] for row in report["energy"])
    assert "changed" in report["derived"]["failure"]
    notifications = hass.data["persistent_notification"]
    assert "were not repaired" in notifications[f"{DOMAIN}_{first.entry_id}"]["message"]


async def test_all_meters_unreachable(
    hass: HomeAssistant, meters, record, setup_both
) -> None:
    """The action fails if nothing could be done."""
    await record(DAY + 2 * H, DAY + 4 * H)
    await record(DAY + 8 * H, DAY + 10 * H)
    await setup_both(**WRITE)
    for item in meters:
        item.offline = True
    with pytest.raises(HomeAssistantError, match="Second: .* is not reachable"):
        await sync_all(hass)


async def test_automatic_run(
    hass: HomeAssistant, meters, freezer, record, setup_both
) -> None:
    """After a start, both meters are synced before the sensors are repaired once."""
    await record(DAY + 2 * H, DAY + 4 * H + 25 * 60)
    await record(DAY + 11 * H + 40 * 60, DAY + 13 * H)
    hass.set_state(CoreState.starting)
    await setup_both(auto_sync=True, startup_delay=10, **WRITE)
    hass.set_state(CoreState.running)
    hass.bus.async_fire("homeassistant_started")
    await hass.async_block_till_done()
    freezer.move_to(dt_util.utc_from_timestamp(DAY + 13 * H + 601))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done(wait_background_tasks=True)
    rows = await read(hass)
    hour = DAY + 6 * H
    assert usage(rows[TOTAL])[hour] > 0.5
    assert usage(rows[ENERGY])[hour] == 0

    freezer.tick(20)
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done(wait_background_tasks=True)
    check(meters, await read(hass), range(DAY + 4 * H, DAY + 12 * H, H))
    notification = hass.data["persistent_notification"][f"{DOMAIN}_derived"]
    assert f"`{POWER}`: 6 of 6 missing hours filled" in notification["message"]


async def test_run_after_a_meter_comes_back(
    hass: HomeAssistant, meters, second_meter: FakeMeter, freezer, record, setup_both
) -> None:
    """A meter that was offline is synced without restarting Home Assistant."""
    await setup_both(auto_sync=True, startup_delay=10, **WRITE)
    await record(DAY + 2 * H, DAY + 4 * H)
    # Half an hour can't leave a full hour empty.
    second_meter.offline = True
    await record(DAY + 4 * H, DAY + 4 * H + 1800)
    second_meter.offline = False
    await record(DAY + 4 * H + 1800, DAY + 5 * H)
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done(wait_background_tasks=True)
    assert second_meter.requests == []

    second_meter.offline = True
    await record(DAY + 5 * H, DAY + 9 * H)
    second_meter.offline = False
    await record(DAY + 9 * H, DAY + 10 * H)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert DAY + 6 * H not in (await read(hass))[POWER]
    # Ten minutes after its return there was no full hour yet. This is the retry.
    for seconds in (310, 330):
        freezer.move_to(dt_util.utc_from_timestamp(DAY + 10 * H + seconds))
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done(wait_background_tasks=True)
    hours = range(DAY + 5 * H, DAY + 9 * H, H)
    check(meters, await read(hass), hours, (POWER, CURRENT, FUSE))
