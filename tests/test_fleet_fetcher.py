"""Unit tests for FleetDataFetcher (fetch cycle, recovery and caching)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed
from pydantic import ValidationError
from pytoyoda.exceptions import ToyotaApiError, ToyotaInternalError, ToyotaLoginError

from custom_components.toyota.fleet_fetcher import _read_odometer_km
from custom_components.toyota.fleet_types import _login_server_status

from ._fleet_helpers import NOW, VIN, ServerLoginError, make_fetcher, make_vehicle

# ---------------------------------------------------------------------------
# _error_code
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (ServerLoginError(502), "HTTP 502"),
        (ToyotaApiError("Request Failed. 429, {}."), "HTTP 429"),
        (ToyotaApiError("Request Failed. 503, {}."), "HTTP 503"),
        (httpx.ConnectTimeout("x"), "connect timeout"),
        (httpx.ReadTimeout("x"), "read timeout"),
        (asyncio.TimeoutError(), "read timeout"),
        (asyncio.CancelledError(), "cancelled"),
        (ToyotaApiError("boom"), "api error"),
        (ToyotaLoginError("bad credentials"), "login error"),
        (RuntimeError("other"), "RuntimeError"),
    ],
)
def test_error_code(exc, expected):
    assert make_fetcher()._error_code(exc) == expected


# ---------------------------------------------------------------------------
# odometer
# ---------------------------------------------------------------------------


def _with_odometer(value) -> SimpleNamespace:
    payload = SimpleNamespace(odometer=SimpleNamespace(value=value))
    return make_vehicle(_endpoint_data={"telemetry": SimpleNamespace(payload=payload)})


def test_read_odometer_km():
    assert _read_odometer_km(_with_odometer(1234.5)) == 1234.5
    assert _read_odometer_km(_with_odometer(None)) is None
    assert _read_odometer_km(make_vehicle()) is None
    assert _read_odometer_km(_with_odometer("not-a-number")) is None


# ---------------------------------------------------------------------------
# persisted fleet and cache
# ---------------------------------------------------------------------------


def test_rebuild_persisted_vehicles_paths():
    persisted = [make_vehicle()]
    fetcher = make_fetcher(store_vehicles=[{"vin": VIN}])
    fetcher.vehicle_list_store.rebuild_vehicles.return_value = persisted
    assert fetcher._rebuild_persisted_vehicles("HTTP 500") is persisted

    fetcher.vehicle_list_store.rebuild_vehicles.side_effect = TypeError("bad")
    assert fetcher._rebuild_persisted_vehicles("HTTP 500") is None

    fetcher.last_good_per_vin[VIN] = {}
    assert fetcher._rebuild_persisted_vehicles("HTTP 500") is None

    assert make_fetcher()._rebuild_persisted_vehicles("HTTP 500") is None


def test_build_vehicle_data_from_cache_marks_cached():
    fetcher = make_fetcher()
    vehicle = make_vehicle()
    fetcher.last_good_per_vin[VIN] = {
        "data": vehicle,
        "statistics": None,
        "metric_values": True,
    }
    fetcher.last_error_per_vin[VIN] = (NOW, "HTTP 429")
    result = fetcher._build_vehicle_data_from_cache(VIN)
    assert result["is_cached"] is True
    assert result["last_error_code"] == "HTTP 429"
    assert result["data"] is vehicle


# ---------------------------------------------------------------------------
# per-vehicle pieces
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_partial_update_failure_is_swallowed():
    fetcher = make_fetcher()
    vehicle = make_vehicle(update=AsyncMock(side_effect=ToyotaInternalError("500")))
    await fetcher._update_non_status_endpoints(vehicle, VIN)


@pytest.mark.asyncio
async def test_statistics_degrade_to_last_known():
    fetcher = make_fetcher()
    fetcher.last_good_per_vin[VIN] = {"statistics": "old"}
    vehicle = make_vehicle(
        get_current_day_summary=AsyncMock(
            side_effect=ToyotaApiError("Request Failed. 429,")
        )
    )
    assert await fetcher._fetch_statistics(vehicle, VIN) == "old"


@pytest.mark.asyncio
async def test_statistics_degrade_without_cache_returns_none():
    fetcher = make_fetcher()
    vehicle = make_vehicle(
        get_current_day_summary=AsyncMock(side_effect=ToyotaApiError("x"))
    )
    assert await fetcher._fetch_statistics(vehicle, VIN) is None


@pytest.mark.asyncio
async def test_statistics_success_returns_all_periods():
    stats = await make_fetcher()._fetch_statistics(make_vehicle(), VIN)
    assert stats == {"day": "day", "week": "week", "month": "month", "year": "year"}


@pytest.mark.asyncio
async def test_call_tagged_reraises_after_logging(caplog):
    fetcher = make_fetcher()

    async def boom():
        raise ToyotaApiError("Request Failed. 429, {}.")

    with pytest.raises(ToyotaApiError):
        await fetcher._call_tagged("week_summary", VIN, boom())
    assert "HTTP 429 on week_summary" in caplog.text

    async def boom_no_vin():
        raise ToyotaApiError("x")

    with pytest.raises(ToyotaApiError):
        await fetcher._call_tagged("x", None, boom_no_vin())
    assert "<no-vin>" in caplog.text


@pytest.mark.asyncio
async def test_refresh_one_vehicle_builds_fresh_data():
    fetcher = make_fetcher()
    vehicle = make_vehicle()
    data = await fetcher._refresh_one_vehicle(vehicle)
    assert data["is_cached"] is False
    assert data["statistics"]["day"] == "day"
    assert data["last_successful_fetch"] is not None
    fetcher.trips_manager.async_maybe_refresh.assert_awaited_once()
    assert VIN in fetcher.diag_bucket["last_status_refresh_state_per_vin"]


@pytest.mark.asyncio
async def test_odometer_change_defers_trips_even_with_status_refresh_disabled():
    """The status trigger can be NONE even while the vehicle is moving."""
    fetcher = make_fetcher()
    fetcher.enable_status_refresh = False
    fetcher.diag_bucket["last_odometer_km_per_vin"][VIN] = 42
    await fetcher._refresh_one_vehicle(_with_odometer(43))
    assert fetcher.diag_bucket["last_status_refresh_trigger_per_vin"][VIN] == "none"
    assert fetcher.diag_bucket["was_moving_last_cycle_per_vin"][VIN] is True
    fetcher.trips_manager.async_maybe_refresh.assert_not_awaited()

    await fetcher._refresh_one_vehicle(_with_odometer(43))
    fetcher.trips_manager.async_maybe_refresh.assert_awaited_once()


@pytest.mark.asyncio
async def test_refresh_one_vehicle_without_vin_skips_vin_state():
    fetcher = make_fetcher()
    data = await fetcher._refresh_one_vehicle(make_vehicle(vin=None))
    assert data["statistics"] is None
    assert fetcher.diag_bucket["last_status_refresh_state_per_vin"] == {}


# ---------------------------------------------------------------------------
# step 1: vehicle list
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_vehicle_list_success_saves_store():
    fetcher = make_fetcher()
    fetcher.client.get_vehicles.return_value = [make_vehicle()]
    result = await fetcher._fetch_vehicle_list()
    assert len(result) == 1
    fetcher.vehicle_list_store.save.assert_awaited_once()


@pytest.mark.asyncio
async def test_vehicle_list_login_error_without_server_status_triggers_reauth():
    fetcher = make_fetcher()
    fetcher.client.get_vehicles.side_effect = ToyotaLoginError("Invalid credentials")
    with pytest.raises(ConfigEntryAuthFailed):
        await fetcher._fetch_vehicle_list()


@pytest.mark.asyncio
async def test_vehicle_list_login_server_error_recovers_with_persisted_fleet():
    fetcher = make_fetcher(store_vehicles=[{"vin": VIN}])
    persisted = [make_vehicle()]
    fetcher.vehicle_list_store.rebuild_vehicles.return_value = persisted
    fetcher.client.get_vehicles.side_effect = ServerLoginError(502)
    assert await fetcher._fetch_vehicle_list() == persisted


@pytest.mark.asyncio
async def test_vehicle_list_api_error_without_fallback_raises_update_failed():
    fetcher = make_fetcher()
    fetcher.client.get_vehicles.side_effect = ToyotaApiError("Request Failed. 500,")
    with pytest.raises(UpdateFailed):
        await fetcher._fetch_vehicle_list()


@pytest.mark.asyncio
async def test_vehicle_list_validation_error_short_circuits_to_none():
    fetcher = make_fetcher()
    fetcher.client.get_vehicles.side_effect = ValidationError.from_exception_data(
        "x", []
    )
    assert await fetcher.async_get_vehicle_data() is None


@pytest.mark.asyncio
async def test_vehicle_list_failure_serves_cached_fleet_when_retaining():
    fetcher = make_fetcher(retain=True)
    fetcher.last_good_per_vin[VIN] = {
        "data": make_vehicle(),
        "statistics": None,
        "metric_values": True,
    }
    fetcher.client.get_vehicles.side_effect = ToyotaApiError("Request Failed. 429,")
    result = await fetcher.async_get_vehicle_data()
    assert result is not None
    assert result[0]["is_cached"] is True
    assert fetcher.last_error_per_vin[VIN][1] == "HTTP 429"


# ---------------------------------------------------------------------------
# step 2: per vehicle
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_one_vehicle_login_server_error_becomes_stub():
    fetcher = make_fetcher()
    fetcher._refresh_one_vehicle = AsyncMock(side_effect=ServerLoginError(503))
    data = await fetcher._fetch_one_vehicle_data(make_vehicle())
    assert data["last_successful_fetch"] is None
    assert data["last_error_code"] == "HTTP 503"


@pytest.mark.asyncio
async def test_one_vehicle_login_failure_triggers_reauth():
    fetcher = make_fetcher()
    fetcher._refresh_one_vehicle = AsyncMock(side_effect=ToyotaLoginError("bad"))
    with pytest.raises(ConfigEntryAuthFailed):
        await fetcher._fetch_one_vehicle_data(make_vehicle())


@pytest.mark.asyncio
async def test_one_vehicle_transient_failure_serves_cache_when_retaining():
    fetcher = make_fetcher(retain=True)
    fetcher.last_good_per_vin[VIN] = {
        "data": make_vehicle(),
        "statistics": None,
        "metric_values": True,
    }
    fetcher._refresh_one_vehicle = AsyncMock(side_effect=httpx.ReadTimeout("slow"))
    data = await fetcher._fetch_one_vehicle_data(make_vehicle())
    assert data["is_cached"] is True
    assert data["last_error_code"] == "read timeout"


@pytest.mark.asyncio
async def test_one_vehicle_success_is_remembered():
    fetcher = make_fetcher()
    fetcher._refresh_one_vehicle = AsyncMock(return_value={"data": "fresh"})
    assert await fetcher._fetch_one_vehicle_data(make_vehicle()) == {"data": "fresh"}
    assert fetcher.last_good_per_vin[VIN] == {"data": "fresh"}


# ---------------------------------------------------------------------------
# whole cycle
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cycle_commits_timestamps_only_for_fresh_entries():
    fetcher = make_fetcher()
    fresh = {"data": make_vehicle(), "is_cached": False, "last_successful_fetch": NOW}
    cached = {
        "data": make_vehicle(vin="OTHER"),
        "is_cached": True,
        "last_successful_fetch": NOW,
    }
    fetcher._commit_fetch_timestamps([fresh, cached])
    assert fetcher.last_fetch_time_per_vin == {VIN: NOW}


@pytest.mark.asyncio
async def test_cycle_fails_when_no_vehicle_could_be_served():
    fetcher = make_fetcher()
    fetcher.client.get_vehicles.return_value = [make_vehicle()]
    fetcher._refresh_one_vehicle = AsyncMock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(UpdateFailed):
        await fetcher.async_get_vehicle_data()


@pytest.mark.asyncio
async def test_cycle_returns_fresh_data_and_skips_vehicles_without_vin():
    fetcher = make_fetcher()
    fetcher.client.get_vehicles.return_value = [
        make_vehicle(),
        make_vehicle(vin=None),
        None,
    ]
    result = await fetcher.async_get_vehicle_data()
    assert [vd["data"].vin for vd in result] == [VIN]
    assert VIN in fetcher.last_fetch_time_per_vin


def test_commit_skips_entries_without_vin_or_timestamp():
    fetcher = make_fetcher()
    fetcher._commit_fetch_timestamps(
        [
            {"data": None, "is_cached": False, "last_successful_fetch": NOW},
            {"data": make_vehicle(), "is_cached": False, "last_successful_fetch": None},
        ]
    )
    assert fetcher.last_fetch_time_per_vin == {}


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (ServerLoginError(502), 502),
        (ServerLoginError(429), 429),
        (ServerLoginError(401), None),
        (ToyotaLoginError("Authentication Failed. 504, <html>"), 504),
        (ToyotaLoginError("Authentication Failed. 403, nope"), None),
        (ToyotaLoginError("something else"), None),
    ],
)
def test_login_server_status(exc, expected):
    assert _login_server_status(exc) == expected
