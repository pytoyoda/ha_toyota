"""Edge cases of RecentTripsManager: trip fetching paths and shape helpers."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.toyota import trips_manager as tm
from custom_components.toyota.trips_manager import RecentTripsManager

VIN = "VIN1"


async def _manager(hass, max_trips=5):
    mgr = RecentTripsManager(hass, SimpleNamespace(entry_id="e"), max_trips)
    await mgr.async_setup()
    return mgr


def test_shape_sort_key():
    assert tm._shape_sort_key({"start_ts": "2026-04-26T07:00:00+00:00"}) > 0
    assert tm._shape_sort_key({"start_ts": "garbage"}) == 0.0
    assert tm._shape_sort_key({}) == 0.0


async def test_max_recent_trips_property(hass):
    assert (await _manager(hass, 3)).max_recent_trips == 3


def test_extract_trip_id():
    extract = RecentTripsManager._extract_trip_id
    assert extract(SimpleNamespace()) is None
    assert extract(SimpleNamespace(_trip=SimpleNamespace())) is None
    assert extract(SimpleNamespace(_trip=SimpleNamespace(id=42))) == "42"


def test_raw_trip_dict_guards():
    raw = RecentTripsManager._raw_trip_dict
    assert raw(SimpleNamespace()) is None
    assert raw(SimpleNamespace(_trip=SimpleNamespace())) is None

    class Exploding:
        @property
        def _trip(self):
            raise RuntimeError

    assert raw(Exploding()) is None


async def test_fetch_shapes_skips_unusable_trips(hass):
    mgr = await _manager(hass)
    mgr._fetch_trips = AsyncMock(
        return_value=[
            SimpleNamespace(),  # no raw dict
            SimpleNamespace(
                _trip=SimpleNamespace(model_dump=lambda **_: {"summary": None})
            ),  # raw dict that cannot be shaped
        ]
    )
    assert await mgr._fetch_shapes(SimpleNamespace(alias="A"), VIN, 5) == []


async def test_delta_fetch_without_shapes_adds_nothing(hass):
    mgr = await _manager(hass)
    mgr._fetch_shapes = AsyncMock(return_value=[])
    assert await mgr._delta_fetch(SimpleNamespace(), VIN) is False


async def test_fetch_trips_prefers_vehicle_helper(hass):
    mgr = await _manager(hass)
    getter = AsyncMock(return_value=["t"])
    vehicle = SimpleNamespace(get_recent_trips=getter)
    assert await mgr._fetch_trips(vehicle, 3) == ["t"]
    getter.assert_awaited_once_with(limit=3, with_route=True)


def _direct_vehicle(trips, fallback=None):
    api = SimpleNamespace(
        get_trips=AsyncMock(
            return_value=SimpleNamespace(payload=SimpleNamespace(trips=trips))
        )
    )
    return SimpleNamespace(
        vin=VIN,
        _api=api,
        _metric=True,
        get_trips=AsyncMock(return_value=fallback or []),
    )


async def test_fetch_trips_direct_endpoint(hass):
    mgr = await _manager(hass)
    vehicle = _direct_vehicle(["a", "b", "c"])
    with patch("pytoyoda.models.trips.Trip", side_effect=lambda t, m: ("trip", t)):
        result = await mgr._fetch_trips(vehicle, 2)
    assert result == [("trip", "a"), ("trip", "b")]
    kwargs = vehicle._api.get_trips.await_args.kwargs
    assert kwargs["route"] is True
    assert isinstance(vehicle._api.get_trips.await_args.args[2], date)
    vehicle.get_trips.assert_not_awaited()


async def test_fetch_trips_falls_back_when_direct_is_empty(hass):
    mgr = await _manager(hass)
    vehicle = _direct_vehicle([], fallback=["x", "y", "z"])
    assert await mgr._fetch_trips(vehicle, 2) == ["x", "y"]


async def test_fetch_trips_falls_back_when_direct_raises(hass):
    mgr = await _manager(hass)
    vehicle = _direct_vehicle([], fallback=["x"])
    vehicle._api.get_trips = AsyncMock(side_effect=RuntimeError("boom"))
    assert await mgr._fetch_trips(vehicle, 5) == ["x"]
