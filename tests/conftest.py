"""Fixtures: a simulated meter and a Home Assistant that recorded it."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from datetime import UTC, datetime
from unittest.mock import patch

from aiohttp.test_utils import TestServer
from freezegun import freeze_time
from freezegun.api import FrozenDateTimeFactory
import pytest

from custom_components.shelly_history_sync.const import (
    CONF_MAC,
    CONF_SENSORS,
    DOMAIN,
    ENERGY_SENSORS,
    MEASUREMENT_SENSORS,
)
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.tasks import (
    CompileMissingStatisticsTask,
    StatisticsTask,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from .common import MockConfigEntry
from .fake_meter import MAC, FakeMeter

H = 3600
# 24 October 2026, 00:00 UTC. Daylight saving time ends the night after.
DAY = int(datetime(2026, 10, 24, tzinfo=UTC).timestamp())
EPOCH = DAY - 10 * H
SECOND_MAC = "A0B1C2D3E4F5"


def entity_id(key: str, prefix: str = "meter") -> str:
    """Return the entity ID used for a sensor key."""
    return f"sensor.{prefix}_{key.split('-')[1]}"


@pytest.fixture
def freezer() -> Generator[FrozenDateTimeFactory]:
    """Return a clock that can be moved, and that keeps running.

    With a stopped clock, timers that are due in a moment never fire. The event loop
    then spins and slows down everything else.
    """
    with freeze_time(datetime.fromtimestamp(DAY, UTC), tick=True) as clock:
        yield clock


@pytest.fixture
async def mock_recorder_before_hass(
    freezer: FrozenDateTimeFactory, async_test_recorder
) -> None:
    """Set the clock and prepare the recorder before the hass fixture."""


@pytest.fixture(autouse=True)
def fast_retries():
    """Don't wait between attempts."""
    with patch("custom_components.shelly_history_sync.shelly_client.RETRY_DELAY", 0):
        yield


@pytest.fixture
def meters() -> list[FakeMeter]:
    """Return all meters of a test."""
    return []


@pytest.fixture
async def meter(
    recorder_mock,
    hass: HomeAssistant,
    enable_custom_integrations: None,
    socket_enabled: None,
    meters: list[FakeMeter],
) -> AsyncGenerator[FakeMeter]:
    """Return a running meter that is set up in the Shelly integration."""
    await hass.config.async_set_time_zone("Europe/Ljubljana")
    await async_setup_component(hass, "sensor", {})
    meter = FakeMeter(lambda: dt_util.utcnow().timestamp(), EPOCH)
    meters.append(meter)
    server = await _async_start(hass, meter)
    yield meter
    await server.close()


@pytest.fixture
async def second_meter(
    hass: HomeAssistant, meter: FakeMeter, meters: list[FakeMeter]
) -> AsyncGenerator[FakeMeter]:
    """Return another meter with a smaller load."""
    second = FakeMeter(meter.clock, EPOCH, SECOND_MAC, "second", 0.4)
    meters.append(second)
    server = await _async_start(hass, second)
    yield second
    await server.close()


async def _async_start(hass: HomeAssistant, meter: FakeMeter) -> TestServer:
    """Start the web server of a meter and add it to the Shelly integration."""
    server = TestServer(meter.app())
    await server.start_server()
    name = meter.prefix.capitalize()
    shelly = MockConfigEntry(
        domain="shelly",
        title=name,
        unique_id=meter.mac,
        data={
            "host": "127.0.0.1",
            "port": server.port,
            "model": "SPEM-003CEBEU",
            "gen": 2,
        },
    )
    shelly.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=shelly.entry_id,
        connections={(dr.CONNECTION_NETWORK_MAC, meter.mac)},
        identifiers={("shelly", meter.mac)},
        name=name,
        model="Shelly Pro 3EM",
        model_id="SPEM-003CEBEU",
    )
    for key in (*ENERGY_SENSORS, *MEASUREMENT_SENSORS):
        er.async_get(hass).async_get_or_create(
            "sensor",
            "shelly",
            f"{meter.mac}-{key}",
            suggested_object_id=entity_id(key, meter.prefix).removeprefix("sensor."),
            config_entry=shelly,
            device_id=device.id,
        )
    return server


