"""Small remaining coverage gaps in strategy, stats and list cache."""

from __future__ import annotations

from custom_components.toyota import refresh_strategy as rs
from custom_components.toyota.refresh_strategy import RefreshTrigger
from custom_components.toyota.trips_transform import _build_stats
from custom_components.toyota.vehicle_list_cache import VehicleListStore


def test_get_only_trigger_labels():
    none = RefreshTrigger.NONE
    stop = RefreshTrigger.JUST_STOPPED
    assert rs._get_only_trigger(stop, cache_stale=True, cache_empty=True) is stop
    assert rs._get_only_trigger(none, cache_stale=False, cache_empty=True) is (
        RefreshTrigger.CACHE_EMPTY
    )
    assert rs._get_only_trigger(none, cache_stale=True, cache_empty=False) is (
        RefreshTrigger.CACHE_STALE
    )
    assert rs._get_only_trigger(none, cache_stale=False, cache_empty=False) is none


def test_build_stats_skips_missing_hdc_values():
    stats = _build_stats({}, {"evTime": None, "evDistance": 5})
    assert stats["ev_distance_m"] == 5
    assert "ev_time_s" not in stats


async def test_vehicle_list_store_loaded_flag(hass):
    store = VehicleListStore(hass, "entry-x")
    assert store.loaded is False
    await store.load()
    assert store.loaded is True
