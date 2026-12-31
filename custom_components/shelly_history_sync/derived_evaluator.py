"""Recalculate group and template sensors from values of the past.

Hourly minimums and maximums of two meters can't be added up, because the meters do
not peak in the same minute. The formula of a sensor is therefore applied to every
single minute, and the results are combined into hourly values afterwards.

Nothing here reads Home Assistant's state machine. Templates see the values they are
given and nothing else. If one asks for anything that is not known for the past, the
sensor is left alone instead of being filled with something wrong.
"""

from __future__ import annotations

from array import array
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from functools import wraps
from math import isfinite, isnan, nan
import statistics
from typing import Any, NoReturn

import jinja2
from jinja2 import nodes, pass_context

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, State, split_entity_id, valid_entity_id
from homeassistant.exceptions import TemplateError
from homeassistant.helpers.template import TemplateEnvironment, result_as_boolean

from .recorder_io import get_converter

ATTR_UNIT = "unit_of_measurement"

# Attributes that describe an entity and don't change with its value.
STATIC_ATTRIBUTES = frozenset(
    {ATTR_UNIT, "device_class", "state_class", "friendly_name", "icon"}
)

_TIME = "depends on the time ({}), not only on the values of sensors"
_CURRENT = "uses {}, which only knows the current state of Home Assistant"
UNSUPPORTED_NAMES = {
    **{
        name: _TIME.format(f"{name}()")
        for name in (
            "now",
            "utcnow",
            "today_at",
            "relative_time",
            "time_since",
            "time_until",
        )
    },
    **{
        name: _CURRENT.format(f"{name}()")
        for name in (
            "area_entities",
            "closest",
            "device_entities",
            "distance",
            "expand",
            "floor_entities",
            "integration_entities",
            "is_hidden_entity",
            "label_entities",
            "state_attr_translated",
            "state_translated",
        )
    },
    "random": "contains a random number",
    "this": "refers to its own previous state (this)",
    "trigger": "is updated by a trigger",
}
TIME_ATTRIBUTES = frozenset({"last_changed", "last_reported", "last_updated"})

GROUP_TYPES: dict[str, Callable[[Sequence[float]], float]] = {
    "sum": sum,
    "mean": statistics.fmean,
    "median": statistics.median,
    "min": min,
    "max": max,
    "range": lambda values: max(values) - min(values),
    "stdev": lambda values: statistics.stdev(values) if len(values) > 1 else nan,
    "first_available": lambda values: values[0],
}


class UnsupportedError(Exception):
    """A sensor can't be recalculated. The message completes "this sensor ..."."""


@dataclass(frozen=True, slots=True)
class GroupFormula:
    """A sensor group, or a "Combine the state of several sensors" helper."""

    kind: str
    members: tuple[str, ...]
    digits: int | None = None


@dataclass(frozen=True, slots=True)
class TemplateFormula:
    """A template sensor."""

    state: str
    availability: str | None = None


@dataclass(frozen=True, slots=True)
class DerivedSensor:
    """A sensor whose value is calculated from the entities of meters."""

    entity_id: str
    formula: GroupFormula | TemplateFormula
    level: int
    """1 if it only uses meters, otherwise one more than what it depends on."""
    sources: tuple[str, ...]
    """Meter entities and other derived sensors in the formula."""
    constants: tuple[str, ...]
    """Helpers in the formula, for example the size of a fuse."""
    meters: frozenset[str]
    """MAC addresses of all meters it depends on, also through other sensors."""
    meter_entities: frozenset[str]
    """Entities of these meters, also through other sensors."""
    all_constants: frozenset[str]
    """Helpers, also through other sensors."""
    result_unit: str | None
    """Unit of what the formula returns."""
    state_unit: str | None
    """Unit of the entity's state, which is what other formulas see."""