@pytest.fixture
def record(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    meter: FakeMeter,
    meters: list[FakeMeter],
) -> Callable[..., Awaitable[None]]:
    """Return a function that runs Home Assistant for a while.

    It feeds states to the state machine and lets Home Assistant compile its own
    statistics, so that an outage looks exactly like it does in reality.
    """

    def _set_states(now: int, energy_unit: str) -> None:
        for meter in meters:
            if meter.offline:
                for key in (*ENERGY_SENSORS, *MEASUREMENT_SENSORS):
                    name = entity_id(key, meter.prefix)
                    attributes = hass.states.get(name).attributes
                    hass.states.async_set(name, "unavailable", attributes)
            else:
                _set_meter_states(meter, now, energy_unit)

    def _set_meter_states(meter: FakeMeter, now: int, energy_unit: str) -> None:
        for key, name in ENERGY_SENSORS.items():
            value = meter.counter(name, now)
            hass.states.async_set(
                entity_id(key, meter.prefix),
                str(value / 1000 if energy_unit == "kWh" else value),
                {
                    "device_class": "energy",
                    "state_class": "total_increasing",
                    "unit_of_measurement": energy_unit,
                },
            )
        watts = {phase: meter.power(phase, now - now % 60) for phase in "abc"}
        amps = {phase: abs(watt) / 230 for phase, watt in watts.items()}
        for key, name in MEASUREMENT_SENSORS.items():
            phase = name[0]
            if name.endswith("power"):
                value = watts.get(phase, sum(watts.values()))
                kind, unit = "power", "W"
            elif name.endswith("current"):
                value = 0.02 if phase == "n" else amps.get(phase, sum(amps.values()))
                kind, unit = "current", "A"
            else:
                value, kind, unit = 229 + now % 7 / 5, "voltage", "V"
            hass.states.async_set(
                entity_id(key, meter.prefix),
                str(value),
                {
                    "device_class": kind,
                    "state_class": "measurement",
                    "unit_of_measurement": unit,
                },
            )

    async def _record(
        start: int, end: int, energy_unit: str = "kWh", repeat: bool = True
    ) -> None:
        if hass.states.async_entity_ids("sensor"):
            # This is a restart. The recorder starts after everything else and then
            # catches up on the statistics it missed. Entities that are back by then
            # get their last known value in all of these hours, others get nothing.
            freezer.move_to(dt_util.utc_from_timestamp(start + 1))
            if repeat:
                _set_states(start + 1, energy_unit)
            else:
                for name in hass.states.async_entity_ids("sensor"):
                    hass.states.async_remove(name)
            await hass.async_block_till_done()
            get_instance(hass).queue_task(CompileMissingStatisticsTask())
            await get_instance(hass).async_block_till_done()
        for period in range(start, end, 300):
            for offset in (20, 150, 280):
                now = period + offset
                freezer.move_to(dt_util.utc_from_timestamp(now))
                _set_states(now, energy_unit)
                # Sensors that are calculated from the meters follow right away.
                await hass.async_block_till_done()
            freezer.move_to(dt_util.utc_from_timestamp(period + 300))
            get_instance(hass).queue_task(
                StatisticsTask(dt_util.utc_from_timestamp(period), False)
            )
            await get_instance(hass).async_block_till_done()

    return _record


@pytest.fixture
def setup_entry(
    hass: HomeAssistant, meter: FakeMeter
) -> Callable[..., Awaitable[ConfigEntry]]:
    """Return a function that sets up the integration."""

    async def _setup(
        password: str | None = None, mac: str = MAC, title: str = "Meter", **options
    ) -> ConfigEntry:
        entry = MockConfigEntry(
            domain=DOMAIN,
            title=title,
            unique_id=mac,
            data={CONF_MAC: mac} | ({"password": password} if password else {}),
            options={CONF_SENSORS: [*ENERGY_SENSORS, *MEASUREMENT_SENSORS], **options},
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        return entry

    return _setup
