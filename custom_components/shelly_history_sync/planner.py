"""Find outages in hourly statistics and work out how to repair them.

This module has no Home Assistant dependencies and never writes anything. Hours
are identified by the UTC timestamp of their start.

How an outage looks in the statistics of an energy sensor (sums in kWh):

    hour    08    09    10    11    12    13    14
    sum     5.0   5.6   5.6   5.6   5.6   9.8   10.1
                  (1)   (3)               (2)

(1) Home Assistant stopped at some point in this hour, so its sum is too low.
(2) The first hour after the restart. Its sum is correct, because the meter kept
    counting, but the energy of the whole outage is booked in this single hour.

(3) When Home Assistant starts, it goes through the hours it missed and repeats the
    last known value in every one of them. If it didn't get around to that, or if
    only the meter was offline, there is nothing at all in these hours. Both count
    as missing here.

The sums at 08:00 and 13:00 are therefore fixed points. The repair calculates new
sums for 09:00 to 12:00 between them and leaves everything from 13:00 on alone,
which is why later days can't be affected.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum

from .meter_data import HOUR, RECORDS_PER_HOUR, HourData

# Sums closer than this are the same.
NO_CHANGE_KWH = 0.001


class Status(StrEnum):
    """Outcome for one outage of one energy sensor."""

    OK = "ok"
    PARTIAL = "partial"
    NO_DATA = "no_data"
    MISMATCH = "mismatch"


@dataclass(frozen=True, slots=True)
class EnergyRow:
    """Hourly statistics of an energy sensor."""

    sum: float
    state: float | None


@dataclass(frozen=True, slots=True)
class Gap:
    """One outage, or several with only a single recorded hour in between."""

    base: int
    """Last hour that is certainly complete."""
    anchor: int
    """First hour after the outage."""
    missing: tuple[int, ...]
    """Hours without real statistics."""

    @property
    def rewrite(self) -> range:
        """Hours that get a new sum."""
        return range(self.base + HOUR, self.anchor, HOUR)

    @property
    def device_hours(self) -> range:
        """Hours the meter's records are needed for."""
        return range(self.base + HOUR, self.anchor + HOUR, HOUR)


@dataclass(slots=True)
class EnergyPlan:
    """Repair of one outage of one energy sensor. All energies in kWh."""

    gap: Gap
    status: Status
    base_sum: float
    final_sum: float
    """Sum in the database after the outage. It is never changed."""
    device_energy: float
    missing_minutes: int
    rows: dict[int, EnergyRow] = field(default_factory=dict)
    unplaced: float = 0.0
    """Energy that stays in the first hour after the outage."""

    @property
    def database_energy(self) -> float:
        """Energy between the two fixed points according to the database."""
        return self.final_sum - self.base_sum

    @property
    def calculated_sum(self) -> float:
        """Final sum according to the meter's records."""
        return self.base_sum + self.device_energy

    changed: bool = True
    """False if the database already has these sums."""

    @property
    def writable(self) -> bool:
        """Return True if there is something safe to write."""
        return bool(self.rows) and self.status in (Status.OK, Status.PARTIAL)


def find_missing_runs(present: Collection[int]) -> list[tuple[int, int]]:
    """Return (first, last) of every run of missing hours between recorded hours.

    Hours after the last recorded one are not reported: Home Assistant may still
    be about to write them, and it can't handle finding them already there.
    """
    hours = sorted(present)
    return [
        (previous + HOUR, following - HOUR)
        for previous, following in zip(hours, hours[1:], strict=False)
        if following - previous > HOUR
    ]


def find_frozen_hours(
    sums: Iterable[Mapping[int, EnergyRow]],
    ranges: Iterable[Mapping[int, tuple[float, float]]],
) -> set[int]:
    """Return the hours in which nothing about the meter changed.

    `sums` are its energy sensors and `ranges` the (min, max) of its other sensors.
    A single sensor can stand still for hours, for example solar export at night, but
    if all of them do, voltage and power included, the values were just repeated.
    """
    changed: set[int] = set()
    unchanged: set[int] = set()
    for rows in sums:
        previous = None
        for hour in sorted(rows):
            if previous is not None:
                same = rows[hour].sum == rows[previous].sum
                (unchanged if same else changed).add(hour)
            previous = hour
    for hours in ranges:
        for hour, (low, high) in hours.items():
            (unchanged if low == high else changed).add(hour)
    return unchanged - changed


