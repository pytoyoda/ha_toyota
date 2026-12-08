"""Tests for displaying and setting Toyota charging times."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant.common import MockConfigEntry

from custom_components.toyota.services import async_register_services
from custom_components.toyota.charging_time import (
    _build_charging_time_settings,
    _send_charging_time,
)
from custom_components.toyota.const import DOMAIN


class _FakeCall:
    """Minimal service-call object for charging-time validation."""

    def __init__(self, data: dict) -> None:
        self.data = data


def _charging_time_call(**overrides: object) -> _FakeCall:
    data: dict = {
        "day": "Wednesday",
        "charge_type": "startEnd",
        "start_time": "22:15:00",
        "end_time": "06:00:00",
    }
    data.update(overrides)
    return _FakeCall(data)


def test_build_charging_time_settings_maps_the_day_and_window() -> None:
    """The service fields become the exact command structure pytoyoda expects."""
    settings = _build_charging_time_settings(_charging_time_call())

    assert settings.model_dump(by_alias=True, exclude_none=True) == {
        "command": "SET_CHARGING_TIME",
        "reservationCharge": {
            "chargeType": "startEnd",
            "day": "WEDNESDAY",
            "startTime": {"hour": 22, "minute": 15},
            "endTime": {"hour": 6, "minute": 0},
        },
    }


def test_build_charging_time_settings_allows_start_only() -> None:
    settings = _build_charging_time_settings(
        _charging_time_call(charge_type="startOnly", end_time=None)
    )

    assert settings.reservationcharge.endtime is None


@pytest.mark.parametrize(
    "fields",
    [
        {"day": "someday"},
        {"charge_type": "invalid"},
        {"start_time": "not a time"},
        {"start_time": "22:15:01"},
        {"end_time": None},
        {"charge_type": "startOnly"},
    ],
)
def test_build_charging_time_settings_rejects_invalid_fields(
    fields: dict[str, object],
) -> None:
    with pytest.raises(HomeAssistantError):
        _build_charging_time_settings(_charging_time_call(**fields))


@pytest.mark.asyncio
async def test_send_charging_time_records_a_successful_response() -> None:
    vehicle = SimpleNamespace(
        vin="VIN123",
        electric_status=SimpleNamespace(can_set_next_charging_event=True),
        send_next_charging_command=AsyncMock(
            return_value=SimpleNamespace(
                payload=SimpleNamespace(return_code="000000"),
                errors=None,
                code=200,
                status="success",
            )
        ),
    )
    hass = SimpleNamespace(data={})
    settings = _build_charging_time_settings(_charging_time_call())

    await _send_charging_time(hass, "entry-id", vehicle, settings)

    assert vehicle.send_next_charging_command.await_count == 1


@pytest.mark.asyncio
async def test_send_charging_time_reports_toyota_rejection() -> None:
    vehicle = SimpleNamespace(
        vin="VIN123",
        electric_status=SimpleNamespace(can_set_next_charging_event=True),
        send_next_charging_command=AsyncMock(
            return_value=SimpleNamespace(
                payload=SimpleNamespace(return_code="FAILED"),
                errors=None,
                code=200,
                status="success",
            )
        ),
    )

    with pytest.raises(HomeAssistantError, match="Toyota rejected"):
        await _send_charging_time(
            SimpleNamespace(data={}),
            "entry-id",
            vehicle,
            _build_charging_time_settings(_charging_time_call()),
        )


@pytest.mark.asyncio
async def test_send_charging_time_rejects_unsupported_vehicles() -> None:
    vehicle = SimpleNamespace(
        vin="VIN123",
        electric_status=SimpleNamespace(can_set_next_charging_event=False),
        send_next_charging_command=AsyncMock(),
    )

    with pytest.raises(HomeAssistantError, match="does not report support"):
        await _send_charging_time(
            SimpleNamespace(data={}),
            "entry-id",
            vehicle,
            _build_charging_time_settings(_charging_time_call()),
        )

    vehicle.send_next_charging_command.assert_not_awaited()


async def test_registered_charging_time_action_sends_and_refreshes(hass) -> None:
    entry = MockConfigEntry(domain=DOMAIN, entry_id="test-charging-time")
    entry.add_to_hass(hass)
    vehicle = SimpleNamespace(
        vin="TESTVIN123",
        electric_status=SimpleNamespace(can_set_next_charging_event=True),
        send_next_charging_command=AsyncMock(
            return_value=SimpleNamespace(
                payload=SimpleNamespace(return_code="000000"),
                errors=None,
                code=200,
                status="success",
            )
        ),
    )
    coordinator = SimpleNamespace(
        data=[{"data": vehicle}], async_request_refresh=AsyncMock()
    )
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, vehicle.vin)}
    )
    await async_register_services(hass)
    await async_register_services(hass)

    await hass.services.async_call(
        DOMAIN,
        "set_charging_time",
        {"device_id": device.id, **_charging_time_call().data},
        blocking=True,
    )
    vehicle.send_next_charging_command.assert_awaited_once()
    assert (
        vehicle.send_next_charging_command.await_args.args[0].model_dump(
            by_alias=True, exclude_none=True
        )["reservationCharge"]["day"]
        == "WEDNESDAY"
    )
    await hass.async_block_till_done()
    coordinator.async_request_refresh.assert_awaited_once()


async def test_registered_charging_time_action_rejects_missing_device(hass) -> None:
    await async_register_services(hass)
    with pytest.raises(HomeAssistantError, match="Select at least one"):
        await hass.services.async_call(
            DOMAIN, "set_charging_time", _charging_time_call().data, blocking=True
        )
