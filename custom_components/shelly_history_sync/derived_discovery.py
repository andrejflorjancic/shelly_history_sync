"""Find the group and template sensors that depend on the entities of a meter.

Sensors made in the UI are read from their config entries. For sensors from YAML
there is no official way to get at their configuration, so it is taken from the
running entity. If that stops working in a future version of Home Assistant, these
sensors are skipped and everything else keeps working.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, State, callback, split_entity_id
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_component import DATA_INSTANCES
from homeassistant.helpers.template import Template

from .const import LOGGER
from .derived_evaluator import (
    ATTR_UNIT,
    GROUP_TYPES,
    Calculator,
    DerivedSensor,
    GroupFormula,
    TemplateFormula,
    TemplateInspector,
    UnsupportedError,
    depends_on,
)
from .recorder_io import get_converter

PLATFORMS = ("group", "min_max", "template")
HELPER_DOMAINS = ("input_number", "number")


@dataclass(slots=True)
class _Candidate:
    """A group or template sensor. It may have nothing to do with a meter."""

    formula: GroupFormula | TemplateFormula | None
    references: set[str]
    """Entities it uses. For templates, also those in branches not used right now."""
    unit: str | None = None
    """Unit of the result, if it is not the unit of the state."""
    problem: str | None = None


@dataclass(slots=True)
class SkippedSensor:
    """A sensor that depends on a meter, but can't be recalculated."""

    reason: str
    meters: frozenset[str]


@dataclass(slots=True)
class Discovery:
    """Everything that depends on the configured meters."""

    sensors: dict[str, DerivedSensor] = field(default_factory=dict)
    """Sorted by level, so every sensor comes after what it depends on."""
    skipped: dict[str, SkippedSensor] = field(default_factory=dict)
    states: dict[str, State] = field(default_factory=dict)
    """Current states of all entities that are involved."""
    units: dict[str, str | None] = field(default_factory=dict)
    """Units of these states."""


@callback
def async_discover(hass: HomeAssistant, meter_entities: Mapping[str, str]) -> Discovery:
    """Find derived sensors. `meter_entities` has the MAC address by entity ID."""
    candidates = _async_get_candidates(hass)
    discovery = _Resolver(hass, candidates, meter_entities).resolve()

    # Some problems only show when a template is rendered. Try every formula once.
    calculator = Calculator(hass, discovery.sensors, discovery.states, discovery.units)
    known = {
        name: [_number(discovery.states[name])]
        for name in meter_entities
        if name in discovery.states
    }
    result = calculator.calculate(discovery.sensors, known, 1)
    for entity_id, reason in result.unsupported.items():
        sensor = discovery.sensors.pop(entity_id)
        discovery.skipped[entity_id] = SkippedSensor(reason, sensor.meters)
    return discovery


def _number(state: State) -> float:
    try:
        return float(state.state)
    except ValueError:
        # The meter is offline. Any number will do to try a formula.
        return 1.0


# Reading the configuration


@callback
def _async_get_candidates(hass: HomeAssistant) -> dict[str, _Candidate]:
    """Return all group and template sensors by entity ID."""
    inspector = TemplateInspector(hass)
    registry = er.async_get(hass)
    candidates: dict[str, _Candidate] = {}
    for platform in PLATFORMS:
        for entry in hass.config_entries.async_loaded_entries(platform):
            for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
                if (
                    entity.domain != "sensor"
                    or hass.states.get(entity.entity_id) is None
                ):
                    continue
                if candidate := _read_config_entry(hass, entry, inspector):
                    candidates[entity.entity_id] = candidate

    try:
        entities = list(hass.data[DATA_INSTANCES]["sensor"].entities)
    except (AttributeError, KeyError) as err:
        LOGGER.warning("Can't look for group and template sensors from YAML: %r", err)
        return candidates
    for entity in entities:
        if (
            entity.entity_id in candidates
            or entity.platform.platform_name not in PLATFORMS
        ):
            continue
        try:
            candidates[entity.entity_id] = _read_entity(hass, entity, inspector)
        except (AttributeError, KeyError, TypeError, ValueError) as err:
            LOGGER.warning(
                "Can't read the configuration of %s, so it is not repaired: %r",
                entity.entity_id,
                err,
            )
    return candidates


