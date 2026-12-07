"""Shared fakes for the fetch cycle tests."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from pytoyoda.exceptions import ToyotaLoginError

from custom_components.toyota.const import (
    CONF_METRIC_VALUES,
    CONF_RETAIN_ON_TRANSIENT_FAILURE,
)
from custom_components.toyota.fleet_fetcher import FleetDataFetcher

VIN = "SB1TESTVIN00000001"
NOW = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)


class ServerLoginError(ToyotaLoginError):
    """Login failure that carries a Toyota server status."""

    def __init__(self, status: int) -> None:
        super().__init__(f"Login service {status}")
        self.status_code = status


def diag_bucket() -> dict:
    keys = (
        "last_good_per_vin",
        "last_fetch_time_per_vin",
        "last_error_per_vin",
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
        "last_status_response_per_vin",
    )
    return {key: {} for key in keys}


def make_vehicle(vin: str | None = VIN, **overrides) -> SimpleNamespace:
    base = {
        "vin": vin,
        "alias": "Car",
        "_endpoint_data": {},
        "update": AsyncMock(),
        "get_current_day_summary": AsyncMock(return_value="day"),
        "get_current_week_summary": AsyncMock(return_value="week"),
        "get_current_month_summary": AsyncMock(return_value="month"),
        "get_current_year_summary": AsyncMock(return_value="year"),
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def make_fetcher(*, retain: bool = False, store_vehicles=None, **client_kwargs):
    entry = SimpleNamespace(
        entry_id="entry1",
        data={CONF_METRIC_VALUES: True},
        options={CONF_RETAIN_ON_TRANSIENT_FAILURE: retain},
    )
    store = MagicMock()
    store.get.return_value = store_vehicles or []
    store.save = AsyncMock()
    client = SimpleNamespace(
        _api=object(), get_vehicles=AsyncMock(return_value=[]), **client_kwargs
    )
    trips = SimpleNamespace(async_maybe_refresh=AsyncMock())
    return FleetDataFetcher(
        MagicMock(),
        entry,
        client=client,
        diag_bucket=diag_bucket(),
        vehicle_list_store=store,
        trips_manager=trips,
    )
