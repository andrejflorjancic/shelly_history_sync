"""The result of a sync, as a notification and as action response data."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from homeassistant.util import dt as dt_util

from .const import HOUR
from .derived_evaluator import DerivedSensor, GroupFormula
from .planner import EnergyPlan, Status

STATUS_TEXT = {
    Status.OK: "can be repaired",
    Status.PARTIAL: "can be repaired in part",
    Status.NO_DATA: "skipped, the meter has no data for this period",
    Status.MISMATCH: "skipped, the meter and the database do not agree",
}
STATUS_TEXT_WRITTEN = {
    Status.OK: "repaired",
    Status.PARTIAL: "repaired in part",
}


def format_time(timestamp: int) -> str:
    """Format a timestamp in Home Assistant's time zone."""
    return dt_util.as_local(dt_util.utc_from_timestamp(timestamp)).strftime(
        "%Y-%m-%d %H:%M"
    )


def _iso(timestamp: int) -> str:
    return dt_util.as_local(dt_util.utc_from_timestamp(timestamp)).isoformat()


@dataclass(slots=True)
class EnergyResult:
    """One outage of one energy sensor."""

    entity_id: str
    plan: EnergyPlan
    verified: bool | None = None
    """Whether the final sum was unchanged after writing. None if not written."""


@dataclass(slots=True)
class MeasurementResult:
    """Missing hours of one voltage, current or power sensor."""

    entity_id: str
    missing: int
    available: int


@dataclass(slots=True)
class NetResult:
    """Phase-netted energy added to the external statistics, in kWh."""

    hours: int
    first: int | None
    last: int | None
    imported: float
    exported: float


@dataclass(slots=True)
class DerivedEnergyResult(EnergyResult):
    """One outage of an energy sensor that is calculated from meters."""

    dry_run: bool = True
    unrepaired: list[str] = field(default_factory=list)
    """Meters whose own statistics were not repaired yet."""


@dataclass(slots=True)
class DerivedMeasurementResult(MeasurementResult):
    """Missing hours of another sensor that is calculated from meters."""

    unit: str | None = None
    rows: dict[int, tuple[float, float, float]] = field(default_factory=dict)
    """New (mean, min, max) by hour."""
    dry_run: bool = True
    verified: bool | None = None


@dataclass(slots=True)
class DerivedReport:
    """What was found and done for group and template sensors."""

    sensors: list[DerivedSensor] = field(default_factory=list)
    energy: list[DerivedEnergyResult] = field(default_factory=list)
    measurements: list[DerivedMeasurementResult] = field(default_factory=list)
    skipped: dict[str, str] = field(default_factory=dict)
    """Reasons by entity ID. They complete a sentence like "this sensor ..."."""
    constants: dict[str, str] = field(default_factory=dict)
    """Helpers whose current value was used."""
    errors: dict[str, str] = field(default_factory=dict)
    """Errors by the name of the meter."""
    failure: str | None = None
    """Set if nothing could be done at all."""

    @property
    def has_results(self) -> bool:
        """Return True if anything can be repaired, or was."""
        return any(result.plan.writable for result in self.energy) or any(
            result.rows for result in self.measurements
        )

    def as_dict(self) -> dict[str, Any]:
        """Return the report as response data for the action."""
        return {
            "sensors": [
                {
                    "entity_id": sensor.entity_id,
                    "type": (
                        "group"
                        if isinstance(sensor.formula, GroupFormula)
                        else "template"
                    ),
                    "level": sensor.level,
                    "sources": list(sensor.sources),
                }
                for sensor in self.sensors
            ],
            "energy": [
                _energy_dict(result, result.dry_run) | {"unrepaired": result.unrepaired}
                for result in self.energy
            ],
            "measurements": [
                _measurement_dict(result, result.dry_run)
                | {
                    "verified": result.verified,
                    "unit": result.unit,
                    "hours": [
                        {
                            "start": _iso(hour),
                            "mean": round(mean, 3),
                            "min": round(low, 3),
                            "max": round(high, 3),
                        }
                        for hour, (mean, low, high) in sorted(result.rows.items())
                    ],
                }
                for result in self.measurements
            ],
            "skipped": [
                {"entity_id": entity_id, "reason": reason}
                for entity_id, reason in self.skipped.items()
            ],
            "constants": self.constants,
            "errors": [
                {"device": name, "error": error} for name, error in self.errors.items()
            ],
            "failure": self.failure,
        }

    def as_markdown(self) -> str:
        """Return the report as notification text."""
        parts: list[str] = []
        if self.failure:
            parts.append(f"**Calculated sensors were not repaired:** {self.failure}")
        lines = [self._energy_line(result) for result in self.energy]
        lines += [self._measurement_line(result) for result in self.measurements]
        if lines:
            parts.append("**Sensors calculated from meters**\n" + "\n".join(lines))
        if self.constants:
            values = ", ".join(
                f"`{entity_id}` ({value})"
                for entity_id, value in self.constants.items()
            )
            parts.append(
                "The current value of these helpers was used, because their history is "
                f"not known: {values}"
            )
        for name, error in self.errors.items():
            parts.append(f"**No data from {name}:** {error}")
        if self.skipped:
            parts.append(
                "**Not supported**\n"
                + "\n".join(
                    f"- `{entity_id}` {reason}."
                    for entity_id, reason in self.skipped.items()
                )
            )
        return "\n\n".join(parts)

    def _energy_line(self, result: DerivedEnergyResult) -> str:
        plan = result.plan
        text = _status_text(plan.status, result.dry_run)
        missing = plan.gap.missing
        line = (
            f"- `{result.entity_id}`: {format_time(missing[0])} to "
            f"{format_time(missing[-1] + HOUR)} {text}"
            f"\n  - Calculated {plan.device_energy:.3f} kWh, "
            f"database {plan.database_energy:.3f} kWh"
        )
        if result.unrepaired:
            line += (
                f"\n  - Not repaired yet: {', '.join(result.unrepaired)}. Its energy "
                "stays in the first hour after the outage until it is synced as well."
            )
        return line + _check_text(result.verified)

    def _measurement_line(self, result: DerivedMeasurementResult) -> str:
        return _measurement_line(result, result.dry_run) + _check_text(result.verified)


