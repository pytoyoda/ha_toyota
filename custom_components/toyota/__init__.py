"""Toyota EU community integration."""

# pylint: disable=W0212, W0511

from __future__ import annotations

import logging
import os
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpcore
import httpx
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
)
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from loguru import logger

from .const import (
    CONF_BRAND,
    CONF_MAX_RECENT_TRIPS,
    CONF_METRIC_VALUES,
    CONF_POLLING_INTERVAL_MINUTES,
    CONFIG_ENTRY_MINOR_VERSION,
    CONFIG_ENTRY_VERSION,
    DEFAULT_MAX_RECENT_TRIPS,
    DEFAULT_POLLING_INTERVAL_MINUTES,
    DOMAIN,
    PLATFORMS,
    STARTUP_MESSAGE,
)
from .trips_manager import RecentTripsManager
from .utils import device_config_entry_ids

_LOGGER = logging.getLogger(__name__)


def loguru_to_hass(message: str) -> None:
    """Forward Loguru logs to standard Python logger used by HACS."""
    level_name = message.record["level"].name.lower()

    if "debug" in level_name:
        _LOGGER.debug(message)
    elif "info" in level_name:
        _LOGGER.info(message)
    elif "warn" in level_name:
        _LOGGER.warning(message)
    elif "error" in level_name:
        _LOGGER.error(message)
    else:
        _LOGGER.critical(message)


logger.remove()
logger.configure(handlers=[{"sink": loguru_to_hass}])

# These imports must be after Loguru configuration to properly intercept logging
from pytoyoda.client import MyT  # noqa: E402
from pytoyoda.exceptions import (  # noqa: E402
    ToyotaLoginError,
)

