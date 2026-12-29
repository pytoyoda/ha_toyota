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
from homeassistant.components.frontend import DATA_EXTRA_MODULE_URL, add_extra_js_url
from homeassistant.components.http.server import StaticPathConfig
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.setup import async_setup_component
from loguru import logger

from .const import (
    CONF_BRAND,
    CONF_ENABLE_TRIP_HISTORY,
    CONF_MAX_RECENT_TRIPS,
    CONF_METRIC_VALUES,
    CONF_POLLING_INTERVAL_MINUTES,
    CONFIG_ENTRY_MINOR_VERSION,
    CONFIG_ENTRY_VERSION,
    DEFAULT_ENABLE_TRIP_HISTORY,
    DEFAULT_MAX_RECENT_TRIPS,
    DEFAULT_POLLING_INTERVAL_MINUTES,
    DOMAIN,
    PLATFORMS,
    STARTUP_MESSAGE,
)
from .trips_manager import RecentTripsManager

_LOGGER = logging.getLogger(__name__)
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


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
from .services import async_register_services  # noqa: E402
from .vehicle_list_cache import VehicleListStore  # noqa: E402

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.typing import ConfigType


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


async def async_setup(hass: HomeAssistant, _config: ConfigType) -> bool:
    """Set up integration-wide resources independently of account access."""
    if hass.data.get(DOMAIN) is None:
        hass.data.setdefault(DOMAIN, {})
        _LOGGER.info(STARTUP_MESSAGE)
    await _async_register_schedule_card(hass)
    return True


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
    trips_manager = RecentTripsManager(
        hass,
        entry,
        max_recent_trips,
        history_enabled=bool(
            entry.options.get(CONF_ENABLE_TRIP_HISTORY, DEFAULT_ENABLE_TRIP_HISTORY)
        ),
    )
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

    await async_register_services(hass)
    await _async_register_schedule_card(hass)

    return True


async def _async_register_schedule_card(hass: HomeAssistant) -> None:
    """Make the charging schedule Lovelace card available globally."""
    bucket = hass.data[DOMAIN]
    if hass.http is None:
        return
    if DATA_EXTRA_MODULE_URL not in hass.data and not await async_setup_component(
        hass, "frontend", {}
    ):
        return
    if bucket.setdefault("_charging_schedule_card_registered", False):
        return
    await hass.http.async_register_static_paths(
        [
            StaticPathConfig(
                "/api/toyota/charging-schedules-card.js",
                str(Path(__file__).parent / "frontend" / "charging_schedules_card.js"),
                cache_headers=False,
            ),
            StaticPathConfig(
                "/api/toyota/charging_schedules_ui.js",
                str(Path(__file__).parent / "frontend" / "charging_schedules_ui.js"),
                cache_headers=False,
            ),
        ]
    )
    add_extra_js_url(hass, "/api/toyota/charging-schedules-card.js?v=0775db")
    bucket["_charging_schedule_card_registered"] = True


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