def _read_config_entry(
    hass: HomeAssistant, entry: ConfigEntry, inspector: TemplateInspector
) -> _Candidate | None:
    """Read a helper that was made in the UI."""
    options = dict(entry.options)
    if entry.domain == "template":
        # Newer versions keep the availability in a section of its own.
        for section in [value for value in options.values() if isinstance(value, dict)]:
            options.update(section)
        if options.get("template_type") != "sensor":
            return None
        return _template_candidate(
            hass,
            inspector,
            options["state"],
            options.get("availability"),
            options.get(ATTR_UNIT),
        )
    if entry.domain == "min_max":
        return _group_candidate(
            hass, options["entity_ids"], options["type"], int(options["round_digits"])
        )
    if options.get("group_type") != "sensor":
        return None
    return _group_candidate(hass, options["entities"], options["type"])


def _read_entity(
    hass: HomeAssistant, entity: Any, inspector: TemplateInspector
) -> _Candidate:
    """Read a sensor from YAML. This uses internals of Home Assistant."""
    platform = entity.platform.platform_name
    if platform == "group":
        return _group_candidate(hass, entity._entity_ids, entity._sensor_type)
    if platform == "min_max":
        return _group_candidate(
            hass, entity._entity_ids, entity._sensor_type, entity._round_digits
        )

    if hasattr(entity, "coordinator"):
        state = entity._config["state"].template
        candidate = _template_candidate(hass, inspector, state, None, None)
        candidate.problem = "is updated by a trigger"
        return candidate
    templates = {
        attribute._attribute: template.template
        for template, attributes in entity._template_attrs.items()
        for attribute in attributes
    }
    candidate = _template_candidate(
        hass,
        inspector,
        templates["_attr_native_value"],
        templates.get("_attr_available"),
        entity.native_unit_of_measurement,
    )
    if entity._run_variables:
        candidate.problem = "uses variables"
    return candidate


def _group_candidate(
    hass: HomeAssistant, members: Iterable[str], kind: str, digits: int | None = None
) -> _Candidate:
    registry = er.async_get(hass)
    # Groups may refer to the registry ID of an entity. If it doesn't exist any more,
    # keep the ID, so that the group is reported and not calculated without it.
    entity_ids = tuple(
        er.async_resolve_entity_id(registry, member) or member for member in members
    )
    if kind not in GROUP_TYPES:
        problem = f'uses the type "{kind}", which can\'t be calculated afterwards'
        return _Candidate(None, set(entity_ids), problem=problem)
    if kind in ("min", "max"):
        # The helper only rounds the other types.
        digits = None
    return _Candidate(GroupFormula(kind, entity_ids, digits), set(entity_ids))


@callback
def _template_candidate(
    hass: HomeAssistant,
    inspector: TemplateInspector,
    state: str,
    availability: str | None,
    unit: str | None,
) -> _Candidate:
    references: set[str] = set()
    problem: str | None = None
    for text in (state, availability):
        if not text:
            continue
        mentioned, reason = inspector.inspect(text)
        problem = problem or reason
        references |= {name for name in mentioned if hass.states.get(name)}
        if reason:
            continue
        # This also finds entities whose ID is put together by the template.
        info = Template(text, hass).async_render_to_info(log_fn=_ignore)
        references |= info.entities
        if info.has_time:
            problem = problem or "depends on the time"
        elif info.all_states or info.domains or info.domains_lifecycle:
            problem = problem or "goes through all entities"
    return _Candidate(TemplateFormula(state, availability), references, unit, problem)


def _ignore(level: int, message: str) -> None:
    """Drop warnings of templates. The template sensor logs them already."""


# Working out what depends on what