def _status_text(status: Status, dry_run: bool) -> str:
    text = STATUS_TEXT[status]
    return text if dry_run else STATUS_TEXT_WRITTEN.get(status, text)


def _check_text(verified: bool | None) -> str:
    if verified is False:
        return "\n  - **The check after writing failed. See the log.**"
    return ""


def _measurement_line(result: MeasurementResult, dry_run: bool) -> str:
    verb = "can be filled" if dry_run else "filled"
    return (
        f"- `{result.entity_id}`: {result.available} of {result.missing} "
        f"missing hours {verb}"
    )


def _energy_dict(result: EnergyResult, dry_run: bool) -> dict[str, Any]:
    plan = result.plan
    return {
        "entity_id": result.entity_id,
        "status": plan.status.value,
        "written": not dry_run and plan.writable,
        "verified": result.verified,
        "from": _iso(plan.gap.missing[0]),
        "to": _iso(plan.gap.missing[-1] + HOUR),
        "missing_hours": len(plan.gap.missing),
        "missing_minutes_on_device": plan.missing_minutes,
        "device_kwh": round(plan.device_energy, 3),
        "database_kwh": round(plan.database_energy, 3),
        "calculated_final_sum": round(plan.calculated_sum, 3),
        "database_final_sum": round(plan.final_sum, 3),
        "unplaced_kwh": round(plan.unplaced, 3),
        "hours": [
            {"start": _iso(hour), "sum": round(row.sum, 3)}
            for hour, row in sorted(plan.rows.items())
        ],
    }


def _measurement_dict(result: MeasurementResult, dry_run: bool) -> dict[str, Any]:
    return {
        "entity_id": result.entity_id,
        "missing_hours": result.missing,
        "available_hours": result.available,
        "written": not dry_run and result.available > 0,
    }


