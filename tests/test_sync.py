"""End-to-end tests with a real recorder and a simulated meter."""

from __future__ import annotations

from datetime import timedelta

import pytest

from custom_components.shelly_history_sync.const import DOMAIN, ENERGY_SENSORS
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import (
    statistics_during_period,
)
from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .common import async_fire_time_changed
from .conftest import DAY, H, entity_id
from .fake_meter import MAC, PASSWORD, FakeMeter

ENERGY = {entity_id(key): name for key, name in ENERGY_SENSORS.items()}
TOTAL = "sensor.meter_total_act"
IMPORT = f"{DOMAIN}:{MAC.lower()}_net_import"
EXPORT = f"{DOMAIN}:{MAC.lower()}_net_export"
WRITE = {"dry_run": False}


async def read(hass: HomeAssistant, *ids: str, units=None) -> dict[str, dict]:
    """Return all hourly rows by statistic ID and hour."""
    await get_instance(hass).async_block_till_done()
    rows = await get_instance(hass).async_add_executor_job(
        lambda: statistics_during_period(
            hass,
            dt_util.utc_from_timestamp(DAY - 48 * H),
            None,
            set(ids) or None,
            "hour",
            units,
            {"sum", "state", "mean", "min", "max"},
        )
    )
    return {
        statistic_id: {int(row["start"]): row for row in values}
        for statistic_id, values in rows.items()
    }


async def sync(hass: HomeAssistant, entry, **data) -> dict:
    """Call the action and return its response."""
    return await hass.services.async_call(
        DOMAIN,
        "sync",
        {"config_entry_id": entry.entry_id, **data},
        blocking=True,
        return_response=True,
    )


def usage(rows: dict[int, dict]) -> dict[int, float]:
    """Return the energy of every hour as the Energy dashboard shows it."""
    hours = sorted(rows)
    return {
        hour: rows[hour]["sum"] - rows[previous]["sum"]
        for previous, hour in zip(hours, hours[1:], strict=False)
    }


@pytest.mark.parametrize("repeat", [True, False])
async def test_outage_is_repaired(
    hass: HomeAssistant, meter: FakeMeter, record, setup_entry, repeat: bool
) -> None:
    """Every hour gets its real energy and everything else stays the same.

    The outage runs from 20:25 to 05:40 UTC and contains the end of daylight
    saving time. Afterwards Home Assistant either repeated the last values or left
    the hours empty.
    """
    await record(DAY + 17 * H, DAY + 20 * H + 25 * 60)
    await record(DAY + 29 * H + 40 * 60, DAY + 32 * H, repeat=repeat)
    before = await read(hass)
    missing = [DAY + hour * H for hour in range(21, 29)]
    for rows in before.values():
        assert set(missing) & set(rows) == (set(missing) if repeat else set())
    if repeat:
        assert {before[TOTAL][hour]["sum"] for hour in missing} == {
            before[TOTAL][DAY + 20 * H]["sum"]
        }
    spike = usage(before[TOTAL])[DAY + 29 * H]
    assert spike > 8

    entry = await setup_entry()

    # Dry run is the default. It reports, but changes nothing.
    report = await sync(hass, entry)
    assert report["dry_run"]
    assert await read(hass) == before
    total = next(row for row in report["energy"] if row["entity_id"] == TOTAL)
    assert total["status"] == "ok"
    assert not total["written"]
    assert total["missing_hours"] == 8
    assert total["from"] == "2026-10-24T23:00:00+02:00"
    assert total["to"] == "2026-10-25T06:00:00+01:00"
    assert total["calculated_final_sum"] == pytest.approx(
        total["database_final_sum"], abs=0.1
    )

    report = await sync(hass, entry, dry_run=False)
    # There is no solar export at night, so repeated export values are correct.
    assert len(report["energy"]) == (4 if repeat else 8)
    for row in report["energy"]:
        assert (row["status"], row["written"], row["verified"]) == ("ok", True, True)
    after = await read(hass)

    for statistic_id, name in ENERGY.items():
        rows = after[statistic_id]
        assert sorted(rows) == list(range(min(rows), DAY + 32 * H, H))
        for hour, value in usage(rows).items():
            expected = meter.energy(name, hour, hour + H) / 1000
            assert value == pytest.approx(expected, abs=0.08), (name, hour)
        # Hours before and after the outage are untouched.
        for hour, row in before[statistic_id].items():
            if hour not in (DAY + 20 * H, *missing):
                assert rows[hour] == row
        # The meter reading moves in step with the sum.
        offsets = {round(row["state"] - row["sum"], 6) for row in rows.values()}
        assert len(offsets) == 1

    # The hours around the outage were only recorded in part and are replaced too.
    around = [DAY + 20 * H, DAY + 29 * H]
    for hour in (*missing, *around):
        row = after["sensor.meter_a_voltage"][hour]
        assert (row["mean"], row["min"], row["max"]) == (230, 228.5, 231.5)
        row = after["sensor.meter_total_act_power"][hour]
        net = meter.energy("total_act", hour, hour + H) - meter.energy(
            "total_act_ret", hour, hour + H
        )
        assert row["mean"] == pytest.approx(net, abs=0.5)
        assert row["min"] <= row["mean"] <= row["max"]
    for name, rows in before.items():
        if name not in ENERGY:
            for hour, row in rows.items():
                if hour not in (*missing, *around):
                    assert after[name][hour] == row

    # Home Assistant carries on without a step, and there is nothing left to do.
    await record(DAY + 32 * H, DAY + 33 * H)
    rows = (await read(hass))[TOTAL]
    assert usage(rows)[DAY + 32 * H] == pytest.approx(
        meter.energy("total_act", DAY + 32 * H, DAY + 33 * H) / 1000, abs=0.08
    )
    report = await sync(hass, entry, dry_run=False)
    assert report["energy"] == report["measurements"] == report["pending"] == []