from .fleet_fetcher import FleetDataFetcher  # noqa: E402
from .fleet_types import (  # noqa: E402
    StatisticsData,  # noqa: F401
    VehicleData,
    _login_server_status,
)
from .vehicle_list_cache import VehicleListStore  # noqa: E402

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse
    from pytoyoda.models.vehicle import Vehicle


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate a config entry to the current version.

    1.1 -> 1.2: repair a non-string title. Entries created before the config
    flow stopped building its title as a 1-tuple persist it as a JSON list
    (``["Toyota - user@example.com"]``), which breaks every consumer that
    reads a config entry title as text. Users cannot clear this themselves:
    the ``config_entries/update`` websocket command validates ``title`` as
    ``str``, so a client that echoes the stored value back is rejected.
    """
    if (
        entry.version == CONFIG_ENTRY_VERSION
        and entry.minor_version < CONFIG_ENTRY_MINOR_VERSION
    ):
        title = entry.title

        if not isinstance(title, str):
            if isinstance(title, (list, tuple)) and title:
                title = str(title[0])
            else:
                # No usable title to unwrap; rebuild the one the flow would
                # have created from the entry's own data.
                brand = str(entry.data.get(CONF_BRAND, "toyota")).capitalize()
                title = f"{brand} - {entry.data.get(CONF_EMAIL, '')}"
            _LOGGER.info("Repaired non-string config entry title: %s", title)

        hass.config_entries.async_update_entry(
            entry, title=title, minor_version=CONFIG_ENTRY_MINOR_VERSION
        )

    return True


async def _async_login(hass: HomeAssistant, entry: ConfigEntry) -> MyT:
    """Create the Toyota client for an entry and log in.

    Raises ConfigEntryNotReady for outages and ConfigEntryAuthFailed for
    rejected credentials.
    """
    email = entry.data[CONF_EMAIL]
    password = entry.data[CONF_PASSWORD]
    metric_values = entry.data[CONF_METRIC_VALUES]
    brand = entry.data.get(
        CONF_BRAND, "toyota"
    )  # Get brand from config, default to toyota

    # Map brand selection to API brand code
    brand_map = {"toyota": "T", "lexus": "L", "subaru": "S"}
    brand_code = brand_map.get(brand, "T")

    _LOGGER.info("Setting up %s integration (brand code: %s)", brand, brand_code)

    (Path(hass.config.config_dir) / ".cache" / "hishel").mkdir(
        parents=True, exist_ok=True
    )
    os.chdir(hass.config.config_dir)

    client = MyT(
        username=email,
        password=password,
        use_metric=metric_values,
        brand=brand_code,
    )

    try:
        await client.login()
    except ToyotaLoginError as ex:
        if _login_server_status(ex) is not None:
            # Toyota's login service is down (e.g. 502/504 from its gateway);
            # the credentials were never judged. Let HA retry setup instead
            # of raising a reauth repair that never clears on its own.
            msg = f"Toyota login service unavailable: {ex}"
            raise ConfigEntryNotReady(msg) from ex
        raise ConfigEntryAuthFailed(ex) from ex
    except (
        httpx.TransportError,
        httpcore.NetworkError,
        httpcore.TimeoutException,
    ) as ex:
        msg = f"Unable to connect to Toyota Connected Services: {ex}"
        raise ConfigEntryNotReady(msg) from ex
    return client


def _get_diag_bucket(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    """Return the per-entry bucket that holds the per-VIN state."""
    # Persist per-VIN state in hass.data so it survives config entry reload
    # (options flow triggers a reload, which would otherwise recreate these as
    # empty and wipe both the retain cache and the diag sensor history). Scoped
    # per entry_id so multiple Toyota accounts don't collide. Also unblocks the
    # setup path when the account is actively rate-limited: a fresh reload with
    # retain=OFF and no cache would loop in setup_retry forever, but with cache
    # preserved the retain=ON stub path (or the retained fleet) gets us through
    # first_refresh even under 429 pressure.
    diag_bucket = hass.data[DOMAIN].setdefault(
        f"{entry.entry_id}_diag",
        {
            "last_good_per_vin": {},
            "last_fetch_time_per_vin": {},
            "last_error_per_vin": {},
        },
    )
    # Defensive setdefault for new keys: existing entries from Phase 1 have only
    # the original three. Each new key auto-created on first cycle for any
    # encountered VIN; declared here at bucket level for clarity.
    for new_key in (
        "last_status_occurrence_date_per_vin",
        "last_status_fetch_at_per_vin",
        "last_post_attempt_at_per_vin",
        "last_odometer_km_per_vin",
        "was_moving_last_cycle_per_vin",
        "consecutive_failed_wakes_per_vin",
        "consecutive_post_rejections_per_vin",
        "soft_disabled_per_vin",
        "remaining_post_cycles_per_vin",
        "last_status_refresh_state_per_vin",
        "last_status_refresh_trigger_per_vin",
        # Latest lock/climate command response, exported by diagnostics.
        "last_command_result_per_vin",
        # Parsed RemoteStatusResponseModel from the most recent successful
        # /status fetch (GET_ONLY OR POST_THEN_GET). Re-injected into the
        # Vehicle's _endpoint_data on SERVE_FROM_CACHE cycles, since each
        # coordinator cycle gets a fresh Vehicle from get_vehicles() with
        # empty _endpoint_data. Without this, lock/door/window/hood sensors
        # flip back to "unknown" between Toyota fetches.
        "last_status_response_per_vin",
    ):
        diag_bucket.setdefault(new_key, {})
    return diag_bucket


def _attach_diag_state(
    coordinator: DataUpdateCoordinator[list[VehicleData]],
    diag_bucket: dict[str, Any],
) -> None:
    """Expose the per-VIN diagnostic dicts on the coordinator."""
    # Attach the per-VIN diagnostic dicts to the coordinator so sensors can read
    # them even when coordinator.data is stale after UpdateFailed. The dicts are
    # updated in the refresh function's exception handlers BEFORE UpdateFailed
    # fires, so they carry the freshest error/timestamp info irrespective of
    # the retain_on_transient toggle. Diag sensors bind via
    # getattr(coordinator, "_diag_last_fetch_per_vin" / "_diag_last_error_per_vin").
    coordinator._diag_last_fetch_per_vin = diag_bucket["last_fetch_time_per_vin"]  # noqa: SLF001
    coordinator._diag_last_error_per_vin = diag_bucket["last_error_per_vin"]  # noqa: SLF001
    coordinator._diag_status_occurrence_per_vin = diag_bucket[  # noqa: SLF001
        "last_status_occurrence_date_per_vin"
    ]
    coordinator._diag_status_refresh_state_per_vin = diag_bucket[  # noqa: SLF001
        "last_status_refresh_state_per_vin"
    ]
    # Bound to the same dict the refresh loop writes was_moving_last_cycle
    # into (via _persist_vin_state), so binary_sensor.py's driving entity
    # sees the freshest value without needing coordinator.data to change.
    coordinator._diag_was_moving_last_cycle_per_vin = diag_bucket[  # noqa: SLF001
        "was_moving_last_cycle_per_vin"
    ]
    # Used by the driving binary sensor to tell "never seen odometer data"
    # (report unknown) apart from "odometer seen but unchanged" (report off).
    coordinator._diag_last_odometer_km_per_vin = diag_bucket[  # noqa: SLF001
        "last_odometer_km_per_vin"
    ]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Toyota Connected Services from a config entry."""
    if hass.data.get(DOMAIN) is None:
        hass.data.setdefault(DOMAIN, {})
        _LOGGER.info(STARTUP_MESSAGE)

    client = await _async_login(hass, entry)

    polling_interval_minutes: int = entry.options.get(
        CONF_POLLING_INTERVAL_MINUTES, DEFAULT_POLLING_INTERVAL_MINUTES
    )
    max_recent_trips: int = int(
        entry.options.get(CONF_MAX_RECENT_TRIPS, DEFAULT_MAX_RECENT_TRIPS)
    )
    diag_bucket = _get_diag_bucket(hass, entry)
    vehicle_list_store = VehicleListStore(hass, entry.entry_id)
    await vehicle_list_store.load()

    # Recent-trips manager. Lives alongside the coordinator (not part of it)
    # because the trips data lifecycle is decoupled from the cycle's
    # /status work. Cache survives HA restart via Store; auto-fetch is gated
    # on max_recent_trips > 0 + smart-strategy stop triggers.
    trips_manager = RecentTripsManager(hass, entry, max_recent_trips)
    await trips_manager.async_setup()
    hass.data[DOMAIN][f"{entry.entry_id}_trips_manager"] = trips_manager

    fetcher = FleetDataFetcher(
        hass,
        entry,
        client=client,
        diag_bucket=diag_bucket,
        vehicle_list_store=vehicle_list_store,
        trips_manager=trips_manager,
    )
    coordinator = DataUpdateCoordinator(
        hass,
        _LOGGER,
        name=DOMAIN,
        update_method=fetcher.async_get_vehicle_data,
        # 0 = automatic polling disabled: the coordinator still does its
        # initial fetch on setup, but relies on the manual refresh
        # services/buttons for subsequent updates.
        update_interval=(
            timedelta(minutes=polling_interval_minutes)
            if polling_interval_minutes > 0
            else None
        ),
    )
    _attach_diag_state(coordinator, diag_bucket)

    await coordinator.async_config_entry_first_refresh()

    # Prune cached trips for VINs that are no longer on the account.
    if coordinator.data:
        known_vins = [
            vd["data"].vin for vd in coordinator.data if vd.get("data") is not None
        ]
        await trips_manager.async_prune_orphans(known_vins)

    hass.data[DOMAIN][entry.entry_id] = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    await _async_register_services(hass)

    return True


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