class _Resolver:
    """Turn candidates into sensors that can be calculated one after the other."""

    def __init__(
        self,
        hass: HomeAssistant,
        candidates: Mapping[str, _Candidate],
        meter_entities: Mapping[str, str],
    ) -> None:
        self._hass = hass
        self._registry = er.async_get(hass)
        self._candidates = candidates
        self._meter_entities = meter_entities
        self._sensors: dict[str, DerivedSensor] = {}
        self._problems: dict[str, str] = {}

    @callback
    def resolve(self) -> Discovery:
        """Return everything that depends on a meter."""
        discovery = Discovery()
        for entity_id in self._candidates:
            # Most template sensors have nothing to do with a meter.
            if not (meters := self._find_meters(entity_id)):
                continue
            try:
                self._resolve(entity_id, ())
            except UnsupportedError as err:
                discovery.skipped[entity_id] = SkippedSensor(str(err), meters)

        ordered = sorted(self._sensors.values(), key=lambda item: item.level)
        for sensor in ordered:
            discovery.sensors[sensor.entity_id] = sensor
            for name in (sensor.entity_id, *sensor.sources, *sensor.constants):
                if (state := self._hass.states.get(name)) is not None:
                    discovery.states[name] = state
                    discovery.units[name] = self._get_unit(name)
        return discovery

    def _find_meters(self, entity_id: str) -> frozenset[str]:
        """Return the MAC addresses of all meters that a candidate uses."""
        meters: set[str] = set()
        seen: set[str] = set()
        waiting = [entity_id]
        while waiting:
            name = waiting.pop()
            if name in seen:
                continue
            seen.add(name)
            if name in self._meter_entities:
                meters.add(self._meter_entities[name])
            elif name in self._candidates:
                waiting.extend(self._candidates[name].references)
        return frozenset(meters)

    def _resolve(self, entity_id: str, path: tuple[str, ...]) -> DerivedSensor:
        """Return a sensor after everything it depends on."""
        if entity_id in self._sensors:
            return self._sensors[entity_id]
        if entity_id in self._problems:
            raise UnsupportedError(self._problems[entity_id])
        if entity_id in path:
            raise UnsupportedError("depends on itself")
        try:
            sensor = self._create(entity_id, (*path, entity_id))
        except UnsupportedError as err:
            self._problems[entity_id] = str(err)
            raise
        self._sensors[entity_id] = sensor
        return sensor

    def _create(self, entity_id: str, path: tuple[str, ...]) -> DerivedSensor:
        candidate = self._candidates[entity_id]
        if candidate.problem or candidate.formula is None:
            raise UnsupportedError(candidate.problem)

        sources: list[str] = []
        constants: list[str] = []
        derived: list[DerivedSensor] = []
        for name in sorted(candidate.references):
            if self._hass.states.get(name) is None:
                raise UnsupportedError(f"uses {name}, which doesn't exist")
            if name in self._meter_entities:
                sources.append(name)
            elif name in self._candidates:
                try:
                    derived.append(self._resolve(name, path))
                except UnsupportedError as err:
                    raise UnsupportedError(depends_on(name, str(err))) from err
                sources.append(name)
            else:
                self._check_constant(name)
                constants.append(name)

        state_unit = result_unit = self._get_unit(entity_id)
        if isinstance(candidate.formula, TemplateFormula):
            # A group adapts to the unit of its state, but a template doesn't know if
            # another unit was selected in the settings of the entity.
            result_unit = candidate.unit
            if get_converter(result_unit, state_unit) is None:
                raise UnsupportedError(
                    f"is shown in {state_unit}, but its template returns {result_unit}"
                )
        return DerivedSensor(
            entity_id=entity_id,
            formula=candidate.formula,
            level=1 + max((sensor.level for sensor in derived), default=0),
            sources=tuple(sources),
            constants=tuple(constants),
            meters=self._find_meters(entity_id),
            meter_entities=frozenset(
                name for name in sources if name in self._meter_entities
            ).union(*(sensor.meter_entities for sensor in derived)),
            all_constants=frozenset(constants).union(
                *(sensor.all_constants for sensor in derived)
            ),
            result_unit=result_unit,
            state_unit=state_unit,
        )

    def _check_constant(self, entity_id: str) -> None:
        """Raise an error if an entity is not a number that somebody has set."""
        if split_entity_id(entity_id)[0] not in HELPER_DOMAINS:
            raise UnsupportedError(
                f"uses {entity_id}, which is not an entity of a meter that is set up here"
            )
        try:
            float(self._hass.states.get(entity_id).state)
        except ValueError:
            raise UnsupportedError(f"uses {entity_id}, which has no value") from None

    def _get_unit(self, entity_id: str) -> str | None:
        """Return the unit of an entity, also while it is unavailable."""
        state = self._hass.states.get(entity_id)
        if state is not None and (unit := state.attributes.get(ATTR_UNIT)):
            return unit
        entry = self._registry.async_get(entity_id)
        return entry.unit_of_measurement if entry else None