@dataclass(slots=True)
class SyncReport:
    """Everything a sync found and did."""

    device_name: str
    dry_run: bool
    energy: list[EnergyResult] = field(default_factory=list)
    measurements: list[MeasurementResult] = field(default_factory=list)
    net: NetResult | None = None
    pending: list[str] = field(default_factory=list)
    """Entities whose outage has no complete hour after it yet."""
    no_statistics: list[str] = field(default_factory=list)
    device_history_start: int | None = None
    derived: DerivedReport | None = None
    """Group and template sensors, if they are repaired as well."""

    @property
    def found_gaps(self) -> bool:
        """Return True if any selected entity has missing hours."""
        return bool(self.energy or self.measurements)

    @property
    def repairable_measurements(self) -> bool:
        """Return True if the meter has data for missing voltage, current or power."""
        return any(result.available for result in self.measurements)

    @property
    def wrote_backfill(self) -> bool:
        """Return True if existing entities were changed."""
        return not self.dry_run and (
            any(result.plan.writable for result in self.energy)
            or self.repairable_measurements
        )

    def as_dict(self) -> dict[str, Any]:
        """Return the report as response data for the action."""
        return {
            "device": self.device_name,
            "dry_run": self.dry_run,
            "device_history_start": (
                _iso(self.device_history_start) if self.device_history_start else None
            ),
            "energy": [_energy_dict(result, self.dry_run) for result in self.energy],
            "measurements": [
                _measurement_dict(result, self.dry_run) for result in self.measurements
            ],
            "phase_netting": (
                {
                    "hours": self.net.hours,
                    "from": _iso(self.net.first) if self.net.first else None,
                    "to": _iso(self.net.last + HOUR) if self.net.last else None,
                    "import_kwh": round(self.net.imported, 3),
                    "export_kwh": round(self.net.exported, 3),
                }
                if self.net
                else None
            ),
            "pending": self.pending,
            "no_statistics": self.no_statistics,
            "derived": self.derived.as_dict() if self.derived else None,
        }

    def as_markdown(self) -> str:
        """Return the report as notification text."""
        parts: list[str] = []
        if self.dry_run:
            parts.append("**Dry run: nothing was written to the database.**")

        for (first, last), results in self._energy_by_period().items():
            hours = len(results[0].plan.gap.missing)
            parts.append(
                f"**Outage {format_time(first)} to {format_time(last + HOUR)}** "
                f"({hours} missing {'hour' if hours == 1 else 'hours'})"
            )
            parts.append("\n".join(self._energy_line(result) for result in results))

        if self.measurements:
            lines = [
                _measurement_line(result, self.dry_run) for result in self.measurements
            ]
            parts.append("**Voltage, current and power**\n" + "\n".join(lines))

        if self.net and self.net.hours:
            verb = "would be added" if self.dry_run else "added"
            parts.append(
                f"**Phase-netted energy:** {self.net.hours} hours {verb} "
                f"(import {self.net.imported:.2f} kWh, "
                f"export {self.net.exported:.2f} kWh)"
            )
        if not self.found_gaps and not self.pending:
            repaired = self.derived and self.derived.has_results
            meter = " for the meter itself" if repaired else ""
            parts.append(f"No missing hours were found{meter}.")
        if self.pending:
            parts.append(
                "**Not finished yet:** the last outage can only be repaired once "
                "Home Assistant has recorded a full hour after it. Run the sync "
                "again a few minutes after the next full hour."
            )
        if self.no_statistics:
            entities = ", ".join(f"`{entity}`" for entity in self.no_statistics)
            parts.append(f"**No long-term statistics exist for:** {entities}")
        if self.device_history_start and any(
            result.plan.status in (Status.PARTIAL, Status.NO_DATA)
            for result in self.energy
        ):
            parts.append(
                "The oldest record on the meter is from "
                f"{format_time(self.device_history_start)}."
            )
        if self.derived and (text := self.derived.as_markdown()):
            parts.append(text)
        return "\n\n".join(parts)

    def _energy_by_period(self) -> dict[tuple[int, int], list[EnergyResult]]:
        periods: dict[tuple[int, int], list[EnergyResult]] = {}
        for result in self.energy:
            missing = result.plan.gap.missing
            periods.setdefault((missing[0], missing[-1]), []).append(result)
        return dict(sorted(periods.items()))

    def _energy_line(self, result: EnergyResult) -> str:
        plan = result.plan
        text = _status_text(plan.status, self.dry_run)
        line = f"- `{result.entity_id}`: {text}"
        if plan.status is not Status.NO_DATA:
            line += (
                f"\n  - Meter {plan.device_energy:.3f} kWh, "
                f"database {plan.database_energy:.3f} kWh"
                f"\n  - Final sum: calculated {plan.calculated_sum:.3f}, "
                f"database {plan.final_sum:.3f} "
                f"(difference {plan.calculated_sum - plan.final_sum:+.3f} kWh)"
            )
        if plan.status is Status.PARTIAL:
            line += (
                f"\n  - {plan.unplaced:.3f} kWh could not be assigned to an hour, "
                f"because {plan.missing_minutes} minutes are missing on the meter. "
                "It stays in the first hour after the outage."
            )
        return line + _check_text(result.verified)
