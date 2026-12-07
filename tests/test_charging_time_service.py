"""Edge cases of the set_charging_time action."""

from __future__ import annotations

from datetime import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.toyota import charging_time as ct
from custom_components.toyota.const import DOMAIN


def _call(**data):
    return SimpleNamespace(data=data)


def test_parse_charging_time_accepts_time_objects_and_strings():
    assert ct._parse_charging_time(time(7, 30), "f").hour == 7
    assert ct._parse_charging_time("07:30", "f").minute == 30


@pytest.mark.parametrize("value", ["nope", 5, None, time(7, 30, 15), "07:30:15"])
def test_parse_charging_time_rejects_bad_values(value):
    with pytest.raises(HomeAssistantError):
        ct._parse_charging_time(value, "f")


@pytest.mark.parametrize(
    "data",
    [
        {"day": "someday", "charge_type": "startOnly", "start_time": "07:00"},
        {"day": "monday", "charge_type": "weekly", "start_time": "07:00"},
        {"day": "monday", "charge_type": "startEnd", "start_time": "07:00"},
        {
            "day": "monday",
            "charge_type": "startOnly",
            "start_time": "07:00",
            "end_time": "08:00",
        },
    ],
)
def test_build_settings_validation(data):
    with pytest.raises(HomeAssistantError):
        ct._build_charging_time_settings(_call(**data))


def _vehicle(can_set=True, response=None, error=None):
    send = AsyncMock(return_value=response, side_effect=error)
    return SimpleNamespace(
        vin="VIN1",
        electric_status=SimpleNamespace(can_set_next_charging_event=can_set),
        send_next_charging_command=send,
    )


async def test_send_requires_support(hass):
    for status in (None, SimpleNamespace(can_set_next_charging_event=False)):
        vehicle = _vehicle()
        vehicle.electric_status = status
        with pytest.raises(HomeAssistantError, match="support"):
            await ct._send_charging_time(hass, "e", vehicle, object())


async def test_send_records_and_wraps_exceptions(hass):
    vehicle = _vehicle(error=RuntimeError("boom"))
    with (
        patch.object(ct, "record_command_result") as record,
        pytest.raises(HomeAssistantError, match="Failed"),
    ):
        await ct._send_charging_time(hass, "e", vehicle, object())
    assert record.call_args.kwargs["ok"] is False


async def test_send_raises_when_rejected(hass):
    response = SimpleNamespace(payload=SimpleNamespace(return_code="999999"))
    with (
        patch.object(ct, "record_command_result"),
        patch.object(ct, "command_failure_reason", return_value=None),
        pytest.raises(HomeAssistantError, match="rejected"),
    ):
        await ct._send_charging_time(hass, "e", _vehicle(response=response), object())


async def test_send_accepts_success(hass):
    response = SimpleNamespace(payload=SimpleNamespace(return_code="000000"))
    with (
        patch.object(ct, "record_command_result") as record,
        patch.object(ct, "command_failure_reason", return_value=None),
    ):
        await ct._send_charging_time(hass, "e", _vehicle(response=response), object())
    assert record.call_args.kwargs["ok"] is True


VALID = {"day": "monday", "charge_type": "startOnly", "start_time": "07:00"}


async def test_set_charging_time_requires_devices(hass):
    with pytest.raises(HomeAssistantError, match="at least one"):
        await ct._set_charging_time(hass, _call(**VALID))


async def test_set_charging_time_no_resolvable_vehicle(hass):
    with (
        patch.object(ct, "_extract_device_ids", return_value=["d"]),
        patch.object(ct, "_resolve_devices_to_vins_per_entry", return_value={}),
        pytest.raises(HomeAssistantError, match="available"),
    ):
        await ct._set_charging_time(hass, _call(**VALID))


@pytest.mark.parametrize("coordinator", [None, SimpleNamespace(data=None)])
async def test_set_charging_time_without_coordinator_data(hass, coordinator):
    hass.data[DOMAIN] = {"e": coordinator} if coordinator else {}
    with (
        patch.object(ct, "_extract_device_ids", return_value=["d"]),
        patch.object(
            ct, "_resolve_devices_to_vins_per_entry", return_value={"e": ["VIN1"]}
        ),
        pytest.raises(HomeAssistantError, match="not available"),
    ):
        await ct._set_charging_time(hass, _call(**VALID))


async def test_set_charging_time_unknown_vin(hass):
    hass.data[DOMAIN] = {"e": SimpleNamespace(data=[])}
    with (
        patch.object(ct, "_extract_device_ids", return_value=["d"]),
        patch.object(
            ct, "_resolve_devices_to_vins_per_entry", return_value={"e": ["VIN1"]}
        ),
        patch.object(ct, "_find_vehicle_by_vin", return_value=None),
        pytest.raises(HomeAssistantError, match="not available"),
    ):
        await ct._set_charging_time(hass, _call(**VALID))


async def test_set_charging_time_sends_and_refreshes(hass):
    coordinator = SimpleNamespace(data=[1], async_request_refresh=AsyncMock())
    hass.data[DOMAIN] = {"e": coordinator}
    with (
        patch.object(ct, "_extract_device_ids", return_value=["d"]),
        patch.object(
            ct, "_resolve_devices_to_vins_per_entry", return_value={"e": ["VIN1"]}
        ),
        patch.object(ct, "_find_vehicle_by_vin", return_value="vehicle"),
        patch.object(ct, "_send_charging_time", new=AsyncMock()) as send,
    ):
        await ct._set_charging_time(hass, _call(**VALID))
        await hass.async_block_till_done()
    send.assert_awaited_once()
    coordinator.async_request_refresh.assert_awaited_once()


async def test_register_service_is_idempotent(hass):
    await ct.async_register_charging_time_service(hass)
    assert hass.services.has_service(DOMAIN, ct.SERVICE_SET_CHARGING_TIME)
    await ct.async_register_charging_time_service(hass)
    with patch.object(ct, "_set_charging_time", new=AsyncMock()) as handler:
        await hass.services.async_call(
            DOMAIN, ct.SERVICE_SET_CHARGING_TIME, VALID, blocking=True
        )
    handler.assert_awaited_once()
