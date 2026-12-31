"""Turn the one-minute records of a Shelly Pro 3EM into hourly values.

This module has no Home Assistant dependencies, so it can be tested on its own.
"""

from __future__ import annotations

from array import array
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from math import nan

HOUR = 3600
RECORDS_PER_HOUR = 60
PHASES = ("a", "b", "c")

_REQUIRED_COLUMNS = frozenset(
    f"{phase}_{name}"
    for phase in PHASES
    for name in (
        "total_act_energy",
        "total_act_ret_energy",
        "min_act_power",
        "max_act_power",
        "min_voltage",
        "max_voltage",
        "avg_voltage",
        "min_current",
        "max_current",
        "avg_current",
    )
)

type Record = tuple[int, dict[str, float]]


class CsvFormatError(ValueError):
    """The meter returned something that is not the expected CSV export."""


def parse_csv(text: str) -> Iterator[Record]:
    """Yield (timestamp, values) for every valid row of an EMData CSV export.

    An empty response is valid: it means there are no records in the period.
    Single damaged rows are skipped and later show up as missing minutes.
    """
    lines = iter(text.splitlines())
    header_line = next((line for line in lines if line.strip()), None)
    if header_line is None:
        return
    header = [column.strip().strip('"') for column in header_line.split(",")]
    if header[0] != "timestamp" or not _REQUIRED_COLUMNS.issubset(header):
        raise CsvFormatError(f"Unexpected CSV header: {header_line[:120]!r}")

    names = header[1:]
    for line in lines:
        cells = line.split(",")
        if len(cells) != len(header):
            continue
        try:
            timestamp = int(cells[0])
            values = {
                name: float(cell)
                for name, cell in zip(names, cells[1:], strict=True)
                if cell.strip()
            }
        except ValueError:
            continue
        if _REQUIRED_COLUMNS.issubset(values):
            yield timestamp, values


@dataclass(slots=True)
class Spread:
    """Mean, minimum and maximum of a measurement."""

    total: float = 0.0
    count: int = 0
    min: float = float("inf")
    max: float = float("-inf")

    def add(self, mean: float, low: float, high: float) -> None:
        """Add one minute."""
        self.total += mean
        self.count += 1
        self.min = min(self.min, low)
        self.max = max(self.max, high)

    @property
    def mean(self) -> float:
        """Return the mean. It is kept inside the range the minutes covered."""
        return min(max(self.total / self.count, self.min), self.max)


@dataclass(slots=True)
class HourData:
    """Everything the meter recorded in one hour, in Wh, W, V and A."""

    minutes: int = 0
    energy: dict[str, float] = field(default_factory=dict)
    measurements: dict[str, Spread] = field(default_factory=dict)
    net_import: float = 0.0
    net_export: float = 0.0
    series: dict[str, array[float]] = field(default_factory=dict)
    """One value per minute of the hour, NaN if missing. Only kept on request."""
    _minute: int | None = field(default=None, repr=False)

    def add(self, values: dict[str, float], keep_minute: int | None = None) -> None:
        """Add a one-minute record, and keep its values if the minute is given."""
        self.minutes += 1
        self._minute = keep_minute
        consumed = returned = current = 0.0
        for phase in PHASES:
            active = values[f"{phase}_total_act_energy"]
            active_returned = values[f"{phase}_total_act_ret_energy"]
            consumed += active
            returned += active_returned
            current += values[f"{phase}_avg_current"]
            self._add_energy(f"{phase}_total_act_energy", active)
            self._add_energy(f"{phase}_total_act_ret_energy", active_returned)

            # There is no average power in the export, but the energy of one
            # minute times 60 is exactly that.
            self._add_measurement(
                f"{phase}_act_power",
                (active - active_returned) * RECORDS_PER_HOUR,
                values[f"{phase}_min_act_power"],
                values[f"{phase}_max_act_power"],
            )
            for name in ("voltage", "current"):
                self._add_measurement(
                    f"{phase}_{name}",
                    values[f"{phase}_avg_{name}"],
                    values[f"{phase}_min_{name}"],
                    values[f"{phase}_max_{name}"],
                )
        if "n_avg_current" in values:
            neutral = values["n_avg_current"]
            self._add_measurement(
                "n_current",
                neutral,
                values.get("n_min_current", neutral),
                values.get("n_max_current", neutral),
            )

        # The phases do not peak at the same moment, so adding up their minimums
        # and maximums would be wrong. Use the one-minute averages instead.
        net = consumed - returned
        power = net * RECORDS_PER_HOUR
        self._add_measurement("total_act_power", power, power, power)
        self._add_measurement("total_current", current, current, current)
        self._add_energy("total_act", consumed)
        self._add_energy("total_act_ret", returned)

        if net >= 0:
            self.net_import += net
        else:
            self.net_export -= net

    def _add_energy(self, name: str, value: float) -> None:
        self.energy[name] = self.energy.get(name, 0.0) + value
        self._keep(name, value)

    def _add_measurement(self, name: str, mean: float, low: float, high: float) -> None:
        self.measurements.setdefault(name, Spread()).add(mean, low, high)
        self._keep(name, mean)

    def _keep(self, name: str, value: float) -> None:
        if self._minute is None:
            return
        if name not in self.series:
            self.series[name] = array("d", [nan]) * RECORDS_PER_HOUR
        self.series[name][self._minute] = value


def aggregate(
    hours: dict[int, HourData], records: Iterable[Record], keep_minutes: bool = False
) -> None:
    """Add records to the hour (in UTC) they belong to."""
    for timestamp, values in records:
        hour = timestamp - timestamp % HOUR
        if hour not in hours:
            hours[hour] = HourData()
        hours[hour].add(values, (timestamp - hour) // 60 if keep_minutes else None)
