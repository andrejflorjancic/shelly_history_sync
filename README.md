# Shelly History Sync

A Home Assistant integration that fills gaps in the long-term statistics of a
**Shelly Pro 3EM** after Home Assistant was down. The meter keeps recording once a
minute, so the missing hours can be read back from it.

- Repairs the statistics of the entities you already have. No duplicate sensors.
- Spreads the energy spike after an outage over the hours in which it was used.
- Repairs the group and template sensors you calculate from your meters as well.
- Writes only through Home Assistant's own statistics functions, never with SQL.
- Starts in dry run mode: you see a report before anything is changed.
- Everything is set up in the UI.

## Requirements

- Home Assistant 2025.11 or later
- A Shelly Pro 3EM in the **triphase** profile, set up in the official Shelly
  integration

Gen1 meters (Shelly 3EM) and the monophase profile are not supported.

## Installation

1. In HACS, open the menu at the top right and select **Custom repositories**.
2. Enter `https://github.com/andrejflorjancic/shelly_history_sync`, select the
   type **Integration** and add it.
3. Find **Shelly History Sync** in HACS, download it and restart Home Assistant.
4. Go to **Settings > Devices & services > Add integration** and select
   **Shelly History Sync**.
5. Select your meter. You are only asked for a password if the meter needs one.

## First run

**Make a backup of your database first.** Imported statistics can't be undone with a
button.

1. Leave **Dry run** turned on.
2. Press **Sync now** on the device page of the integration.
3. Read the report in the notifications. For every outage it shows:
   - the number of missing hours
   - the energy according to the meter and according to the database
   - the calculated final sum next to the one in the database

   The two should be almost the same. Small differences are normal, because Home
   Assistant always trails the meter by up to a minute.
4. If it looks right, turn off **Dry run** in the options and press **Sync now**
   again.

The action `shelly_history_sync.sync` returns the same report with the new sum of
every hour. Its `dry_run` field overrides the option for one run. If you have more than
one meter, `shelly_history_sync.sync_all` syncs all of them and is the better choice for
sensors that combine them.

## How energy is repaired

| Hour | 08 | 09 | 10 | 11 | 12 | 13 |
| --- | --- | --- | --- | --- | --- | --- |
| Before | 0.5 kWh | 0.2 kWh | 0 | 0 | 0 | **4.6 kWh** |
| After | 0.5 kWh | 0.6 kWh | 1.1 kWh | 0.9 kWh | 1.2 kWh | 1.0 kWh |

When Home Assistant starts, it fills the hours it missed by repeating the last known
values. That is why they often show 0 kWh and a flat line instead of nothing at all.
An hour counts as missing if it is empty, or if none of the meter's entities changed.

The last complete hour before the outage and the first hour after it are fixed
points. Only the hours between them get a new sum, so later days can't change.

An outage is skipped if the meter and the database disagree by more than the allowed
difference, for example after the meter was reset. If the meter no longer has all
the records, known hours are filled and the rest of the energy stays in the first
hour after the outage. The report tells you in both cases.

Voltage, current and power are replaced for the same hours, including the two at
either end that were only recorded in part.

## Sensors calculated from your meters

Group and template sensors that use the entities of a meter also stand still during an
outage. They are found automatically, and repaired after the meters. Nothing has to be
configured.

| Sensor | |
| --- | --- |
| Sensor group, *Combine the state of several sensors* | Sum, mean, median, minimum, maximum, range, standard deviation, first available |
| Template sensor from the UI | |
| Template sensor and group from YAML | Uses internals of Home Assistant. If a new version changes them, these sensors are skipped |

- **The formula is applied to every single minute**, because two meters don't peak at the
  same time. The minimum and maximum of an hour are the real ones of the sum.
- **Sensors can depend on each other**, for example a remaining fuse capacity on a total
  current of two meters.
- **Older outages are found too**, even if the meters were repaired long ago. A sensor
  that stood still although its formula says otherwise is repaired as long as the meters
  still have the records.
- **Helpers** (`input_number`, `number`) can be part of a formula. Their current value is
  used, and the report says so.
- **Today's formula is used for the past.** If you changed a template since the outage,
  add the sensor to *Calculated sensors to leave alone*.

Sensors are skipped if their formula needs something the meters don't know: the time
(`now()`), triggers, variables, `this`, or entities of other devices. The report gives the
reason. Utility meters, integral (Riemann sum) and derivative sensors are not supported.

## Options

| Option | Default | |
| --- | --- | --- |
| Entities to repair | all | Enabled entities for energy, power, current and voltage |
| Dry run | on | Report only |
| Sync automatically | off | After a start, and when a meter is back after more than an hour. Repairs the outage once a full hour has been recorded again |
| Delay before the sync | 10 min | |
| Phase netting | off | See below |
| Repair calculated sensors | on | Has to be on for every meter that a sensor uses |
| Calculated sensors to leave alone | none | |
| Period to check | 30 days | Up to 60 |
| Allowed difference | 5 % | Differences below 0.1 kWh are always accepted |

### Phase netting

The official integration has no phase-netted energy, so this adds two statistics,
*net import* and *net export*, which you can select in the Energy dashboard. Import
and export of the three phases are offset against each other for every minute. Your
utility meter may do this over a different interval. While dry run is off, they are
updated every hour.

## Updating from 1.0

*Repair calculated sensors* is on after the update. Turn on **Dry run** once more, or call
`shelly_history_sync.sync_all` with `dry_run: true`, and read what it would change.

## Good to know

- **Only long-term statistics are filled.** The Energy dashboard and statistics
  graphs are repaired. The detailed history graph still shows the gap.
- **Voltage, current and per-phase energy are disabled by default** in the Shelly
  integration. An entity can only be repaired if it was enabled before the outage.
- **Short outages** in which no full hour is missing are not touched.
- **Right after a restart** the report may say that an outage can't be repaired yet.
  Home Assistant first has to record one full hour.
- **Cost sensors** of the Energy dashboard are separate entities and not corrected.
- **The meter's clock must be right.** If the meter has no internet access, give it a
  local NTP server. The sync refuses to run if the clock is off by over two minutes.
- The meter keeps at least 45 days. Data is requested in pieces of six hours, because
  firmware 2.x returns nothing for large exports.

## Development

```shell
pip install -r requirements_test.txt
pytest
```

The tests run Home Assistant's real recorder against a simulated meter.
