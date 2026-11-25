"""Tests for recurring charging schedule actions."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.toyota.charging_schedule import async_register_schedule_services
from custom_components.toyota.const import DOMAIN

VIN = "TESTVIN123"


@pytest.fixture
async def setup_actions(hass):
    entry = MockConfigEntry(domain=DOMAIN, entry_id="test-schedules")
    entry.add_to_hass(hass)
    response = SimpleNamespace(
        payload=SimpleNamespace(return_code="000000"), code=200, status="success", errors=None
    )
    vehicle = SimpleNamespace(
        vin=VIN,
        create_charging_schedule=AsyncMock(return_value=response),
        update_charging_schedule=AsyncMock(return_value=response),
        delete_charging_schedule=AsyncMock(return_value=response),
    )
    coordinator = SimpleNamespace(
        data=[{"data": vehicle}], async_request_refresh=AsyncMock()
    )
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, VIN)}
    )
    await async_register_schedule_services(hass)
    return vehicle, coordinator, device.id


def _settings(device_id):
    return {
        "device_id": device_id,
        "enabled": True,
        "charge_type": "startEnd",
        "days": ["mon", "wed"],
        "start_time": "22:15:00",
        "end_time": "06:00:00",
    }


async def test_create_and_update_schedule(hass, setup_actions):
    vehicle, coordinator, device_id = setup_actions
    await hass.services.async_call(
        DOMAIN, "create_charging_schedule", _settings(device_id), blocking=True
    )
    request = vehicle.create_charging_schedule.await_args.args[0]
    assert request.model_dump(by_alias=True, exclude_none=True) == {
        "enabled": True,
        "type": "startEnd",
        "startTime": {"hour": 22, "minute": 15},
        "endTime": {"hour": 6, "minute": 0},
        "days": {"mon": 1, "tue": 0, "wed": 1, "thu": 0, "fri": 0, "sat": 0, "sun": 0},
    }
    data = _settings(device_id) | {
        "schedule_id": 7,
        "charge_type": "startOnly",
        "enabled": False,
    }
    data.pop("end_time")
    await hass.services.async_call(DOMAIN, "update_charging_schedule", data, blocking=True)
    schedule_id, request = vehicle.update_charging_schedule.await_args.args
    assert schedule_id == 7
    assert request.enabled is False
    assert request.end_time is None
    await hass.async_block_till_done()
    assert coordinator.async_request_refresh.await_count == 2


async def test_delete_schedule(hass, setup_actions):
    vehicle, coordinator, device_id = setup_actions
    await hass.services.async_call(
        DOMAIN, "delete_charging_schedule",
        {"device_id": device_id, "schedule_id": 3}, blocking=True
    )
    vehicle.delete_charging_schedule.assert_awaited_once_with(3)
    await hass.async_block_till_done()
    coordinator.async_request_refresh.assert_awaited_once()


@pytest.mark.parametrize(
    "overrides",
    [
        {"days": []},
        {"days": ["mon", "mon"]},
        {"days": ["monday"]},
        {"enabled": "true"},
        {"start_time": "22:00:01"},
        {"start_time": "22:00:00+02:00"},
        {"end_time": None},
        {"charge_type": "startOnly"},
        {"device_id": []},
        {"device_id": ["one", "two"]},
    ],
)
async def test_reject_invalid_create_without_sending(hass, setup_actions, overrides):
    vehicle, _, device_id = setup_actions
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN, "create_charging_schedule",
            _settings(device_id) | overrides, blocking=True
        )
    vehicle.create_charging_schedule.assert_not_awaited()


@pytest.mark.parametrize("schedule_id", [-1, True, "1", None, 1.5])
async def test_reject_invalid_schedule_id(hass, setup_actions, schedule_id):
    vehicle, _, device_id = setup_actions
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN, "delete_charging_schedule",
            {"device_id": device_id, "schedule_id": schedule_id}, blocking=True
        )
    vehicle.delete_charging_schedule.assert_not_awaited()


async def test_rejected_command_is_reported_without_refresh(hass, setup_actions):
    vehicle, coordinator, device_id = setup_actions
    vehicle.create_charging_schedule.return_value.payload.return_code = "FAILED"
    with pytest.raises(HomeAssistantError, match="rejected"):
        await hass.services.async_call(
            DOMAIN, "create_charging_schedule", _settings(device_id), blocking=True
        )
    coordinator.async_request_refresh.assert_not_awaited()


async def test_missing_acknowledgement_is_uncertain(hass, setup_actions):
    vehicle, coordinator, device_id = setup_actions
    vehicle.delete_charging_schedule.return_value.payload = None
    with pytest.raises(HomeAssistantError, match="did not confirm.*check the vehicle"):
        await hass.services.async_call(
            DOMAIN, "delete_charging_schedule",
            {"device_id": device_id, "schedule_id": 3}, blocking=True
        )
    vehicle.delete_charging_schedule.assert_awaited_once()
    coordinator.async_request_refresh.assert_not_awaited()


async def test_transport_error_is_explicit_and_never_retried(hass, setup_actions):
    vehicle, coordinator, device_id = setup_actions
    vehicle.delete_charging_schedule.side_effect = TimeoutError()
    with pytest.raises(HomeAssistantError, match="check the vehicle"):
        await hass.services.async_call(
            DOMAIN, "delete_charging_schedule",
            {"device_id": device_id, "schedule_id": 3}, blocking=True
        )
    vehicle.delete_charging_schedule.assert_awaited_once()
    coordinator.async_request_refresh.assert_not_awaited()


async def test_unavailable_library_action_is_explicit(hass, setup_actions):
    vehicle, _, device_id = setup_actions
    vehicle.delete_charging_schedule = None
    with pytest.raises(HomeAssistantError, match="pytoyoda version"):
        await hass.services.async_call(
            DOMAIN, "delete_charging_schedule",
            {"device_id": device_id, "schedule_id": 3}, blocking=True
        )


async def test_unavailable_request_model_is_explicit(hass, setup_actions, monkeypatch):
    from pytoyoda.models.endpoints import electric

    vehicle, _, device_id = setup_actions
    monkeypatch.delattr(electric, "ChargingScheduleRequest")
    with pytest.raises(HomeAssistantError, match="pytoyoda version"):
        await hass.services.async_call(
            DOMAIN, "create_charging_schedule", _settings(device_id), blocking=True
        )
    vehicle.create_charging_schedule.assert_not_awaited()


async def test_concurrent_writes_are_serialized(hass, setup_actions):
    vehicle, _, device_id = setup_actions
    started = asyncio.Event()
    release = asyncio.Event()

    async def delete(_schedule_id):
        started.set()
        await release.wait()
        return SimpleNamespace(
            payload=SimpleNamespace(return_code="000000"),
            code=200,
            status="success",
            errors=None,
        )

    vehicle.delete_charging_schedule.side_effect = delete
    first = asyncio.create_task(
        hass.services.async_call(
            DOMAIN, "delete_charging_schedule",
            {"device_id": device_id, "schedule_id": 1}, blocking=True
        )
    )
    await started.wait()
    second = asyncio.create_task(
        hass.services.async_call(
            DOMAIN, "delete_charging_schedule",
            {"device_id": device_id, "schedule_id": 2}, blocking=True
        )
    )
    await asyncio.sleep(0)
    assert vehicle.delete_charging_schedule.await_count == 1
    release.set()
    await asyncio.gather(first, second)
    assert vehicle.delete_charging_schedule.await_count == 2
