"""Service registration for the Toyota integration.

Each service handler resolves its target devices to VINs via the device
registry and acts on the coordinator of the owning config entry.
"""

from __future__ import annotations

import logging
from datetime import date
from functools import partial
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv

from .charging_schedule import async_register_schedule_services
from .charging_time import async_register_charging_time_service
from .const import DOMAIN
from .service_helpers import (
    _extract_device_ids,
    _find_vehicle_by_vin,
    _resolve_devices_to_vins_per_entry,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse
    from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
    from pytoyoda.models.vehicle import Vehicle

    from .fleet_types import VehicleData
    from .trips_manager import RecentTripsManager

_LOGGER = logging.getLogger(__name__)

SERVICE_REFRESH_VEHICLE_STATUS = "refresh_vehicle_status"
ATTR_TIMEOUT_SECONDS = "timeout_seconds"
SERVICE_REFRESH_RECENT_TRIPS = "refresh_recent_trips"
ATTR_LIMIT = "limit"
SERVICE_GET_TRIP_ROUTE = "get_trip_route"
ATTR_TRIP_ID = "trip_id"
SERVICE_REFRESH_ELECTRIC_REALTIME_STATUS = "refresh_electric_realtime_status"
SERVICE_START_CLIMATE = "start_climate"
ATTR_TEMPERATURE = "temperature"
ATTR_FRONT_DEFROSTER = "front_defroster"
ATTR_REAR_DEFOGGER = "rear_defogger"
ATTR_STEERING_HEATER = "steering_heater"
ATTR_SEAT_HEATER_DRIVER = "seat_heater_driver"
ATTR_SEAT_HEATER_PASSENGER = "seat_heater_passenger"
ATTR_SEAT_HEATER_REAR_DRIVER = "seat_heater_rear_driver"
ATTR_SEAT_HEATER_REAR_PASSENGER = "seat_heater_rear_passenger"
ATTR_DURATION_MINUTES = "duration_minutes"
# Maps a start_climate service field to the SeatOptionsModel field it targets.
_SEAT_HEATER_FIELD_MAP = {
    ATTR_SEAT_HEATER_DRIVER: "driver_seat",
    ATTR_SEAT_HEATER_PASSENGER: "passenger_seat",
    ATTR_SEAT_HEATER_REAR_DRIVER: "rear_driver_seat",
    ATTR_SEAT_HEATER_REAR_PASSENGER: "rear_passenger_seat",
}

_MIN_TRIPS_LIMIT = 1
_MAX_TRIPS_LIMIT = 50


def _onoff_field(call: ServiceCall, field: str) -> str | None:
    """Read an optional boolean service field as the wire "on"/"off" string."""
    value = call.data.get(field)
    return None if value is None else ("on" if value else "off")


async def async_register_services(hass: HomeAssistant) -> None:
    """Register all Toyota services exactly once.

    Service handlers resolve their target devices to VINs via the device
    registry, set a per-VIN flag in each entry's diag bucket, and trigger
    an immediate coordinator refresh. The smart strategy then picks up
    user_service_call_pending=True on the next cycle (within seconds), so
    the wake POST happens out-of-band of the normal polling cadence.
    """
    if hass.services.has_service(DOMAIN, SERVICE_REFRESH_VEHICLE_STATUS):
        return

    hass.services.async_register(
        DOMAIN,
        SERVICE_REFRESH_VEHICLE_STATUS,
        partial(_handle_refresh_vehicle_status, hass),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_REFRESH_ELECTRIC_REALTIME_STATUS,
        partial(_handle_refresh_electric_realtime_status, hass),
    )
    await async_register_charging_time_service(hass)
    await async_register_schedule_services(hass)
    _register_climate_services(hass)
    _register_trips_services(hass)
    async_register_history_services(hass)


async def _handle_refresh_vehicle_status(
    hass: HomeAssistant, call: ServiceCall
) -> None:
    """Flag the targeted VINs for a wake POST and refresh their coordinators."""
    device_ids = _extract_device_ids(call)
    if not device_ids:
        _LOGGER.warning("toyota.refresh_vehicle_status called with no device target")
        return
    # Pull the user-supplied wake-poll budget. services.yaml constrains
    # this to 10..180 with a default of 60; we mirror that default here
    # in case the call somehow arrives without the field.
    timeout_seconds = int(call.data.get(ATTR_TIMEOUT_SECONDS, 60))
    _LOGGER.info(
        "toyota.refresh_vehicle_status invoked for devices=%s (timeout=%ds)",
        device_ids,
        timeout_seconds,
    )
    per_entry_vins = _resolve_devices_to_vins_per_entry(hass, device_ids)
    for entry_id, vins in per_entry_vins.items():
        entry_diag = hass.data[DOMAIN].get(f"{entry_id}_diag")
        if entry_diag is None:
            continue
        pending = entry_diag.setdefault("pending_service_calls", {})
        for vin in vins:
            pending[vin] = timeout_seconds
        coord = hass.data[DOMAIN].get(entry_id)
        if coord is not None:
            # Schedule an immediate refresh; the strategy will read the
            # pending flag and POST. We don't await here because the
            # refresh chain can take ~25s (poll loop) and HA service
            # calls block the calling automation by default.
            hass.async_create_task(coord.async_request_refresh())


async def _wake_vehicle_electric_realtime_status(
    vehicle_data: list[VehicleData], vin: str
) -> None:
    """Find the vehicle matching vin in vehicle_data and wake its EV status.

    Missing vehicles and refresh failures are logged and swallowed so one
    bad VIN doesn't abort the refresh for the rest of the targeted fleet.
    """
    vehicle = _find_vehicle_by_vin(vehicle_data, vin)
    if vehicle is None:
        _LOGGER.warning(
            "toyota.refresh_electric_realtime_status: VIN ...%s "
            "not in coordinator data; skipping",
            vin[-6:],
        )
        return
    try:
        await vehicle.refresh_electric_realtime_status()
    except Exception:
        _LOGGER.exception(
            "toyota.refresh_electric_realtime_status failed for vin=...%s",
            vin[-6:],
        )


async def _handle_refresh_electric_realtime_status(
    hass: HomeAssistant, call: ServiceCall
) -> None:
    """Force a fresh electric/EV realtime status read for the targeted vehicles.

    Calls pytoyoda's Vehicle.refresh_electric_realtime_status(), which
    wakes the vehicle to report fresh battery level and charging state.
    Use sparingly - each call uses cellular airtime and, per pytoyoda's
    own docs, drains a small amount of 12V battery if used too often.
    """
    device_ids = _extract_device_ids(call)
    if not device_ids:
        _LOGGER.warning(
            "toyota.refresh_electric_realtime_status called with no device target"
        )
        return
    _LOGGER.info(
        "toyota.refresh_electric_realtime_status invoked for devices=%s",
        device_ids,
    )
    per_entry_vins = _resolve_devices_to_vins_per_entry(hass, device_ids)
    for entry_id, vins in per_entry_vins.items():
        coord = hass.data[DOMAIN].get(entry_id)
        if coord is None or coord.data is None:
            continue
        for vin in vins:
            await _wake_vehicle_electric_realtime_status(coord.data, vin)
        # Schedule a refresh so the electric/battery sensors pick up the
        # freshly-woken data on the next coordinator cycle.
        hass.async_create_task(coord.async_request_refresh())


_START_CLIMATE_UNAVAILABLE = (
    "The Toyota vehicle is not available right now; no climate start was sent."
)
_START_CLIMATE_NO_DEVICE = (
    "toyota.start_climate needs the car as device_id; no climate start was sent."
)


async def _apply_start_climate(
    hass: HomeAssistant,
    entry_id: str,
    vehicle: Vehicle,
    call: ServiceCall,
    seat_overrides: dict[str, str],
) -> str | None:
    """Apply one ``toyota.start_climate`` call's fields to a single vehicle.

    Returns None when Toyota accepted the start, else the reason it failed.
    Failures are returned rather than raised so one bad vehicle doesn't abort
    the call for the rest of the targeted fleet; the service handler raises
    once every vehicle has been tried.
    """
    from .climate import async_apply_climate_settings  # noqa: PLC0415

    try:
        await async_apply_climate_settings(
            vehicle,
            steering_heater=_onoff_field(call, ATTR_STEERING_HEATER),
            front_defroster=_onoff_field(call, ATTR_FRONT_DEFROSTER),
            rear_defogger=_onoff_field(call, ATTR_REAR_DEFOGGER),
            seat_overrides=seat_overrides or None,
            temperature=call.data.get(ATTR_TEMPERATURE),
            duration_minutes=call.data.get(ATTR_DURATION_MINUTES),
            hass=hass,
            entry_id=entry_id,
        )
    except HomeAssistantError as err:
        # Toyota's own rejection: expected, so a warning without a traceback.
        _LOGGER.warning(
            "toyota.start_climate rejected for vin=...%s: %s",
            (vehicle.vin or "")[-6:],
            err,
        )
        return f"{_vehicle_label(vehicle)}: {err}"
    except Exception as err:
        # Anything else is unexpected: keep the traceback in the log.
        _LOGGER.exception(
            "toyota.start_climate failed for vin=...%s", (vehicle.vin or "")[-6:]
        )
        return (
            f"{_vehicle_label(vehicle)}: Failed to start Toyota climate: "
            f"{type(err).__name__}"
        )
    return None


def _vehicle_label(vehicle: Vehicle) -> str:
    """Name a vehicle in a user-facing message without exposing its VIN."""
    return getattr(vehicle, "alias", None) or "Toyota vehicle"


async def _apply_start_climate_to_entry(  # noqa: PLR0913
    hass: HomeAssistant,
    coord: DataUpdateCoordinator,
    vins: list[str],
    call: ServiceCall,
    seat_overrides: dict[str, str],
    *,
    entry_id: str,
) -> list[str]:
    """Apply ``toyota.start_climate`` to every targeted VIN in one config entry.

    Returns the failure reason of each vehicle whose start failed.
    """
    if coord.data is None:
        return [_START_CLIMATE_UNAVAILABLE] * len(vins)
    failures: list[str] = []
    for vin in vins:
        vehicle = _find_vehicle_by_vin(coord.data, vin)
        if vehicle is None:
            _LOGGER.warning(
                "toyota.start_climate: VIN ...%s not in coordinator data; skipping",
                vin[-6:],
            )
            failures.append(_START_CLIMATE_UNAVAILABLE)
            continue
        failure = await _apply_start_climate(
            hass, entry_id, vehicle, call, seat_overrides
        )
        if failure is not None:
            failures.append(failure)
    # Schedule a refresh so the climate/seat/steering entities pick up the
    # just-applied settings on the next coordinator cycle.
    hass.async_create_task(coord.async_request_refresh())
    return failures


def _register_climate_services(hass: HomeAssistant) -> None:
    """Register the toyota.start_climate service exactly once."""
    if hass.services.has_service(DOMAIN, SERVICE_START_CLIMATE):
        return
    hass.services.async_register(
        DOMAIN,
        SERVICE_START_CLIMATE,
        partial(_handle_start_climate, hass),
    )


async def _handle_start_climate(hass: HomeAssistant, call: ServiceCall) -> None:
    """Send one consolidated climate-control ``start`` for the targeted vehicles.

    Toyota enforces a strict per-ignition-cycle quota on remote climate
    starts (2 starts / 20 cumulative minutes between two READY-mode
    cycles). Setting the steering heater, seat heaters, defrost and
    temperature one entity at a time each dispatches its own ``start``
    and can exhaust that quota within seconds (ha_toyota#424). This
    service batches every provided field into a single
    ``async_apply_climate_settings`` call per vehicle, so only one
    remote-start unit is consumed regardless of how many settings are
    changed.
    """
    device_ids = _extract_device_ids(call)
    if not device_ids:
        # Without a device there is nothing to start; returning normally would
        # look like success to a script targeting e.g. the climate entity.
        raise ServiceValidationError(_START_CLIMATE_NO_DEVICE)
    _LOGGER.info("toyota.start_climate invoked for devices=%s", device_ids)
    seat_overrides = {
        seat_field: call.data[attr]
        for attr, seat_field in _SEAT_HEATER_FIELD_MAP.items()
        if attr in call.data
    }
    per_entry_vins = _resolve_devices_to_vins_per_entry(hass, device_ids)
    # A target that resolves to no loaded vehicle (the entry is still starting
    # or failed to set up) is a failure too, not a silent success.
    failures: list[str] = [] if per_entry_vins else [_START_CLIMATE_UNAVAILABLE]
    for entry_id, vins in per_entry_vins.items():
        coord = hass.data[DOMAIN].get(entry_id)
        if coord is None:
            failures += [_START_CLIMATE_UNAVAILABLE] * len(vins)
            continue
        failures += await _apply_start_climate_to_entry(
            hass, coord, vins, call, seat_overrides, entry_id=entry_id
        )
    # Raise only after every vehicle was tried, so the caller (a script,
    # automation or dashboard button) learns the start did not happen.
    if failures:
        raise HomeAssistantError("; ".join(dict.fromkeys(failures)))


def _register_trips_services(hass: HomeAssistant) -> None:
    """Register the recent-trips services exactly once."""
    if hass.services.has_service(DOMAIN, SERVICE_REFRESH_RECENT_TRIPS):
        return
    hass.services.async_register(
        DOMAIN,
        SERVICE_REFRESH_RECENT_TRIPS,
        partial(_handle_refresh_recent_trips, hass),
    )
    if not hass.services.has_service(DOMAIN, SERVICE_GET_TRIP_ROUTE):
        hass.services.async_register(
            DOMAIN,
            SERVICE_GET_TRIP_ROUTE,
            partial(_handle_get_trip_route, hass),
            supports_response=SupportsResponse.ONLY,
        )


def _parse_trips_limit(call: ServiceCall) -> int | None:
    """Return the validated ``limit`` of a refresh_recent_trips call, or None."""
    try:
        limit = int(call.data.get(ATTR_LIMIT, 0))
    except TypeError, ValueError:
        _LOGGER.warning(
            "toyota.refresh_recent_trips: invalid limit value %r",
            call.data.get(ATTR_LIMIT),
        )
        return None
    if not _MIN_TRIPS_LIMIT <= limit <= _MAX_TRIPS_LIMIT:
        _LOGGER.warning(
            "toyota.refresh_recent_trips: limit must be 1..50, got %s",
            limit,
        )
        return None
    return limit


async def _refresh_trips_for_vin(
    mgr: RecentTripsManager, vin: str, coord: DataUpdateCoordinator, limit: int
) -> None:
    """Refetch the recent trips of one VIN, logging and swallowing failures."""
    # We need the live Vehicle (with auth + api) from the most recent
    # coordinator data to issue get_recent_trips, not just the stored trip dicts.
    vehicle = _find_vehicle_by_vin(coord.data, vin)
    if vehicle is None:
        _LOGGER.warning(
            "toyota.refresh_recent_trips: VIN ...%s not in coordinator data; skipping",
            vin[-6:],
        )
        return
    try:
        count = await mgr.async_service_refresh(vin, vehicle, limit)
        _LOGGER.info(
            "toyota.refresh_recent_trips vin=...%s -> %d trips", vin[-6:], count
        )
    except Exception:
        _LOGGER.exception("toyota.refresh_recent_trips failed for vin=...%s", vin[-6:])


async def _handle_refresh_recent_trips(hass: HomeAssistant, call: ServiceCall) -> None:
    """Discard the cached trips for the targeted VINs and refetch limit=N.

    Works regardless of CONF_MAX_RECENT_TRIPS (so users with auto-fetch
    disabled can drive on-demand fetches via daily automations).
    """
    device_ids = _extract_device_ids(call)
    if not device_ids:
        _LOGGER.warning("toyota.refresh_recent_trips called with no device target")
        return
    limit = _parse_trips_limit(call)
    if limit is None:
        return
    _LOGGER.info(
        "toyota.refresh_recent_trips invoked for devices=%s (limit=%d)",
        device_ids,
        limit,
    )
    per_entry_vins = _resolve_devices_to_vins_per_entry(hass, device_ids)
    for entry_id, vins in per_entry_vins.items():
        mgr = hass.data[DOMAIN].get(f"{entry_id}_trips_manager")
        coord = hass.data[DOMAIN].get(entry_id)
        if mgr is None or coord is None or coord.data is None:
            continue
        for vin in vins:
            await _refresh_trips_for_vin(mgr, vin, coord, limit)
        # Trigger a coordinator refresh so the sensor's state reflects
        # the new cache contents on the next tick.
        hass.async_create_background_task(
            coord.async_request_refresh(), "toyota_recent_trips_refresh"
        )


def _find_cached_trip_route(
    hass: HomeAssistant, per_entry_vins: dict[str, list[str]], trip_id: str
) -> list[Any] | None:
    """Return the cached route of a trip id, or None if it is not cached."""
    for entry_id, vins in per_entry_vins.items():
        mgr = hass.data[DOMAIN].get(f"{entry_id}_trips_manager")
        if mgr is None:
            continue
        for vin in vins:
            for trip in mgr.cache.get(vin):
                if str(trip.get("id")) == trip_id:
                    return list(trip.get("route") or [])
    return None


async def _handle_get_trip_route(
    hass: HomeAssistant, call: ServiceCall
) -> ServiceResponse:
    """Return the cached route polyline for a single trip by id.

    Read-only lookup against the per-entry trips cache. The card calls this
    lazily when the user navigates to a trip - keeps
    sensor.<alias>_recent_trips's `attributes.trips` payload small (no
    per-trip polyline) so the recorder, state machine, and WebSocket
    subscribers don't carry the bulk on every cache mutation. Mirrors HA
    core's 2024.x weather-forecast shape (state stays small; bulk fetched on
    demand).
    """
    device_ids = _extract_device_ids(call)
    trip_id = str(call.data.get(ATTR_TRIP_ID) or "").strip()
    if not device_ids or not trip_id:
        _LOGGER.warning(
            "toyota.get_trip_route called with missing device or "
            "trip_id (devices=%s, trip_id=%r)",
            device_ids,
            trip_id,
        )
        return {"found": False, "route": []}

    per_entry_vins = _resolve_devices_to_vins_per_entry(hass, device_ids)
    route = _find_cached_trip_route(hass, per_entry_vins, trip_id)
    if route is None:
        return {"found": False, "trip_id": trip_id, "route": []}
    return {"found": True, "trip_id": trip_id, "route": route}


# --- Persistent trip history services ---------------------------------------
SERVICE_FETCH_TRIP_HISTORY = "fetch_trip_history"
SERVICE_GET_TRIP_HISTORY = "get_trip_history"
_MAX_HISTORY_DAYS = 1100


def _history_targets(
    hass: HomeAssistant, call: ServiceCall
) -> list[tuple[Any, str, Any]]:
    """Resolve the call's devices to (manager, vin, vehicle) triples."""
    device_ids = _extract_device_ids(call)
    if not device_ids:
        msg = "No Toyota vehicle targeted"
        raise ServiceValidationError(msg)
    out = []
    for entry_id, vins in _resolve_devices_to_vins_per_entry(hass, device_ids).items():
        mgr = hass.data[DOMAIN].get(f"{entry_id}_trips_manager")
        coord = hass.data[DOMAIN].get(entry_id)
        if mgr is None:
            continue
        if not mgr.history_enabled:
            msg = (
                "Trip history is disabled. Enable 'Keep a permanent trip "
                "history' in the Toyota integration options first."
            )
            raise ServiceValidationError(msg)
        for vin in vins:
            vehicle = (
                _find_vehicle_by_vin(coord.data, vin) if coord and coord.data else None
            )
            out.append((mgr, vin, vehicle))
    return out


async def _handle_fetch_trip_history(
    hass: HomeAssistant, call: ServiceCall
) -> ServiceResponse:
    """Fetch every trip Toyota still serves for the last N days into history."""
    try:
        days = int(call.data.get("days", 400))
    except (TypeError, ValueError) as err:
        msg = "days must be a number"
        raise ServiceValidationError(msg) from err
    if not 1 <= days <= _MAX_HISTORY_DAYS:
        msg = f"days must be between 1 and {_MAX_HISTORY_DAYS}"
        raise ServiceValidationError(msg)
    end_date = None
    if call.data.get("to_date"):
        try:
            end_date = date.fromisoformat(str(call.data["to_date"])[:10])
        except ValueError as err:
            msg = "to_date must be YYYY-MM-DD"
            raise ServiceValidationError(msg) from err
    results = []
    for mgr, vin, vehicle in _history_targets(hass, call):
        if vehicle is None:
            _LOGGER.warning("toyota.fetch_trip_history: VIN ...%s not loaded", vin[-6:])
            continue
        try:
            results.append(
                await mgr.async_fetch_full_history(vehicle, vin, days, end_date)
            )
        except Exception as err:
            _LOGGER.exception(
                "toyota.fetch_trip_history failed for vin=...%s", vin[-6:]
            )
            msg = f"Fetching trip history failed: {err}"
            raise HomeAssistantError(msg) from err
    return {"results": results}


def _parse_from_date(raw: object) -> str:
    """Return ``raw`` normalised to YYYY-MM-DD ('' when unset)."""
    if not raw:
        return ""
    try:
        return date.fromisoformat(str(raw)[:10]).isoformat()
    except ValueError as err:
        msg = "from_date must be YYYY-MM-DD"
        raise ServiceValidationError(msg) from err


def _parse_include_location(raw: object) -> bool:
    """Return the include_location flag as a bool (strings like "false" work)."""
    try:
        return cv.boolean(raw)
    except vol.Invalid as err:
        msg = "include_location must be a boolean"
        raise ServiceValidationError(msg) from err


def _public_trip(trip: dict, *, include_location: bool) -> dict:
    """Copy of a stored trip, without coordinates unless asked for."""
    item = dict(trip)
    if not include_location:
        item.pop("start", None)
        item.pop("end", None)
    return item


async def _handle_get_trip_history(
    hass: HomeAssistant, call: ServiceCall
) -> ServiceResponse:
    """Return the stored trip history (newest first)."""
    from_date = _parse_from_date(call.data.get("from_date"))
    include_location = _parse_include_location(call.data.get("include_location", False))
    trips = [
        _public_trip(trip, include_location=include_location)
        for mgr, vin, _ in _history_targets(hass, call)
        for trip in mgr.history.get(vin)
        if (trip.get("start_ts") or "") >= from_date
    ]
    trips.sort(key=lambda t: t.get("start_ts") or "", reverse=True)
    return {
        "count": len(trips),
        "first_trip": trips[-1]["start_ts"] if trips else None,
        "last_trip": trips[0]["start_ts"] if trips else None,
        "trips": trips,
    }


def async_register_history_services(hass: HomeAssistant) -> None:
    """Register the trip-history services (idempotent)."""
    if hass.services.has_service(DOMAIN, SERVICE_FETCH_TRIP_HISTORY):
        return
    hass.services.async_register(
        DOMAIN,
        SERVICE_FETCH_TRIP_HISTORY,
        partial(_handle_fetch_trip_history, hass),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_TRIP_HISTORY,
        partial(_handle_get_trip_history, hass),
        supports_response=SupportsResponse.ONLY,
    )