@dataclass(slots=True)
class Calculation:
    """Results by entity ID. Values are in the unit of the formula, NaN if missing."""

    values: dict[str, array[float]] = field(default_factory=dict)
    unsupported: dict[str, str] = field(default_factory=dict)
    """Sensors that turned out to use something that is not known for the past."""
    errors: dict[str, str] = field(default_factory=dict)
    """Sensors that didn't return a number even once, although all inputs exist."""


def _to_state(value: float) -> str:
    """Return a value as it would appear in the state machine."""
    return str(round(value, 6))


# What templates see instead of the state machine


class _Attributes:
    """The attributes of an entity."""

    def __init__(self, state: State, constant: bool) -> None:
        self._state = state
        self._constant = constant

    def __getitem__(self, name: str) -> Any:
        if not self._constant and name not in STATIC_ATTRIBUTES:
            raise UnsupportedError(
                f"reads the attribute {name} of {self._state.entity_id}"
            )
        return self._state.attributes.get(name)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        return self[name]

    def get(self, name: str, default: Any = None) -> Any:
        """Return an attribute."""
        value = self[name]
        return default if value is None else value


class _State:
    """One entity, for example states.sensor.meter_power."""

    def __init__(self, state: State, value: str, constant: bool) -> None:
        self.entity_id = state.entity_id
        self.domain, self.object_id = split_entity_id(state.entity_id)
        self.name = state.name
        self.state = value
        self.attributes = _Attributes(state, constant)

    def __getattr__(self, name: str) -> NoReturn:
        if name.startswith("_"):
            raise AttributeError(name)
        raise UnsupportedError(f"reads {name} of {self.entity_id}")


class _Domain:
    """All entities of a domain, for example states.sensor."""

    def __init__(self, states: _States, domain: str) -> None:
        self._states = states
        self._domain = domain

    def __getattr__(self, name: str) -> _State:
        if name.startswith("_"):
            raise AttributeError(name)
        return self._states.get(f"{self._domain}.{name}")

    __getitem__ = __getattr__

    def __iter__(self) -> Iterator[_State]:
        raise UnsupportedError(f"goes through all entities (states.{self._domain})")

    def __len__(self) -> int:
        raise UnsupportedError(f"counts all entities (states.{self._domain})")


class _States:
    """Replaces `states` and the functions that belong to it."""

    def __init__(self, states: Mapping[str, State]) -> None:
        self._states = states
        self._domains = {split_entity_id(entity_id)[0] for entity_id in states}
        self.constants: Mapping[str, str] = {}
        self.values: Mapping[str, str] = {}

    def get(self, entity_id: str) -> _State:
        """Return an entity at the moment that is being calculated."""
        constant = entity_id in self.constants
        value = (self.constants if constant else self.values).get(entity_id)
        if value is None:
            raise UnsupportedError(f"reads {entity_id}, whose history is not known")
        return _State(self._states[entity_id], value, constant)

    def __call__(
        self, entity_id: str, rounded: bool = False, with_unit: bool = False
    ) -> str:
        if rounded or with_unit:
            raise UnsupportedError("uses states() with rounded or with_unit")
        return self.get(entity_id).state

    def __getattr__(self, name: str) -> _Domain:
        if name not in self._domains:
            raise AttributeError(name)
        return _Domain(self, name)

    def __getitem__(self, name: str) -> _State | _Domain:
        return self.get(name) if "." in name else _Domain(self, name)

    def __iter__(self) -> Iterator[_State]:
        raise UnsupportedError("goes through all entities (states)")

    def __len__(self) -> int:
        raise UnsupportedError("counts all entities (states)")

    def is_state(self, entity_id: str, state: str | list[str]) -> bool:
        """Replace is_state()."""
        current = self.get(entity_id).state
        return current == state or (isinstance(state, list) and current in state)

    def has_value(self, entity_id: str) -> bool:
        """Replace has_value()."""
        return self.get(entity_id).state not in (STATE_UNAVAILABLE, STATE_UNKNOWN)

    def state_attr(self, entity_id: str, name: str) -> Any:
        """Replace state_attr()."""
        return self.get(entity_id).attributes[name]

    def is_state_attr(self, entity_id: str, name: str, value: Any) -> bool:
        """Replace is_state_attr()."""
        return bool(self.state_attr(entity_id, name) == value)


