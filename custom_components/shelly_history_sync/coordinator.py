"""Find missing statistics of a Shelly Pro 3EM and fill them from the meter."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_HOST,
    CONF_PASSWORD,
    CONF_PORT,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import (
    CALLBACK_TYPE,
    CoreState,
    Event,
    EventStateChangedData,
    HomeAssistant,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import (
    async_call_later,
    async_track_point_in_utc_time,
    async_track_state_change_event,
    async_track_time_change,
)
from homeassistant.helpers.start import async_at_started
from homeassistant.util import dt as dt_util

from . import recorder_io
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
    ENERGY_SENSORS,
    HOUR,
    LOGGER,
    MAX_AUTO_RETRIES,
    MAX_CLOCK_DRIFT_SECONDS,
    MAX_LOOKBACK_DAYS,
    MEASUREMENT_SENSORS,
    MIN_RECOVERY_SECONDS,
    MIN_TOLERANCE_KWH,
    NATIVE_UNITS,
    SETTLE_MINUTES,
    SHELLY_DOMAIN,
)
from .derived_sync import DATA_DERIVED, MeterResult
from .meter_data import RECORDS_PER_HOUR, HourData
from .planner import (
    EnergyRow,
    Gap,
    find_frozen_hours,
    find_gaps,
    plan_energy,
)
from .report import EnergyResult, MeasurementResult, NetResult, SyncReport
from .shelly_client import (
    HTTPS_PORT,
    ShellyAuthError,
    ShellyClient,
    ShellyConnectionError,
    ShellyDataError,
    ShellyError,
)

type HistorySyncConfigEntry = ConfigEntry[HistorySyncCoordinator]

# How far back to look for the start of an outage that is longer than the
# configured period.
LONG_OUTAGE_DAYS = 400
SUM_CHECK_KWH = 0.001


@callback
def async_get_shelly_entry(hass: HomeAssistant, mac: str) -> ConfigEntry | None:
    """Return the config entry of the official Shelly integration for a meter."""
    return next(
        (
            entry
            for entry in hass.config_entries.async_entries(SHELLY_DOMAIN)
            if entry.unique_id == mac
        ),
        None,
    )


@callback
def async_get_sensors(hass: HomeAssistant, mac: str) -> dict[str, str]:
    """Return the enabled Shelly entities that can be filled, by sensor key."""
    if (shelly_entry := async_get_shelly_entry(hass, mac)) is None:
        return {}
    entities = {
        entity.unique_id: entity.entity_id
        for entity in er.async_entries_for_config_entry(
            er.async_get(hass), shelly_entry.entry_id
        )
        if entity.domain == "sensor" and not entity.disabled_by
    }
    return {
        key: entities[f"{mac}-{key}"]
        for key in (*ENERGY_SENSORS, *MEASUREMENT_SENSORS)
        if f"{mac}-{key}" in entities
    }


@callback
def async_create_client(
    hass: HomeAssistant, mac: str, password: str | None
) -> ShellyClient:
    """Create a client. The address is always taken from the Shelly integration."""
    if (shelly_entry := async_get_shelly_entry(hass, mac)) is None:
        raise ShellyConnectionError("The meter is not set up in the Shelly integration")
    port = shelly_entry.data.get(CONF_PORT, 80)
    return ShellyClient(
        # Shelly devices use self-signed certificates.
        async_get_clientsession(hass, verify_ssl=port != HTTPS_PORT),
        shelly_entry.data[CONF_HOST],
        port,
        password,
    )


@dataclass(slots=True)
class _Work[RowT]:
    """The outages of one entity."""

    entity_id: str
    name: str
    rows: dict[int, RowT]
    gaps: list[Gap]


class HistorySyncCoordinator:
    """Run syncs for one meter."""

    def __init__(self, hass: HomeAssistant, entry: HistorySyncConfigEntry) -> None:
        """Initialize the coordinator."""
        self.hass = hass
        self.entry = entry
        self.mac: str = entry.data[CONF_MAC]
        self._lock = asyncio.Lock()
        self._retries = 0
        self._cancel_timer: CALLBACK_TYPE | None = None
        self._net_failed = False

    @property
    def dry_run(self) -> bool:
        """Return True if nothing may be written."""
        return self.entry.options.get(CONF_DRY_RUN, DEFAULT_DRY_RUN)

    @property
    def phase_netting(self) -> bool:
        """Return True if phase-netted energy is enabled."""
        return self.entry.options.get(CONF_PHASE_NETTING, DEFAULT_PHASE_NETTING)

    @property
    def sync_derived(self) -> bool:
        """Return True if sensors that are calculated from this meter are repaired."""
        return self.entry.options.get(CONF_SYNC_DERIVED, DEFAULT_SYNC_DERIVED)

    @property
    def lookback_days(self) -> int:
        """Return the number of days to check."""
        return self.entry.options.get(CONF_LOOKBACK_DAYS, DEFAULT_LOOKBACK_DAYS)

    @property
    def tolerance(self) -> int:
        """Return the allowed difference in percent."""
        return self.entry.options.get(CONF_TOLERANCE, DEFAULT_TOLERANCE)

    @property
    def name(self) -> str:
        """Return the name of the meter."""
        return self.entry.title

    @property
    def is_syncing(self) -> bool:
        """Return True while a sync is running."""
        return self._lock.locked()

    # Used for sensors that are calculated from this meter

    @callback
    def async_get_sources(self) -> dict[str, str]:
        """Return the enabled entities by the name of the value in the records."""
        names = ENERGY_SENSORS | MEASUREMENT_SENSORS
        return {
            names[key]: entity_id
            for key, entity_id in async_get_sensors(self.hass, self.mac).items()
        }

    @callback
    def async_get_selected(self) -> set[str]:
        """Return the entities that are selected for repair."""
        sensors = async_get_sensors(self.hass, self.mac)
        return {
            sensors[key]
            for key in self.entry.options.get(CONF_SENSORS, [])
            if key in sensors
        }

    @callback
    def async_get_excluded(self) -> set[str]:
        """Return the calculated sensors that must not be changed."""
        registry = er.async_get(self.hass)
        return {
            entity_id
            for item in self.entry.options.get(CONF_EXCLUDE_DERIVED, [])
            if (entity_id := er.async_resolve_entity_id(registry, item))
        }

    async def async_get_minutes(self, needed: set[int]) -> dict[int, HourData]:
        """Download hours together with the values of every minute."""
        report = SyncReport(device_name=self.name, dry_run=True)
        try:
            client = await self._async_connect(report)
            return await self._async_download(client, needed, report, keep_minutes=True)
        except ShellyAuthError:
            self.entry.async_start_reauth(self.hass)
            raise

    # Scheduling

    @callback
    def async_start(self) -> None:
        """Schedule automatic work."""
        # Only after a real start. Reloading the entry, for example after changing
        # an option, is not an outage.
        if (
            self.entry.options.get(CONF_AUTO_SYNC, DEFAULT_AUTO_SYNC)
            and self.hass.state is not CoreState.running
        ):
            self.entry.async_on_unload(
                async_at_started(self.hass, self._async_schedule_first_run)
            )
        if self.entry.options.get(CONF_AUTO_SYNC, DEFAULT_AUTO_SYNC):
            self.entry.async_on_unload(
                async_track_state_change_event(
                    self.hass,
                    async_get_sensors(self.hass, self.mac).values(),
                    self._async_state_changed,
                )
            )
        if self.phase_netting and not self.dry_run:
            self.entry.async_on_unload(
                async_track_time_change(
                    self.hass,
                    self._async_background(self._async_update_net_statistics),
                    minute=SETTLE_MINUTES + 2,
                    second=30,
                )
            )
        self.entry.async_on_unload(self._async_cancel_timer)

    @callback
    def _async_background(self, target: Callable) -> Callable[..., None]:
        """Return a callback that runs target in a task that ends with the entry."""

        @callback
        def _run(*_: object) -> None:
            self.entry.async_create_background_task(
                self.hass, target(), f"{DOMAIN} {target.__name__}"
            )

        return _run

    @callback
    def _async_cancel_timer(self) -> None:
        if self._cancel_timer:
            self._cancel_timer()
            self._cancel_timer = None

    @callback
    def _async_state_changed(self, event: Event[EventStateChangedData]) -> None:
        """Sync if the meter is back after it was away for at least an hour."""
        old, new = event.data["old_state"], event.data["new_state"]
        if (
            old is None
            or new is None
            or old.state != STATE_UNAVAILABLE
            or new.state in (STATE_UNAVAILABLE, STATE_UNKNOWN)
            or (new.last_changed - old.last_changed).total_seconds()
            < MIN_RECOVERY_SECONDS
        ):
            return
        # All entities come back at the same time. The last one starts the timer.
        self._retries = 0
        self._async_cancel_timer()
        self._async_schedule_first_run(self.hass)

    @callback
    def _async_schedule_first_run(self, _: HomeAssistant) -> None:
        delay = self.entry.options.get(CONF_STARTUP_DELAY, DEFAULT_STARTUP_DELAY)
        LOGGER.debug("Automatic sync in %s minutes", delay)
        self._cancel_timer = async_call_later(
            self.hass, delay * 60, self._async_background(self._async_auto_sync)
        )

    @callback
    def _async_schedule_retry(self) -> None:
        """Try again shortly after the next full hour."""
        if self._retries >= MAX_AUTO_RETRIES:
            LOGGER.warning("Giving up on the automatic sync of %s", self.entry.title)
            return
        self._retries += 1
        next_hour = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        self._async_cancel_timer()
        self._cancel_timer = async_track_point_in_utc_time(
            self.hass,
            self._async_background(self._async_auto_sync),
            next_hour + timedelta(hours=1, minutes=SETTLE_MINUTES),
        )

    async def _async_auto_sync(self) -> None:
        """Sync without a user waiting for it."""
        self._cancel_timer = None
        try:
            report = await self.async_sync(notify=False, derived=False)
        except ShellyAuthError:
            return
        except (ShellyConnectionError, SyncInProgressError) as err:
            LOGGER.warning("Automatic sync postponed: %s", err)
            self._async_schedule_retry()
            return
        except (ShellyError, HomeAssistantError, TimeoutError) as err:
            LOGGER.error("Automatic sync failed: %s", err)
            self._async_notify(f"The automatic sync failed: {err}")
            return
        if report.energy or report.repairable_measurements:
            self._async_notify(report.as_markdown())
        if report.pending:
            self._async_schedule_retry()
        if self.sync_derived:
            self.hass.data[DATA_DERIVED].async_schedule()

    # Syncing

    async def async_sync(
        self, *, dry_run: bool | None = None, notify: bool = True, derived: bool = True
    ) -> SyncReport:
        """Find and repair missing statistics.

        Sensors that are calculated from the meter are included, unless the caller
        takes care of them after syncing other meters.
        """
        if self._lock.locked():
            raise SyncInProgressError("A sync is already running")
        async with self._lock:
            try:
                report = await self._async_sync(
                    self.dry_run if dry_run is None else dry_run
                )
            except ShellyAuthError:
                self.entry.async_start_reauth(self.hass)
                raise
        if derived and self.sync_derived:
            report.derived = await self.hass.data[DATA_DERIVED].async_run(
                dry_run=dry_run, mac=self.mac
            )
        LOGGER.debug("Sync finished: %s", report)
        if notify:
            self._async_notify(report.as_markdown())
        return report

    @callback
    def _async_notify(self, message: str) -> None:
        """Show a notification that replaces the last one of this meter."""
        persistent_notification.async_create(
            self.hass,
            message,
            title=f"Shelly History Sync: {self.entry.title}",
            notification_id=f"{DOMAIN}_{self.entry.entry_id}",
        )

    async def _async_sync(self, dry_run: bool) -> SyncReport:
        report = SyncReport(device_name=self.entry.title, dry_run=dry_run)
        energy, measurements, metadata = await self._async_find_work(report)

        # Everything the meter has to be asked for, so that sensors with the same
        # outage share one download.
        needed: set[int] = set()
        for work in (*energy, *measurements):
            for gap in work.gaps:
                needed.update(gap.device_hours)

        client: ShellyClient | None = None
        if needed or self.phase_netting:
            client = await self._async_connect(report)

        hours: dict[int, HourData] = {}
        if needed and client:
            hours = await self._async_download(
                client, needed, report, keep_minutes=self.sync_derived
            )
            await self._async_repair_energy(report, energy, metadata, hours)
            self._repair_measurements(report, measurements, metadata, hours)
            if report.wrote_backfill:
                await recorder_io.async_wait_for_commit(self.hass)
                await self._async_verify(report)
        if self.sync_derived:
            self.hass.data[DATA_DERIVED].async_add_result(
                self.mac,
                MeterResult(
                    gaps={
                        work.entity_id: {
                            hour for gap in work.gaps for hour in gap.missing
                        }
                        for work in (*energy, *measurements)
                    },
                    energy=_get_new_sums(report),
                    hours=hours,
                ),
            )

        if self.phase_netting and client:
            report.net = await self._async_add_net_statistics(client, report)
        return report

    async def _async_connect(self, report: SyncReport) -> ShellyClient:
        """Return a client for a meter that is online and knows the time."""
        client = async_create_client(
            self.hass, self.mac, self.entry.data.get(CONF_PASSWORD)
        )
        device_time = await client.async_get_time()
        now = dt_util.utcnow().timestamp()
        if device_time is None or abs(device_time - now) > MAX_CLOCK_DRIFT_SECONDS:
            raise ShellyDataError(
                "The clock of the meter is not set or differs from Home Assistant's "
                f"by more than {MAX_CLOCK_DRIFT_SECONDS} seconds, so its records "
                "can't be assigned to the right hours. Check its NTP server"
            )
        report.device_history_start = await client.async_get_first_record()
        return client

    async def _async_find_work(
        self, report: SyncReport
    ) -> tuple[
        list[_Work[EnergyRow]],
        list[_Work[recorder_io.MeasurementRow]],
        dict[str, Any],
    ]:
        """Find the outages of all selected entities."""
        sensors = async_get_sensors(self.hass, self.mac)
        metadata = await recorder_io.async_get_metadata(
            self.hass, set(sensors.values())
        )
        selected = {
            key: sensors[key]
            for key in self.entry.options.get(CONF_SENSORS, [])
            if key in sensors
        }
        report.no_statistics = sorted(set(selected.values()) - set(metadata))

        # Entities that are not selected are read as well, because all of them
        # together show best when Home Assistant only repeated old values.
        sensors = {key: name for key, name in sensors.items() if name in metadata}
        energy_ids = {name for key, name in sensors.items() if key in ENERGY_SENSORS}
        other_ids = set(sensors.values()) - energy_ids

        now = int(dt_util.utcnow().timestamp())
        end = now // HOUR * HOUR
        start = read_from = end - self.lookback_days * 24 * HOUR
        while True:
            energy_rows = await recorder_io.async_get_energy_rows(
                self.hass, energy_ids, read_from, end
            )
            other_rows = await recorder_io.async_get_measurement_rows(
                self.hass, other_ids, read_from, end
            )
            frozen = find_frozen_hours(
                energy_rows.values(),
                (
                    {hour: (low, high) for hour, (_, low, high) in rows.items()}
                    for rows in other_rows.values()
                ),
            )
            if read_from < start or (
                start not in frozen
                and all(start in rows for rows in energy_rows.values())
                and all(start in rows for rows in other_rows.values())
            ):
                break
            # An outage may have started before the period. Look further back.
            read_from -= LONG_OUTAGE_DAYS * 24 * HOUR

        # The hour that just ended may not have been compiled yet.
        last_complete = (now - SETTLE_MINUTES * 60) // HOUR * HOUR - HOUR

        def _work[RowT](
            supported: dict[str, str], all_rows: dict[str, dict[int, RowT]]
        ) -> list[_Work[RowT]]:
            result = []
            for key, name in supported.items():
                if key not in selected or key not in sensors:
                    continue
                rows = all_rows[sensors[key]]
                recorded = rows.keys() - frozen
                if max(recorded, default=0) < last_complete:
                    report.pending.append(sensors[key])
                gaps = [gap for gap in find_gaps(recorded) if gap.anchor >= start]
                result.append(_Work(sensors[key], name, rows, gaps))
            return result

        energy = _work(ENERGY_SENSORS, energy_rows)
        measurements = _work(MEASUREMENT_SENSORS, other_rows)
        report.pending.sort()
        return energy, measurements, metadata

    async def _async_download(
        self,
        client: ShellyClient,
        needed: set[int],
        report: SyncReport,
        keep_minutes: bool = False,
    ) -> dict[int, HourData]:
        """Download the needed hours, skipping what the meter can't have."""
        first = report.device_history_start
        if first is None:
            return {}
        first -= first % HOUR
        hours: dict[int, HourData] = {}
        wanted = sorted(hour for hour in needed if hour >= first)
        while wanted:
            start = end = wanted.pop(0)
            while wanted and wanted[0] == end + HOUR:
                end = wanted.pop(0)
            hours.update(await client.async_get_hours(start, end + HOUR, keep_minutes))
        return hours

    async def _async_repair_energy(
        self,
        report: SyncReport,
        energy: list[_Work[EnergyRow]],
        metadata: dict[str, Any],
        hours: dict[int, HourData],
    ) -> None:
        for work in energy:
            for gap in work.gaps:
                plan = plan_energy(
                    gap,
                    work.rows,
                    hours,
                    work.name,
                    tolerance_percent=self.tolerance,
                    min_tolerance=MIN_TOLERANCE_KWH,
                )
                if not plan.changed and plan.unplaced < MIN_TOLERANCE_KWH:
                    # Nothing was used, or this was repaired before.
                    continue
                report.energy.append(EnergyResult(work.entity_id, plan))
                if plan.writable and not report.dry_run:
                    recorder_io.import_energy(
                        self.hass, metadata[work.entity_id], plan.rows
                    )

    def _repair_measurements(
        self,
        report: SyncReport,
        measurements: list[_Work[recorder_io.MeasurementRow]],
        metadata: dict[str, Any],
        hours: dict[int, HourData],
    ) -> None:
        for work in measurements:
            rows: dict[int, recorder_io.MeasurementRow] = {}
            missing = {hour for gap in work.gaps for hour in gap.missing}
            for hour in sorted(
                {hour for gap in work.gaps for hour in gap.device_hours}
            ):
                if (data := hours.get(hour)) is None:
                    continue
                # The hours around the outage are only recorded in part. Replace
                # them if the meter can do better.
                if hour not in missing and data.minutes < RECORDS_PER_HOUR:
                    continue
                if spread := data.measurements.get(work.name):
                    rows[hour] = (spread.mean, spread.min, spread.max)
            if not missing:
                continue
            report.measurements.append(
                MeasurementResult(
                    work.entity_id, len(missing), len(missing & rows.keys())
                )
            )
            if rows and not report.dry_run:
                recorder_io.import_measurements(
                    self.hass,
                    metadata[work.entity_id],
                    NATIVE_UNITS[work.name],
                    rows,
                )

    async def _async_verify(self, report: SyncReport) -> None:
        """Read the repaired hours back and compare them with the plan."""
        for result in report.energy:
            plan = result.plan
            if not plan.writable:
                continue
            stored = (
                await recorder_io.async_get_energy_rows(
                    self.hass,
                    {result.entity_id},
                    plan.gap.base,
                    plan.gap.anchor + HOUR,
                )
            )[result.entity_id]
            expected = {hour: row.sum for hour, row in plan.rows.items()}
            expected[plan.gap.anchor] = plan.final_sum
            result.verified = all(
                hour in stored and abs(stored[hour].sum - value) < SUM_CHECK_KWH
                for hour, value in expected.items()
            )
            if not result.verified:
                LOGGER.error(
                    "Statistics of %s don't match after writing. Expected %s, got %s",
                    result.entity_id,
                    expected,
                    stored,
                )

    # Phase netting

    async def _async_update_net_statistics(self) -> None:
        """Add the last hour to the phase-netted statistics."""
        if self._lock.locked():
            return
        async with self._lock:
            report = SyncReport(device_name=self.entry.title, dry_run=False)
            try:
                client = await self._async_connect(report)
                await self._async_add_net_statistics(client, report)
            except ShellyAuthError:
                self.entry.async_start_reauth(self.hass)
            except (ShellyError, HomeAssistantError, TimeoutError) as err:
                # The next run catches up, so one message is enough.
                if not self._net_failed:
                    LOGGER.warning("Phase-netted energy was not updated: %s", err)
                self._net_failed = True
            else:
                self._net_failed = False

    async def _async_add_net_statistics(
        self, client: ShellyClient, report: SyncReport
    ) -> NetResult:
        """Continue the phase-netted statistics up to the last complete hour."""
        now = int(dt_util.utcnow().timestamp())
        end = (now - SETTLE_MINUTES * 60) // HOUR * HOUR
        last = await recorder_io.async_get_last_net_sums(self.hass, self.mac)
        if last:
            start, import_sum, export_sum = last
            start += HOUR
        else:
            start = end - self.lookback_days * 24 * HOUR
            import_sum = export_sum = 0.0

        result = NetResult(0, None, None, 0.0, 0.0)
        first = report.device_history_start
        if first is None:
            return result
        start = max(start, first - first % HOUR, end - MAX_LOOKBACK_DAYS * 24 * HOUR)
        rows: dict[int, tuple[float, float, float, float]] = {}
        for hour, data in sorted((await client.async_get_hours(start, end)).items()):
            imported = data.net_import / 1000
            exported = data.net_export / 1000
            import_sum += imported
            export_sum += exported
            result.imported += imported
            result.exported += exported
            rows[hour] = (imported, import_sum, exported, export_sum)
        if rows:
            result.hours = len(rows)
            result.first, result.last = min(rows), max(rows)
            if not report.dry_run:
                recorder_io.add_net_statistics(
                    self.hass, self.mac, self.entry.title, rows
                )
                await recorder_io.async_wait_for_commit(self.hass)
        return result


def _get_new_sums(report: SyncReport) -> dict[str, dict[int, EnergyRow]]:
    """Return all new sums by entity ID, also if they were not written."""
    sums: dict[str, dict[int, EnergyRow]] = {}
    for result in report.energy:
        if result.plan.writable:
            sums.setdefault(result.entity_id, {}).update(result.plan.rows)
    return sums


class SyncInProgressError(HomeAssistantError):
    """A sync is already running."""