async def test_only_the_outage_is_downloaded(
    hass: HomeAssistant, meter: FakeMeter, record, setup_entry
) -> None:
    """The meter is asked for the missing range once, in small pieces."""
    await record(DAY, DAY + 3 * H)
    await record(DAY + 20 * H, DAY + 22 * H)
    entry = await setup_entry()
    await sync(hass, entry)
    assert meter.requests[0][0] == DAY + 2 * H
    assert meter.requests[-1][1] == DAY + 21 * H
    for (_, end), (start, _) in zip(meter.requests, meter.requests[1:], strict=False):
        assert end == start
    assert max(end - start for start, end in meter.requests) <= 6 * H


async def test_a_quiet_night_is_not_an_outage(
    hass: HomeAssistant, meter: FakeMeter, record, setup_entry
) -> None:
    """Solar export stands still for hours without anything being wrong."""
    await record(DAY, DAY + 5 * H)
    rows = (await read(hass))["sensor.meter_total_act_ret"]
    assert len({row["sum"] for row in rows.values()}) == 1
    entry = await setup_entry(**WRITE)
    report = await sync(hass, entry)
    assert report["energy"] == report["measurements"] == []
    assert meter.requests == []


async def test_repairing_twice_changes_nothing(
    hass: HomeAssistant, meter: FakeMeter, record, setup_entry
) -> None:
    """Hours the meter doesn't have stay missing, but are only reported once."""
    await record(DAY, DAY + 3 * H)
    await record(DAY + 12 * H, DAY + 14 * H)
    meter.first_record = DAY + 8 * H
    entry = await setup_entry(**WRITE)
    assert (await sync(hass, entry))["energy"]
    after = await read(hass)
    assert (await sync(hass, entry))["energy"] == []
    assert await read(hass) == after


async def test_unit_of_statistics(
    hass: HomeAssistant, meter: FakeMeter, record, setup_entry
) -> None:
    """Statistics that are stored in Wh stay in Wh."""
    await record(DAY, DAY + 3 * H, "Wh")
    await record(DAY + 6 * H, DAY + 8 * H, "Wh")
    entry = await setup_entry(**WRITE)
    await sync(hass, entry)
    rows = (await read(hass, TOTAL))[TOTAL]
    assert usage(rows)[DAY + 4 * H] == pytest.approx(
        meter.energy("total_act", DAY + 4 * H, DAY + 5 * H), abs=80
    )


async def test_two_outages_with_a_short_restart(
    hass: HomeAssistant, meter: FakeMeter, record, setup_entry
) -> None:
    """Home Assistant was up for ten minutes in the middle of an outage."""
    await record(DAY, DAY + 3 * H)
    await record(DAY + 6 * H + 600, DAY + 6 * H + 1200)
    await record(DAY + 9 * H, DAY + 11 * H)
    entry = await setup_entry(**WRITE)
    report = await sync(hass, entry)
    assert len([row for row in report["energy"] if row["entity_id"] == TOTAL]) == 1
    for hour, value in usage((await read(hass, TOTAL))[TOTAL]).items():
        assert value == pytest.approx(
            meter.energy("total_act", hour, hour + H) / 1000, abs=0.08
        )