def _resolve_devices_to_vins_per_entry(
    hass: HomeAssistant, device_ids: list[str]
) -> dict[str, list[str]]:
    """Group VINs by config entry id for the requested device targets.

    Devices not registered, devices without a Toyota VIN identifier, and
    devices whose entry has been unloaded are silently skipped.
    """
    from homeassistant.helpers import device_registry as dr  # noqa: PLC0415

    device_reg = dr.async_get(hass)
    per_entry_vins: dict[str, list[str]] = {}
    for device_id in device_ids:
        device = device_reg.async_get(device_id)
        if device is None:
            continue
        vin = next(
            (
                identifier
                for domain, identifier in device.identifiers
                if domain == DOMAIN
            ),
            None,
        )
        if not vin:
            continue
        for entry_id in device_config_entry_ids(device):
            if entry_id in hass.data.get(DOMAIN, {}):
                per_entry_vins.setdefault(entry_id, []).append(vin)
    return per_entry_vins


def _extract_device_ids(call: ServiceCall) -> list[str]:
    """Normalize a service call's device_id field to a list.

    device_id arrives either as a string (when called with
    data={"device_id":...}) or a list (target.device normalization).
    """
    raw = call.data.get("device_id") or []
    return [raw] if isinstance(raw, str) else list(raw)


async def _wake_vehicle_electric_realtime_status(
    vehicle_data: list[VehicleData], vin: str
) -> None:
    """Find the vehicle matching vin in vehicle_data and wake its EV status.

    Missing vehicles and refresh failures are logged and swallowed so one
    bad VIN doesn't abort the refresh for the rest of the targeted fleet.
    """
    vehicle = next(
        (
            vd["data"]
            for vd in vehicle_data
            if vd.get("data") is not None and vd["data"].vin == vin
        ),
        None,
    )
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


