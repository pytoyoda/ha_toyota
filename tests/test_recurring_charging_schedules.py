"""Tests for recurring charging schedule actions."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry
from pytoyoda.models.endpoints.electric import ChargingSchedule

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


async def test_schedule_type_is_derived_from_end_time(hass, setup_actions):
    vehicle, _, device_id = setup_actions
    data = _settings(device_id)
    data.pop("charge_type")
    await hass.services.async_call(
        DOMAIN, "create_charging_schedule", data, blocking=True
    )

    request = vehicle.create_charging_schedule.await_args.args[0]
    assert request.type == "startEnd"


async def test_service_accepts_non_five_minute_times(hass, setup_actions):
    vehicle, _, device_id = setup_actions
    data = _settings(device_id) | {"start_time": "22:07:00"}

    await hass.services.async_call(
        DOMAIN, "create_charging_schedule", data, blocking=True
    )

    request = vehicle.create_charging_schedule.await_args.args[0]
    assert request.start_time.minute == 7


async def test_start_end_reports_missing_end_time(hass, setup_actions):
    vehicle, _, device_id = setup_actions
    data = _settings(device_id)
    data.pop("end_time")

    with pytest.raises(HomeAssistantError, match="end_time is required"):
        await hass.services.async_call(
            DOMAIN, "create_charging_schedule", data, blocking=True
        )

    vehicle.create_charging_schedule.assert_not_awaited()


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


def _reported_schedule(schedule_id: int, *, enabled: bool = True) -> ChargingSchedule:
    return ChargingSchedule.model_validate(
        {
            "id": schedule_id,
            "enabled": enabled,
            "type": "startOnly",
            "startTime": {"hour": 22, "minute": 0},
            "days": {"mon": 1},
        }
    )


async def test_apply_reconciles_all_schedules_with_one_refresh(
    hass, setup_actions, monkeypatch
):
    vehicle, coordinator, device_id = setup_actions
    vehicle.refresh_electric_realtime_status = AsyncMock()
    monkeypatch.setattr(
        "custom_components.toyota.charging_schedule._schedule_notification_marker",
        AsyncMock(return_value=set()),
    )
    monkeypatch.setattr(
        "custom_components.toyota.charging_schedule._wait_for_schedule_notification",
        AsyncMock(),
    )
    vehicle.electric_status = SimpleNamespace(
        charging_schedules=[_reported_schedule(1), _reported_schedule(2)]
    )
    entity = er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        "charging-schedules",
        device_id=device_id,
    )

    await hass.services.async_call(
        DOMAIN,
        "apply_charging_schedules",
        {
            "entity_id": entity.entity_id,
            "schedules": [
                {
                    "schedule_id": 2,
                    "enabled": False,
                    "charge_type": "startOnly",
                    "days": ["mon"],
                    "start_time": "22:00",
                },
                {
                    "enabled": True,
                    "charge_type": "startEnd",
                    "days": ["fri"],
                    "start_time": "23:00:00",
                    "end_time": "06:00:00",
                },
            ],
        },
        blocking=True,
    )

    vehicle.delete_charging_schedule.assert_not_awaited()
    assert vehicle.update_charging_schedule.await_count == 2
    vehicle.create_charging_schedule.assert_not_awaited()
    await hass.async_block_till_done()
    coordinator.async_request_refresh.assert_awaited_once()
    vehicle.refresh_electric_realtime_status.assert_awaited_once()


async def test_apply_rolls_back_confirmed_updates_after_later_failure(
    hass, setup_actions, monkeypatch
):
    vehicle, coordinator, device_id = setup_actions
    vehicle.electric_status = SimpleNamespace(
        charging_schedules=[_reported_schedule(1), _reported_schedule(2)]
    )
    response = SimpleNamespace(
        payload=SimpleNamespace(return_code="000000"),
        code=200,
        status="success",
        errors=None,
    )
    vehicle.update_charging_schedule.side_effect = [
        response,
        TimeoutError(),
        response,
        response,
    ]
    vehicle.refresh_electric_realtime_status = AsyncMock()
    monkeypatch.setattr(
        "custom_components.toyota.charging_schedule._schedule_notification_marker",
        AsyncMock(return_value=set()),
    )
    monkeypatch.setattr(
        "custom_components.toyota.charging_schedule._wait_for_schedule_notification",
        AsyncMock(),
    )

    with pytest.raises(HomeAssistantError, match="schedule request failed"):
        await hass.services.async_call(
            DOMAIN,
            "apply_charging_schedules",
            {
                "device_id": device_id,
                "schedules": [
                    {
                        "schedule_id": 1,
                        "enabled": False,
                        "charge_type": "startOnly",
                        "days": ["mon"],
                        "start_time": "22:00",
                    },
                    {
                        "schedule_id": 2,
                        "enabled": False,
                        "charge_type": "startOnly",
                        "days": ["mon"],
                        "start_time": "22:00",
                    },
                ],
            },
            blocking=True,
        )

    assert vehicle.update_charging_schedule.await_count == 4
    rollback_calls = vehicle.update_charging_schedule.await_args_list[-2:]
    assert [call.args[0] for call in rollback_calls] == [2, 1]
    assert all(call.args[1].enabled is True for call in rollback_calls)
    vehicle.refresh_electric_realtime_status.assert_awaited_once()
    await hass.async_block_till_done()
    coordinator.async_request_refresh.assert_awaited_once()


async def test_failed_later_delete_restores_deleted_schedule(
    hass, setup_actions, monkeypatch
):
    vehicle, _, device_id = setup_actions
    vehicle.electric_status = SimpleNamespace(
        charging_schedules=[_reported_schedule(1), _reported_schedule(2)]
    )
    vehicle.delete_charging_schedule.side_effect = [
        SimpleNamespace(
            payload=SimpleNamespace(return_code="000000"),
            code=200,
            status="success",
            errors=None,
        ),
        TimeoutError(),
    ]
    vehicle.create_charging_schedule.return_value = SimpleNamespace(
        payload=SimpleNamespace(return_code="000000"),
        code=200,
        status="success",
        errors=None,
    )
    vehicle.refresh_electric_realtime_status = AsyncMock()
    monkeypatch.setattr(
        "custom_components.toyota.charging_schedule._schedule_notification_marker",
        AsyncMock(return_value=set()),
    )
    monkeypatch.setattr(
        "custom_components.toyota.charging_schedule._wait_for_schedule_notification",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "custom_components.toyota.charging_schedule._read_rollback_schedules",
        AsyncMock(return_value=[_reported_schedule(2)]),
    )

    with pytest.raises(HomeAssistantError, match="schedule request failed"):
        await hass.services.async_call(
            DOMAIN,
            "apply_charging_schedules",
            {"device_id": device_id, "schedules": []},
            blocking=True,
        )

    assert vehicle.delete_charging_schedule.await_count == 2
    vehicle.create_charging_schedule.assert_awaited_once()
    assert vehicle.create_charging_schedule.await_args.args[0].enabled is True


async def test_partial_create_failure_removes_new_schedule(
    hass, setup_actions, monkeypatch
):
    vehicle, _, device_id = setup_actions
    vehicle.electric_status = SimpleNamespace(
        charging_schedules=[_reported_schedule(1)]
    )
    response = SimpleNamespace(
        payload=SimpleNamespace(return_code="000000"),
        code=200,
        status="success",
        errors=None,
    )
    vehicle.create_charging_schedule.side_effect = [response, TimeoutError()]
    vehicle.refresh_electric_realtime_status = AsyncMock()
    monkeypatch.setattr(
        "custom_components.toyota.charging_schedule._schedule_notification_marker",
        AsyncMock(return_value=set()),
    )
    monkeypatch.setattr(
        "custom_components.toyota.charging_schedule._wait_for_schedule_notification",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "custom_components.toyota.charging_schedule._unexpected_schedule_ids",
        AsyncMock(return_value=[2]),
    )

    with pytest.raises(HomeAssistantError, match="schedule request failed"):
        await hass.services.async_call(
            DOMAIN,
            "apply_charging_schedules",
            {
                "device_id": device_id,
                "schedules": [
                    {
                        "schedule_id": 1,
                        "enabled": True,
                        "charge_type": "startOnly",
                        "days": ["mon"],
                        "start_time": "22:00",
                    },
                    {
                        "enabled": True,
                        "charge_type": "startOnly",
                        "days": ["tue"],
                        "start_time": "23:00",
                    },
                    {
                        "enabled": True,
                        "charge_type": "startOnly",
                        "days": ["wed"],
                        "start_time": "01:00",
                    },
                ],
            },
            blocking=True,
        )

    vehicle.delete_charging_schedule.assert_awaited_once_with(2)


async def test_rejected_create_does_not_scan_for_rollback_id(
    hass, setup_actions, monkeypatch
):
    vehicle, _, device_id = setup_actions
    vehicle.electric_status = SimpleNamespace(
        charging_schedules=[_reported_schedule(1)]
    )
    vehicle.create_charging_schedule.return_value = SimpleNamespace(
        payload=SimpleNamespace(return_code="999999"),
        code=400,
        status="failure",
        errors=["rejected"],
    )
    unexpected = AsyncMock()
    monkeypatch.setattr(
        "custom_components.toyota.charging_schedule._schedule_notification_marker",
        AsyncMock(return_value=set()),
    )
    monkeypatch.setattr(
        "custom_components.toyota.charging_schedule._unexpected_schedule_ids",
        unexpected,
    )

    with pytest.raises(HomeAssistantError, match="Toyota reported an error"):
        await hass.services.async_call(
            DOMAIN,
            "apply_charging_schedules",
            {
                "device_id": device_id,
                "schedules": [
                    {
                        "schedule_id": 1,
                        "enabled": True,
                        "charge_type": "startOnly",
                        "days": ["mon"],
                        "start_time": "22:00",
                    },
                    {
                        "enabled": True,
                        "charge_type": "startOnly",
                        "days": ["tue"],
                        "start_time": "23:00",
                    },
                ],
            },
            blocking=True,
        )

    unexpected.assert_not_awaited()


async def test_apply_does_nothing_for_matching_schedules(hass, setup_actions):
    vehicle, coordinator, device_id = setup_actions
    vehicle.electric_status = SimpleNamespace(
        charging_schedules=[_reported_schedule(1)]
    )
    entity = er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        "matching-charging-schedules",
        device_id=device_id,
    )

    await hass.services.async_call(
        DOMAIN,
        "apply_charging_schedules",
        {
            "entity_id": entity.entity_id,
            "schedules": [
                {
                    "schedule_id": 1,
                    "enabled": True,
                    "charge_type": "startOnly",
                    "days": ["mon"],
                    "start_time": "22:00",
                }
            ],
        },
        blocking=True,
    )

    vehicle.delete_charging_schedule.assert_not_awaited()
    vehicle.update_charging_schedule.assert_not_awaited()
    vehicle.create_charging_schedule.assert_not_awaited()
    coordinator.async_request_refresh.assert_not_awaited()


async def test_apply_rejects_stale_card_source(hass, setup_actions):
    vehicle, coordinator, device_id = setup_actions
    vehicle.electric_status = SimpleNamespace(
        charging_schedules=[_reported_schedule(1), _reported_schedule(2)]
    )

    with pytest.raises(HomeAssistantError, match="changed while editing"):
        await hass.services.async_call(
            DOMAIN,
            "apply_charging_schedules",
            {
                "device_id": device_id,
                "schedules": [
                    {
                        "schedule_id": 1,
                        "enabled": True,
                        "charge_type": "startOnly",
                        "days": ["mon"],
                        "start_time": "22:00",
                    }
                ],
                "expected_schedules": [
                    {
                        "schedule_id": 1,
                        "enabled": True,
                        "charge_type": "startOnly",
                        "days": ["mon"],
                        "start_time": "22:00",
                    }
                ],
            },
            blocking=True,
        )

    vehicle.delete_charging_schedule.assert_not_awaited()
    vehicle.update_charging_schedule.assert_not_awaited()
    vehicle.create_charging_schedule.assert_not_awaited()
    coordinator.async_request_refresh.assert_not_awaited()


async def test_apply_rejects_more_than_five_schedules(hass, setup_actions):
    vehicle, _, device_id = setup_actions
    vehicle.electric_status = SimpleNamespace(charging_schedules=[])
    schedules = [
        {
            "enabled": True,
            "charge_type": "startOnly",
            "days": ["mon"],
            "start_time": "22:00:00",
        }
        for _ in range(6)
    ]

    with pytest.raises(HomeAssistantError, match="at most 5"):
        await hass.services.async_call(
            DOMAIN,
            "apply_charging_schedules",
            {"device_id": device_id, "schedules": schedules},
            blocking=True,
        )
    vehicle.create_charging_schedule.assert_not_awaited()


async def test_apply_accepts_json_example_payload(hass, setup_actions, monkeypatch):
    vehicle, _, device_id = setup_actions
    vehicle.electric_status = SimpleNamespace(charging_schedules=[])
    monkeypatch.setattr(
        "custom_components.toyota.charging_schedule._schedule_notification_marker",
        AsyncMock(return_value=set()),
    )
    monkeypatch.setattr(
        "custom_components.toyota.charging_schedule._wait_for_schedule_notification",
        AsyncMock(),
    )
    vehicle.refresh_electric_realtime_status = AsyncMock()
    schedules = (
        '[{"enabled":true,"days":["mon"],'
        '"start_time":"22:00:00","end_time":"06:00:00"}]'
    )

    await hass.services.async_call(
        DOMAIN,
        "apply_charging_schedules",
        {"device_id": device_id, "schedules": schedules},
        blocking=True,
    )

    vehicle.create_charging_schedule.assert_awaited_once()


async def test_waits_for_new_matching_schedule_notification(monkeypatch):
    before = datetime.now(UTC)
    old = SimpleNamespace(
        category="ChargingScheduleUpdate", notification_date=before
    )
    new = SimpleNamespace(
        category="ChargingScheduleUpdate",
        notification_date=before + timedelta(seconds=1),
    )
    notifications = AsyncMock(side_effect=[[old], [old], [new, old]])
    monkeypatch.setattr(
        "custom_components.toyota.charging_schedule._raw_notifications",
        notifications,
    )
    monkeypatch.setattr(
        "custom_components.toyota.charging_schedule.asyncio.sleep", AsyncMock()
    )
    vehicle = SimpleNamespace()

    marker = {before}
    from custom_components.toyota.charging_schedule import (
        _wait_for_schedule_notification,
    )

    await _wait_for_schedule_notification(
        vehicle, "update_charging_schedule", marker
    )

    assert notifications.await_count == 3


async def test_notification_lookup_failure_is_home_assistant_error(monkeypatch):
    vehicle = SimpleNamespace(
        _api=SimpleNamespace(get_notifications=AsyncMock(side_effect=TimeoutError()))
    )
    from custom_components.toyota.charging_schedule import _raw_notifications

    with pytest.raises(HomeAssistantError, match="notification lookup failed"):
        await _raw_notifications(vehicle)


async def test_final_electric_refresh_failure_does_not_fail_batch(
    hass, setup_actions, monkeypatch
):
    vehicle, _, device_id = setup_actions
    vehicle.electric_status = SimpleNamespace(charging_schedules=[])
    vehicle.refresh_electric_realtime_status = AsyncMock(side_effect=TimeoutError())
    monkeypatch.setattr(
        "custom_components.toyota.charging_schedule._schedule_notification_marker",
        AsyncMock(return_value=set()),
    )
    monkeypatch.setattr(
        "custom_components.toyota.charging_schedule._wait_for_schedule_notification",
        AsyncMock(),
    )

    await hass.services.async_call(
        DOMAIN,
        "apply_charging_schedules",
        {
            "device_id": device_id,
            "schedules": [
                {
                    "enabled": True,
                    "days": ["mon"],
                    "start_time": "22:00:00",
                }
            ],
        },
        blocking=True,
    )

    vehicle.create_charging_schedule.assert_awaited_once()
    vehicle.refresh_electric_realtime_status.assert_awaited_once()
