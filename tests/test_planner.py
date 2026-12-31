"""Tests for the parts without Home Assistant."""

from __future__ import annotations

from math import isnan

import pytest

from custom_components.shelly_history_sync.meter_data import (
    CsvFormatError,
    HourData,
    aggregate,
    parse_csv,
)
from custom_components.shelly_history_sync.planner import (
    EnergyRow,
    Gap,
    Status,
    find_frozen_hours,
    find_gaps,
    plan_energy,
)

from .fake_meter import COLUMNS, FakeMeter

H = 3600


def _hours(**kwh: float) -> dict[int, HourData]:
    """Return full hours, for example h3=1.5."""
    return {
        int(key[1:]) * H: HourData(minutes=60, energy={"total_act": value * 1000})
        for key, value in kwh.items()
    }


def _rows(**sums: float) -> dict[int, EnergyRow]:
    """Return rows whose meter reading is 100 kWh above the sum."""
    return {
        int(key[1:]) * H: EnergyRow(value, value + 100) for key, value in sums.items()
    }


def _plan(rows, device, tolerance=5, signed=False):
    (gap,) = find_gaps(rows)
    return plan_energy(
        gap,
        rows,
        device,
        "total_act",
        tolerance_percent=tolerance,
        min_tolerance=0.1,
        signed=signed,
    )


def test_no_gap() -> None:
    """Complete hours, and hours that are not compiled yet, are not a gap."""
    assert find_gaps([]) == []
    assert find_gaps([H]) == []
    assert find_gaps([H, 2 * H, 3 * H]) == []


def test_gap_fixed_points() -> None:
    """The last complete hour and the first hour afterwards are fixed."""
    (gap,) = find_gaps([1 * H, 2 * H, 3 * H, 7 * H, 8 * H])
    assert gap == Gap(base=2 * H, anchor=7 * H, missing=(4 * H, 5 * H, 6 * H))
    assert list(gap.rewrite) == [3 * H, 4 * H, 5 * H, 6 * H]


def test_frozen_hours() -> None:
    """Hours only count as frozen if every sensor stood still."""
    used = _rows(h1=1, h2=2, h3=2, h4=2, h5=5)
    returned = _rows(h1=0, h2=0, h3=0, h4=0, h5=0)
    voltage = {
        1 * H: (229, 231),
        2 * H: (229, 230),
        3 * H: (230, 230),
        4 * H: (229, 230),
    }
    assert find_frozen_hours([used, returned], []) == {3 * H, 4 * H}
    assert find_frozen_hours([used, returned], [voltage]) == {3 * H}
    assert find_frozen_hours([], []) == set()


def test_isolated_hour_joins_two_outages() -> None:
    """An hour between two outages is not a fixed point."""
    (gap,) = find_gaps([1 * H, 2 * H, 5 * H, 8 * H, 9 * H])
    assert gap.base == 1 * H
    assert gap.anchor == 8 * H
    assert gap.missing == (3 * H, 4 * H, 6 * H, 7 * H)

    # With two hours in between they are independent.
    first, second = find_gaps([1 * H, 2 * H, 5 * H, 6 * H, 8 * H])
    assert (first.base, first.anchor) == (1 * H, 5 * H)
    assert (second.base, second.anchor) == (5 * H, 8 * H)


def test_gap_at_start_of_statistics() -> None:
    """Without an earlier hour the first recorded hour has to do."""
    (gap,) = find_gaps([1 * H, 4 * H])
    assert (gap.base, gap.anchor) == (1 * H, 4 * H)


def test_spike_is_distributed() -> None:
    """Energy goes to the hours in which it was used and the total stays."""
    rows = _rows(h1=10, h2=10.2, h6=16, h7=17)
    plan = _plan(rows, _hours(h2=1, h3=2, h4=0.5, h5=0.5, h6=2))
    assert plan.status is Status.OK
    assert [round(row.sum, 6) for row in plan.rows.values()] == [11, 13, 13.5, 14]
    assert [round(row.state, 6) for row in plan.rows.values()] == [111, 113, 113.5, 114]
    assert set(plan.rows) == {2 * H, 3 * H, 4 * H, 5 * H}
    assert plan.final_sum == 16
    assert plan.calculated_sum == pytest.approx(16)


def test_small_difference_is_spread() -> None:
    """A difference within the tolerance never ends up as a step."""
    rows = _rows(h1=10, h2=10.2, h5=13.9)
    plan = _plan(rows, _hours(h2=1, h3=1, h4=1, h5=1))
    assert plan.status is Status.OK
    assert [row.sum for row in plan.rows.values()] == pytest.approx(
        [10.975, 11.95, 12.925]
    )


def test_nothing_used() -> None:
    """An outage without consumption, for example solar export at night."""
    rows = _rows(h1=10, h2=10, h5=10)
    plan = _plan(rows, _hours(h2=0, h3=0, h4=0, h5=0))
    assert plan.status is Status.OK
    assert [row.sum for row in plan.rows.values()] == [10, 10, 10]