def _create_environment(hass: HomeAssistant, states: _States) -> TemplateEnvironment:
    """Return Home Assistant's own template environment without its state machine.

    In a limited environment everything that depends on the current state of Home
    Assistant raises an error. All other functions and filters are the originals, so
    that they behave exactly like they do in the template sensor itself.
    """

    def _uncached(function: Callable) -> Callable:
        """Keep jinja from calling a filter only once, when it compiles."""

        @wraps(function)
        def _call(_: Any, *args: Any, **kwargs: Any) -> Any:
            return function(*args, **kwargs)

        return pass_context(_call)

    environment = TemplateEnvironment(
        hass, limited=True, strict=False, log_fn=lambda level, message: None
    )
    functions = {
        "has_value": states.has_value,
        "is_state": states.is_state,
        "is_state_attr": states.is_state_attr,
        "state_attr": states.state_attr,
    }
    environment.globals.update(functions, states=states)
    for name, function in (*functions.items(), ("states", states.__call__)):
        environment.filters[name] = _uncached(function)
        environment.tests[name] = _uncached(function)
    return environment


# Looking into templates


class TemplateInspector:
    """Find out what a template uses without rendering it.

    Rendering would only show the entities in the branches that are used right now.
    """

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the inspector."""
        self._environment = _create_environment(hass, _States({}))

    def inspect(self, text: str) -> tuple[set[str], str | None]:
        """Return possible entity IDs, and a reason if it can't be calculated."""
        try:
            tree = self._environment.parse(text)
        except jinja2.TemplateError as err:
            return set(), f"has an error in its template ({err})"
        return _find_entity_ids(tree), _find_problem(tree)


def _find_entity_ids(tree: nodes.Template) -> set[str]:
    found = {
        node.value
        for node in tree.find_all(nodes.Const)
        if isinstance(node.value, str) and valid_entity_id(node.value)
    }
    for node in tree.find_all(nodes.Getattr):
        # states.sensor.meter_power
        if (
            isinstance(node.node, nodes.Getattr)
            and isinstance(node.node.node, nodes.Name)
            and node.node.node.name == "states"
        ):
            found.add(f"{node.node.attr}.{node.attr}")
    return found


def _find_problem(tree: nodes.Template) -> str | None:
    names = {node.name for node in tree.find_all(nodes.Name) if node.ctx == "load"}
    # The template's own variables may have any name.
    names -= {node.name for node in tree.find_all(nodes.Name) if node.ctx != "load"}
    names |= {node.name for node in tree.find_all((nodes.Filter, nodes.Test))}
    for name, reason in UNSUPPORTED_NAMES.items():
        if name in names:
            return reason
    for node in tree.find_all(nodes.Getattr):
        if node.attr in TIME_ATTRIBUTES:
            return _TIME.format(node.attr)
    return None


# Calculating