async def test_waits_for_a_full_hour(
    hass: HomeAssistant, meter: FakeMeter, record, setup_entry
) -> None:
    """Right after the restart there is no fixed point yet."""
    await record(DAY, DAY + 3 * H)
    await record(DAY + 6 * H + 1200, DAY + 6 * H + 1800)
    entry = await setup_entry(**WRITE)
    before = await read(hass)
    report = await sync(hass, entry)
    assert TOTAL in report["pending"]
    assert report["energy"] == []
    assert await read(hass) == before


async def test_meter_history_too_short(
    hass: HomeAssistant, meter: FakeMeter, record, setup_entry
) -> None:
    """Hours the meter no longer has are reported and not made up."""
    await record(DAY, DAY + 3 * H)
    await record(DAY + 12 * H, DAY + 14 * H)
    before = (await read(hass, TOTAL))[TOTAL]
    meter.first_record = DAY + 8 * H
    entry = await setup_entry(**WRITE)
    report = await sync(hass, entry)
    total = next(row for row in report["energy"] if row["entity_id"] == TOTAL)
    assert total["status"] == "partial"
    assert total["missing_minutes_on_device"] == 6 * 60
    lost = meter.energy("total_act", DAY + 3 * H, DAY + 8 * H) / 1000
    assert total["unplaced_kwh"] == pytest.approx(lost, abs=0.1)

    rows = (await read(hass, TOTAL))[TOTAL]
    values = usage(rows)
    for hour in range(8, 12):
        start = DAY + hour * H
        assert values[start] == pytest.approx(
            meter.energy("total_act", start, start + H) / 1000, abs=0.01
        )
    assert rows[DAY + 12 * H] == before[DAY + 12 * H]
    assert rows[DAY + 13 * H] == before[DAY + 13 * H]


async def test_meter_was_reset(
    hass: HomeAssistant, meter: FakeMeter, record, setup_entry
) -> None:
    """If the counters don't add up, energy is left alone."""
    await record(DAY, DAY + 3 * H)
    meter.epoch = DAY + 8 * H
    meter._cache.clear()
    await record(DAY + 9 * H, DAY + 11 * H)
    before = (await read(hass, TOTAL))[TOTAL]
    entry = await setup_entry(**WRITE)
    report = await sync(hass, entry)
    total = next(row for row in report["energy"] if row["entity_id"] == TOTAL)
    assert (total["status"], total["written"]) == ("mismatch", False)
    assert (await read(hass, TOTAL))[TOTAL] == before


async def test_outage_longer_than_period(
    hass: HomeAssistant, meter: FakeMeter, record, setup_entry
) -> None:
    """An outage that started before the checked period is still found."""
    await record(DAY, DAY + 3 * H)
    await record(DAY + 33 * H, DAY + 35 * H)
    entry = await setup_entry(lookback_days=1, **WRITE)
    report = await sync(hass, entry)
    assert {row["missing_hours"] for row in report["energy"]} == {30}
    assert {row["available_hours"] for row in report["measurements"]} == {30}
    for hour, value in usage((await read(hass, TOTAL))[TOTAL]).items():
        assert value == pytest.approx(
            meter.energy("total_act", hour, hour + H) / 1000, abs=0.08
        )


async def test_password(
    hass: HomeAssistant, meter: FakeMeter, record, setup_entry
) -> None:
    """Digest authentication works, and a wrong password asks for a new one."""
    await record(DAY, DAY + 3 * H)
    await record(DAY + 6 * H, DAY + 8 * H)
    meter.auth = True
    entry = await setup_entry(password="wrong")
    with pytest.raises(HomeAssistantError, match="Authentication failed"):
        await sync(hass, entry)
    await hass.async_block_till_done()
    (flow,) = hass.config_entries.flow.async_progress()
    assert flow["context"]["source"] == SOURCE_REAUTH

    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"password": "also wrong"}
    )
    assert result["errors"] == {"base": "invalid_auth"}
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"password": PASSWORD}
    )
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    report = await sync(hass, entry)
    assert report["energy"][0]["status"] == "ok"


async def test_wrong_clock(
    hass: HomeAssistant, meter: FakeMeter, record, setup_entry
) -> None:
    """Records with wrong timestamps would end up in the wrong hours."""
    await record(DAY, DAY + 3 * H)
    await record(DAY + 6 * H, DAY + 8 * H)
    meter.clock_offset = 3600
    entry = await setup_entry(**WRITE)
    with pytest.raises(HomeAssistantError, match="clock"):
        await sync(hass, entry)


