"""Tests for the persistent trip history (store, full backfill, services)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.toyota import services, trips_manager
from custom_components.toyota.const import DOMAIN
from custom_components.toyota.refresh_strategy import RefreshTrigger
from custom_components.toyota.trips_history import TripsHistoryStore, compact_trip
from custom_components.toyota.trips_manager import RecentTripsManager

from ._fleet_helpers import VIN
from .test_trips_manager import _make_decision, _make_entry, _trip_dict, _wrap_as_trip


def _shape(trip_id: str, start: str = "2026-04-26T07:00:00Z", **extra) -> dict:
    return {
        "id": trip_id,
        "start_ts": start,
        "end_ts": "2026-04-26T07:10:00Z",
        "start": {"lat": 1.0, "lon": 2.0},
        "end": {"lat": 3.0, "lon": 4.0},
        "stats": {"distance_m": 1000, "duration_s": 600},
        "route": [{"lat": 1.0, "lon": 2.0}],
        **extra,
    }


def test_compact_trip_drops_route_and_counts_behaviours():
    out = compact_trip(
        _shape("a", scores={"global": 70}, behaviours=[{"x": 1}, {"x": 2}])
    )
    assert out is not None
    assert "route" not in out
    assert out["behaviours_count"] == 2
    assert out["scores"] == {"global": 70}
    assert compact_trip({"start_ts": "x"}) is None


@pytest.mark.asyncio
async def test_store_merge_dedups_and_persists(hass):
    store = TripsHistoryStore(hass, "e1")
    assert store.loaded is False
    await store.load()
    assert store.loaded is True
    assert store.merge("V", [_shape("a"), _shape("b", "2026-05-01T00:00:00Z")]) == 2
    assert store.merge("V", [_shape("a"), {"no_id": 1}]) == 0
    await store.save()

    again = TripsHistoryStore(hass, "e1")
    await again.load()
    assert [t["id"] for t in again.get("V")] == ["b", "a"]  # newest first
    assert again.count("V") == 2
    assert again.get("other") == []


def _history_vehicle(pages: list[list[dict]]):
    api = SimpleNamespace(
        get_trips=AsyncMock(
            side_effect=[
                SimpleNamespace(payload=SimpleNamespace(trips=p)) for p in pages
            ]
        )
    )
    return SimpleNamespace(alias="Car", vin=VIN, _api=api, _metric=True)


@pytest.fixture
def fake_trip(monkeypatch):
    monkeypatch.setattr(
        "pytoyoda.models.trips.Trip", lambda t, _metric: _wrap_as_trip(t)
    )
    monkeypatch.setattr(trips_manager, "HISTORY_PAGE_DELAY_S", 0)
    monkeypatch.setattr(trips_manager, "HISTORY_PAGE_SIZE", 2)


@pytest.mark.asyncio
async def test_full_history_pages_until_short_page(hass, fake_trip):
    mgr = RecentTripsManager(
        hass, _make_entry(), max_recent_trips=5, history_enabled=True
    )
    await mgr.async_setup()
    pages = [
        [_trip_dict("t01"), _trip_dict("t02")],
        [_trip_dict("t03"), {**_trip_dict("t04"), "summary": None}],
        [_trip_dict("t05")],
    ]
    v = _history_vehicle(pages)
    res = await mgr.async_fetch_full_history(v, VIN, 30, date(2026, 5, 1))

    assert v._api.get_trips.await_count == 3
    offsets = [c.kwargs["offset"] for c in v._api.get_trips.await_args_list]
    assert offsets == [0, 2, 4]
    assert all(c.kwargs["summary"] is False for c in v._api.get_trips.await_args_list)
    assert all("route" not in c.kwargs for c in v._api.get_trips.await_args_list)
    assert (res["pages"], res["fetched"], res["added"], res["total"]) == (3, 5, 4, 4)
    assert res["skipped"] == 1
    assert res["truncated"] is False
    assert res["from_date"] == "2026-04-01"
    assert res["to_date"] == "2026-05-01"
    assert res["vin"] == f"...{VIN[-6:]}"
    assert mgr.history.count(VIN) == 4

    # Second run adds nothing (dedup by trip id).
    v2 = _history_vehicle([[_trip_dict("t01")]])
    res2 = await mgr.async_fetch_full_history(v2, VIN, 30)
    assert (res2["added"], res2["total"]) == (0, 4)


@pytest.mark.asyncio
async def test_full_history_stops_on_empty_page(hass, fake_trip):
    mgr = RecentTripsManager(
        hass, _make_entry(), max_recent_trips=5, history_enabled=True
    )
    await mgr.async_setup()
    v = _history_vehicle([[]])
    res = await mgr.async_fetch_full_history(v, VIN, 10)
    assert (res["pages"], res["fetched"], res["total"]) == (1, 0, 0)
    assert res["first_trip"] is None


@pytest.mark.asyncio
async def test_cache_saves_mirror_into_history(hass):
    mgr = RecentTripsManager(
        hass, _make_entry(), max_recent_trips=5, history_enabled=True
    )
    await mgr.async_setup()
    mgr.cache.set(VIN, [_shape("a"), _shape("b")])
    await mgr._save_cache()  # noqa: SLF001
    assert mgr.history.count(VIN) == 2
    # Trips rolling out of the cache stay in the history.
    mgr.cache.set(VIN, [_shape("c")])
    await mgr._save_cache()  # noqa: SLF001
    assert mgr.history.count(VIN) == 3


@pytest.mark.asyncio
async def test_setup_backfills_history_from_existing_cache(hass):
    first = RecentTripsManager(
        hass, _make_entry(), max_recent_trips=5, history_enabled=True
    )
    await first.async_setup()
    first.cache.set(VIN, [_shape("a")])
    await first.cache.save()  # cache written without history (pre-upgrade state)

    mgr = RecentTripsManager(
        hass, _make_entry(), max_recent_trips=5, history_enabled=True
    )
    await mgr.async_setup()
    assert mgr.history.count(VIN) == 1


# ---------------------------------------------------------------------------
# services
# ---------------------------------------------------------------------------


def _call(**data):
    return SimpleNamespace(data=data)


def _hass_with(mgr, vehicle=None):
    hass = MagicMock()
    coord = SimpleNamespace(data=[{"data": vehicle}] if vehicle else None)
    hass.data = {DOMAIN: {"e1_trips_manager": mgr, "e1": coord}}
    return hass


@pytest.fixture
def resolve(monkeypatch):
    mapping: dict[str, list[str]] = {}
    monkeypatch.setattr(
        services, "_resolve_devices_to_vins_per_entry", lambda _hass, _ids: mapping
    )
    return mapping


def _store_with(trips: list[dict]):
    store = SimpleNamespace(
        get=lambda _vin: sorted(trips, key=lambda t: t["start_ts"], reverse=True)
    )
    return SimpleNamespace(history=store, history_enabled=True)


@pytest.mark.asyncio
async def test_get_trip_history_handler(resolve):
    trips = [
        compact_trip(_shape("old", "2026-01-01T00:00:00Z")),
        compact_trip(_shape("new", "2026-06-01T00:00:00Z")),
    ]
    hass = _hass_with(_store_with(trips))
    resolve["e1"] = [VIN]

    res = await services._handle_get_trip_history(hass, _call(device_id="d"))
    assert [t["id"] for t in res["trips"]] == ["new", "old"]
    assert res["count"] == 2
    assert res["first_trip"] == "2026-01-01T00:00:00Z"
    assert res["last_trip"] == "2026-06-01T00:00:00Z"
    assert all("start" not in t and "end" not in t for t in res["trips"])

    res = await services._handle_get_trip_history(
        hass, _call(device_id="d", from_date="2026-03-01", include_location=True)
    )
    assert [t["id"] for t in res["trips"]] == ["new"]
    assert "start" in res["trips"][0]

    empty = await services._handle_get_trip_history(
        hass, _call(device_id="d", from_date="2027-01-01")
    )
    assert empty["count"] == 0
    assert empty["first_trip"] is None


@pytest.mark.asyncio
async def test_get_trip_history_validation(resolve):
    hass = _hass_with(_store_with([]))
    with pytest.raises(ServiceValidationError):
        await services._handle_get_trip_history(hass, _call())
    resolve["e1"] = [VIN]
    with pytest.raises(ServiceValidationError):
        await services._handle_get_trip_history(
            hass, _call(device_id="d", from_date="nope")
        )


@pytest.mark.asyncio
async def test_fetch_trip_history_handler(resolve, monkeypatch):
    mgr = SimpleNamespace(
        history_enabled=True,
        async_fetch_full_history=AsyncMock(return_value={"ok": 1}),
    )
    vehicle = SimpleNamespace(vin=VIN)
    hass = _hass_with(mgr, vehicle)
    resolve["e1"] = [VIN]
    monkeypatch.setattr(services, "_find_vehicle_by_vin", lambda _data, _vin: vehicle)

    res = await services._handle_fetch_trip_history(
        hass, _call(device_id="d", days="30", to_date="2026-05-01T00:00:00")
    )
    assert res == {"results": [{"ok": 1}]}
    mgr.async_fetch_full_history.assert_awaited_once_with(
        vehicle, VIN, 30, date(2026, 5, 1)
    )

    mgr.async_fetch_full_history.side_effect = RuntimeError("boom")
    with pytest.raises(HomeAssistantError):
        await services._handle_fetch_trip_history(hass, _call(device_id="d"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "data",
    [
        {"days": "abc"},
        {"days": 0},
        {"days": 1101},
        {"days": 5, "to_date": "garbage"},
    ],
)
async def test_fetch_trip_history_rejects_bad_input(resolve, data):
    hass = _hass_with(SimpleNamespace(history_enabled=True))
    resolve["e1"] = [VIN]
    with pytest.raises(ServiceValidationError):
        await services._handle_fetch_trip_history(hass, _call(device_id="d", **data))


@pytest.mark.asyncio
async def test_fetch_trip_history_skips_unloaded_vehicle(resolve):
    mgr = SimpleNamespace(history_enabled=True, async_fetch_full_history=AsyncMock())
    hass = _hass_with(mgr, None)
    resolve["e1"] = [VIN]
    res = await services._handle_fetch_trip_history(hass, _call(device_id="d"))
    assert res == {"results": []}
    mgr.async_fetch_full_history.assert_not_called()


@pytest.mark.asyncio
async def test_history_services_registered_once(hass):
    services.async_register_history_services(hass)
    services.async_register_history_services(hass)
    assert hass.services.has_service(DOMAIN, "fetch_trip_history")
    assert hass.services.has_service(DOMAIN, "get_trip_history")


def test_compact_trip_makes_values_json_friendly():
    class Model:
        def model_dump(self, mode):
            return {"when": datetime(2026, 1, 2, tzinfo=UTC), "n": 1}

    out = compact_trip(
        {
            "id": uuid.UUID(int=1),
            "start_ts": datetime(2026, 1, 1, tzinfo=UTC),
            "start": Model(),
            "stats": {"tags": ("a", "b"), "odd": object().__class__},
        }
    )
    assert out is not None
    assert out["id"] == str(uuid.UUID(int=1))
    assert out["start_ts"] == "2026-01-01T00:00:00+00:00"
    assert out["start"] == {"when": "2026-01-02T00:00:00+00:00", "n": 1}
    assert out["stats"]["tags"] == ["a", "b"]
    assert isinstance(out["stats"]["odd"], str)
    assert compact_trip({"id": "x"})["start_ts"] is None


@pytest.mark.asyncio
async def test_history_sync_failure_does_not_break_cache_save(hass, monkeypatch):
    mgr = RecentTripsManager(
        hass, _make_entry(), max_recent_trips=5, history_enabled=True
    )
    await mgr.async_setup()
    monkeypatch.setattr(
        mgr.history, "merge", MagicMock(side_effect=RuntimeError("disk"))
    )
    mgr.cache.set(VIN, [_shape("a")])
    await mgr._save_cache()  # noqa: SLF001  (must not raise)


@pytest.mark.asyncio
async def test_full_history_is_capped_and_loads_store_lazily(
    hass, fake_trip, monkeypatch
):
    monkeypatch.setattr(trips_manager, "HISTORY_MAX_PAGES", 2)
    mgr = RecentTripsManager(
        hass, _make_entry(), max_recent_trips=5, history_enabled=True
    )  # no setup
    v = _history_vehicle(
        [[_trip_dict("t01"), _trip_dict("t02")], [_trip_dict("t03"), _trip_dict("t04")]]
    )
    res = await mgr.async_fetch_full_history(v, VIN, 30)
    assert mgr.history.loaded is True
    assert (res["pages"], res["total"]) == (2, 4)


@pytest.mark.asyncio
async def test_history_targets_skip_entries_without_manager(resolve):
    hass = MagicMock()
    hass.data = {DOMAIN: {}}
    resolve["gone"] = [VIN]
    res = await services._handle_get_trip_history(hass, _call(device_id="d"))
    assert res["count"] == 0


@pytest.mark.asyncio
async def test_full_history_keeps_trips_without_gps(hass, fake_trip):
    mgr = RecentTripsManager(
        hass, _make_entry(), max_recent_trips=5, history_enabled=True
    )
    await mgr.async_setup()
    nogps = _trip_dict("t01")
    nogps["summary"] = {**nogps["summary"], "startLat": None, "endLat": None}
    res = await mgr.async_fetch_full_history(_history_vehicle([[nogps]]), VIN, 5)
    assert (res["added"], res["skipped"]) == (1, 0)
    stored = mgr.history.get(VIN)[0]
    assert stored["stats"]["distance_m"] == 1000
    assert stored["start"] is None


@pytest.mark.asyncio
async def test_full_history_truncated_flag_and_partial_save(
    hass, fake_trip, monkeypatch
):
    monkeypatch.setattr(trips_manager, "HISTORY_MAX_PAGES", 1)
    mgr = RecentTripsManager(
        hass, _make_entry(), max_recent_trips=5, history_enabled=True
    )
    await mgr.async_setup()
    v = _history_vehicle([[_trip_dict("t01"), _trip_dict("t02")]])
    assert (await mgr.async_fetch_full_history(v, VIN, 5))["truncated"] is True

    # A failing later page still persists what was merged before it.
    monkeypatch.setattr(trips_manager, "HISTORY_MAX_PAGES", 5)
    v = _history_vehicle([[_trip_dict("t03"), _trip_dict("t04")]])
    v._api.get_trips.side_effect = [
        SimpleNamespace(
            payload=SimpleNamespace(trips=[_trip_dict("t03"), _trip_dict("t04")])
        ),
        RuntimeError("api down"),
    ]
    with pytest.raises(RuntimeError):
        await mgr.async_fetch_full_history(v, VIN, 5)
    fresh = RecentTripsManager(
        hass, _make_entry(), max_recent_trips=5, history_enabled=True
    )
    await fresh.async_setup()
    assert fresh.history.count(VIN) == 4


@pytest.mark.asyncio
async def test_gap_reseed_keeps_fetched_trips_in_history(hass, fake_trip):
    mgr = RecentTripsManager(
        hass, _make_entry(), max_recent_trips=1, history_enabled=True
    )
    await mgr.async_setup()
    mgr.cache.set(VIN, [_shape("t01")])
    v = _gap_vehicle(["t04", "t03"])
    async with mgr._lock(VIN):  # noqa: SLF001
        await mgr._delta_fetch(v, VIN)  # noqa: SLF001
    ids = {t["id"] for t in mgr.history.get(VIN)}
    assert {"t04", "t03"} <= ids
    assert [t["id"] for t in mgr.cache.get(VIN)] == ["t04"]


@pytest.mark.asyncio
async def test_get_trip_history_normalises_from_date_and_flag(resolve):
    trips = [compact_trip(_shape("a", "2026-06-01T00:00:00+00:00"))]
    hass = _hass_with(_store_with(trips))
    resolve["e1"] = [VIN]
    res = await services._handle_get_trip_history(
        hass, _call(device_id="d", from_date="20260301", include_location="true")
    )
    assert res["count"] == 1
    assert "start" in res["trips"][0]
    res = await services._handle_get_trip_history(
        hass, _call(device_id="d", include_location="false")
    )
    assert "start" not in res["trips"][0]
    with pytest.raises(ServiceValidationError):
        await services._handle_get_trip_history(
            hass, _call(device_id="d", include_location="maybe")
        )


@pytest.mark.asyncio
async def test_history_is_off_by_default_and_does_not_sync(hass):
    mgr = RecentTripsManager(hass, _make_entry(), max_recent_trips=5)
    assert mgr.history_enabled is False
    await mgr.async_setup()
    mgr.cache.set(VIN, [_shape("a")])
    await mgr._save_cache()  # noqa: SLF001
    assert mgr.history.loaded is False
    assert mgr.history.count(VIN) == 0


@pytest.mark.asyncio
async def test_gap_reseed_skips_history_when_disabled(hass):
    mgr = RecentTripsManager(hass, _make_entry(), max_recent_trips=1)
    await mgr.async_setup()
    mgr.cache.set(VIN, [_shape("t01")])
    v = _gap_vehicle(["t04", "t03"])
    async with mgr._lock(VIN):  # noqa: SLF001
        await mgr._delta_fetch(v, VIN)  # noqa: SLF001
    v._api.get_trips.assert_not_awaited()
    assert mgr.history.count(VIN) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "handler", ["_handle_get_trip_history", "_handle_fetch_trip_history"]
)
async def test_services_refuse_when_history_disabled(resolve, handler):
    hass = _hass_with(SimpleNamespace(history_enabled=False))
    resolve["e1"] = [VIN]
    with pytest.raises(ServiceValidationError, match="disabled"):
        await getattr(services, handler)(hass, _call(device_id="d"))


def _gap_vehicle(ids):
    trips = [_trip_dict(i) for i in ids]
    vehicle = _history_vehicle([trips])
    vehicle.trip_history = [_wrap_as_trip(trips[0])]
    vehicle.get_recent_trips = AsyncMock(
        side_effect=lambda limit, **_: [_wrap_as_trip(t) for t in trips[:limit]]
    )
    return vehicle


@pytest.mark.asyncio
async def test_gap_rescue_covers_missed_trips_and_is_persisted(
    hass, fake_trip, monkeypatch
):
    monkeypatch.setattr(trips_manager, "HISTORY_PAGE_SIZE", 50)
    mgr = RecentTripsManager(
        hass, _make_entry(), max_recent_trips=3, history_enabled=True
    )
    await mgr.async_setup()
    mgr.cache.set(VIN, [_shape("t01")])
    v = _gap_vehicle(["t09", "t08", "t07", "t06", "t05", "t04"])
    async with mgr._lock(VIN):  # noqa: SLF001
        await mgr._delta_fetch(v, VIN)  # noqa: SLF001

    assert [c.kwargs["limit"] for c in v.get_recent_trips.await_args_list] == [2, 3]
    v._api.get_trips.assert_awaited_once()
    assert v._api.get_trips.await_args.kwargs == {
        "summary": False, "limit": 50, "offset": 0
    }
    fresh = RecentTripsManager(
        hass, _make_entry(), max_recent_trips=3, history_enabled=True
    )
    await fresh.async_setup()  # simulated restart
    ids = {t["id"] for t in fresh.history.get(VIN)}
    assert {"t04", "t05", "t06", "t07", "t08", "t09"} <= ids


@pytest.mark.asyncio
async def test_gap_rescue_falls_back_when_page_fetch_fails(hass, monkeypatch):
    mgr = RecentTripsManager(
        hass, _make_entry(), max_recent_trips=1, history_enabled=True
    )
    await mgr.async_setup()
    shapes = [_shape("t03"), _shape("t02")]
    monkeypatch.setattr(mgr, "_fetch_history_page", AsyncMock(side_effect=TimeoutError))
    await mgr._rescue_gap_into_history(object(), VIN, shapes)  # noqa: SLF001
    assert mgr.history.count(VIN) == 2


@pytest.mark.asyncio
async def test_gap_rescue_stops_after_one_retry_with_rejected_refill(
    hass, monkeypatch, fake_trip
):
    """Even when the latest route never reaches the cache, bound the rescue."""
    mgr = RecentTripsManager(
        hass, _make_entry(), max_recent_trips=1, history_enabled=True
    )
    await mgr.async_setup()
    cached = _shape("t01")
    mgr.cache.set(VIN, [cached])
    v = _gap_vehicle(["t04", "t03"])
    delta = [_wrap_as_trip(_trip_dict(i)) for i in ("t04", "t03")]
    # The one-slot refill only returns the older trip. The first rescue
    # times out and the second recovers a trip outside the delta.
    v.get_recent_trips.side_effect = lambda limit, **_: delta[-limit:]
    v._api.get_trips.side_effect = [
        TimeoutError(),
        SimpleNamespace(payload=SimpleNamespace(trips=[_trip_dict("t02")])),
    ]
    clock = MagicMock()
    monkeypatch.setattr(trips_manager, "monotonic", clock)
    decision = _make_decision(RefreshTrigger.NONE)
    for seconds, attempts in [
        (0, 1), (1799, 1), (1800, 2), (3600, 2), (5400, 2), (86400, 2)
    ]:
        clock.return_value = seconds
        await mgr.async_maybe_refresh(v, VIN, decision)
        assert mgr.cache.get(VIN) == [cached]
        assert v._api.get_trips.await_count == attempts
        limits = [c.kwargs["limit"] for c in v.get_recent_trips.await_args_list]
        assert limits == [2, 1] * attempts
        assert mgr.history.count(VIN) == attempts + 1
    assert {t["id"] for t in mgr.history.get(VIN)} == {"t02", "t03", "t04"}


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["startLat", "startLon", "endLat", "endLon"])
async def test_only_backfill_accepts_missing_gps(hass, fake_trip, key):
    mgr = RecentTripsManager(
        hass, _make_entry(), max_recent_trips=1, history_enabled=True
    )
    await mgr.async_setup()
    trip = _trip_dict("t02")
    trip["summary"][key] = None
    v = _history_vehicle([[trip], [trip]])
    await mgr._rescue_gap_into_history(v, VIN, [_shape("t03")])
    assert [t["id"] for t in mgr.history.get(VIN)] == ["t03"]
    result = await mgr.async_fetch_full_history(v, VIN, 30)
    assert result["added"] == 1
    assert {t["id"] for t in mgr.history.get(VIN)} == {"t02", "t03"}


@pytest.mark.asyncio
async def test_backfill_rejects_parallel_run_but_not_cache_refresh(hass, fake_trip):
    mgr = RecentTripsManager(
        hass, _make_entry(), max_recent_trips=5, history_enabled=True
    )
    await mgr.async_setup()
    started, release = asyncio.Event(), asyncio.Event()

    async def slow_get_trips(*_a, **_k):
        started.set()
        await release.wait()
        return SimpleNamespace(payload=SimpleNamespace(trips=[]))

    v = _history_vehicle([])
    v._api.get_trips = slow_get_trips
    first = asyncio.create_task(mgr.async_fetch_full_history(v, VIN, 5))
    await started.wait()

    with pytest.raises(HomeAssistantError, match="already running"):
        await mgr.async_fetch_full_history(v, VIN, 5)
    # The cache lock stays free, so the coordinator refresh is not stalled.
    assert not mgr._lock(VIN).locked()  # noqa: SLF001
    # Another VIN is independent.
    assert not mgr._backfill_locks.setdefault("OTHER", asyncio.Lock()).locked()  # noqa: SLF001

    release.set()
    await first
    assert not mgr._backfill_locks[VIN].locked()  # noqa: SLF001
