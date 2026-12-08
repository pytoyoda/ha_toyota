"""Remaining edge branches of buttons, the tracker and diagnostics helpers."""

from __future__ import annotations

import sys
from unittest.mock import AsyncMock, Mock, patch

from homeassistant.core import State

from custom_components.toyota import diagnostics
from custom_components.toyota.button import (
    CHARGE_NOW_BUTTON_DESCRIPTION,
    REFRESH_RECENT_TRIPS_BUTTON_DESCRIPTION,
    ToyotaChargeNowButton,
    ToyotaRefreshRecentTripsButton,
)

from .test_button import _button, _Vehicle
from .test_device_tracker import _tracker
from .test_device_tracker import _Vehicle as _TrackerVehicle


async def test_recent_trips_button_without_device_is_a_noop(hass) -> None:
    button = _button(
        hass,
        ToyotaRefreshRecentTripsButton,
        _Vehicle(),
        REFRESH_RECENT_TRIPS_BUTTON_DESCRIPTION,
    )
    await button.async_press()


async def test_cancel_charge_refresh_without_task(hass) -> None:
    button = _button(
        hass,
        ToyotaChargeNowButton,
        _Vehicle(type_="electric"),
        CHARGE_NOW_BUTTON_DESCRIPTION,
    )
    button._cancel_charge_refresh()
    assert button._charge_refresh_task is None


async def test_refresh_after_charge_skips_when_charging(hass) -> None:
    button = _button(
        hass,
        ToyotaChargeNowButton,
        _Vehicle(type_="electric"),
        CHARGE_NOW_BUTTON_DESCRIPTION,
    )
    button._is_charging = Mock(return_value=True)
    with patch("custom_components.toyota.button.asyncio.sleep", new=AsyncMock()):
        await button._async_refresh_after_charge()


async def test_tracker_restores_only_complete_fixes(hass) -> None:
    for state, expected in (
        (
            State(
                "device_tracker.x",
                "home",
                {"latitude": 1.5, "longitude": 2.5, "location_timestamp": "t"},
            ),
            (1.5, 2.5, "t"),
        ),
        (State("device_tracker.x", "home", {"latitude": 1.5}), None),
        (None, None),
    ):
        tracker = _tracker(hass, _TrackerVehicle())
        tracker.entity_id = "device_tracker.test"
        tracker.async_get_last_state = AsyncMock(return_value=state)
        with patch.object(type(tracker), "_name_translation_key", None):
            await tracker.async_added_to_hass()
        assert tracker._last_fix == expected


def test_pytoyoda_meta_survives_import_failure() -> None:
    with patch.dict(sys.modules, {"pytoyoda": None}):
        meta = diagnostics._pytoyoda_meta(Mock(data=[]))
    assert meta["pytoyoda_version"] == "import-failed"


def test_redaction_helpers_edge_cases() -> None:
    assert diagnostics._tok_str(5, {"V": "t"}) == 5
    assert diagnostics._tok_str("car V here", {"V": "t"}) == "car t here"
    deep = {"a": 1}
    assert diagnostics._deep_redact(deep, {}, diagnostics._MAX_REDACT_DEPTH + 1) is deep