def _find_vehicle_by_vin(vehicle_data: list[VehicleData], vin: str) -> Vehicle | None:
    """Return the vehicle matching vin in vehicle_data, or None if untracked."""
    return next(
        (
            vd["data"]
            for vd in vehicle_data
            if vd.get("data") is not None and vd["data"].vin == vin
        ),
        None,
    )


def _onoff_field(call: ServiceCall, field: str) -> str | None:
    """Read an optional boolean service field as the wire "on"/"off" string."""
    value = call.data.get(field)
    return None if value is None else ("on" if value else "off")


async def _async_register_services(hass: HomeAssistant) -> None:  # noqa: C901
    """Register the toyota.refresh_vehicle_status service exactly once.

    Service handlers resolve their target devices to VINs via the device
    registry, set a per-VIN flag in each entry's diag bucket, and trigger
    an immediate coordinator refresh. The smart strategy then picks up
    user_service_call_pending=True on the next cycle (within seconds), so
    the wake POST happens out-of-band of the normal polling cadence.
    """
    if hass.services.has_service(DOMAIN, SERVICE_REFRESH_VEHICLE_STATUS):
        return

    async def _handle_refresh_vehicle_status(call: ServiceCall) -> None:
        device_ids = _extract_device_ids(call)
        if not device_ids:
            _LOGGER.warning(
                "toyota.refresh_vehicle_status called with no device target"
            )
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

    hass.services.async_register(
        DOMAIN,
        SERVICE_REFRESH_VEHICLE_STATUS,
        _handle_refresh_vehicle_status,
    )

    async def _handle_refresh_electric_realtime_status(call: ServiceCall) -> None:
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

    hass.services.async_register(
        DOMAIN,
        SERVICE_REFRESH_ELECTRIC_REALTIME_STATUS,
        _handle_refresh_electric_realtime_status,
    )

    from .charging_schedule import async_register_schedule_services  # noqa: PLC0415
    from .charging_time import async_register_charging_time_service  # noqa: PLC0415

    await async_register_charging_time_service(hass)
    await async_register_schedule_services(hass)
    await _async_register_climate_services(hass)
    await _async_register_trips_services(hass)


