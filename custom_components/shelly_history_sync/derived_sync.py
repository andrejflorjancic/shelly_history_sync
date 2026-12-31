"""Repair sensors that are calculated from one or more meters.

While Home Assistant is down, group and template sensors stand still like everything
else. Their statistics can be repaired too, because their formula is known and the
meters still have the values that go into it.

There is one object for all meters, because a sensor often combines several of them.
"""

from __future__ import annotations

from array import array
import asyncio
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from math import isclose, isfinite, nan
from typing import TYPE_CHECKING, Any

from homeassistant.components import persistent_notification
from homeassistant.components.recorder.models import (
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey

from . import recorder_io
from .const import (
    DERIVED_DEBOUNCE_SECONDS,
    DOMAIN,
    ENERGY_SENSORS,
    HOUR,
    LOGGER,
    MIN_TOLERANCE_KWH,
    NATIVE_UNITS,
)
from .derived_discovery import Discovery, async_discover
from .derived_evaluator import Calculator, DerivedSensor
from .meter_data import RECORDS_PER_HOUR, HourData
from .planner import (
    NO_CHANGE_KWH,
    EnergyRow,
    Gap,
    Status,
    find_gaps,
    plan_energy,
)
from .recorder_io import MeasurementRow, get_converter
from .report import DerivedEnergyResult, DerivedMeasurementResult, DerivedReport
from .shelly_client import ShellyError

if TYPE_CHECKING:
    from .coordinator import HistorySyncCoordinator

DATA_DERIVED: HassKey[DerivedSync] = HassKey(DOMAIN)

KWH = "kWh"
ENERGY_NAMES = frozenset(ENERGY_SENSORS.values())

# An hour in which a sensor had a single value is only an outage if its formula gives
# something else. Sensors that are rounded, or that are zero at night, do stand still.
MIN_CHANGE = 0.01
MIN_CHANGE_KWH = 0.01
SUM_CHECK_KWH = 0.001

type Series = dict[str, array[float]]


@dataclass(slots=True)
class MeterResult:
    """What the sync of a meter found out. It is kept until the next derived sync."""

    gaps: dict[str, set[int]] = field(default_factory=dict)
    """Missing hours by entity ID."""
    energy: dict[str, dict[int, EnergyRow]] = field(default_factory=dict)
    """New sums by entity ID. In a dry run, they are not in the database."""
    hours: dict[int, HourData] = field(default_factory=dict)
    """Downloaded hours, so that they don't have to be downloaded again."""


@dataclass(slots=True)
class _Target:
    """A sensor whose statistics may need a repair."""

    sensor: DerivedSensor
    metadata: StatisticMetaData
    dry_run: bool
    unit: str | None
    """Unit in which its statistics are read and written here."""
    new_gaps: set[int]
    """Hours that were missing for one of its meters in the current sync."""
    rows: dict[int, Any] = field(default_factory=dict)
    gaps: list[Gap] = field(default_factory=list)

    @property
    def entity_id(self) -> str:
        return self.sensor.entity_id


class DerivedSync:
    """Repair sensors that are calculated from meters."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize."""
        self.hass = hass
        self._results: dict[str, MeterResult] = {}
        self._lock = asyncio.Lock()
        self._cancel_timer: CALLBACK_TYPE | None = None

    @callback
    def async_get_coordinators(self) -> dict[str, HistorySyncCoordinator]:
        """Return the coordinators of all meters by MAC address."""
        return {
            entry.runtime_data.mac: entry.runtime_data
            for entry in self.hass.config_entries.async_loaded_entries(DOMAIN)
        }

    # Working together with the meters

    @callback
    def async_add_result(self, mac: str, result: MeterResult) -> None:
        """Remember what the sync of a meter found out."""
        self._results[mac] = result

    @callback
    def async_remove_meter(self, mac: str) -> None:
        """Forget a meter that is being unloaded."""
        self._results.pop(mac, None)
        if self._cancel_timer and not self.async_get_coordinators().keys() - {mac}:
            self._cancel_timer()
            self._cancel_timer = None

    @callback
    def async_schedule(self) -> None:
        """Run after the automatic sync of a meter, but wait for the other meters."""
        if self._cancel_timer:
            self._cancel_timer()

        @callback
        def _run(_: datetime) -> None:
            self._cancel_timer = None
            if any(
                coordinator.is_syncing
                for coordinator in self.async_get_coordinators().values()
            ):
                self.async_schedule()
                return
            self.hass.async_create_background_task(
                self._async_scheduled_run(), f"{DOMAIN} derived sensors"
            )

        self._cancel_timer = async_call_later(self.hass, DERIVED_DEBOUNCE_SECONDS, _run)

    async def _async_scheduled_run(self) -> None:
        report = await self.async_run()
        if report.has_results:
            self.async_notify(report)

    @callback
    def async_notify(self, report: DerivedReport) -> None:
        """Show the report if it was not part of the report of a meter."""
        if not (message := report.as_markdown()):
            return
        persistent_notification.async_create(
            self.hass,
            message,
            title="Shelly History Sync: calculated sensors",
            notification_id=f"{DOMAIN}_derived",
        )

    async def async_run(
        self, *, dry_run: bool | None = None, mac: str | None = None
    ) -> DerivedReport:
        """Find and repair sensors that depend on one meter, or on any meter."""
        async with self._lock:
            results = dict(self._results)
            try:
                return await self._async_run(results, dry_run, mac)
            except Exception as err:  # noqa: BLE001
                # The meters themselves are repaired at this point. Don't lose their
                # report because of a sensor that Home Assistant handles differently.
                LOGGER.exception("Calculated sensors were not repaired")
                return DerivedReport(failure=str(err) or type(err).__name__)
            finally:
                for name, result in results.items():
                    if mac in (None, name) and self._results.get(name) is result:
                        del self._results[name]

    async def _async_run(
        self, results: Mapping[str, MeterResult], dry_run: bool | None, mac: str | None
    ) -> DerivedReport:
        coordinators = self.async_get_coordinators()
        # The MAC address and the name of the value by entity ID.
        sources = {
            entity_id: (coordinator.mac, name)
            for coordinator in coordinators.values()
            for name, entity_id in coordinator.async_get_sources().items()
        }
        discovery = async_discover(
            self.hass, {entity_id: owner for entity_id, (owner, _) in sources.items()}
        )
        report = DerivedReport()
        targets = await self._async_get_targets(
            report, discovery, coordinators, results, sources, dry_run, mac
        )
        LOGGER.debug("Sensors calculated from meters: %s", targets)
        if not targets:
            return report

        run = _Run(self.hass, discovery, coordinators, results, sources, targets)
        await run.async_read()
        await run.async_find_gaps()
        await run.async_repair_measurements(report)
        run.repair_energy(report)
        await run.async_verify(report)

        report.skipped = dict(sorted((report.skipped | run.unsupported).items()))
        used = {result.entity_id for result in (*report.energy, *report.measurements)}
        report.constants = {
            name: discovery.states[name].state
            for name in sorted(
                {
                    name
                    for target in targets
                    if target.entity_id in used
                    for name in target.sensor.all_constants
                }
            )
        }
        return report

    async def _async_get_targets(
        self,
        report: DerivedReport,
        discovery: Discovery,
        coordinators: Mapping[str, HistorySyncCoordinator],
        results: Mapping[str, MeterResult],
        sources: Mapping[str, tuple[str, str]],
        dry_run: bool | None,
        mac: str | None,
    ) -> list[_Target]:
        """Return the sensors that have statistics and may be repaired."""
        excluded = set().union(
            *(item.async_get_excluded() for item in coordinators.values())
        )

        def _is_wanted(entity_id: str, meters: Collection[str]) -> bool:
            return (
                entity_id not in excluded
                and (mac is None or mac in meters)
                and all(coordinators[name].sync_derived for name in meters)
            )

        metadata = await recorder_io.async_get_metadata(
            self.hass, {*discovery.sensors, *discovery.skipped}
        )
        skipped = {
            entity_id: item.reason
            for entity_id, item in discovery.skipped.items()
            if entity_id in metadata and _is_wanted(entity_id, item.meters)
        }
        targets = []
        for entity_id, sensor in discovery.sensors.items():
            if entity_id not in metadata or not _is_wanted(entity_id, sensor.meters):
                continue
            meta = metadata[entity_id]
            meters = [coordinators[name] for name in sensor.meters]
            unit = recorder_io.WORK_UNITS.get(
                meta.get("unit_class"), meta["unit_of_measurement"]
            )
            if reason := _find_problem(sensor, meta, unit, meters, sources):
                skipped[entity_id] = reason
                continue
            targets.append(
                _Target(
                    sensor=sensor,
                    metadata=meta,
                    dry_run=(
                        any(meter.dry_run for meter in meters)
                        if dry_run is None
                        else dry_run
                    ),
                    unit=unit,
                    new_gaps={
                        hour
                        for name in sensor.meter_entities
                        if (result := results.get(sources[name][0]))
                        for hour in result.gaps.get(name, ())
                    },
                )
            )
        report.sensors = [target.sensor for target in targets]
        report.skipped = dict(sorted(skipped.items()))
        return targets


def _find_problem(
    sensor: DerivedSensor,
    metadata: StatisticMetaData,
    unit: str | None,
    meters: Iterable[HistorySyncCoordinator],
    sources: Mapping[str, tuple[str, str]],
) -> str | None:
    """Return the reason why the statistics of a sensor can't be repaired."""
    names = {sources[entity_id][1] for entity_id in sensor.meter_entities}
    if metadata["has_sum"]:
        if unit != KWH:
            return "adds up something other than energy"
        if names - ENERGY_NAMES:
            return "is a total, but not only calculated from energy"
    elif metadata.get("mean_type") != StatisticMeanType.ARITHMETIC:
        return "has no hourly mean"
    if get_converter(sensor.result_unit, unit) is None or (
        # These are converted while they are read, so they can't be compared.
        metadata.get("unit_class") not in recorder_io.WORK_UNITS
        and sensor.state_unit != unit
    ):
        return f"has statistics in {unit}, but its state is in {sensor.state_unit}"
    selected = {name for meter in meters for name in meter.async_get_selected()}
    if ignored := sorted(
        entity_id
        for entity_id in sensor.meter_entities
        if sources[entity_id][1] in ENERGY_NAMES and entity_id not in selected
    ):
        return f"needs {ignored[0]}, which is not selected for repair"
    return None


class _Run:
    """One pass over the sensors."""

    def __init__(
        self,
        hass: HomeAssistant,
        discovery: Discovery,
        coordinators: Mapping[str, HistorySyncCoordinator],
        results: Mapping[str, MeterResult],
        sources: Mapping[str, tuple[str, str]],
        targets: Iterable[_Target],
    ) -> None:
        self.hass = hass
        self._coordinators = coordinators
        self._results = results
        self._sources = sources
        self._units = discovery.units
        self._calculator = Calculator(
            hass, discovery.sensors, discovery.states, discovery.units
        )
        self._energy = [item for item in targets if item.metadata["has_sum"]]
        self._measurements = [item for item in targets if not item.metadata["has_sum"]]
        # Statistics of the meters' entities.
        self._energy_rows: dict[str, dict[int, EnergyRow]] = {}
        self._measurement_rows: dict[str, dict[int, MeasurementRow]] = {}
        # Values of energy sensors (kWh) at the end of every hour, by entity ID.
        self._readings: dict[str, dict[int, float]] = {}
        # Energy entities by MAC address.
        self._counters: dict[str, set[str]] = {}
        self.unsupported: dict[str, str] = {}

    # Finding gaps

    async def async_read(self) -> None:
        """Read the statistics of the sensors and of everything they use."""
        targets = [*self._energy, *self._measurements]
        meters = {name for target in targets for name in target.sensor.meters}
        end = int(dt_util.utcnow().timestamp()) // HOUR * HOUR
        days = max(self._coordinators[mac].lookback_days for mac in meters)
        # An outage that started earlier needs the hours before it.
        start = min(
            end - days * 24 * HOUR,
            *(min(target.new_gaps, default=end) - 2 * HOUR for target in targets),
        )
        entities = {name for target in targets for name in target.sensor.meter_entities}
        energy = {name for name in entities if self._sources[name][1] in ENERGY_NAMES}
        # All counters of a meter together show if it was repaired already.
        self._counters = {
            mac: {
                name
                for name, (owner, value) in self._sources.items()
                if owner == mac and value in ENERGY_NAMES
            }
            for mac in meters
        }
        self._energy_rows = await recorder_io.async_get_energy_rows(
            self.hass,
            energy.union(
                *self._counters.values(), (target.entity_id for target in self._energy)
            ),
            start,
            end,
        )
        self._measurement_rows = await recorder_io.async_get_measurement_rows(
            self.hass,
            entities - energy | {target.entity_id for target in self._measurements},
            start,
            end,
        )
        for target in self._energy:
            target.rows = self._energy_rows.pop(target.entity_id)
        for target in self._measurements:
            target.rows = self._measurement_rows.pop(target.entity_id)
        # After a dry run the database still has the old sums of the meters.
        for result in self._results.values():
            for entity_id, rows in result.energy.items():
                if entity_id in self._energy_rows:
                    self._energy_rows[entity_id].update(rows)

    async def async_find_gaps(self) -> None:
        """Find hours in which a sensor stood still although its formula didn't."""
        # Energy: calculate the reading at the end of every hour.
        hours = sorted({hour for rows in self._energy_rows.values() for hour in rows})
        if self._energy and hours:
            values = await self._async_calculate(
                self._energy,
                {
                    name: self._create_series(
                        name, KWH, self._get_readings(name, hours)
                    )
                    for target in self._energy
                    for name in target.sensor.meter_entities
                },
                len(hours),
            )
            for target in self._energy:
                self._readings[target.entity_id] = {
                    hour: value
                    for hour, value in zip(
                        hours, values.get(target.entity_id, ()), strict=False
                    )
                    if isfinite(value)
                }
        for target in self._energy:
            suspects = self._find_flat_energy(target)
            target.gaps = self._find_gaps(target, suspects)

        # Everything else: apply the formula to the hourly mean, minimum and maximum
        # of the meters. That is not exact, but it shows if anything was going on,
        # and saves asking the meters for hours that are fine.
        flat = {
            target.entity_id: {
                hour for hour, (_, low, high) in target.rows.items() if low == high
            }
            for target in self._measurements
        }
        hours = sorted(set().union(*flat.values()))
        values = {}
        if hours:
            values = await self._async_calculate(
                self._measurements,
                {
                    name: self._get_hourly_spread(name, hours)
                    for target in self._measurements
                    for name in target.sensor.meter_entities
                },
                len(hours) * 3,
            )
        positions = {hour: index * 3 for index, hour in enumerate(hours)}
        for target in self._measurements:
            suspects = set()
            series = values.get(target.entity_id)
            for run in _group_hours(flat[target.entity_id]) if series else ():
                suspects |= _trim(
                    run,
                    {
                        hour
                        for hour in run
                        if _differs(
                            target.rows[hour][0],
                            series[positions[hour] : positions[hour] + 3],
                        )
                    },
                )
            target.gaps = self._find_gaps(target, suspects)

    def _find_gaps(self, target: _Target, flat: set[int]) -> list[Gap]:
        """Return the outages of a sensor."""
        suspects = flat | target.new_gaps
        for name in target.sensor.meter_entities:
            rows = self._energy_rows.get(name) or self._measurement_rows.get(name) or {}
            # The meter was repaired before, or this sensor alone has a gap.
            suspects = suspects | (rows.keys() - target.rows.keys())
        return [
            gap
            for gap in find_gaps(target.rows.keys() - suspects)
            if not suspects.isdisjoint(gap.missing)
        ]

    def _find_flat_energy(self, target: _Target) -> set[int]:
        """Return hours without energy in which there should have been some."""
        rows, readings = target.rows, self._readings.get(target.entity_id, {})
        flat = {
            hour
            for hour in rows
            if hour - HOUR in rows and rows[hour].sum == rows[hour - HOUR].sum
        }
        suspects: set[int] = set()
        for run in _group_hours(flat):
            energy = {
                hour: abs(readings[hour] - readings[hour - HOUR])
                for hour in run
                if hour in readings and hour - HOUR in readings
            }
            if sum(energy.values()) > MIN_CHANGE_KWH:
                suspects |= _trim(
                    run,
                    {hour for hour, value in energy.items() if value > NO_CHANGE_KWH},
                )
        return suspects

    # Values of the meters

    def _create_series(
        self, entity_id: str, unit: str, values: Iterable[float]
    ) -> array[float]:
        """Return values in the unit that formulas expect."""
        convert = get_converter(unit, self._units.get(entity_id))
        return array("d", map(convert, values) if convert else [nan for _ in values])

    def _get_readings(self, entity_id: str, hours: Iterable[int]) -> list[float]:
        """Return the reading (kWh) of an energy counter at the end of every hour."""
        rows = self._energy_rows[entity_id]
        return [
            row.state
            if (row := rows.get(hour)) is not None and row.state is not None
            else nan
            for hour in hours
        ]

    def _get_hourly_spread(self, entity_id: str, hours: Iterable[int]) -> array[float]:
        """Return the mean, minimum and maximum of every hour, one after the other."""
        name = self._sources[entity_id][1]
        if name in ENERGY_NAMES:
            readings = self._get_readings(entity_id, hours)
            return self._create_series(
                entity_id, KWH, [value for value in readings for _ in range(3)]
            )
        rows = self._measurement_rows[entity_id]
        return self._create_series(
            entity_id,
            NATIVE_UNITS[name],
            [value for hour in hours for value in rows.get(hour, (nan, nan, nan))],
        )

    def _get_minutes(
        self,
        entity_id: str,
        hours: Iterable[int],
        downloaded: Mapping[str, Mapping[int, HourData]],
    ) -> array[float]:
        """Return the value of every minute."""
        mac, name = self._sources[entity_id]
        missing = array("d", [nan]) * RECORDS_PER_HOUR
        values = array("d")
        for hour in hours:
            data = downloaded[mac].get(hour)
            minutes = data.series.get(name, missing) if data else missing
            if name in ENERGY_NAMES:
                minutes = self._get_minute_readings(entity_id, hour, minutes)
            values.extend(minutes)
        unit = KWH if name in ENERGY_NAMES else NATIVE_UNITS[name]
        return self._create_series(entity_id, unit, values)

    def _get_minute_readings(
        self, entity_id: str, hour: int, energy: array[float]
    ) -> array[float]:
        """Turn the energy of every minute into readings (kWh) of the counter.

        The readings at the start and at the end of the hour are in the statistics.
        """
        start, end = self._get_readings(entity_id, (hour - HOUR, hour))
        total = sum(value for value in energy if isfinite(value))
        readings = array("d", [nan]) * RECORDS_PER_HOUR
        if not isfinite(start) or not isfinite(end):
            return readings
        used = 0.0
        for minute, value in enumerate(energy):
            if isfinite(value):
                used += value
                share = used / total if total else 1.0
                readings[minute] = start + (end - start) * share
        return readings

    async def _async_calculate(
        self, targets: Iterable[_Target], known: Series, length: int
    ) -> Series:
        """Return the results of formulas in the units of the targets."""
        targets = list(targets)
        result = await self.hass.async_add_executor_job(
            self._calculator.calculate,
            [target.entity_id for target in targets],
            known,
            length,
        )
        values: Series = {}
        for target in targets:
            if reason := result.unsupported.get(target.entity_id):
                self.unsupported[target.entity_id] = reason
            elif error := result.errors.get(target.entity_id):
                LOGGER.debug("No result for %s: %s", target.entity_id, error)
            if target.entity_id in result.values:
                convert = get_converter(target.sensor.result_unit, target.unit)
                assert convert is not None
                values[target.entity_id] = array(
                    "d", map(convert, result.values[target.entity_id])
                )
        return values

    # Repairing

    async def async_repair_measurements(self, report: DerivedReport) -> None:
        """Calculate missing hours from the values of every minute."""
        targets = [target for target in self._measurements if target.gaps]
        needed: dict[str, set[int]] = {}
        for target in targets:
            for mac in target.sensor.meters:
                needed.setdefault(mac, set()).update(
                    hour for gap in target.gaps for hour in gap.device_hours
                )
        if not needed:
            return
        downloaded = {
            mac: await self._async_download(report, mac, hours)
            for mac, hours in needed.items()
        }
        hours = sorted(set().union(*needed.values()))
        values = await self._async_calculate(
            targets,
            {
                name: self._get_minutes(name, hours, downloaded)
                for target in targets
                for name in target.sensor.meter_entities
            },
            len(hours) * RECORDS_PER_HOUR,
        )
        positions = {hour: index for index, hour in enumerate(hours)}
        for target in targets:
            if (series := values.get(target.entity_id)) is None:
                continue
            calculated: dict[int, list[float]] = {}
            for hour in {hour for gap in target.gaps for hour in gap.device_hours}:
                first = positions[hour] * RECORDS_PER_HOUR
                calculated[hour] = [
                    value
                    for value in series[first : first + RECORDS_PER_HOUR]
                    if isfinite(value)
                ]
            if result := self._create_result(target, calculated):
                report.measurements.append(result)
                if result.rows and not target.dry_run:
                    recorder_io.import_measurements(
                        self.hass, target.metadata, target.unit, result.rows
                    )

    async def _async_download(
        self, report: DerivedReport, mac: str, hours: set[int]
    ) -> dict[int, HourData]:
        """Return hours of a meter. Some may have been downloaded already."""
        result = self._results.get(mac)
        downloaded = dict(result.hours) if result else {}
        if missing := hours - downloaded.keys():
            coordinator = self._coordinators[mac]
            try:
                downloaded.update(await coordinator.async_get_minutes(missing))
            except (ShellyError, TimeoutError) as err:
                LOGGER.warning("No data from %s: %s", coordinator.name, err)
                report.errors[coordinator.name] = str(err) or type(err).__name__
        return downloaded

    def _create_result(
        self, target: _Target, calculated: Mapping[int, list[float]]
    ) -> DerivedMeasurementResult | None:
        """Combine the values of every minute into hours."""
        missing: set[int] = set()
        rows: dict[int, MeasurementRow] = {}
        for gap in target.gaps:
            if not target.new_gaps.intersection(gap.missing) and not any(
                hour not in target.rows
                or _differs(target.rows[hour][0], calculated[hour])
                for hour in gap.missing
            ):
                # A closer look shows that the sensor really stood still.
                continue
            missing.update(gap.missing)
            for hour in gap.device_hours:
                values = calculated[hour]
                # The hours around an outage were recorded in part. Only replace them
                # if the meters can do better.
                if values and (hour in gap.missing or len(values) == RECORDS_PER_HOUR):
                    low, high = min(values), max(values)
                    mean = min(max(sum(values) / len(values), low), high)
                    rows[hour] = (mean, low, high)
        available = len(missing & rows.keys())
        if not missing or (
            available == len(missing)
            and all(
                hour in target.rows and _is_same(target.rows[hour], row)
                for hour, row in rows.items()
            )
        ):
            return None
        return DerivedMeasurementResult(
            entity_id=target.entity_id,
            missing=len(missing),
            available=available,
            unit=target.unit,
            rows=dict(sorted(rows.items())),
            dry_run=target.dry_run,
        )

    def repair_energy(self, report: DerivedReport) -> None:
        """Distribute energy over missing hours like the meters' own sensors do.

        The meters' counters were repaired before, and the sum of an hour only
        depends on their readings at its end, so no further data is needed.
        """
        for target in self._energy:
            readings = self._readings.get(target.entity_id, {})
            meters = [self._coordinators[mac] for mac in target.sensor.meters]
            for gap in target.gaps:
                device = {
                    hour: HourData(
                        minutes=RECORDS_PER_HOUR,
                        energy={KWH: (readings[hour] - readings[hour - HOUR]) * 1000},
                    )
                    for hour in gap.device_hours
                    if hour in readings and hour - HOUR in readings
                }
                plan = plan_energy(
                    gap,
                    target.rows,
                    device,
                    KWH,
                    tolerance_percent=min(meter.tolerance for meter in meters),
                    min_tolerance=MIN_TOLERANCE_KWH,
                    signed=self._can_decrease(target.entity_id),
                )
                if plan.status is not Status.NO_DATA and not plan.changed:
                    continue
                report.energy.append(
                    DerivedEnergyResult(
                        target.entity_id,
                        plan,
                        dry_run=target.dry_run,
                        unrepaired=self._find_unrepaired(target, gap),
                    )
                )
                if plan.writable and not target.dry_run:
                    recorder_io.import_energy(self.hass, target.metadata, plan.rows)

    def _can_decrease(self, entity_id: str) -> bool:
        state = self.hass.states.get(entity_id)
        return state is None or state.attributes.get("state_class") == "total"

    def _find_unrepaired(self, target: _Target, gap: Gap) -> list[str]:
        """Return the names of meters that have the whole outage in one hour."""

        def _stood_still(entity_id: str) -> bool:
            rows = self._energy_rows[entity_id]
            before = rows.get(gap.missing[0] - HOUR)
            last = rows.get(gap.missing[-1])
            return before is None or last is None or before.sum == last.sum

        return sorted(
            self._coordinators[mac].name
            for mac in target.sensor.meters - self._results.keys()
            if all(map(_stood_still, self._counters[mac]))
        )

    async def async_verify(self, report: DerivedReport) -> None:
        """Read everything that was written and compare it."""
        energy = [
            result
            for result in report.energy
            if result.plan.writable and not result.dry_run
        ]
        measurements = [
            result
            for result in report.measurements
            if result.rows and not result.dry_run
        ]
        if not energy and not measurements:
            return
        await recorder_io.async_wait_for_commit(self.hass)
        for item in energy:
            plan = item.plan
            sums = (
                await recorder_io.async_get_energy_rows(
                    self.hass, {item.entity_id}, plan.gap.base, plan.gap.anchor + HOUR
                )
            )[item.entity_id]
            expected = {hour: row.sum for hour, row in plan.rows.items()}
            expected[plan.gap.anchor] = plan.final_sum
            item.verified = all(
                hour in sums and abs(sums[hour].sum - value) < SUM_CHECK_KWH
                for hour, value in expected.items()
            )
            if not item.verified:
                _log_mismatch(item.entity_id, expected, sums)
        for result in measurements:
            rows = (
                await recorder_io.async_get_measurement_rows(
                    self.hass,
                    {result.entity_id},
                    min(result.rows),
                    max(result.rows) + HOUR,
                )
            )[result.entity_id]
            result.verified = all(
                hour in rows and _is_same(rows[hour], row)
                for hour, row in result.rows.items()
            )
            if not result.verified:
                _log_mismatch(result.entity_id, result.rows, rows)


def _log_mismatch(entity_id: str, expected: Any, stored: Any) -> None:
    LOGGER.error(
        "Statistics of %s don't match after writing. Expected %s, got %s",
        entity_id,
        expected,
        stored,
    )


def _group_hours(hours: Iterable[int]) -> list[list[int]]:
    """Group hours that directly follow each other."""
    groups: list[list[int]] = []
    for hour in sorted(hours):
        if groups and groups[-1][-1] == hour - HOUR:
            groups[-1].append(hour)
        else:
            groups.append([hour])
    return groups


def _trim(run: Iterable[int], wrong: set[int]) -> set[int]:
    """Return the part of a run between its first and its last wrong hour.

    An outage can follow a quiet night. The hours before it must stay as they are,
    because they hold the last value that is known to be right.
    """
    if not wrong:
        return set()
    return {hour for hour in run if min(wrong) <= hour <= max(wrong)}


def _differs(recorded: float, calculated: Iterable[float]) -> bool:
    """Return True if a sensor should not have been at this one value all the time."""
    return any(
        abs(value - recorded) > MIN_CHANGE * max(abs(value), abs(recorded))
        for value in calculated
        if isfinite(value)
    )


def _is_same(first: MeasurementRow, second: MeasurementRow) -> bool:
    return all(
        isclose(one, other, rel_tol=1e-6, abs_tol=1e-6)
        for one, other in zip(first, second, strict=True)
    )
