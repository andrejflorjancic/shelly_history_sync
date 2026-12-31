"""Local HTTP client for the history stored on a Shelly Pro 3EM."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
from typing import Any

from aiohttp import (
    ClientError,
    ClientSession,
    ClientTimeout,
    DigestAuthMiddleware,
)
from yarl import URL

from .const import HOUR, LOGGER
from .meter_data import CsvFormatError, HourData, Record, aggregate, parse_csv

USERNAME = "admin"
HTTPS_PORT = 443

# Firmware 2.x answers requests of more than about 1 MB (some 3300 records) with
# an empty page, and large exports can also fail on older versions. Six hours are
# 360 records or roughly 120 kB.
CHUNK_SECONDS = 6 * HOUR
ATTEMPTS = 3
RETRY_DELAY = 3
RPC_TIMEOUT = ClientTimeout(total=15)
CSV_TIMEOUT = ClientTimeout(total=120, sock_connect=10, sock_read=60)


class ShellyError(Exception):
    """Base class for errors while talking to the meter."""


class ShellyConnectionError(ShellyError):
    """The meter can't be reached."""


class ShellyAuthError(ShellyError):
    """The meter requires a password, or rejected the one that was given."""


class ShellyDataError(ShellyError):
    """The meter answered with something unexpected."""


@dataclass(frozen=True, slots=True)
class DeviceInfo:
    """What the meter says about itself without authentication."""

    mac: str
    model: str
    firmware: str
    auth_enabled: bool
    profile: str | None


class ShellyClient:
    """Read the stored measurements of a Shelly Pro 3EM."""

    def __init__(
        self,
        session: ClientSession,
        host: str,
        port: int = 80,
        password: str | None = None,
    ) -> None:
        """Initialize the client."""
        self._session = session
        self._base = URL.build(
            scheme="https" if port == HTTPS_PORT else "http", host=host, port=port
        )
        self._options: dict[str, Any] = {"allow_redirects": False}
        if password:
            self._options["middlewares"] = (DigestAuthMiddleware(USERNAME, password),)

    async def async_get_info(self) -> DeviceInfo:
        """Return basic device information. This works without a password."""
        info = await self._async_get_json("shelly")
        try:
            return DeviceInfo(
                mac=str(info["mac"]).upper(),
                model=str(info.get("model", "")),
                firmware=str(info.get("ver", "")),
                auth_enabled=bool(info.get("auth_en")),
                profile=info.get("profile"),
            )
        except KeyError as err:
            raise ShellyDataError("Not a Shelly Gen2 device") from err

    async def async_get_time(self) -> int | None:
        """Return the meter's clock, or None if it isn't set."""
        status = await self._async_get_json("rpc/Sys.GetStatus")
        return status.get("unixtime")

    async def async_get_first_record(self) -> int | None:
        """Return the timestamp of the oldest stored record."""
        result = await self._async_get_json("rpc/EMData.GetRecords", id=0, ts=0)
        blocks = [
            block["ts"]
            for block in result.get("data_blocks") or []
            if block.get("records") and "ts" in block
        ]
        return min(blocks, default=None)

    async def async_get_hours(
        self, start: int, end: int, keep_minutes: bool = False
    ) -> dict[int, HourData]:
        """Return hourly values for the full hours in [start, end)."""
        hours: dict[int, HourData] = {}
        for chunk_start in range(start, end, CHUNK_SECONDS):
            chunk_end = min(chunk_start + CHUNK_SECONDS, end)
            records = await self._async_get_records(chunk_start, chunk_end)
            aggregate(hours, records, keep_minutes)
        return hours

    async def _async_get_records(self, start: int, end: int) -> list[Record]:
        """Download the records in [start, end)."""
        text = await self._async_request(
            "emdata/0/data.csv",
            {"add_keys": "true", "ts": str(start), "end_ts": str(end)},
            CSV_TIMEOUT,
        )
        try:
            # A dict drops duplicates. The end of the range may be included in
            # the answer, and it belongs to the next request.
            records = {
                timestamp: values
                for timestamp, values in parse_csv(text)
                if start <= timestamp < end
            }
        except CsvFormatError as err:
            raise ShellyDataError(str(err)) from err
        LOGGER.debug("Received %s records for %s-%s", len(records), start, end)
        return sorted(records.items())

    async def _async_get_json(self, path: str, **params: int) -> dict[str, Any]:
        """Request a JSON object."""
        text = await self._async_request(
            path, {key: str(value) for key, value in params.items()}, RPC_TIMEOUT
        )
        try:
            result = json.loads(text)
        except ValueError as err:
            raise ShellyDataError(f"Invalid answer to {path}") from err
        if not isinstance(result, dict):
            raise ShellyDataError(f"Invalid answer to {path}")
        return result

    async def _async_request(
        self, path: str, params: dict[str, str], timeout: ClientTimeout
    ) -> str:
        """Send a GET request, and repeat it if the connection fails."""
        url = self._base / path
        for attempt in range(1, ATTEMPTS + 1):
            try:
                async with self._session.get(
                    url, params=params, timeout=timeout, **self._options
                ) as response:
                    if response.status == 401:
                        raise ShellyAuthError("Authentication failed")
                    if response.status < 500:
                        if response.status != 200:
                            raise ShellyDataError(
                                f"{path} returned HTTP status {response.status}"
                            )
                        return await response.text(encoding="utf-8", errors="replace")
                    error: Exception | str = f"HTTP status {response.status}"
            except (ClientError, TimeoutError, OSError) as err:
                error = str(err) or type(err).__name__
            LOGGER.debug("Attempt %s for %s failed: %s", attempt, path, error)
            if attempt < ATTEMPTS:
                await asyncio.sleep(RETRY_DELAY)
        raise ShellyConnectionError(f"{self._base.host} is not reachable: {error}")
