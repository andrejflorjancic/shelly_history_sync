"""The result of a sync, as a notification and as action response data."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from homeassistant.util import dt as dt_util

from .const import HOUR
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
            "energy": [
                {
                    "entity_id": result.entity_id,
                    "status": result.plan.status.value,
                    "written": not self.dry_run and result.plan.writable,
                    "verified": result.verified,
                    "from": _iso(result.plan.gap.missing[0]),
                    "to": _iso(result.plan.gap.missing[-1] + HOUR),
                    "missing_hours": len(result.plan.gap.missing),
                    "missing_minutes_on_device": result.plan.missing_minutes,
                    "device_kwh": round(result.plan.device_energy, 3),
                    "database_kwh": round(result.plan.database_energy, 3),
                    "calculated_final_sum": round(result.plan.calculated_sum, 3),
                    "database_final_sum": round(result.plan.final_sum, 3),
                    "unplaced_kwh": round(result.plan.unplaced, 3),
                    "hours": [
                        {"start": _iso(hour), "sum": round(row.sum, 3)}
                        for hour, row in sorted(result.plan.rows.items())
                    ],
                }
                for result in self.energy
            ],
            "measurements": [
                {
                    "entity_id": result.entity_id,
                    "missing_hours": result.missing,
                    "available_hours": result.available,
                    "written": not self.dry_run and result.available > 0,
                }
                for result in self.measurements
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
            verb = "can be filled" if self.dry_run else "filled"
            lines = [
                f"- `{result.entity_id}`: {result.available} of {result.missing} "
                f"missing hours {verb}"
                for result in self.measurements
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
            parts.append("No missing hours were found.")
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
        return "\n\n".join(parts)

    def _energy_by_period(self) -> dict[tuple[int, int], list[EnergyResult]]:
        periods: dict[tuple[int, int], list[EnergyResult]] = {}
        for result in self.energy:
            missing = result.plan.gap.missing
            periods.setdefault((missing[0], missing[-1]), []).append(result)
        return dict(sorted(periods.items()))

    def _energy_line(self, result: EnergyResult) -> str:
        plan = result.plan
        text = STATUS_TEXT[plan.status]
        if not self.dry_run:
            text = STATUS_TEXT_WRITTEN.get(plan.status, text)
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
        if result.verified is False:
            line += "\n  - **The check after writing failed. See the log.**"
        return line
