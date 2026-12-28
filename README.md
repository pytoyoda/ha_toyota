[![License](https://img.shields.io/github/license/pytoyoda/ha_toyota)](LICENSE)
[![hacs_badge](https://img.shields.io/badge/HACS-Default-orange.svg)](https://github.com/hacs/integration)
![Version](https://img.shields.io/github/v/release/pytoyoda/ha_toyota)
![Downloads](https://img.shields.io/github/downloads/pytoyoda/ha_toyota/total)
[![CodeQL](https://github.com/pytoyoda/ha_toyota/actions/workflows/codeql.yml/badge.svg)](https://github.com/pytoyoda/ha_toyota/actions/workflows/codeql.yml)
[![Code Coverage](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2Fpytoyoda%2Fha_toyota%2Fbadges%2Fcoverage.json)](https://github.com/pytoyoda/ha_toyota/actions/workflows/testing.yml)

<p align="center">
    <img src="https://brands.home-assistant.io/_/toyota/icon@2x.png" alt="logo" height="200">
</p>

<h2 align="center">Toyota EU community integration</h2>

<p align="center">
    This custom integration aims to provide plug-and-play integration for your Toyota vehicle.
</p>

## Summary

- [About](#about)
  - [Upgrading to 4.0.0](#upgrading-to-400)
- [Features](#features)
  - [Overview](#overview)
  - [Binary sensor(s)](#binary-sensors)
  - [Device tracker(s)](#device-trackers)
  - [Lock(s)](#locks)
  - [Climate](#climate)
  - [Select(s)](#selects)
  - [Switch(es)](#switches)
  - [Sensor(s)](#sensors)
  - [Button(s)](#buttons)
  - [Service(s)](#services)
  - [Charging schedules card](#charging-schedules-card)
  - [Smart status refresh](#smart-status-refresh)
  - [Statistics sensors](#statistics-sensors)
    - [Important](#important)
    - [Attributes available](#attributes-available)
- [Getting started](#getting-started)
  - [Prerequisites](#prerequisites)
  - [HACS installation (Recommended)](#hacs-installation-recommended)
  - [Manual Installation](#manual-installation)
    - [Git clone method](#git-clone-method)
    - [Copy method](#copy-method)
  - [Integration Setup](#integration-setup)
  - [Configuration](#configuration)
- [Contribution](#contribution)
  - [License](#license)
- [Credits](#credits)

## About

This is a custom integration the retrieves' data from the
Toyota EU MyToyota ctpa-oneapi API and makes them available in Home Assistant as different types of sensors.
As there is no official API from Toyota, I will try my best to keep
it working, but there are no promises.

With Version 2.0.0 the toyota Custom Component only supports the new Toyota ctpa-oneapi API!
This means that this version is **no longer compatible** with your vehicle **if you are still using the old [MyT](https://play.google.com/store/apps/details?id=app.mytoyota.toyota.com.mytoyota) app**! Before updating, please make sure that you are already using the new [MyToyota](https://play.google.com/store/apps/details?id=com.toyota.oneapp.eu) app and that your vehicle has already been migrated to the new API.

**If you already have an installation of the custom component, make sure when updating to a version >= 2.0 to completely remove the previous installation from your Home Assistant devices and HACS!
You should then perform a reboot and can then reinstall the custom component via HACS again.**

### Upgrading to 4.0.0

- **Hazard lights are now a button.** `switch.<you_car_alias>_hazard_lights` is
  gone, because Toyota's API only knows a hazard-light "on" command and turning
  the switch off always failed. Use `button.<you_car_alias>_hazard_lights`
  instead. Home Assistant lists the old switch as no longer provided. Point
  your automations and dashboards to the new button, there is no automatic
  migration.

## Features

Only Europe is supported.
See [here](https://github.com/widewing/ha-toyota-na) for North America.

**Disclaimer: Features available depends on your car model and year.**

### Overview

- VIN (Vehicle Identification Number) sensor
- Fuel, battery and odometer information
- Current day, week, month and year statistics.
- Door and door lock sensors, including hood and trunk sensor.
- Remote door lock/unlock.
- Remote climate control (start/stop, target temperature, front/rear
  defrost, seat-heater levels, steering-wheel heater).
- Recent trips (rolling per-vehicle cache with route data).
- Diagnostic sensors for fetch health and cache freshness.
- Smart status refresh: wake the vehicle on demand or automatically when it
  has just stopped, mimicking the Toyota app's two-stage protocol so that
  lock/door/window/hood state reflects reality instead of getting stuck stale.
- Per-vehicle button to trigger a manual wake from the dashboard, plus a
  `toyota.refresh_vehicle_status` service for use in automations.

### Binary sensor(s)

| <div style="width:250px">Name</div>            | Description                                                                                                                                                                                                                                                                                           |
| ---------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `binary_sensor.<you_car_alias>_hood`           | If the hood is open of not.                                                                                                                                                                                                                                                                           |
| `binary_sensor.<you_car_alias>_*_door`         | Door sensors, one is created for each door and trunk.                                                                                                                                                                                                                                                 |
| `binary_sensor.<you_car_alias>_*_lock`         | Lock sensors, one is created for each door and trunk.                                                                                                                                                                                                                                                 |
| `binary_sensor.<you_car_alias>_*_window`       | Window sensors, one is created for window.                                                                                                                                                                                                                                                            |
| `binary_sensor.<you_car_alias>_vehicle_health` | Problem sensor for the vehicle health report: `on` when warning lights are active. See below.                                                                                                                                                                                                         |
| `binary_sensor.<you_car_alias>_driving`        | Best-effort driving/parked status, inferred from odometer changes between poll cycles. **Not a live GPS/ignition signal** - it can lag by up to your configured polling interval (default 6 minutes; see `polling_interval_minutes`). Reads `unknown` until the odometer has been read at least once. |

The `vehicle_health` sensor is a problem sensor: it is `on` while the car reports
at least one active warning light and `off` when the list is empty. It reads
`unknown` until Toyota has reported vehicle health at all. Details are in the
`warning_lights` sensor.

When the underlying vehicle status payload is missing a field (cold cache
on first start, vehicle that does not report that field), these sensors
read as `unknown` rather than falsely reporting `open` / `unlocked`.

### Device tracker(s)

| <div style="width:250px">Name</div> | Description                         |
| ----------------------------------- | ----------------------------------- |
| `device_tracker.<you_car_alias>`    | Shows you last parking information. |

### Lock(s)

| <div style="width:250px">Name</div> | Description                                                                                          |
| ----------------------------------- | ---------------------------------------------------------------------------------------------------- |
| `lock.<you_car_alias>_door_lock`    | Remote lock/unlock for all doors. Only created for vehicles that report door lock/unlock capability. |

The entity shows `assumed_state` immediately after a command (optimistic),
then reconciles against the car's next reported lock telemetry so a
rejected command (e.g. car unlocked with a key inside) doesn't silently
show as locked.

### Climate

| <div style="width:250px">Name</div> | Description                                                                                                                                                                                                                                                                                              |
| ----------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `climate.<you_car_alias>_climate`   | Remote climate control. Only created for vehicles that report climate/remote-engine-start capability. The `remote_status` attribute is Toyota's own state (`stopped` / `starting` / `running` / `stopping`): the HVAC mode shows `starting` as on, but only `running` means the car confirmed the start. |

Supports `off`/`heat_cool` HVAC modes, target temperature (18-29 °C), and a
preset mode for the front/rear defroster (`none` / `front_defrost` /
`rear_defrost` / `both_defrost`). Per-seat heater level and steering-wheel
heater state are surfaced as `extra_state_attributes` here too, but are
independently controllable via the `select.*_seat_heater_*` and
`switch.*_steering_wheel_heater` entities below.

Toyota's remote API has no settings-only write - starting climate, changing
a seat-heater level, or toggling the steering-wheel heater all send the
same `POST /v2/remote/climate-control` "start" command with the full
desired body (matching the MyToyota app's own behavior).

> [!WARNING]
> Toyota enforces a strict per-ignition-cycle quota on remote climate
> starts: a maximum of **2 starts, or 20 cumulative minutes**, between two
> physical ignition (READY mode) cycles. Every climate "start" - whether
> from the climate entity, a seat-heater select, or the steering-wheel
> heater switch - consumes one unit of that quota. Toggling several of
> these individually within a short time (e.g. a scene or a few quick
> dashboard taps) can exhaust the quota within seconds and lock out remote
> climate control until the car is physically started. Use the
> `toyota.start_climate` service (see [Service(s)](#services)) to set
> temperature, defrost, steering heater and seat heaters together in a
> single call - one call, one quota unit, regardless of how many settings
> you change.

### Select(s)

| <div style="width:250px">Name</div>                 | Description                                                                  |
| --------------------------------------------------- | ---------------------------------------------------------------------------- |
| `select.<you_car_alias>_seat_heater_driver`         | Driver seat heater level: `off` / `low` / `medium` / `high` / `ventilation`. |
| `select.<you_car_alias>_seat_heater_passenger`      | Front passenger seat heater level.                                           |
| `select.<you_car_alias>_seat_heater_rear_driver`    | Rear driver-side seat heater level.                                          |
| `select.<you_car_alias>_seat_heater_rear_passenger` | Rear passenger-side seat heater level.                                       |

Only the seats your vehicle actually reports get an entity - a car without
rear seat heaters won't show those two. Seats (and the steering heater) that
the vehicle's capabilities flag as not remotely controllable are skipped too,
even if the climate settings echo them as `off`. Picking a level (re)starts remote
climate control, since Toyota's API has no way to change it independently.
See the [climate quota warning](#climate) above - prefer
`toyota.start_climate` when setting multiple seat heaters (and/or the
steering heater, defrost, temperature) at once.

### Switch(es)

| <div style="width:250px">Name</div>            | Description                                                                            |
| ---------------------------------------------- | -------------------------------------------------------------------------------------- |
| `switch.<you_car_alias>_steering_wheel_heater` | On/off control for the steering-wheel heater. Only created if your vehicle reports it. |

Same caveat as the seat-heater selects: toggling the steering-wheel heater
(re)starts remote climate control. See the
[climate quota warning](#climate) above.

### Sensor(s)

| <div style="width:250px">Name</div>                    | Description                                                                                                                                   |
| ------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------- |
| `sensor.<you_car_alias>_vin`                           | Static data about your car.                                                                                                                   |
| `sensor.<you_car_alias>_odometer`                      | Odometer information.                                                                                                                         |
| `sensor.<you_car_alias>_fuel_level`                    | Fuel level information.                                                                                                                       |
| `sensor.<you_car_alias>_fuel_range`                    | Fuel range information.                                                                                                                       |
| `sensor.<you_car_alias>_battery_level`                 | Battery level information.                                                                                                                    |
| `sensor.<you_car_alias>_phev_usable_battery_level`     | Usable-for-EV-driving battery level (plug-in hybrids only); separate from `battery_level`, which may report a higher, non-usable value.       |
| `sensor.<you_car_alias>_battery_range`                 | Battery range information.                                                                                                                    |
| `sensor.<you_car_alias>_battery_range_ac`              | Battery range information when AC is on.                                                                                                      |
| `sensor.<you_car_alias>_total_range`                   | Information about combined fuel and battery range.                                                                                            |
| `sensor.<you_car_alias>_charging_status`               | Charging status\*                                                                                                                             |
| `sensor.<you_car_alias>_charging_schedules`            | Number of reported recurring charging schedules, with details and IDs in its attributes. See [Charging schedules](#charging-schedules).       |
| `sensor.<you_car_alias>_next_scheduled_charging_start` | Next enabled recurring charging start; see [Charging schedules](#charging-schedules) for time-zone requirements.                              |
| `sensor.<you_car_alias>_remaining_charge_time`         | Remaining minutes until charging is complete.                                                                                                 |
| `sensor.<you_car_alias>_current_day_stats`             | Statistics for current day.                                                                                                                   |
| `sensor.<you_car_alias>_current_week_stats`            | Statistics for current week.                                                                                                                  |
| `sensor.<you_car_alias>_current_month_stats`           | Statistics for current month.                                                                                                                 |
| `sensor.<you_car_alias>_current_year_stats`            | Statistics for current year.                                                                                                                  |
| `sensor.<you_car_alias>_last_service`                  | Date of the vehicle's last service; attributes include full service history detail (operations, notes, dealer).                               |
| `sensor.<you_car_alias>_notifications`                 | Number of Toyota app notifications; attributes include the most recent ones (masked VIN).                                                     |
| `sensor.<you_car_alias>_recent_trips`                  | Rolling cache of the most recent trips (see [Recent trips](#configuration) option); attributes include per-trip data with optional route.     |
| `sensor.<you_car_alias>_last_trip_score`               | Overall driving score of the most recently cached trip.                                                                                       |
| `sensor.<you_car_alias>_cabin_temperature`             | Current cabin temperature, from climate status.                                                                                               |
| `sensor.<you_car_alias>_warning_lights`                | Number of active dashboard warning lights, with detail attributes.                                                                            |
| `sensor.<you_car_alias>_last_service_detail`           | Date of the most recent service record; attributes include the full service history list.                                                     |
| `sensor.<you_car_alias>_average_speed_week`            | Average speed from the current week's trip summary.                                                                                           |
| `sensor.<you_car_alias>_last_successful_fetch`         | Diagnostic: timestamp of the last successful refresh.                                                                                         |
| `sensor.<you_car_alias>_last_refresh_error`            | Diagnostic: timestamp of the last error refreshing data from Toyota (HTTP/network - not a vehicle fault).                                     |
| `sensor.<you_car_alias>_last_refresh_error_code`       | Diagnostic: HTTP status or exception class of the last refresh error; reads `none` while no error has occurred yet.                           |
| `sensor.<you_car_alias>_status_last_reported_by_car`   | Diagnostic: `occurrence_date` of the most recent `/v1/global/remote/status` payload (i.e. when the car last transmitted its lock/door state). |
| `sensor.<you_car_alias>_status_refresh_state`          | Diagnostic: smart-refresh state (`active` / `soft_disabled_unreachable` / `hard_disabled_auto` / `hard_disabled_user`).                       |

\* _Possible charging states_: `Charge complete` | `Charging` | `Not connected` | `Plugged in`

Some sensors depend on your car model/year and Toyota account capabilities
and may not appear for every vehicle (e.g. `cabin_temperature` needs climate
status support).

### Button(s)

| <div style="width:250px">Name</div>                       | Description                                                                                                                                                                                                           |
| --------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `button.<you_car_alias>_refresh_vehicle_status`           | One-tap wake. Wraps `toyota.refresh_vehicle_status` for the corresponding vehicle.                                                                                                                                    |
| `button.<you_car_alias>_refresh_recent_trips`             | Wraps `toyota.refresh_recent_trips` (fetches `max_recent_trips`, or 5 if disabled/unset).                                                                                                                             |
| `button.<you_car_alias>_refresh_electric_realtime_status` | Wraps `toyota.refresh_electric_realtime_status`. Only created for EV/PHEV vehicles.                                                                                                                                   |
| `button.<you_car_alias>_charge_now`                       | Sends the remote charge-now command. Only created when the vehicle explicitly reports the `next_charge` or `charge_management` capability.                                                                            |
| `button.<you_car_alias>_sound_buzzer`                     | Sends the remote buzzer/horn-warning command. Only created for vehicles that report buzzer capability.                                                                                                                |
| `button.<you_car_alias>_hazard_lights`                    | Sends the remote hazard-light (flasher) command. The lights switch off again on their own. Only created for vehicles that report hazard-light capability. Replaces the former `switch.<you_car_alias>_hazard_lights`. |

### Service(s)

| Service                                   | Description                                                                                                                                                            |
| ----------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `toyota.refresh_vehicle_status`           | Wakes the vehicle's cellular modem and fetches a fresh door / lock / window / hood payload. Targets one or more `device_id`.                                           |
| `toyota.refresh_recent_trips`             | Fetches the most recent trips (with route data) and replaces the `recent_trips` sensor's cache.                                                                        |
| `toyota.refresh_electric_realtime_status` | Wakes the vehicle to force a fresh read of the EV realtime status (battery level, charging state, range).                                                              |
| `toyota.set_charging_time`                | Sets a one-day charging time without modifying recurring schedules. See [Charging schedules](#charging-schedules).                                                     |
| `toyota.create_charging_schedule`         | Creates one recurring vehicle charging schedule. See [Charging schedules](#charging-schedules).                                                                        |
| `toyota.update_charging_schedule`         | Replaces one recurring vehicle charging schedule by ID. See [Charging schedules](#charging-schedules).                                                                 |
| `toyota.delete_charging_schedule`         | Deletes one recurring vehicle charging schedule by ID. See [Charging schedules](#charging-schedules).                                                                  |
| `toyota.apply_charging_schedules`         | Reconciles all recurring schedules for one vehicle in one staged, notification-paced batch. Used by the dashboard card.                                                |
| `toyota.start_climate`                    | Sends temperature, defrost, steering-wheel heater and/or seat-heater levels as **one** consolidated climate-control start - see the [climate quota warning](#climate). |
| `toyota.get_trip_route`                   | Read-only: returns the cached GPS route polyline for a single cached trip, by trip id.                                                                                 |
| `toyota.fetch_trip_history`               | Backfill: pages through every trip Toyota still serves and stores it permanently. See [Trip history](#trip-history).                                                   |
| `toyota.get_trip_history`                 | Read-only: returns the stored trip history (newest first) as a response. See [Trip history](#trip-history).                                                            |

Service fields:

| Service                         | Field                                                                                                                                                                                            | Default | Description                                                                                                        |
| ------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ------- | ------------------------------------------------------------------------------------------------------------------ |
| `toyota.refresh_vehicle_status` | `timeout_seconds`                                                                                                                                                                                | `60`    | How long to wait for the car to transmit fresh data before returning (10 - 180).                                   |
| `toyota.refresh_recent_trips`   | `limit`                                                                                                                                                                                          | -       | How many recent trips to fetch (1 - 50, required). Replaces the entire cache.                                      |
| `toyota.start_climate`          | `temperature`, `front_defroster`, `rear_defogger`, `steering_heater`, `seat_heater_driver`, `seat_heater_passenger`, `seat_heater_rear_driver`, `seat_heater_rear_passenger`, `duration_minutes` | -       | All optional; any field left unset keeps the vehicle's last-read value. See below.                                 |
| `toyota.get_trip_route`         | `trip_id`                                                                                                                                                                                        | -       | UUID of the cached trip whose route to return (required). Match the `id` field on an item in the sensor's `trips`. |
| `toyota.fetch_trip_history`     | `days`, `to_date`                                                                                                                                                                                | `400`   | How far back to look (1 - 1100 days) and an optional `YYYY-MM-DD` end of the window (default today).               |
| `toyota.get_trip_history`       | `from_date`, `include_location`                                                                                                                                                                  | -       | Only trips starting on/after `from_date`; start/end coordinates are left out unless `include_location` is `true`.  |

`toyota.start_climate` fields, in detail:

- `temperature` - target cabin temperature (18-29 °C).
- `front_defroster` / `rear_defogger` / `steering_heater` - on/off booleans.
- `seat_heater_driver` / `seat_heater_passenger` / `seat_heater_rear_driver` /
  `seat_heater_rear_passenger` - `off` / `heater` / `ventilation` (the modes
  Toyota's API accepts; `ventilation` needs ventilated seats). The legacy
  levels `low` / `medium` / `high` are still accepted and sent as `heater`.
- `duration_minutes` - how many minutes remote climate should run for
  (1 - 20); leave unset to use Toyota's default duration.

`toyota.start_climate` fails (an error in the UI, and a stopped script or
automation) when Toyota rejects the start, the request gets no answer, the
call names no vehicle as `device_id`, or the targeted vehicle isn't loaded.
Every targeted vehicle is still tried first.
Add `continue_on_error: true` to the step if a script should carry on anyway.
Toyota accepting a start is not the car confirming it: the climate entity
shows the start once the car reports it, which can take 20-45 seconds when
the car has been asleep.

Use sparingly: `refresh_vehicle_status` and `refresh_electric_realtime_status`
each use a small amount of cellular airtime and 12 V battery. For routine
polling, the integration's smart strategy already picks the right moments
(see below).

### Trip history

Toyota only serves roughly the last 365 days of trips, and the recent-trips
cache keeps just the latest few. The integration can therefore keep a compact,
permanent per-vehicle trip history in `.storage/toyota.trips_history.<entry_id>`.
This is **opt-in**: switch on _Keep a permanent trip history_ in the integration
options (it stores timestamps and start/end coordinates indefinitely). While it
is off nothing is stored and both services refuse to run.

- Every trip that passes through the recent-trips cache is added automatically
  when _Recent trips to keep in cache_ is above zero. Copying cached trips
  into history uses no extra API calls and skips duplicate IDs. Switching
  the option off stops the sync. Stored data stays on disk until you delete
  the storage file.
- Each stored trip holds id, start/end time, start/end coordinates, stats
  (distance, duration, speed, fuel, EV time/distance), scores and a behaviour
  count. Route polylines are **not** stored (roughly 0.8 KB per trip).
- Call `toyota.fetch_trip_history` to backfill everything Toyota still
  returns (re-run it after long downtime to close gaps). It pages 50 trips per request with a short pause between requests
  and returns a summary (`pages`, `fetched`, `added`, `total`, ...).
- When two new trips reveal a gap, automatic recovery also requests one
  page of up to 50 trips without downloading their routes. If that page
  fails, the two trips already fetched are still saved to history.
- Both the cache and automatic recovery require start and end coordinates.
  Only the explicit backfill stores trips with missing GPS data.
- Read the history with `toyota.get_trip_history` (`return_response: true`).
  Coordinates are only included with `include_location: true`.

### Charging schedules

The charging schedules sensor reports the number of recurring schedules and
includes their IDs and settings as attributes. The next scheduled charging
start sensor shows the next enabled start, or unknown if no upcoming start is
available. It calculates the timestamp using Home Assistant's
configured time zone, which must match the vehicle's schedule time zone.

The `toyota.set_charging_time` action sets a one-day charging time without
changing recurring schedules. Use the `toyota.create_charging_schedule`,
`toyota.update_charging_schedule` and `toyota.delete_charging_schedule` actions
to manage recurring schedules.

For recurring schedule actions, select one vehicle per action. Create and
update require `enabled`, `charge_type`, `days` (a non-empty list of `mon`
through `sun`) and `start_time`; `startEnd` also requires `end_time`, while
`startOnly` must omit it. Update replaces the complete schedule; update and
delete require the `schedule_id` shown in the charging schedules sensor.
Times use the vehicle's local schedule time. Toyota's acknowledgement does
not confirm the vehicle applied the change: check the sensor or MyToyota app
before retrying, especially after a timeout.

### Charging schedules card

The integration automatically registers a custom Lovelace card named
**Toyota charging schedules**. It is not added to Home Assistant's device page
automatically; add it to any dashboard, either from the card picker or with:

```yaml
type: custom:toyota-charging-schedules-card
entity: sensor.<vehicle_alias>_charging_schedules
```

The card provides one vehicle-level editor for all recurring charging
schedules:

- add and delete schedules, up to Toyota's five-schedule limit;
- enable or disable each schedule;
- edit start time and optional end time with an Android-style, 5-minute clock
  picker;
- select active weekdays;
- collapse schedules for a compact overview;
- stage several changes and revert or apply them together.

Applying a batch sends each changed schedule separately. Before the next
change is submitted, the integration waits for Toyota's matching notification
so it does not overload the vehicle while the previous remote command is still
being processed. Notification polling is limited to one request every 10
seconds. A matching notification is only a synchronization barrier: Toyota
may use the same category for successful and failed operations, so it does not
mean the schedule change itself succeeded. The final vehicle refresh and card
state comparison determine what Toyota applied. When a schedule is replaced,
the integration updates a vacated
existing ID instead of deleting first and recreating it. If a later confirmed
write fails, attempted updates are restored on a best-effort basis, even when
their confirmation timed out. Newly created IDs are removed when they can be
identified from a follow-up schedule read. Deleted schedules that no longer
appear are recreated on a best-effort basis, possibly with a different Toyota
ID. The card always reloads reported vehicle state afterward. The card also
sends the schedule state on which its draft was based; Apply is rejected if
Home Assistant has since reported different schedules, preventing a dirty
draft from accidentally deleting an externally added schedule. Toyota's remote
API is not transactional, so a timeout whose result is not reported by the
vehicle can still require checking the MyToyota app. After all writes are
acknowledged, one realtime electric status refresh attempts to synchronize the
vehicle's reported schedules. This is best-effort and is triggered by an
explicit Apply action; it uses the vehicle modem and a small amount of 12 V
battery. A refresh failure does not turn an already completed batch into a
failed action.

While commands are being submitted and refreshed, the card shows the
anticipated state and blocks further edits. It automatically updates and
unlocks when Home Assistant receives matching vehicle data. If synchronization
does not complete, it returns to the last reported state after 30 seconds.
If the action fails, the user's draft remains editable so it can be corrected
or retried instead of being discarded.

### Smart status refresh

Lock / door / window / hood data tends to get stuck stale. The Toyota mobile
app issues a `POST /v1/global/remote/refresh-status` to wake the vehicle's
modem before reading `/v1/global/remote/status`; doing the same in this
integration empirically gives fresher payloads and reduces (but does not
eliminate) the `429 APIGW-403` responses on the GET. We do not have a
confirmed model for every 429 - some 429s are unrelated to cache state and
look random - so the integration treats this as a best-effort improvement
rather than a guarantee. When this option is on (default), the integration
fires the wake POST under specific triggers; each wake costs a small amount
of cellular airtime and 12 V battery, so the strategy gates WHEN to fire one:

- **`just_stopped`**: the integration detects via the odometer that the vehicle
  was driving last cycle and is stationary now, and fires a wake POST. A
  configurable number of follow-up POSTs is fired on the immediately
  following coordinator cycles (default 2 total POSTs per stop event) to
  catch state the user changes shortly after stopping - locking the doors,
  opening the trunk to grab bags, etc. - which trigger fresh modem reports
  that the followup POSTs' poll loops pick up. This is the main path that
  aims to address the stuck-stale reports in [#87], [#137], [#157],
  [#190], [#229], [#281] and [#284] without any user action.
- **`service_call`**: the user fires `toyota.refresh_vehicle_status` (via the
  per-vehicle button or an automation). Bypasses soft-disable.
- **`idle_wake`** (opt-in, default off): wakes the vehicle every N hours
  even if it has not moved. Useful for cars that sit unused for days.
- **`cache_stale`**: a regular GET if the cached payload is older than the
  configured `max_cache_age_minutes` (default 30 minutes).

Cars that do not respond to the wake POST (deeply parked Aygo, etc.) are
**soft-disabled per VIN** after a configurable number of failed wakes (default
3). Soft-disable auto-clears as soon as the car shows any sign of life
(driving event, external app refresh, manual service call). Vehicles whose
Toyota account does not support `/refresh-status` at all are **hard-disabled**
automatically; the user clears this by toggling the master switch off then on.

[#87]: https://github.com/pytoyoda/ha_toyota/issues/87
[#137]: https://github.com/pytoyoda/ha_toyota/issues/137
[#157]: https://github.com/pytoyoda/ha_toyota/issues/157
[#190]: https://github.com/pytoyoda/ha_toyota/issues/190
[#229]: https://github.com/pytoyoda/ha_toyota/issues/229
[#281]: https://github.com/pytoyoda/ha_toyota/issues/281
[#284]: https://github.com/pytoyoda/ha_toyota/issues/284

### Statistics sensors

#### Important

When starting a new week, month or year, it will not show any information before your first trip. Even though a new month starts on the 1, you will need to wait for the 2 of the month before it is able to show you current month stats. This due to a limitation in Toyota API. This limitation also applies to weeks.
Due to this, this integration will list sensors as unavailable when no data is available.

#### Attributes available

**Disclaimer: Attributes available depends on your car model and year.**

All values will show `None` if no data is available for the period.

| Attribute               | Description                                                                     |
| ----------------------- | ------------------------------------------------------------------------------- |
| `Distance`              | Distance driven (Displayed as sensor value).                                    |
| `Average_speed`         | The average speed in the respective period (can be km/h or mph).                |
| `Countries`             | The countries travelled through in the respective period.                       |
| `Duration`              | The total driving time in the respective period.                                |
| `Hybrid_score`          | Toyota's eco-driving/hybrid score (0-100) for the respective period.            |
| `Total_fuel_consumed`   | The total fuel consumption in the respective period (can be litres or gallons). |
| `Average_fuel_consumed` | The average fuel consumption in the respective period (can be l/100km or mpg).  |
| `EV_distance`           | The driving distiance in EV mode in the respective period .                     |
| `EV_duration`           | The driving time in EV mode in the respective period .                          |
| `From_date`             | Start date of the calculation period.                                           |
| `To_date`               | End date of the calculation period.                                             |

## Getting started

### Prerequisites

Use Home Assistant build 2026.1.0 or above.

If you can confirm that it is working as advertised on older version please open a PR.

**Note:** It is **_only_** tested against latest, but should work on older versions too.

**Note:** Future updates may change which version are required.

### HACS installation (Recommended)

The integration is part of the default Marketplace repositories, so no custom repository is needed.
Open Settings->Marketplace and search for `Toyota EU community integration` under integrations.
You can choose to install a specific version or from main (Not recommended).

If you added this repository as a custom repository in HACS earlier, you can remove that entry. Your installation keeps working.

### Manual Installation

1. Open the directory with your Home Assistant configuration (where you find `configuration.yaml`,
   usually `~/.homeassistant/`).
2. If you do not have a `custom_components` directory there, you need to create it.

#### Git clone method

This is a preferred method of manual installation, because it allows you to keep the `git` functionality,
allowing you to manually install updates just by running `git pull origin main` from the created directory.

Now you can clone the repository somewhere else and symlink it to Home Assistant like so:

1. Clone the repo.

   ```shell
   git clone https://github.com/pytoyoda/ha_toyota.git
   ```

2. Create the symlink to `toyota` in the configuration directory.
   If you have non-standard directory for configuration, use it instead.

   ```shell
   ln -s ha_toyota/custom_components/toyota ~/.homeassistant/custom_components/toyota
   ```

#### Copy method

1. Download [ZIP](https://github.com/pytoyoda/ha_toyota/archive/main.zip) with the code.
2. Unpack it.
3. Copy the `custom_components/toyota/` from the unpacked archive to `custom_components`
   in your Home Assistant configuration directory.

### Integration Setup

- Browse to your Home Assistant instance.
- In the sidebar click on [Configuration](https://my.home-assistant.io/redirect/config).
- From the configuration menu select: [Integrations](https://my.home-assistant.io/redirect/integrations).
- In the bottom right, click on the [Add Integration](https://my.home-assistant.io/redirect/config_flow_start?domain=toyota) button.
- From the list, search and select “Toyota Connected Services”.
- Follow the instruction on screen to complete the set-up.
- After completing, the Toyota Connected Services integration will be immediately available for use.

### Configuration

After setup, options can be tuned per integration entry from
**Settings → Devices & Services → Toyota Connected Services → Configure**.
Defaults are tuned for a typical daily-driven car.

| Option                                             | Default | Range    | Description                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| -------------------------------------------------- | ------- | -------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Polling interval (minutes)**                     | 6       | 0 - 1440 | How often the integration polls Toyota for fresh data. Lower values may hit rate limits. 0 disables automatic polling entirely (data still updates on manual refresh via the button/service).                                                                                                                                                                                                                                                                                                             |
| **Recent trips to keep in cache (0 = disabled)**   | 1       | 0 - 20   | Populates a per-vehicle `recent_trips` sensor with the last N trips (route waypoints + per-trip stats), suitable for journey-viewer custom cards. 0 disables auto-fetch entirely (no extra API calls). 1-20 (default 1) enables automatic updates. The cache survives an HA restart. The `toyota.refresh_recent_trips` service and the "Refresh recent trips" button work regardless of this setting.                                                                                                     |
| **Retain last good data on transient failures**    | off     | toggle   | When a refresh fails (HTTP 429, timeout, connection error), keep the last successful per-vehicle data in place instead of flipping to `unavailable`. The diagnostic sensors above still surface the underlying failure.                                                                                                                                                                                                                                                                                   |
| **Refresh vehicle status remotely**                | on      | toggle   | Master switch for the smart status refresh feature. Scope is only the `/v1/global/remote/status` endpoint (door / window / lock / hood); other data is fetched every cycle regardless. Disable for vehicles whose Toyota account does not support `/refresh-status`; the integration also auto-disables this for you when it detects unsupported responses. **When this option is OFF, the four options below (idle wake, failed-wake threshold, status cache age, wake POSTs per stop) have no effect.** |
| **Wake idle vehicle every N hours (0 = disabled)** | 0       | 0 - 72   | Wake the car periodically even if it has not moved. Useful for cars that sit unused for days where you still want fresh lock state. 0 disables the feature; 1-72 fires a wake POST every N hours. Off by default to spare 12 V battery. The wake only refreshes the `/v1/global/remote/status` endpoint (door / window / lock / hood); other data is fetched every cycle regardless.                                                                                                                      |
| **Mark unreachable after N failed wakes**          | 3       | 1 - 10   | A vehicle that fails to respond to this many consecutive wake POSTs is marked unreachable per-VIN. Auto-clears on any sign of life from the car.                                                                                                                                                                                                                                                                                                                                                          |
| **Refresh status cache if older**                  | 30      | 5 - 180  | Maximum acceptable age of the cached `/status` data before issuing a fresh GET. Controls only the `/v1/global/remote/status` endpoint (door / window / lock / hood). Other data (odometer, fuel, location, etc.) is fetched every cycle regardless.                                                                                                                                                                                                                                                       |
| **Wake POSTs per stop event**                      | 2       | 1 - 5    | Number of wake POSTs fired when a stop event is detected, one per coordinator cycle. 1 = single POST. 2 = an additional POST on the next cycle, which typically catches state the user changes shortly after stopping (locking the doors, opening the trunk) - those events trigger fresh modem reports that the second POST's poll loop picks up. Higher rarely helps and burns 12 V battery.                                                                                                            |

#### Recent trips after a missed stop

When the vehicle is stationary, an uncached trip ID in the latest summary
can trigger a refresh even if the stop event was missed. Automatic route
requests wait while movement is detected.

If the trip is still missing, including after a timeout or server error,
regular polls retry once after 30 minutes. Further regular polls for that
vehicle and trip ID then stop fetching routes. Another ID, a stop check,
a scheduled stop follow-up or a manual refresh can still fetch trips.
The integration remembers up to 50 unresolved IDs per vehicle in memory.
Reloading clears the limit, and the oldest entry drops out when full.
If a route arrives late, use the refresh button to check again.

#### ⚠️ 12 V battery drain

Every poll and every "wake" POST asks the car's telematics module to talk to Toyota's
servers, which briefly draws on the 12 V starter battery. Some owners — especially of
hybrids without a full alternator-based charging path, or vehicles that already sit
unused for long stretches — have reported a nearly-depleted 12 V battery after leaving
the integration on its defaults for several days (see
[#229](https://github.com/pytoyoda/ha_toyota/issues/229)). If that applies to you:

- Raise **Polling interval (minutes)** instead of lowering it.
- Leave **Wake idle vehicle every N hours** at `0` (disabled) unless you specifically
  need fresh lock/door state while the car is unused for days.
- Keep **Wake POSTs per stop event** at its default of `2`; higher rarely helps and
  only adds extra wake-ups.

This does not replace addressing a car with a genuinely weak 12 V battery (check with
your dealer), but it minimizes how much the integration itself contributes to the
drain.

## Contribution

Contributions are more the welcome. This project uses `poetry` and `pre-commit` to make sure that
we use a unified coding style throughout the code. Poetry can be installed by running `poetry install`.
Please run `poetry run pre-commit run --all-files` and make sure that all tests passes before
opening a PR or committing to the PR. All PR's must pass all checks for them to get approved.

### License

By contributing, you agree that your contributions will be licensed under its MIT License.

## Credits

Under the hood this integration uses the [pytoyoda](https://github.com/pytoyoda/pytoyoda) python package.
