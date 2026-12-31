"""Constants for the Shelly History Sync integration."""

from __future__ import annotations

from logging import Logger, getLogger
from typing import Final

LOGGER: Logger = getLogger(__package__)

DOMAIN: Final = "shelly_history_sync"
SHELLY_DOMAIN: Final = "shelly"

# All Shelly Pro 3EM variants (120 A, 3CT63, 400 A) share this model prefix.
PRO_3EM_MODEL_PREFIX: Final = "SPEM-003"

CONF_MAC: Final = "mac"
CONF_SENSORS: Final = "sensors"
CONF_DRY_RUN: Final = "dry_run"
CONF_AUTO_SYNC: Final = "auto_sync"
CONF_STARTUP_DELAY: Final = "startup_delay"
CONF_LOOKBACK_DAYS: Final = "lookback_days"
CONF_TOLERANCE: Final = "tolerance"
CONF_PHASE_NETTING: Final = "phase_netting"
CONF_SYNC_DERIVED: Final = "sync_derived"
CONF_EXCLUDE_DERIVED: Final = "exclude_derived"

DEFAULT_DRY_RUN: Final = True
DEFAULT_AUTO_SYNC: Final = False
DEFAULT_STARTUP_DELAY: Final = 10
DEFAULT_LOOKBACK_DAYS: Final = 30
DEFAULT_TOLERANCE: Final = 5
DEFAULT_PHASE_NETTING: Final = False
DEFAULT_SYNC_DERIVED: Final = True

MAX_LOOKBACK_DAYS: Final = 60

SERVICE_SYNC: Final = "sync"
SERVICE_SYNC_ALL: Final = "sync_all"
ATTR_CONFIG_ENTRY_ID: Final = "config_entry_id"

HOUR: Final = 3600

# Below this many kWh a difference is never treated as a mismatch. It covers the
# minute or so by which Home Assistant always trails the meter.
MIN_TOLERANCE_KWH: Final = 0.1

# Hourly statistics are compiled just after the hour, and the meter writes its
# last minute a little later still. Never touch an hour younger than this.
SETTLE_MINUTES: Final = 5

# If the meter's clock is off by more than this, its records would land in the
# wrong hours, so nothing is imported.
MAX_CLOCK_DRIFT_SECONDS: Final = 120

# How often an automatic run is repeated (once an hour) while it is still waiting
# for the first complete hour after an outage, or for the meter to come online.
MAX_AUTO_RETRIES: Final = 24

# After automatic syncs, wait this long for other meters before the sensors that
# combine them are repaired.
DERIVED_DEBOUNCE_SECONDS: Final = 15

# A meter that was away for less than this can't have missed a full hour.
MIN_RECOVERY_SECONDS: Final = HOUR

# Entities of the official Shelly integration that can be filled. The key is the
# part of the entity's unique ID after the MAC address.
ENERGY_SENSORS: Final[dict[str, str]] = {
    "emdata:0-total_act": "total_act",
    "emdata:0-total_act_ret": "total_act_ret",
    "emdata:0-a_total_act_energy": "a_total_act_energy",
    "emdata:0-b_total_act_energy": "b_total_act_energy",
    "emdata:0-c_total_act_energy": "c_total_act_energy",
    "emdata:0-a_total_act_ret_energy": "a_total_act_ret_energy",
    "emdata:0-b_total_act_ret_energy": "b_total_act_ret_energy",
    "emdata:0-c_total_act_ret_energy": "c_total_act_ret_energy",
}
MEASUREMENT_SENSORS: Final[dict[str, str]] = {
    "em:0-total_act_power": "total_act_power",
    "em:0-a_act_power": "a_act_power",
    "em:0-b_act_power": "b_act_power",
    "em:0-c_act_power": "c_act_power",
    "em:0-total_current": "total_current",
    "em:0-a_current": "a_current",
    "em:0-b_current": "b_current",
    "em:0-c_current": "c_current",
    "em:0-n_current": "n_current",
    "em:0-a_voltage": "a_voltage",
    "em:0-b_voltage": "b_voltage",
    "em:0-c_voltage": "c_voltage",
}

# Unit of the values calculated from the meter's records.
NATIVE_UNITS: Final[dict[str, str]] = {
    **dict.fromkeys(ENERGY_SENSORS.values(), "Wh"),
    **{
        name: "W" if name.endswith("power") else "V" if "voltage" in name else "A"
        for name in MEASUREMENT_SENSORS.values()
    },
}