async def _apply_start_climate(
    vehicle: Vehicle, call: ServiceCall, seat_overrides: dict[str, str]
) -> None:
    """Apply one ``toyota.start_climate`` call's fields to a single vehicle.

    Failures are logged and swallowed so one bad vehicle doesn't abort the
    call for the rest of the targeted fleet.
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
        )
    except Exception:
        _LOGGER.exception(
            "toyota.start_climate failed for vin=...%s", (vehicle.vin or "")[-6:]
        )


async def _apply_start_climate_to_entry(
    hass: HomeAssistant,
    coord: DataUpdateCoordinator,
    vins: list[str],
    call: ServiceCall,
    seat_overrides: dict[str, str],
) -> None:
    """Apply ``toyota.start_climate`` to every targeted VIN in one config entry."""
    if coord.data is None:
        return
    for vin in vins:
        vehicle = _find_vehicle_by_vin(coord.data, vin)
        if vehicle is None:
            _LOGGER.warning(
                "toyota.start_climate: VIN ...%s not in coordinator data; skipping",
                vin[-6:],
            )
            continue
        await _apply_start_climate(vehicle, call, seat_overrides)
    # Schedule a refresh so the climate/seat/steering entities pick up the
    # just-applied settings on the next coordinator cycle.
    hass.async_create_task(coord.async_request_refresh())


async def _async_register_climate_services(hass: HomeAssistant) -> None:
    """Register the toyota.start_climate service exactly once."""
    if hass.services.has_service(DOMAIN, SERVICE_START_CLIMATE):
        return

    async def _handle_start_climate(call: ServiceCall) -> None:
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
            _LOGGER.warning("toyota.start_climate called with no device target")
            return
        _LOGGER.info("toyota.start_climate invoked for devices=%s", device_ids)
        seat_overrides = {
            seat_field: call.data[attr]
            for attr, seat_field in _SEAT_HEATER_FIELD_MAP.items()
            if attr in call.data
        }
        per_entry_vins = _resolve_devices_to_vins_per_entry(hass, device_ids)
        for entry_id, vins in per_entry_vins.items():
            coord = hass.data[DOMAIN].get(entry_id)
            if coord is None:
                continue
            await _apply_start_climate_to_entry(hass, coord, vins, call, seat_overrides)

    hass.services.async_register(
        DOMAIN,
        SERVICE_START_CLIMATE,
        _handle_start_climate,
    )


async def _async_register_trips_services(hass: HomeAssistant) -> None:  # noqa: C901
    """Register the recent-trips services exactly once."""
    if hass.services.has_service(DOMAIN, SERVICE_REFRESH_RECENT_TRIPS):
        return

    async def _handle_refresh_recent_trips(call: ServiceCall) -> None:
        """Discard the cached trips for the targeted VINs and refetch limit=N.

        Works regardless of CONF_MAX_RECENT_TRIPS (so users with auto-fetch
        disabled can drive on-demand fetches via daily automations).
        """
        raw = call.data.get("device_id") or []
        device_ids: list[str] = [raw] if isinstance(raw, str) else list(raw)
        if not device_ids:
            _LOGGER.warning("toyota.refresh_recent_trips called with no device target")
            return
        try:
            limit = int(call.data.get(ATTR_LIMIT, 0))
        except TypeError, ValueError:
            _LOGGER.warning(
                "toyota.refresh_recent_trips: invalid limit value %r",
                call.data.get(ATTR_LIMIT),
            )
            return
        if not 1 <= limit <= 50:  # noqa: PLR2004
            _LOGGER.warning(
                "toyota.refresh_recent_trips: limit must be 1..50, got %s",
                limit,
            )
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
            # Find each VIN's Vehicle object inside the most recent
            # coordinator data. We need the live Vehicle (with auth + api)
            # to issue get_recent_trips, not just the stored trip dicts.
            for vin in vins:
                vehicle = next(
                    (
                        vd["data"]
                        for vd in coord.data
                        if vd.get("data") is not None and vd["data"].vin == vin
                    ),
                    None,
                )
                if vehicle is None:
                    _LOGGER.warning(
                        "toyota.refresh_recent_trips: VIN ...%s not in "
                        "coordinator data; skipping",
                        vin[-6:],
                    )
                    continue
                try:
                    count = await mgr.async_service_refresh(vin, vehicle, limit)
                    _LOGGER.info(
                        "toyota.refresh_recent_trips vin=...%s -> %d trips",
                        vin[-6:],
                        count,
                    )
                except Exception:
                    _LOGGER.exception(
                        "toyota.refresh_recent_trips failed for vin=...%s",
                        vin[-6:],
                    )
            # Trigger a coordinator refresh so the sensor's state reflects
            # the new cache contents on the next tick.
            hass.async_create_background_task(
                coord.async_request_refresh(), "toyota_recent_trips_refresh"
            )

    hass.services.async_register(
        DOMAIN,
        SERVICE_REFRESH_RECENT_TRIPS,
        _handle_refresh_recent_trips,
    )

    if not hass.services.has_service(DOMAIN, SERVICE_GET_TRIP_ROUTE):
        from homeassistant.core import SupportsResponse  # noqa: PLC0415

        async def _handle_get_trip_route(call: ServiceCall) -> ServiceResponse:
            """Return the cached route polyline for a single trip by id.

            Read-only lookup against the per-entry trips cache. The card
            calls this lazily when the user navigates to a trip - keeps
            sensor.<alias>_recent_trips's `attributes.trips` payload
            small (no per-trip polyline) so the recorder, state machine,
            and WebSocket subscribers don't carry the bulk on every
            cache mutation. Mirrors HA core's 2024.x weather-forecast
            shape (state stays small; bulk fetched on demand).
            """
            raw = call.data.get("device_id") or []
            device_ids: list[str] = [raw] if isinstance(raw, str) else list(raw)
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
            for entry_id, vins in per_entry_vins.items():
                mgr = hass.data[DOMAIN].get(f"{entry_id}_trips_manager")
                if mgr is None:
                    continue
                for vin in vins:
                    for trip in mgr.cache.get(vin):
                        if str(trip.get("id")) == trip_id:
                            return {
                                "found": True,
                                "trip_id": trip_id,
                                "route": list(trip.get("route") or []),
                            }
            return {"found": False, "trip_id": trip_id, "route": []}

        hass.services.async_register(
            DOMAIN,
            SERVICE_GET_TRIP_ROUTE,
            _handle_get_trip_route,
            supports_response=SupportsResponse.ONLY,
        )


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the integration when options change so the new toggle takes effect."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id)
        # Drop the trips manager too. The cache is on disk and survives;
        # the diag bucket intentionally stays in hass.data so per-VIN
        # state survives a reload (matches the existing pattern).
        hass.data[DOMAIN].pop(f"{entry.entry_id}_trips_manager", None)

    return unload_ok
