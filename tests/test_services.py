"""Unit tests for the service handlers and their helpers."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant.common import MockConfigEntry

from custom_components.toyota import services
from custom_components.toyota.const import DOMAIN
from custom_components.toyota.service_helpers import (
    _extract_device_ids,
    _resolve_devices_to_vins_per_entry,
)

from ._fleet_helpers import VIN, make_vehicle


def _call(**data):
    return SimpleNamespace(data=data)


def _coordinator(vehicles=None):
    coord = MagicMock()
    coord.data = None if vehicles is None else [{"data": v} for v in vehicles]
    coord.async_request_refresh = MagicMock(return_value="refresh")
    return coord


def _hass(data=None):
    hass = MagicMock()
    hass.data = {DOMAIN: data or {}}
    return hass


@pytest.fixture
def resolve(monkeypatch):
    """Make every handler resolve its devices to a fixed per-entry VIN map."""
    mapping: dict[str, list[str]] = {}
    monkeypatch.setattr(
        services, "_resolve_devices_to_vins_per_entry", lambda _hass, _ids: mapping
    )
    return mapping


# ---------------------------------------------------------------------------
# service_helpers
# ---------------------------------------------------------------------------


def test_extract_device_ids_accepts_string_list_and_missing():
    assert _extract_device_ids(_call(device_id="a")) == ["a"]
    assert _extract_device_ids(_call(device_id=["a", "b"])) == ["a", "b"]
    assert _extract_device_ids(_call()) == []


@pytest.mark.asyncio
async def test_resolve_devices_skips_unknown_foreign_and_unloaded(hass):
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    other = MockConfigEntry(domain="other")
    other.add_to_hass(hass)
    registry = dr.async_get(hass)
    toyota = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, VIN)}
    )
    foreign = registry.async_get_or_create(
        config_entry_id=other.entry_id, identifiers={("other", "x")}
    )
    unloaded_entry = MockConfigEntry(domain=DOMAIN)
    unloaded_entry.add_to_hass(hass)
    unloaded = registry.async_get_or_create(
        config_entry_id=unloaded_entry.entry_id, identifiers={(DOMAIN, "UNLOADED")}
    )
    hass.data[DOMAIN] = {entry.entry_id: object()}

    result = _resolve_devices_to_vins_per_entry(
        hass, ["missing-device", foreign.id, unloaded.id, toyota.id]
    )
    assert result == {entry.entry_id: [VIN]}


# ---------------------------------------------------------------------------
# registration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_register_services_is_idempotent(hass):
    await services.async_register_services(hass)
    for name in (
        services.SERVICE_REFRESH_VEHICLE_STATUS,
        services.SERVICE_REFRESH_ELECTRIC_REALTIME_STATUS,
        services.SERVICE_START_CLIMATE,
        services.SERVICE_REFRESH_RECENT_TRIPS,
        services.SERVICE_GET_TRIP_ROUTE,
    ):
        assert hass.services.has_service(DOMAIN, name)
    await services.async_register_services(hass)


# ---------------------------------------------------------------------------
# refresh_vehicle_status
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_refresh_vehicle_status_without_device_is_noop(resolve):
    hass = _hass()
    await services._handle_refresh_vehicle_status(hass, _call())
    hass.async_create_task.assert_not_called()


@pytest.mark.asyncio
async def test_refresh_vehicle_status_flags_vins_and_refreshes(resolve):
    coord = _coordinator()
    diag: dict = {}
    hass = _hass({"e1_diag": diag, "e1": coord})
    resolve.update({"e1": [VIN], "e2": ["X"], "e3": ["Y"]})
    hass.data[DOMAIN]["e3_diag"] = {}
    await services._handle_refresh_vehicle_status(
        hass, _call(device_id="d1", timeout_seconds=30)
    )
    assert diag["pending_service_calls"] == {VIN: 30}
    assert hass.data[DOMAIN]["e3_diag"]["pending_service_calls"] == {"Y": 30}
    hass.async_create_task.assert_called_once_with("refresh")


# ---------------------------------------------------------------------------
# refresh_electric_realtime_status
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wake_electric_status_paths(caplog):
    ok = make_vehicle(refresh_electric_realtime_status=AsyncMock())
    await services._wake_vehicle_electric_realtime_status([{"data": ok}], VIN)
    ok.refresh_electric_realtime_status.assert_awaited_once()

    await services._wake_vehicle_electric_realtime_status([], VIN)
    assert "not in coordinator data" in caplog.text

    bad = make_vehicle(
        refresh_electric_realtime_status=AsyncMock(side_effect=RuntimeError("boom"))
    )
    await services._wake_vehicle_electric_realtime_status([{"data": bad}], VIN)
    assert "refresh_electric_realtime_status failed" in caplog.text


@pytest.mark.asyncio
async def test_refresh_electric_status_handler(resolve):
    vehicle = make_vehicle(refresh_electric_realtime_status=AsyncMock())
    coord = _coordinator([vehicle])
    hass = _hass({"e1": coord, "e2": _coordinator(None)})
    resolve.update({"e1": [VIN], "e2": ["X"], "e3": ["Y"]})

    await services._handle_refresh_electric_realtime_status(hass, _call())
    vehicle.refresh_electric_realtime_status.assert_not_awaited()

    await services._handle_refresh_electric_realtime_status(hass, _call(device_id="d1"))
    vehicle.refresh_electric_realtime_status.assert_awaited_once()
    hass.async_create_task.assert_called_once_with("refresh")


# ---------------------------------------------------------------------------
# start_climate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_apply_start_climate_passes_fields_and_returns_failures(
    monkeypatch, caplog
):
    apply = AsyncMock()
    monkeypatch.setattr(
        "custom_components.toyota.climate.async_apply_climate_settings", apply
    )
    hass = _hass()
    vehicle = make_vehicle()
    call = _call(steering_heater=True, front_defroster=False, temperature=21)
    result = await services._apply_start_climate(
        hass, "e1", vehicle, call, {"driver_seat": "high"}
    )
    assert result is None
    kwargs = apply.await_args.kwargs
    assert kwargs["steering_heater"] == "on"
    assert kwargs["front_defroster"] == "off"
    assert kwargs["rear_defogger"] is None
    assert kwargs["seat_overrides"] == {"driver_seat": "high"}
    assert kwargs["temperature"] == 21
    assert kwargs["hass"] is hass
    assert kwargs["entry_id"] == "e1"

    apply.side_effect = RuntimeError("boom")
    result = await services._apply_start_climate(hass, "e1", vehicle, _call(), {})
    assert "start_climate failed" in caplog.text
    assert result is not None
    assert "RuntimeError" in result


@pytest.mark.asyncio
async def test_apply_start_climate_to_entry(monkeypatch, caplog):
    apply = AsyncMock(return_value=None)
    monkeypatch.setattr(services, "_apply_start_climate", apply)
    hass = _hass()

    failures = await services._apply_start_climate_to_entry(
        hass, _coordinator(None), [VIN], _call(), {}, entry_id="e1"
    )
    apply.assert_not_awaited()
    assert failures == [services._START_CLIMATE_UNAVAILABLE]

    coord = _coordinator([make_vehicle()])
    failures = await services._apply_start_climate_to_entry(
        hass, coord, [VIN, "UNKNOWN"], _call(), {}, entry_id="e1"
    )
    apply.assert_awaited_once()
    assert "not in coordinator data" in caplog.text
    assert failures == [services._START_CLIMATE_UNAVAILABLE]
    hass.async_create_task.assert_called_once_with("refresh")


@pytest.mark.asyncio
async def test_start_climate_handler(monkeypatch, resolve):
    apply = AsyncMock(return_value=[])
    monkeypatch.setattr(services, "_apply_start_climate_to_entry", apply)
    hass = _hass({"e1": _coordinator([make_vehicle()])})
    resolve.update({"e1": [VIN]})

    # A call without a device (e.g. a YAML target on the climate entity) fails
    # instead of returning as if a start had been sent.
    with pytest.raises(ServiceValidationError, match="device_id"):
        await services._handle_start_climate(hass, _call())
    apply.assert_not_awaited()

    await services._handle_start_climate(
        hass, _call(device_id="d1", seat_heater_driver="high")
    )
    apply.assert_awaited_once()
    assert apply.await_args.args[4] == {"driver_seat": "high"}
    assert apply.await_args.kwargs["entry_id"] == "e1"

    # An entry with no loaded coordinator is reported, not silently skipped.
    resolve.update({"e2": ["X"]})
    with pytest.raises(HomeAssistantError, match="not available"):
        await services._handle_start_climate(hass, _call(device_id="d1"))

    # A vehicle's failure reason reaches the caller.
    resolve.pop("e2")
    apply.return_value = ["Car: Toyota did not accept"]
    with pytest.raises(HomeAssistantError, match="Car: Toyota did not accept"):
        await services._handle_start_climate(hass, _call(device_id="d1"))


# ---------------------------------------------------------------------------
# recent trips
# ---------------------------------------------------------------------------


def test_parse_trips_limit():
    assert services._parse_trips_limit(_call(limit=5)) == 5
    assert services._parse_trips_limit(_call(limit=None)) is None
    assert services._parse_trips_limit(_call(limit="many")) is None
    assert services._parse_trips_limit(_call(limit=0)) is None
    assert services._parse_trips_limit(_call(limit=51)) is None
    assert services._parse_trips_limit(_call()) is None


@pytest.mark.asyncio
async def test_refresh_trips_for_vin_paths(caplog):
    mgr = SimpleNamespace(async_service_refresh=AsyncMock(return_value=3))
    coord = _coordinator([make_vehicle()])
    await services._refresh_trips_for_vin(mgr, VIN, coord, 5)
    mgr.async_service_refresh.assert_awaited_once()

    await services._refresh_trips_for_vin(mgr, "UNKNOWN", coord, 5)
    assert "not in coordinator data" in caplog.text

    mgr.async_service_refresh.side_effect = RuntimeError("boom")
    await services._refresh_trips_for_vin(mgr, VIN, coord, 5)
    assert "refresh_recent_trips failed" in caplog.text


@pytest.mark.asyncio
async def test_refresh_recent_trips_handler(resolve):
    mgr = SimpleNamespace(async_service_refresh=AsyncMock(return_value=2))
    coord = _coordinator([make_vehicle()])
    hass = _hass(
        {
            "e1": coord,
            "e1_trips_manager": mgr,
            "e2": _coordinator(None),
            "e2_trips_manager": mgr,
        }
    )
    resolve.update({"e1": [VIN], "e2": ["X"], "e3": ["Y"]})

    await services._handle_refresh_recent_trips(hass, _call(limit=5))
    await services._handle_refresh_recent_trips(hass, _call(device_id="d1", limit=0))
    mgr.async_service_refresh.assert_not_awaited()

    await services._handle_refresh_recent_trips(hass, _call(device_id="d1", limit=5))
    mgr.async_service_refresh.assert_awaited_once()
    hass.async_create_background_task.assert_called_once()
    hass.async_create_background_task.call_args.args[0]  # the refresh coroutine marker


def test_find_cached_trip_route():
    cache = SimpleNamespace(
        get=lambda vin: (
            [{"id": 1, "route": [[1, 2]]}, {"id": "2", "route": None}]
            if vin == VIN
            else []
        )
    )
    hass = _hass({"e1_trips_manager": SimpleNamespace(cache=cache)})
    find = services._find_cached_trip_route
    assert find(hass, {"e1": [VIN]}, "1") == [[1, 2]]
    assert find(hass, {"e1": [VIN]}, "2") == []
    assert find(hass, {"e1": [VIN]}, "3") is None
    assert find(hass, {"e1": ["OTHER"], "e2": [VIN]}, "1") is None


@pytest.mark.asyncio
async def test_get_trip_route_handler(resolve):
    cache = SimpleNamespace(get=lambda _vin: [{"id": "t1", "route": [[1, 2]]}])
    hass = _hass({"e1_trips_manager": SimpleNamespace(cache=cache)})
    resolve["e1"] = [VIN]

    missing = await services._handle_get_trip_route(hass, _call(trip_id="t1"))
    assert missing == {"found": False, "route": []}

    found = await services._handle_get_trip_route(
        hass, _call(device_id="d1", trip_id=" t1 ")
    )
    assert found == {"found": True, "trip_id": "t1", "route": [[1, 2]]}

    unknown = await services._handle_get_trip_route(
        hass, _call(device_id="d1", trip_id="zzz")
    )
    assert unknown == {"found": False, "trip_id": "zzz", "route": []}


@pytest.mark.asyncio
async def test_partial_registration_helpers_are_idempotent(hass):
    services._register_climate_services(hass)
    services._register_climate_services(hass)
    assert hass.services.has_service(DOMAIN, services.SERVICE_START_CLIMATE)

    # Route service already present: only the refresh service gets added.
    hass.services.async_register(
        DOMAIN,
        services.SERVICE_GET_TRIP_ROUTE,
        AsyncMock(),
        supports_response=services.SupportsResponse.ONLY,
    )
    services._register_trips_services(hass)
    services._register_trips_services(hass)
    assert hass.services.has_service(DOMAIN, services.SERVICE_REFRESH_RECENT_TRIPS)
