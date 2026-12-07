"""Unit tests for the /status refresh steps (wake POST, poll, GET, cache)."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import ValidationError
from pytoyoda.exceptions import ToyotaApiError

from custom_components.toyota import status_refresh
from custom_components.toyota.const import CONF_AUTO_DISABLED_STATUS_REFRESH
from custom_components.toyota.refresh_strategy import (
    RefreshAction,
    RefreshDecision,
    RefreshState,
    RefreshTrigger,
    VinState,
)

from ._fleet_helpers import NOW, VIN, make_fetcher, make_vehicle


@pytest.fixture
def clock(monkeypatch):
    """A controllable clock; the mocked sleep advances it."""
    state = {"now": NOW}
    monkeypatch.setattr(status_refresh.dt_util, "now", lambda: state["now"])

    async def fake_sleep(seconds):
        state["now"] += timedelta(seconds=seconds)

    monkeypatch.setattr(status_refresh.asyncio, "sleep", fake_sleep)
    return state


def _response(return_code: str | None = "000000"):
    return SimpleNamespace(payload=SimpleNamespace(return_code=return_code))


def _occurrence(when):
    return SimpleNamespace(payload=SimpleNamespace(occurrence_date=when))


def _vehicle(**overrides):
    overrides.setdefault("refresh_status", AsyncMock(return_value=_response()))
    return make_vehicle(**overrides)


def _decision(action, trigger=RefreshTrigger.NONE):
    return RefreshDecision(
        action=action, trigger=trigger, refresh_state=RefreshState.ACTIVE
    )


# ---------------------------------------------------------------------------
# POST helpers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_post_refresh_status_success():
    fetcher = make_fetcher()
    vehicle = _vehicle()
    response, transient = await fetcher._post_refresh_status(vehicle, VIN)
    assert response.payload.return_code == "000000"
    assert transient is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc", "expected_status"),
    [
        (ToyotaApiError("Request Failed. 429, {}."), "429"),
        (ToyotaApiError("Request Failed. 403, {}."), "403"),
        (ToyotaApiError("Request Failed. 500, {}."), None),
        (httpx.ReadTimeout("slow"), None),
        (ValueError("bad json"), None),
        (ValidationError.from_exception_data("x", []), None),
    ],
)
async def test_post_refresh_status_failures(exc, expected_status):
    fetcher = make_fetcher()
    vehicle = _vehicle(refresh_status=AsyncMock(side_effect=exc))
    response, transient = await fetcher._post_refresh_status(vehicle, VIN)
    assert response is None
    assert transient == expected_status


@pytest.mark.asyncio
async def test_failure_fallback_skips_get_on_429_only():
    fetcher = make_fetcher()
    fetcher._execute_get_only = AsyncMock()
    await fetcher._post_failure_status_fallback(_vehicle(), VIN, VinState(), "429")
    fetcher._execute_get_only.assert_not_awaited()
    await fetcher._post_failure_status_fallback(_vehicle(), VIN, VinState(), "403")
    await fetcher._post_failure_status_fallback(_vehicle(), VIN, VinState(), None)
    assert fetcher._execute_get_only.await_count == 2


# ---------------------------------------------------------------------------
# auto-disable flag
# ---------------------------------------------------------------------------


def test_clear_auto_disable_only_when_set():
    fetcher = make_fetcher()
    fetcher._clear_auto_disable(VIN)
    fetcher.hass.config_entries.async_update_entry.assert_not_called()

    fetcher.entry.options[CONF_AUTO_DISABLED_STATUS_REFRESH] = True
    fetcher._clear_auto_disable(VIN)
    _, kwargs = fetcher.hass.config_entries.async_update_entry.call_args
    assert kwargs["options"][CONF_AUTO_DISABLED_STATUS_REFRESH] is False


def test_auto_disable_is_not_repeated():
    fetcher = make_fetcher()
    fetcher._auto_disable_status_refresh(VIN, VinState())
    _, kwargs = fetcher.hass.config_entries.async_update_entry.call_args
    assert kwargs["options"][CONF_AUTO_DISABLED_STATUS_REFRESH] is True

    fetcher.hass.config_entries.async_update_entry.reset_mock()
    fetcher.entry.options[CONF_AUTO_DISABLED_STATUS_REFRESH] = True
    fetcher._auto_disable_status_refresh(VIN, VinState())
    fetcher.hass.config_entries.async_update_entry.assert_not_called()


# ---------------------------------------------------------------------------
# POST then GET
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_post_then_get_advances_occurrence(clock):
    fetcher = make_fetcher()
    vehicle = _vehicle()

    async def update(**_kwargs):
        vehicle._endpoint_data["status"] = _occurrence(NOW + timedelta(minutes=5))

    vehicle.update = AsyncMock(side_effect=update)
    state = VinState(consecutive_post_rejections=1, consecutive_failed_wakes=1)
    await fetcher._execute_post_then_get(vehicle, VIN, state)
    assert state.consecutive_post_rejections == 0
    assert state.consecutive_failed_wakes == 0
    assert state.last_status_occurrence_date == NOW + timedelta(minutes=5)
    assert state.last_post_attempt_at == NOW


@pytest.mark.asyncio
async def test_post_then_get_polls_through_transient_errors(clock):
    fetcher = make_fetcher()
    vehicle = _vehicle()
    calls = {"n": 0}

    async def update(**_kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ToyotaApiError("Request Failed. 429, {}.")
        vehicle._endpoint_data["status"] = _occurrence(NOW + timedelta(minutes=1))

    vehicle.update = AsyncMock(side_effect=update)
    state = VinState()
    await fetcher._execute_post_then_get(vehicle, VIN, state)
    assert calls["n"] == 2
    assert state.last_status_occurrence_date == NOW + timedelta(minutes=1)


@pytest.mark.asyncio
async def test_post_then_get_counts_failed_wake_and_soft_disables(clock):
    fetcher = make_fetcher()
    vehicle = _vehicle()
    stale = NOW - timedelta(hours=1)
    vehicle._endpoint_data["status"] = _occurrence(stale)
    state = VinState(last_status_occurrence_date=stale)
    for _ in range(3):
        await fetcher._execute_post_then_get(vehicle, VIN, state, timeout_s=25)
    assert state.consecutive_failed_wakes == 3
    assert state.soft_disabled is True


@pytest.mark.asyncio
async def test_post_then_get_service_call_clears_auto_disable(clock):
    fetcher = make_fetcher()
    fetcher.entry.options[CONF_AUTO_DISABLED_STATUS_REFRESH] = True
    vehicle = _vehicle()
    await fetcher._execute_post_then_get(
        vehicle, VIN, VinState(), timeout_s=10, via_service_call=True
    )
    _, kwargs = fetcher.hass.config_entries.async_update_entry.call_args
    assert kwargs["options"][CONF_AUTO_DISABLED_STATUS_REFRESH] is False


@pytest.mark.asyncio
async def test_post_rejection_counts_then_auto_disables_and_falls_back(clock):
    fetcher = make_fetcher()
    fetcher._execute_get_only = AsyncMock()
    vehicle = _vehicle(refresh_status=AsyncMock(return_value=_response("999999")))
    state = VinState()
    await fetcher._execute_post_then_get(vehicle, VIN, state)
    assert state.consecutive_post_rejections == 1
    fetcher.hass.config_entries.async_update_entry.assert_not_called()
    await fetcher._execute_post_then_get(vehicle, VIN, state)
    assert state.consecutive_post_rejections == 2
    _, kwargs = fetcher.hass.config_entries.async_update_entry.call_args
    assert kwargs["options"][CONF_AUTO_DISABLED_STATUS_REFRESH] is True
    assert fetcher._execute_get_only.await_count == 2


@pytest.mark.asyncio
async def test_transient_post_failure_neither_counts_nor_gets(clock):
    fetcher = make_fetcher()
    fetcher._execute_get_only = AsyncMock()
    vehicle = _vehicle(
        refresh_status=AsyncMock(side_effect=ToyotaApiError("Request Failed. 429, {}."))
    )
    state = VinState()
    await fetcher._execute_post_then_get(vehicle, VIN, state)
    assert state.consecutive_post_rejections == 0
    fetcher._execute_get_only.assert_not_awaited()


# ---------------------------------------------------------------------------
# GET only and decision dispatch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_only_records_fetch_and_advances_occurrence(clock):
    fetcher = make_fetcher()
    vehicle = _vehicle()

    async def update(**_kwargs):
        vehicle._endpoint_data["status"] = _occurrence(NOW)

    vehicle.update = AsyncMock(side_effect=update)
    state = VinState()
    await fetcher._execute_get_only(vehicle, VIN, state)
    assert state.last_status_fetch_at == NOW
    assert state.last_status_occurrence_date == NOW

    # An older occurrence date must not move the state backwards.
    vehicle._endpoint_data["status"] = _occurrence(NOW - timedelta(hours=1))
    await fetcher._execute_get_only(vehicle, VIN, state)
    assert state.last_status_occurrence_date == NOW


@pytest.mark.asyncio
async def test_get_only_without_status_and_on_error_leaves_state(clock):
    fetcher = make_fetcher()
    state = VinState()
    await fetcher._execute_get_only(_vehicle(), VIN, state)
    assert state.last_status_fetch_at is None

    failing = _vehicle(update=AsyncMock(side_effect=httpx.ReadTimeout("slow")))
    await fetcher._execute_get_only(failing, VIN, state)
    assert state.last_status_fetch_at is None


@pytest.mark.asyncio
async def test_enact_decision_dispatch():
    fetcher = make_fetcher()
    fetcher._execute_post_then_get = AsyncMock()
    fetcher._execute_get_only = AsyncMock()
    vehicle = _vehicle()
    state = VinState(remaining_post_cycles=2)

    await fetcher._enact_decision(
        vehicle,
        VIN,
        state,
        _decision(RefreshAction.POST_THEN_GET, RefreshTrigger.JUST_STOPPED),
    )
    assert state.remaining_post_cycles == fetcher.post_count_per_stop - 1

    await fetcher._enact_decision(
        vehicle,
        VIN,
        state,
        _decision(RefreshAction.POST_THEN_GET, RefreshTrigger.JUST_STOPPED_FOLLOWUP),
    )
    assert state.remaining_post_cycles == max(0, fetcher.post_count_per_stop - 2)

    await fetcher._enact_decision(
        vehicle,
        VIN,
        state,
        _decision(RefreshAction.POST_THEN_GET, RefreshTrigger.SERVICE_CALL),
        wake_timeout_s=99,
    )
    args = fetcher._execute_post_then_get.await_args
    assert args.args[3] == 99
    assert args.kwargs["via_service_call"] is True

    await fetcher._enact_decision(
        vehicle, VIN, state, _decision(RefreshAction.GET_ONLY)
    )
    await fetcher._enact_decision(
        vehicle, VIN, state, _decision(RefreshAction.HARD_DISABLED)
    )
    await fetcher._enact_decision(
        vehicle, VIN, state, _decision(RefreshAction.SERVE_FROM_CACHE)
    )
    assert fetcher._execute_get_only.await_count == 2


# ---------------------------------------------------------------------------
# state mirror and cache re-injection
# ---------------------------------------------------------------------------


def test_vin_state_round_trip():
    fetcher = make_fetcher()
    state = VinState(
        last_odometer_km=10.0,
        was_moving_last_cycle=True,
        last_status_occurrence_date=NOW,
        last_status_fetch_at=NOW,
        last_post_attempt_at=NOW,
        consecutive_failed_wakes=2,
        consecutive_post_rejections=1,
        soft_disabled=True,
        remaining_post_cycles=1,
    )
    fetcher._persist_vin_state(VIN, state)
    fetcher.last_good_per_vin[VIN] = {}
    rebuilt = fetcher._build_vin_state(VIN)
    assert rebuilt.last_odometer_km == 10.0
    assert rebuilt.soft_disabled is True
    assert rebuilt.remaining_post_cycles == 1
    assert rebuilt.has_cached_response is True
    assert fetcher._build_vin_state("OTHER").has_cached_response is False


def test_persist_status_for_cache_stores_and_reinjects():
    fetcher = make_fetcher()
    fresh = _vehicle()
    fresh._endpoint_data["status"] = _occurrence(NOW)
    fetcher._persist_status_for_cache(fresh, VIN)
    assert (
        fetcher.diag_bucket["last_status_response_per_vin"][VIN]
        is (fresh._endpoint_data["status"])
    )

    next_cycle = _vehicle()
    fetcher._persist_status_for_cache(next_cycle, VIN)
    assert next_cycle._endpoint_data["status"] is fresh._endpoint_data["status"]

    nothing = _vehicle()
    fetcher._persist_status_for_cache(nothing, "OTHER")
    assert "status" not in nothing._endpoint_data