async def test_button_and_notification(
    hass: HomeAssistant, meter: FakeMeter, record, setup_entry
) -> None:
    """The button respects dry run and leaves a readable report."""
    await record(DAY, DAY + 3 * H)
    await record(DAY + 6 * H, DAY + 8 * H)
    entry = await setup_entry()
    before = await read(hass)
    await hass.services.async_call(
        "button",
        "press",
        {"entity_id": "button.meter_history_sync_sync_now"},
        blocking=True,
    )
    assert await read(hass) == before
    (notification,) = hass.data["persistent_notification"].values()
    assert notification["notification_id"] == f"{DOMAIN}_{entry.entry_id}"
    message = notification["message"]
    assert "Dry run: nothing was written" in message
    assert "3 missing hours" in message
    assert f"`{TOTAL}`: can be repaired" in message

    meter.offline = True
    with pytest.raises(HomeAssistantError, match="not reachable"):
        await hass.services.async_call(
            "button",
            "press",
            {"entity_id": "button.meter_history_sync_sync_now"},
            blocking=True,
        )


async def test_phase_netting(
    hass: HomeAssistant, meter: FakeMeter, freezer, record, setup_entry
) -> None:
    """Netted energy is stored separately and continues every hour."""
    await record(DAY + 10 * H, DAY + 12 * H)
    freezer.move_to(dt_util.utc_from_timestamp(DAY + 12 * H + 600))
    entry = await setup_entry(sensors=[], phase_netting=True, lookback_days=1)
    report = await sync(hass, entry)
    assert report["phase_netting"]["hours"] == 22
    assert IMPORT not in await read(hass)

    await sync(hass, entry, dry_run=False)
    # The same again adds nothing.
    assert (await sync(hass, entry, dry_run=False))["phase_netting"]["hours"] == 0
    freezer.move_to(dt_util.utc_from_timestamp(DAY + 15 * H + 600))
    assert (await sync(hass, entry, dry_run=False))["phase_netting"]["hours"] == 3

    rows = await read(hass, IMPORT, EXPORT)
    assert len(rows[IMPORT]) == len(rows[EXPORT]) == 25
    for hour in list(rows[IMPORT])[1:]:
        imported, exported = meter.net(hour, hour + H)
        assert usage(rows[IMPORT])[hour] == pytest.approx(imported, abs=0.001)
        assert usage(rows[EXPORT])[hour] == pytest.approx(exported, abs=0.001)
    assert max(row["sum"] for row in rows[EXPORT].values()) > 1


async def test_netting_is_updated_every_hour(
    hass: HomeAssistant, meter: FakeMeter, freezer, setup_entry
) -> None:
    """The hourly update runs without a button press, except in dry run."""
    freezer.move_to(dt_util.utc_from_timestamp(DAY + 1800))
    entry = await setup_entry(sensors=[], phase_netting=True, **WRITE)
    freezer.move_to(dt_util.utc_from_timestamp(DAY + H + 450))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done(wait_background_tasks=True)
    rows = await read(hass, IMPORT)
    assert max(rows[IMPORT]) == DAY
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_automatic_run(
    hass: HomeAssistant, meter: FakeMeter, freezer, record, setup_entry
) -> None:
    """After a start it waits for the delay, then for the first full hour."""
    await record(DAY, DAY + 3 * H)
    hass.set_state(CoreState.starting)
    await setup_entry(auto_sync=True, startup_delay=10, **WRITE)
    freezer.move_to(dt_util.utc_from_timestamp(DAY + 8 * H + 1200))
    hass.set_state(CoreState.running)
    hass.bus.async_fire("homeassistant_started")
    await hass.async_block_till_done()
    await record(DAY + 8 * H + 1200, DAY + 8 * H + 2100)
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done(wait_background_tasks=True)
    assert usage((await read(hass, TOTAL))[TOTAL])[DAY + 5 * H] == 0

    await record(DAY + 8 * H + 2100, DAY + 9 * H)
    freezer.move_to(dt_util.utc_from_timestamp(DAY + 9 * H + 310))
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=1))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert usage((await read(hass, TOTAL))[TOTAL])[DAY + 5 * H] == pytest.approx(
        meter.energy("total_act", DAY + 5 * H, DAY + 6 * H) / 1000, abs=0.08
    )
