"""Read and write long-term statistics through Home Assistant's recorder API.

Everything goes through the official recorder functions, so it works the same for
MariaDB, SQLite and PostgreSQL. There is no SQL here.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    async_import_statistics,
    get_last_statistics,
    get_metadata,
    statistics_during_period,
)
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import (
    ElectricCurrentConverter,
    ElectricPotentialConverter,
    EnergyConverter,
    PowerConverter,
)

from .const import DOMAIN, HOUR
from .planner import EnergyRow

COMMIT_TIMEOUT = 120

type MeasurementRow = tuple[float, float, float]

# The planner works in these units, whatever unit the statistics are stored in.
UNIT_CONVERTERS = {
    "kWh": EnergyConverter,
    "W": PowerConverter,
    "V": ElectricPotentialConverter,
    "A": ElectricCurrentConverter,
}
WORK_UNITS = {converter.UNIT_CLASS: unit for unit, converter in UNIT_CONVERTERS.items()}


def get_converter(
    from_unit: str | None, to_unit: str | None
) -> Callable[[float], float] | None:
    """Return a function that converts between two units, or None if there is none."""
    if from_unit == to_unit:
        return lambda value: value
    for converter in UNIT_CONVERTERS.values():
        if from_unit in converter.VALID_UNITS and to_unit in converter.VALID_UNITS:
            return converter.converter_factory(from_unit, to_unit)
    return None


async def async_get_metadata(
    hass: HomeAssistant, statistic_ids: set[str]
) -> dict[str, StatisticMetaData]:
    """Return the metadata of the statistics that exist."""
    if not statistic_ids:
        return {}
    metadata = await get_instance(hass).async_add_executor_job(
        lambda: get_metadata(hass, statistic_ids=statistic_ids)
    )
    return {statistic_id: meta for statistic_id, (_, meta) in metadata.items()}


async def _async_get_rows(
    hass: HomeAssistant,
    statistic_ids: set[str],
    start: int,
    end: int,
    types: set[Any],
) -> dict[str, list[Any]]:
    """Return hourly rows that start in [start, end)."""
    if not statistic_ids:
        return {}
    return await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        dt_util.utc_from_timestamp(start),
        dt_util.utc_from_timestamp(end),
        statistic_ids,
        "hour",
        WORK_UNITS,
        types,
    )


async def async_get_energy_rows(
    hass: HomeAssistant, statistic_ids: set[str], start: int, end: int
) -> dict[str, dict[int, EnergyRow]]:
    """Return hourly sums in kWh by statistic ID and hour."""
    rows = await _async_get_rows(hass, statistic_ids, start, end, {"sum", "state"})
    return {
        statistic_id: {
            int(row["start"]): EnergyRow(sum=row["sum"], state=row.get("state"))
            for row in rows.get(statistic_id, [])
            if row.get("sum") is not None
        }
        for statistic_id in statistic_ids
    }


async def async_get_measurement_rows(
    hass: HomeAssistant, statistic_ids: set[str], start: int, end: int
) -> dict[str, dict[int, MeasurementRow]]:
    """Return hourly (mean, min, max) by statistic ID and hour."""
    rows = await _async_get_rows(
        hass, statistic_ids, start, end, {"mean", "min", "max"}
    )
    return {
        statistic_id: {
            int(row["start"]): (row["mean"], row["min"], row["max"])
            for row in rows.get(statistic_id, [])
            if row.get("mean") is not None
        }
        for statistic_id in statistic_ids
    }


def _start(hour: int) -> datetime:
    return dt_util.utc_from_timestamp(hour)


def import_energy(
    hass: HomeAssistant, metadata: StatisticMetaData, rows: Mapping[int, EnergyRow]
) -> None:
    """Queue new sums (kWh) of an existing energy sensor."""
    convert = EnergyConverter.converter_factory(
        UnitOfEnergy.KILO_WATT_HOUR, metadata["unit_of_measurement"]
    )
    statistics = []
    for hour, row in sorted(rows.items()):
        data = StatisticData(start=_start(hour), sum=convert(row.sum))
        if row.state is not None:
            data["state"] = convert(row.state)
        statistics.append(data)
    async_import_statistics(hass, metadata, statistics)


def import_measurements(
    hass: HomeAssistant,
    metadata: StatisticMetaData,
    unit: str | None,
    rows: Mapping[int, MeasurementRow],
) -> None:
    """Queue (mean, min, max) values of an existing measurement sensor."""
    convert = get_converter(unit, metadata["unit_of_measurement"])
    assert convert is not None
    async_import_statistics(
        hass,
        metadata,
        [
            StatisticData(
                start=_start(hour),
                mean=convert(mean),
                min=convert(low),
                max=convert(high),
            )
            for hour, (mean, low, high) in sorted(rows.items())
        ],
    )


async def async_wait_for_commit(hass: HomeAssistant) -> None:
    """Wait until the recorder has written everything that is queued."""
    async with asyncio.timeout(COMMIT_TIMEOUT):
        await get_instance(hass).async_block_till_done()


# Phase-netted energy has no entity in the official integration, so it is stored as
# external statistics that belong to this integration.


def net_statistic_ids(mac: str) -> tuple[str, str]:
    """Return the statistic IDs for netted import and export."""
    prefix = f"{DOMAIN}:{mac.lower()}_net"
    return f"{prefix}_import", f"{prefix}_export"


async def async_get_last_net_sums(
    hass: HomeAssistant, mac: str
) -> tuple[int, float, float] | None:
    """Return the last netted hour and its import and export sums."""
    ids = net_statistic_ids(mac)
    last_hours = []
    for statistic_id in ids:
        last = await get_instance(hass).async_add_executor_job(
            get_last_statistics, hass, 1, statistic_id, False, {"sum"}
        )
        if not last.get(statistic_id):
            return None
        last_hours.append(int(last[statistic_id][0]["start"]))

    # Both are always written together. If that was interrupted, redo the rest.
    hour = min(last_hours)
    rows = await async_get_energy_rows(hass, set(ids), hour, hour + HOUR)
    imported, exported = (rows[statistic_id].get(hour) for statistic_id in ids)
    if imported is None or exported is None:
        return None
    return hour, imported.sum, exported.sum


def add_net_statistics(
    hass: HomeAssistant,
    mac: str,
    device_name: str,
    rows: Mapping[int, tuple[float, float, float, float]],
) -> None:
    """Queue netted hours: (import, import sum, export, export sum) in kWh."""
    for index, (statistic_id, label) in enumerate(
        zip(net_statistic_ids(mac), ("net import", "net export"), strict=True)
    ):
        metadata = StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=f"{device_name} {label}",
            source=DOMAIN,
            statistic_id=statistic_id,
            unit_class=EnergyConverter.UNIT_CLASS,
            unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        )
        async_add_external_statistics(
            hass,
            metadata,
            [
                StatisticData(
                    start=_start(hour), state=row[index * 2], sum=row[index * 2 + 1]
                )
                for hour, row in sorted(rows.items())
            ],
        )