class Calculator:
    """Apply the formulas of derived sensors to a series of values.

    It works on copies of the states, so it can run outside of the event loop.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        sensors: Mapping[str, DerivedSensor],
        states: Mapping[str, State],
        units: Mapping[str, str | None],
    ) -> None:
        """Initialize. `sensors` must be sorted by level."""
        self._sensors = sensors
        self._states = states
        self._units = units
        self._view = _States(states)
        self._environment = _create_environment(hass, self._view)

    def calculate(
        self, wanted: Iterable[str], known: Mapping[str, Sequence[float]], length: int
    ) -> Calculation:
        """Calculate sensors and everything they depend on.

        `known` has the values of the meters' entities in the unit of their state.
        All series have the same length, and moments in which a value is missing are
        skipped.
        """
        needed = set(wanted)
        for sensor in reversed(self._sensors.values()):
            if sensor.entity_id in needed:
                needed.update(source for source in sensor.sources)

        result = Calculation()
        series: dict[str, Sequence[float]] = dict(known)
        for entity_id, sensor in self._sensors.items():
            if entity_id not in needed:
                continue
            if blocked := next(
                (name for name in sensor.sources if name in result.unsupported), None
            ):
                result.unsupported[entity_id] = depends_on(
                    blocked, result.unsupported[blocked]
                )
                continue
            try:
                values, error = self._calculate(sensor, series, length)
            except UnsupportedError as err:
                result.unsupported[entity_id] = str(err)
                continue
            if error is not None:
                result.errors[entity_id] = error
            result.values[entity_id] = values
            convert = get_converter(sensor.result_unit, sensor.state_unit)
            assert convert is not None
            series[entity_id] = (
                values
                if sensor.result_unit == sensor.state_unit
                else array("d", map(convert, values))
            )
        return result

    def _calculate(
        self,
        sensor: DerivedSensor,
        series: Mapping[str, Sequence[float]],
        length: int,
    ) -> tuple[array[float], str | None]:
        """Return the values of one sensor, and an error if there is not a single one."""
        formula = sensor.formula
        function = (
            self._group_function(sensor, formula)
            if isinstance(formula, GroupFormula)
            else self._template_function(sensor, formula)
        )
        values = array("d", [nan]) * length
        error: str | None = None
        worked = False
        columns = [series[name] for name in sensor.sources]
        for index, row in enumerate(zip(*columns, strict=True)):
            if any(map(isnan, row)):
                continue
            try:
                value = function(row)
            except UnsupportedError:
                raise
            except TemplateError as err:
                # Only functions that are disabled in limited templates raise this.
                raise UnsupportedError(f"can't be used for the past ({err})") from err
            except Exception as err:  # noqa: BLE001
                # Home Assistant makes the sensor unavailable in this case.
                error = str(err) or type(err).__name__
                continue
            if value is not None and isfinite(value):
                values[index] = value
                worked = True
        return values, None if worked else error

    def _group_function(
        self, sensor: DerivedSensor, formula: GroupFormula
    ) -> Callable[[Sequence[float]], float | None]:
        """Return a function that calculates a group."""
        combine = GROUP_TYPES[formula.kind]
        positions = {name: index for index, name in enumerate(sensor.sources)}
        members: list[tuple[int | None, float, Callable[[float], float]]] = []
        for name in formula.members:
            # Without a unit, a group combines the numbers as they are.
            unit = self._units[name] if sensor.result_unit else None
            if (convert := get_converter(unit, sensor.result_unit)) is None:
                raise UnsupportedError("combines units that can't be converted")
            constant = (
                0.0 if name in positions else convert(float(self._states[name].state))
            )
            members.append((positions.get(name), constant, convert))

        def _function(row: Sequence[float]) -> float | None:
            value = combine(
                [
                    constant if position is None else convert(row[position])
                    for position, constant, convert in members
                ]
            )
            return value if formula.digits is None else round(value, formula.digits)

        return _function

    def _template_function(
        self, sensor: DerivedSensor, formula: TemplateFormula
    ) -> Callable[[Sequence[float]], float | None]:
        """Return a function that renders a template."""
        try:
            state = self._environment.from_string(formula.state)
            availability = (
                self._environment.from_string(formula.availability)
                if formula.availability
                else None
            )
        except jinja2.TemplateError as err:
            raise UnsupportedError(f"has an error in its template ({err})") from err
        self._view.constants = {
            name: self._states[name].state for name in sensor.constants
        }

        def _function(row: Sequence[float]) -> float | None:
            self._view.values = dict(
                zip(sensor.sources, map(_to_state, row), strict=True)
            )
            if availability and not result_as_boolean(availability.render().strip()):
                return None
            text = state.render().strip()
            try:
                return float(text)
            except ValueError as err:
                raise ValueError(f"The result {text[:40]!r} is not a number") from err

        return _function


def depends_on(entity_id: str, reason: str) -> str:
    """Return the reason for a sensor that uses an unsupported one."""
    return f"depends on {entity_id}, which {reason}"
