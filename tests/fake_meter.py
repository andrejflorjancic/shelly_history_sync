"""A Shelly Pro 3EM that only exists in memory.

It measures a load curve that is a pure function of time, so tests know the exact
energy of every hour without looking at what the integration calculated.
"""

from __future__ import annotations

from collections.abc import Callable
import hashlib
import math
import secrets

from aiohttp import web

MAC = "AABBCCDDEEFF"
PASSWORD = "correct horse"
COLUMNS = ["timestamp"]
for _phase in "abc":
    COLUMNS += [
        f"{_phase}_{name}"
        for name in [
            "total_act_energy",
            "fund_act_energy",
            "total_act_ret_energy",
            "fund_act_ret_energy",
            "lag_react_energy",
            "lead_react_energy",
            "max_act_power",
            "min_act_power",
            "max_aprt_power",
            "min_aprt_power",
            "max_voltage",
            "min_voltage",
            "avg_voltage",
            "max_current",
            "min_current",
            "avg_current",
        ]
    ]
COLUMNS += ["n_max_current", "n_min_current", "n_avg_current"]


def power(phase: str, at: int) -> float:
    """Return the average power in W of a minute. Phase C has solar panels."""
    day = at % 86400 / 86400
    base = {"a": 900.0, "b": 350.0, "c": 200.0}[phase]
    load = base * (1.2 + math.sin(2 * math.pi * day * 3 + ord(phase)))
    if phase == "c":
        load -= 7000 * max(0.0, math.sin(2 * math.pi * (day - 0.25)))
    return round(load, 1)


class FakeMeter:
    """Records, counters and HTTP interface of the meter."""

    def __init__(
        self,
        clock: Callable[[], float],
        epoch: int,
        mac: str = MAC,
        prefix: str = "meter",
        scale: float = 1.0,
    ) -> None:
        """Initialize the meter. It starts counting at epoch."""
        self.prefix = prefix
        self.scale = scale
        self.clock = clock
        self.epoch = epoch
        self.first_record = epoch
        self.auth = False
        self.profile = "triphase"
        self.mac = mac
        self.clock_offset = 0
        self.offline = False
        self.requests: list[tuple[int, int]] = []
        self._cache: dict[tuple[str, int], float] = {}
        self._nonce = secrets.token_hex(8)

    # Measurements

    def power(self, phase: str, at: int) -> float:
        """Return the average power in W of a minute."""
        return round(self.scale * power(phase, at), 1)

    def energy(self, name: str, start: int, end: int) -> float:
        """Return the energy in Wh of a counter between two times."""
        phases = "abc" if name.startswith("total") else name[0]
        sign = -1 if "ret" in name else 1
        return sum(
            max(0.0, sign * self.power(phase, minute)) / 60
            for minute in range(start, end, 60)
            for phase in phases
        )

    def counter(self, name: str, at: int) -> float:
        """Return a perpetual counter in Wh, updated once a minute."""
        at -= at % 60
        if (name, at) not in self._cache:
            known = [t for (n, t) in self._cache if n == name and t < at]
            start = max(known, default=self.epoch)
            value = self._cache.get((name, start), 0.0)
            self._cache[name, at] = value + self.energy(name, start, at)
        return self._cache[name, at]

    def net(self, start: int, end: int) -> tuple[float, float]:
        """Return netted import and export in kWh."""
        imported = exported = 0.0
        for minute in range(start, end, 60):
            total = sum(self.power(phase, minute) for phase in "abc") / 60000
            if total >= 0:
                imported += total
            else:
                exported -= total
        return imported, exported

    # HTTP

    def app(self) -> web.Application:
        """Return the web interface."""
        app = web.Application()
        app.router.add_get("/shelly", self._shelly)
        app.router.add_get("/rpc/Sys.GetStatus", self._protected(self._sys_status))
        app.router.add_get("/rpc/EMData.GetRecords", self._protected(self._records))
        app.router.add_get("/emdata/0/data.csv", self._protected(self._csv))
        return app

    def _protected(self, handler):
        async def _handle(request: web.Request) -> web.Response:
            if self.offline:
                return web.Response(status=503)
            if self.auth and not self._authorized(request):
                return web.Response(
                    status=401,
                    headers={
                        "WWW-Authenticate": (
                            'Digest qop="auth", realm="shellypro3em-aabbccddeeff", '
                            f'nonce="{self._nonce}", algorithm=SHA-256'
                        )
                    },
                )
            return await handler(request)

        return _handle

    def _authorized(self, request: web.Request) -> bool:
        header = request.headers.get("Authorization", "")
        if not header.startswith("Digest "):
            return False
        fields = {
            key.strip(): value.strip().strip('"')
            for key, _, value in (
                part.partition("=") for part in header[7:].split(", ")
            )
        }

        def sha(text: str) -> str:
            return hashlib.sha256(text.encode()).hexdigest()

        ha1 = sha(f"admin:shellypro3em-aabbccddeeff:{PASSWORD}")
        ha2 = sha(f"GET:{request.raw_path}")
        expected = sha(
            f"{ha1}:{self._nonce}:{fields['nc']}:{fields['cnonce']}:auth:{ha2}"
        )
        return fields["uri"] == request.raw_path and fields["response"] == expected

    async def _shelly(self, request: web.Request) -> web.Response:
        if self.offline:
            return web.Response(status=503)
        return web.json_response(
            {
                "id": f"shellypro3em-{self.mac.lower()}",
                "mac": self.mac,
                "model": "SPEM-003CEBEU",
                "gen": 2,
                "ver": "1.7.5",
                "auth_en": self.auth,
                "profile": self.profile,
            }
        )

    async def _sys_status(self, request: web.Request) -> web.Response:
        return web.json_response({"unixtime": int(self.clock()) + self.clock_offset})

    async def _records(self, request: web.Request) -> web.Response:
        count = max(0, (int(self.clock()) - self.first_record) // 60)
        return web.json_response(
            {"data_blocks": [{"ts": self.first_record, "period": 60, "records": count}]}
        )

    async def _csv(self, request: web.Request) -> web.Response:
        start, end = int(request.query["ts"]), int(request.query["end_ts"])
        self.requests.append((start, end))
        if end - start > 3300 * 60:
            # What firmware 2.x does with large requests.
            return web.Response(text="")
        lines = [",".join(COLUMNS)]
        last = int(self.clock()) // 60 * 60 - 60
        first = max(start, self.first_record)
        lines += [self._row(ts) for ts in range(first, min(end, last) + 1, 60)]
        return web.Response(text="\r\n".join(lines) + "\r\n", content_type="text/csv")

    def _row(self, ts: int) -> str:
        cells = [str(ts)]
        for phase in "abc":
            watt = self.power(phase, ts)
            consumed, returned = max(0, watt) / 60, max(0, -watt) / 60
            amps = abs(watt) / 230
            cells += [
                f"{value:.4f}" for value in (consumed, consumed, returned, returned)
            ]
            cells += ["0.0000", "0.0000", f"{watt + 5:.1f}", f"{watt - 5:.1f}"]
            cells += [f"{abs(watt) + 6:.1f}", f"{abs(watt):.1f}"]
            cells += ["231.500", "228.500", "230.000"]
            cells += [f"{amps + 0.1:.3f}", f"{max(0, amps - 0.1):.3f}", f"{amps:.3f}"]
        cells += ["0.030", "0.010", "0.020"]
        return ",".join(cells)