def find_gaps(present: Collection[int]) -> list[Gap]:
    """Group missing hours into outages that can be repaired independently."""
    hours = set(present)
    grouped: list[list[tuple[int, int]]] = []
    for run in find_missing_runs(hours):
        # A single recorded hour between two runs is cut off on both sides, so
        # neither its start nor its end is a fixed point.
        if grouped and run[0] - grouped[-1][-1][1] == 2 * HOUR:
            grouped[-1].append(run)
        else:
            grouped.append([run])

    gaps = []
    for runs in grouped:
        last_recorded = runs[0][0] - HOUR
        base = last_recorded - HOUR
        if base not in hours:
            # The statistics start with this hour. There is nothing before it to
            # hold on to, so its own sum has to do.
            base = last_recorded
        gaps.append(
            Gap(
                base=base,
                anchor=runs[-1][1] + HOUR,
                missing=tuple(
                    hour
                    for first, last in runs
                    for hour in range(first, last + HOUR, HOUR)
                ),
            )
        )
    return gaps


def plan_energy(
    gap: Gap,
    recorded: Mapping[int, EnergyRow],
    device: Mapping[int, HourData],
    name: str,
    *,
    tolerance_percent: float,
    min_tolerance: float,
    signed: bool = False,
) -> EnergyPlan:
    """Work out the new sums for one outage. `recorded` must be in kWh.

    A meter's counters only go up. Set `signed` for a total that may also go down,
    for example import minus export.
    """
    base = recorded[gap.base]
    anchor = recorded[gap.anchor]
    energy = {
        hour: device[hour].energy.get(name, 0.0) / 1000 if hour in device else 0.0
        for hour in gap.device_hours
    }
    minutes = sum(
        min(device[hour].minutes, RECORDS_PER_HOUR)
        for hour in gap.device_hours
        if hour in device
    )
    plan = EnergyPlan(
        gap=gap,
        status=Status.OK,
        base_sum=base.sum,
        final_sum=anchor.sum,
        device_energy=sum(energy.values()),
        missing_minutes=len(gap.device_hours) * RECORDS_PER_HOUR - minutes,
    )
    if minutes == 0:
        plan.status = Status.NO_DATA
        return plan

    difference = plan.database_energy - plan.device_energy
    volume = sum(abs(value) for value in energy.values())
    allowed = max(
        min_tolerance,
        tolerance_percent / 100 * max(abs(plan.database_energy), volume),
    )
    correction = 0.0
    if (plan.database_energy < 0 and not signed) or difference < -allowed:
        plan.status = Status.MISMATCH
        return plan
    if difference > allowed:
        if not plan.missing_minutes:
            plan.status = Status.MISMATCH
            return plan
        # The meter no longer has all records. Place what is known and leave the
        # rest where Home Assistant put it rather than inventing a distribution.
        plan.status = Status.PARTIAL
    elif volume > 0:
        # Home Assistant trails the meter by up to a minute, so the totals never
        # match exactly. Spread that small rest so that the final sum stays put.
        correction = difference / volume

    # The state is the meter reading. It moves in step with the sum unless the
    # meter was reset.
    state_offset = None
    if (
        base.state is not None
        and anchor.state is not None
        and abs((anchor.state - base.state) - plan.database_energy) <= allowed
    ):
        state_offset = base.state - base.sum

    total = base.sum
    for hour in gap.rewrite:
        total += energy[hour] + correction * abs(energy[hour])
        existing = recorded.get(hour)
        if not signed:
            if existing is not None:
                # Whatever was recorded before Home Assistant stopped did happen.
                total = max(total, existing.sum)
            total = min(total, anchor.sum)
        if state_offset is not None:
            state = total + state_offset
        else:
            state = existing.state if existing is not None else None
        plan.rows[hour] = EnergyRow(sum=total, state=state)
    plan.changed = any(
        hour not in recorded or abs(recorded[hour].sum - row.sum) > NO_CHANGE_KWH
        for hour, row in plan.rows.items()
    )
    if plan.status is Status.PARTIAL:
        plan.unplaced = max(0.0, anchor.sum - total - energy[gap.anchor])
    return plan