def test_meter_reset_is_a_mismatch() -> None:
    """If the meter saw more than the database, nothing is written."""
    plan = _plan(_rows(h1=10, h2=10.2, h5=11), _hours(h2=1, h3=1, h4=1, h5=1))
    assert plan.status is Status.MISMATCH
    assert not plan.writable


def test_unexplained_energy_is_a_mismatch() -> None:
    """The meter has every minute but the database has much more energy."""
    plan = _plan(_rows(h1=10, h2=10.2, h5=30), _hours(h2=1, h3=1, h4=1, h5=1))
    assert plan.status is Status.MISMATCH
    assert not plan.writable


def test_expired_records_are_not_invented() -> None:
    """Only known hours are placed. The rest stays where it was."""
    rows = _rows(h1=10, h2=10.4, h6=20)
    plan = _plan(rows, _hours(h4=2, h5=1, h6=1))
    assert plan.status is Status.PARTIAL
    # Hour 2 keeps what Home Assistant had recorded before it stopped.
    assert [row.sum for row in plan.rows.values()] == pytest.approx(
        [10.4, 10.4, 12.4, 13.4]
    )
    assert plan.unplaced == pytest.approx(5.6)
    assert plan.missing_minutes == 120


def test_no_records() -> None:
    """Nothing is written without records."""
    plan = _plan(_rows(h1=10, h2=10.4, h6=20), {})
    assert plan.status is Status.NO_DATA
    assert not plan.writable


def test_sums_never_decrease() -> None:
    """Whatever the meter says, sums stay between the fixed points."""
    rows = _rows(h1=10, h2=10.9, h5=11, h8=14)
    plan = _plan(rows, _hours(h2=0.3, h3=0.2, h4=0.1, h5=0.1, h6=0.1, h7=0.1, h8=3))
    sums = [10, *(row.sum for row in plan.rows.values()), 14]
    assert sums == sorted(sums)


def test_total_that_goes_down() -> None:
    """Import minus export can go down. A counter of the meter can't."""
    rows = _rows(h1=10, h2=10, h5=9.06)
    device = _hours(h2=0, h3=2, h4=-3, h5=0)
    plan = _plan(rows, device, signed=True)
    assert plan.status is Status.OK
    # The difference of 0.06 kWh is spread by how much was going on in an hour.
    assert [row.sum for row in plan.rows.values()] == pytest.approx([10, 12.024, 9.06])
    assert [row.state for row in plan.rows.values()] == pytest.approx(
        [110, 112.024, 109.06]
    )
    assert _plan(rows, device).status is Status.MISMATCH


def test_values_of_every_minute() -> None:
    """They are only kept on request, and missing minutes stay empty."""
    meter = FakeMeter(lambda: 10 * H, 0)
    lines = [",".join(COLUMNS), *(meter._row(ts) for ts in range(H, 2 * H, 60))]
    del lines[31]
    hours: dict[int, HourData] = {}
    aggregate(hours, parse_csv("\n".join(lines)))
    assert hours[H].series == {}
    hours.clear()
    aggregate(hours, parse_csv("\n".join(lines)), keep_minutes=True)
    series = hours[H].series
    assert {len(values) for values in series.values()} == {60}
    assert [minute for minute in range(60) if isnan(series["b_voltage"][minute])] == [
        30
    ]
    assert series["a_act_power"][7] == pytest.approx(
        meter.power("a", H + 7 * 60), abs=0.01
    )
    assert series.keys() == hours[H].energy.keys() | hours[H].measurements.keys()


def test_csv() -> None:
    """Values are per minute and damaged rows are left out."""
    meter = FakeMeter(lambda: 10 * H, 0)
    good = [meter._row(ts) for ts in range(H, 2 * H, 60)]
    lines = [
        ",".join(COLUMNS),
        *good,
        good[0][:40],
        good[0].replace("230.000", "nonsense"),
        "",
    ]
    hours: dict[int, HourData] = {}
    aggregate(hours, parse_csv("\n".join(lines)))
    (hour, data), *rest = hours.items()
    assert (hour, rest, data.minutes) == (H, [], 60)
    for name in ("total_act", "a_total_act_energy", "c_total_act_ret_energy"):
        assert data.energy[name] == pytest.approx(
            meter.energy(name, H, 2 * H), abs=0.01
        )
    voltage = data.measurements["b_voltage"]
    assert (voltage.mean, voltage.min, voltage.max) == (230, 228.5, 231.5)
    watts = data.measurements["a_act_power"]
    assert watts.min < watts.mean < watts.max
    assert watts.mean == pytest.approx(data.energy["a_total_act_energy"], abs=0.1)


def test_csv_errors() -> None:
    """An empty page means no records. Anything else is an error."""
    assert list(parse_csv("")) == []
    assert list(parse_csv(",".join(COLUMNS))) == []
    with pytest.raises(CsvFormatError):
        list(parse_csv("<html>Not found</html>"))
