"""Home Assistant actions for Toyota recurring charging schedules."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, time
from typing import TYPE_CHECKING, Any

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pydantic import ValidationError

from .charging_time import _parse_charging_time
from .const import DOMAIN
from .service_helpers import (
    _extract_device_ids,
    _find_vehicle_by_vin,
    _resolve_devices_to_vins_per_entry,
)
from .utils import command_failure_reason, record_command_result

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from homeassistant.core import HomeAssistant, ServiceCall
    from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
    from pytoyoda.models.endpoints.electric import (
        ChargeTime,
        ChargingSchedule,
        ChargingScheduleRequest,
        ElectricCommandResponseModel,
    )
    from pytoyoda.models.vehicle import Vehicle

    from . import VehicleData

_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_ACTIONS = (
    "create_charging_schedule",
    "update_charging_schedule",
    "delete_charging_schedule",
    "apply_charging_schedules",
)
_MAX_SCHEDULES = 5
_SCHEDULE_NOTIFICATION_TIMEOUT = 90
_SCHEDULE_POLL_INTERVAL = 10
_SCHEDULE_NOTIFICATION_CATEGORY = {
    "create_charging_schedule": "ChargingScheduleCreate",
    "update_charging_schedule": "ChargingScheduleUpdate",
    "delete_charging_schedule": "ChargingScheduleRemove",
}
_MISSING_SUPPORT = (
    "Recurring schedule actions require a pytoyoda version with schedule write support"
)
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class _ScheduleWrite:
    action: str
    schedule_id: int | None
    request: ChargingScheduleRequest | None


@dataclass(frozen=True)
class _ScheduleBatch:
    deletes: list[int]
    updates: list[Mapping[str, Any]]
    new: list[Mapping[str, Any]]
    reported: Mapping[int, Mapping[str, Any]]


@dataclass(frozen=True)
class _ScheduleRollback:
    reported: Mapping[int, Mapping[str, Any]]
    updates: list[int]
    created: list[Mapping[str, Any]]
    deletes: list[int]
    original_error: Exception


class _ScheduleWriteUncertainError(HomeAssistantError):
    """A schedule command may have reached Toyota before transport failed."""


def _schedule_time(value: object, field: str) -> ChargeTime:
    """Parse a local wall-clock time without silently dropping an offset."""
    parsed = _parse_charging_time(value, field)
    local_time = time.fromisoformat(value) if isinstance(value, str) else value
    if isinstance(local_time, time) and local_time.tzinfo is not None:
        msg = f"{field} must be a local time without a timezone"
        raise HomeAssistantError(msg)
    return parsed


def _schedule_request(data: Mapping[str, Any]) -> ChargingScheduleRequest:
    """Validate all fields of a complete recurring schedule."""
    try:
        from pytoyoda.models.endpoints.electric import (  # noqa: PLC0415
            ChargingScheduleRequest,
        )
    except ImportError as err:
        raise HomeAssistantError(_MISSING_SUPPORT) from err

    days = _schedule_days(data)
    enabled = _schedule_enabled(data)
    charge_type = _schedule_charge_type(data)
    start, end = _schedule_window(data, charge_type)
    try:
        return ChargingScheduleRequest.model_validate(
            {
                "enabled": enabled,
                "type": charge_type,
                "startTime": start,
                "endTime": end,
                "days": {day: int(day in days) for day in _WEEKDAYS},
            }
        )
    except ValidationError as err:
        msg = "Invalid recurring charging schedule"
        raise HomeAssistantError(msg) from err


def _schedule_days(data: Mapping[str, Any]) -> list[str]:
    """Validate selected weekdays."""
    days = data.get("days")
    if not isinstance(days, list) or not days:
        msg = "days must be a non-empty list of distinct weekdays"
        raise HomeAssistantError(msg)
    if any(not isinstance(day, str) or day not in _WEEKDAYS for day in days):
        msg = "days must be a non-empty list of distinct weekdays"
        raise HomeAssistantError(msg)
    if len(set(days)) != len(days):
        msg = "days must be a non-empty list of distinct weekdays"
        raise HomeAssistantError(msg)
    return days


def _schedule_enabled(data: Mapping[str, Any]) -> bool:
    """Validate the schedule enabled flag."""
    enabled = data.get("enabled")
    if not isinstance(enabled, bool):
        msg = "enabled must be true or false"
        raise HomeAssistantError(msg)

    return enabled


def _schedule_charge_type(data: Mapping[str, Any]) -> str:
    """Derive the charge type from whether an end time exists."""
    requested_type = data.get("charge_type")
    if requested_type is not None and requested_type not in ("startOnly", "startEnd"):
        msg = "charge_type must be startOnly or startEnd"
        raise HomeAssistantError(msg)
    return requested_type or (
        "startEnd" if data.get("end_time") is not None else "startOnly"
    )


def _schedule_window(
    data: Mapping[str, Any], charge_type: str
) -> tuple[ChargeTime, ChargeTime | None]:
    """Validate and parse the schedule's start and optional end time."""
    start = _schedule_time(data.get("start_time"), "start_time")
    raw_end = data.get("end_time")
    if charge_type == "startEnd" and raw_end is None:
        msg = "end_time is required for startEnd"
        raise HomeAssistantError(msg)
    if charge_type == "startOnly" and raw_end is not None:
        msg = "end_time must be omitted for startOnly"
        raise HomeAssistantError(msg)
    end = _schedule_time(raw_end, "end_time") if raw_end is not None else None
    return start, end


def _schedule_id(data: Mapping[str, Any]) -> int:
    """Validate a vehicle schedule identifier without coercing booleans."""
    schedule_id = data.get("schedule_id")
    if (
        isinstance(schedule_id, bool)
        or not isinstance(schedule_id, int)
        or schedule_id < 0
    ):
        msg = "schedule_id must be a non-negative integer"
        raise HomeAssistantError(msg)
    return schedule_id


def _resolve_vehicle(
    hass: HomeAssistant, call: ServiceCall
) -> tuple[str, Vehicle, DataUpdateCoordinator[list[VehicleData]]]:
    """Resolve exactly one live Toyota vehicle."""
    device_ids = _resolve_schedule_device_ids(hass, call)
    if len(device_ids) != 1:
        msg = "Select exactly one Toyota vehicle"
        raise HomeAssistantError(msg)
    targets = _resolve_devices_to_vins_per_entry(hass, device_ids)
    if len(targets) != 1:
        msg = "The selected Toyota vehicle is not available"
        raise HomeAssistantError(msg)
    entry_id, vins = next(iter(targets.items()))
    if len(vins) != 1:
        msg = "The selected Toyota vehicle is ambiguous"
        raise HomeAssistantError(msg)
    coordinator = hass.data[DOMAIN].get(entry_id)
    if coordinator is None or coordinator.data is None:
        msg = "Toyota vehicle data is not available"
        raise HomeAssistantError(msg)
    vehicle = _find_vehicle_by_vin(coordinator.data, vins[0])
    if vehicle is None:
        msg = "Toyota vehicle data is not available"
        raise HomeAssistantError(msg)
    return entry_id, vehicle, coordinator


def _resolve_schedule_device_ids(hass: HomeAssistant, call: ServiceCall) -> list[str]:
    """Resolve explicit device targets or a card-selected sensor entity."""
    device_ids = _extract_device_ids(call)
    if device_ids:
        return device_ids
    entity_ids = call.data.get("entity_id")
    if entity_ids is None:
        return []
    if isinstance(entity_ids, str):
        entity_ids = [entity_ids]
    registry = er.async_get(hass)
    return list(
        {
            entry.device_id
            for entity_id in entity_ids
            if (entry := registry.async_get(entity_id)) is not None
            and entry.device_id is not None
        }
    )


async def _handle_schedule_service(hass: HomeAssistant, call: ServiceCall) -> None:
    """Send a single explicit write to the selected vehicle."""
    entry_id, vehicle, coordinator = _resolve_vehicle(hass, call)
    if call.service == _ACTIONS[3]:
        await _apply_schedules(hass, entry_id, vehicle, coordinator, call.data)
        return
    action = call.service
    write = _schedule_write_arguments(action, call.data)
    command = getattr(vehicle, action, None)
    if not callable(command):
        raise HomeAssistantError(_MISSING_SUPPORT)
    locks = hass.data[DOMAIN].setdefault("_charging_schedule_locks", {})
    lock = locks.setdefault((entry_id, vehicle.vin), asyncio.Lock())
    async with lock:
        response = await _send_schedule_command(hass, entry_id, vehicle, write, command)
        _validate_schedule_response(hass, entry_id, vehicle, write.action, response)
        hass.async_create_task(coordinator.async_request_refresh())


def _reported_schedule_data(vehicle: Vehicle) -> dict[int, dict[str, Any]]:
    """Return the latest reported schedules in service field format."""
    electric_status = getattr(vehicle, "electric_status", None)
    schedules = (
        None
        if electric_status is None
        else getattr(electric_status, "charging_schedules", None)
    )
    if schedules is None:
        msg = "The vehicle does not expose recurring charging schedules"
        raise HomeAssistantError(msg)
    return {
        schedule.id: {
            "schedule_id": schedule.id,
            "enabled": schedule.enabled,
            "charge_type": schedule.type,
            "days": [
                day for day in _WEEKDAYS if bool(getattr(schedule.days, day, False))
            ],
            "start_time": (
                f"{schedule.start_time.hour:02d}:{schedule.start_time.minute:02d}"
            ),
            "end_time": (
                None
                if schedule.end_time is None
                else f"{schedule.end_time.hour:02d}:{schedule.end_time.minute:02d}"
            ),
        }
        for schedule in schedules
    }


def _desired_schedules(
    data: Mapping[str, Any],
) -> tuple[dict[int, Mapping[str, Any]], list[Mapping[str, Any]]]:
    """Validate the complete desired schedule set."""
    raw = _decode_schedule_list(data.get("schedules"))
    existing: dict[int, Mapping[str, Any]] = {}
    new: list[Mapping[str, Any]] = []
    for item in raw:
        schedule = _validate_schedule_item(item)
        schedule_id = schedule.get("schedule_id")
        if schedule_id is None:
            new.append(schedule)
            continue
        if schedule_id in existing:
            msg = "schedule_id values must be unique"
            raise HomeAssistantError(msg)
        existing[schedule_id] = schedule
    return existing, new


def _decode_schedule_list(value: object) -> list[Any]:
    """Decode and validate the desired schedule collection."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as err:
            msg = "schedules must be valid JSON when supplied as a string"
            raise HomeAssistantError(msg) from err
    if not isinstance(value, list) or len(value) > _MAX_SCHEDULES:
        msg = f"schedules must be a list containing at most {_MAX_SCHEDULES} items"
        raise HomeAssistantError(msg)
    return value


def _validate_schedule_item(item: object) -> Mapping[str, Any]:
    """Validate one desired schedule and normalize its identifier."""
    if not isinstance(item, Mapping):
        msg = "Each schedule must be an object"
        raise HomeAssistantError(msg)
    _schedule_request(item)
    if "schedule_id" not in item:
        return item
    schedule = dict(item)
    schedule["schedule_id"] = _schedule_id(item)
    return schedule


def _comparable_schedule(data: Mapping[str, Any]) -> tuple[Any, ...]:
    """Normalize a schedule for semantic change detection."""
    return (
        data.get("schedule_id"),
        *_schedule_body_key(data),
    )


def _normalize_schedule_time(value: object) -> str | None:
    """Normalize a service schedule time to Home Assistant minute precision."""
    if value is None:
        return None
    return time.fromisoformat(str(value)).strftime("%H:%M")


def _schedule_body_key(data: Mapping[str, Any]) -> tuple[Any, ...]:
    """Normalize schedule settings while ignoring its identifier."""
    days = data.get("days")
    return (
        data.get("enabled"),
        "startEnd" if data.get("end_time") is not None else "startOnly",
        tuple(day for day in _WEEKDAYS if day in (days or [])),
        _normalize_schedule_time(data.get("start_time")),
        _normalize_schedule_time(data.get("end_time")),
    )


async def _apply_schedules(
    hass: HomeAssistant,
    entry_id: str,
    vehicle: Vehicle,
    coordinator: DataUpdateCoordinator[list[VehicleData]],
    data: Mapping[str, Any],
) -> None:
    """Reconcile one vehicle's schedules under one write lock and refresh."""
    desired, new = _desired_schedules(data)
    locks = hass.data[DOMAIN].setdefault("_charging_schedule_locks", {})
    lock = locks.setdefault((entry_id, vehicle.vin), asyncio.Lock())
    async with lock:
        reported = _reported_schedule_data(vehicle)
        _assert_reported_schedules_unchanged(data, reported)
        batch = _schedule_diff(desired, new, reported)
        if not batch.deletes and not batch.updates and not batch.new:
            return
        try:
            await _execute_schedule_batch(hass, entry_id, vehicle, batch)
        finally:
            await coordinator.async_request_refresh()


def _assert_reported_schedules_unchanged(
    data: Mapping[str, Any], reported: Mapping[int, Mapping[str, Any]]
) -> None:
    """Reject a card batch if its source state is no longer authoritative."""
    expected_data = data.get("expected_schedules")
    if expected_data is None:
        return
    expected, new = _desired_schedules({"schedules": expected_data})
    if (
        new
        or expected.keys() != reported.keys()
        or any(
            _comparable_schedule(expected[schedule_id])
            != _comparable_schedule(reported[schedule_id])
            for schedule_id in expected
        )
    ):
        msg = "Vehicle schedules changed while editing; revert and try again"
        raise HomeAssistantError(msg)


def _schedule_diff(
    desired: Mapping[int, Mapping[str, Any]],
    new: list[Mapping[str, Any]],
    reported: Mapping[int, Mapping[str, Any]],
) -> _ScheduleBatch:
    """Reuse deleted IDs for additions before considering create/delete writes."""
    unknown = desired.keys() - reported.keys()
    if unknown:
        msg = f"Unknown schedule_id values: {sorted(unknown)}"
        raise HomeAssistantError(msg)
    updates = [
        item
        for schedule_id, item in desired.items()
        if _comparable_schedule(item) != _comparable_schedule(reported[schedule_id])
    ]
    reusable_ids = sorted(reported.keys() - desired.keys())
    reusable_count = min(len(reusable_ids), len(new))
    for schedule_id, item in zip(
        reusable_ids[:reusable_count], new[:reusable_count], strict=True
    ):
        updates.append({"schedule_id": schedule_id, **item})
    return _ScheduleBatch(
        reusable_ids[reusable_count:],
        updates,
        new[reusable_count:],
        reported,
    )


async def _execute_schedule_batch(
    hass: HomeAssistant,
    entry_id: str,
    vehicle: Vehicle,
    batch: _ScheduleBatch,
) -> None:
    """Execute schedule operations serially and finish with one status refresh."""
    attempted_updates: list[int] = []
    attempted_creates: list[Mapping[str, Any]] = []
    attempted_deletes: list[int] = []
    try:
        await _execute_updates(
            hass, entry_id, vehicle, batch.updates, attempted_updates
        )
        await _execute_creates(hass, entry_id, vehicle, batch.new, attempted_creates)
        await _execute_deletes(
            hass, entry_id, vehicle, batch.deletes, attempted_deletes
        )
    except Exception as err:
        await _restore_schedule_writes(
            hass,
            entry_id,
            vehicle,
            _ScheduleRollback(
                batch.reported,
                attempted_updates,
                attempted_creates,
                attempted_deletes,
                err,
            ),
        )
        raise


async def _execute_updates(
    hass: HomeAssistant,
    entry_id: str,
    vehicle: Vehicle,
    updates: list[Mapping[str, Any]],
    attempted: list[int],
) -> None:
    """Execute schedule updates in order."""
    for item in updates:
        marker = await _track_schedule_write(
            _send_schedule_write(
                hass, entry_id, vehicle, "update_charging_schedule", item
            ),
            attempted,
            item["schedule_id"],
        )
        await _wait_for_schedule_notification(
            vehicle, "update_charging_schedule", marker
        )


async def _execute_creates(
    hass: HomeAssistant,
    entry_id: str,
    vehicle: Vehicle,
    creates: list[Mapping[str, Any]],
    attempted: list[Mapping[str, Any]],
) -> None:
    """Execute schedule creates in order."""
    for item in creates:
        marker = await _track_schedule_write(
            _send_schedule_write(
                hass, entry_id, vehicle, "create_charging_schedule", item
            ),
            attempted,
            item,
        )
        await _wait_for_schedule_notification(
            vehicle, "create_charging_schedule", marker
        )


async def _execute_deletes(
    hass: HomeAssistant,
    entry_id: str,
    vehicle: Vehicle,
    deletes: list[int],
    attempted: list[int],
) -> None:
    """Execute schedule deletes in order."""
    for schedule_id in deletes:
        marker = await _track_schedule_write(
            _send_schedule_write(
                hass,
                entry_id,
                vehicle,
                "delete_charging_schedule",
                {"schedule_id": schedule_id},
            ),
            attempted,
            schedule_id,
        )
        await _wait_for_schedule_notification(
            vehicle, "delete_charging_schedule", marker
        )


async def _restore_schedule_writes(
    hass: HomeAssistant,
    entry_id: str,
    vehicle: Vehicle,
    rollback: _ScheduleRollback,
) -> None:
    """Best-effort restore uncertain or confirmed writes after a failure."""
    try:
        for schedule_id in reversed(rollback.updates):
            await _write_and_wait(
                hass,
                entry_id,
                vehicle,
                "update_charging_schedule",
                rollback.reported[schedule_id],
            )
        if rollback.created:
            for schedule_id in await _unexpected_schedule_ids(
                vehicle, set(rollback.reported), rollback.created
            ):
                await _write_and_wait(
                    hass,
                    entry_id,
                    vehicle,
                    "delete_charging_schedule",
                    {"schedule_id": schedule_id},
                )
        for schedule_id in reversed(rollback.deletes):
            await _restore_deleted_schedule(
                hass, entry_id, vehicle, schedule_id, rollback.reported[schedule_id]
            )
    except HomeAssistantError as rollback_error:
        msg = "Batch failed and Toyota could not restore the prior schedules"
        raise HomeAssistantError(msg) from ExceptionGroup(
            "schedule apply and rollback failed",
            [rollback.original_error, rollback_error],
        )


async def _unexpected_schedule_ids(
    vehicle: Vehicle,
    original_ids: set[int],
    created: list[Mapping[str, Any]],
) -> list[int]:
    """Return unexpected IDs matching schedules attempted by this batch."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _SCHEDULE_NOTIFICATION_TIMEOUT
    while loop.time() < deadline:
        schedules = await _read_rollback_schedules(vehicle)
        unexpected = _matching_new_schedule_ids(schedules, original_ids, created)
        if unexpected:
            return unexpected
        await asyncio.sleep(_SCHEDULE_POLL_INTERVAL)
    return []


async def _restore_deleted_schedule(
    hass: HomeAssistant,
    entry_id: str,
    vehicle: Vehicle,
    schedule_id: int,
    reported: Mapping[str, Any],
) -> None:
    """Recreate a schedule only when rollback confirms it is missing."""
    schedules = await _read_rollback_schedules(vehicle)
    if any(schedule.id == schedule_id for schedule in schedules):
        return
    await _write_and_wait(
        hass,
        entry_id,
        vehicle,
        "create_charging_schedule",
        {key: value for key, value in reported.items() if key != "schedule_id"},
    )


async def _read_rollback_schedules(vehicle: Vehicle) -> list[ChargingSchedule]:
    """Read schedules for rollback with a user-facing transport error."""
    try:
        response = await vehicle._api.get_vehicle_electric_status(  # noqa: SLF001
            vehicle.vin
        )
    except Exception as err:
        msg = "Toyota schedule state lookup failed during rollback"
        raise HomeAssistantError(msg) from err
    return (
        response.payload.charging_schedules
        if response.payload is not None
        and response.payload.charging_schedules is not None
        else []
    )


def _matching_new_schedule_ids(
    schedules: list[ChargingSchedule],
    original_ids: set[int],
    created: list[Mapping[str, Any]],
) -> list[int]:
    """Match newly reported IDs to the schedule bodies attempted in this batch."""
    remaining = [_schedule_body_key(item) for item in created]
    unexpected: list[int] = []
    for schedule in schedules:
        if schedule.id in original_ids:
            continue
        key = _schedule_body_key_from_model(schedule)
        if key not in remaining:
            continue
        unexpected.append(schedule.id)
        remaining.remove(key)
    return unexpected


def _schedule_body_key_from_model(schedule: ChargingSchedule) -> tuple[Any, ...]:
    """Build a body key from a pytoyoda schedule response."""
    return _schedule_body_key(
        {
            "enabled": schedule.enabled,
            "days": [
                day for day in _WEEKDAYS if bool(getattr(schedule.days, day, False))
            ],
            "start_time": (
                f"{schedule.start_time.hour:02d}:{schedule.start_time.minute:02d}"
            ),
            "end_time": (
                None
                if schedule.end_time is None
                else f"{schedule.end_time.hour:02d}:{schedule.end_time.minute:02d}"
            ),
        }
    )


async def _write_and_wait(
    hass: HomeAssistant,
    entry_id: str,
    vehicle: Vehicle,
    action: str,
    data: Mapping[str, Any],
) -> None:
    """Send one schedule write and wait for its completion notification."""
    marker = await _send_schedule_write(hass, entry_id, vehicle, action, data)
    await _wait_for_schedule_notification(vehicle, action, marker)


async def _send_schedule_write(
    hass: HomeAssistant,
    entry_id: str,
    vehicle: Vehicle,
    action: str,
    data: Mapping[str, Any],
) -> set[datetime]:
    """Capture a notification marker and send one accepted write."""
    marker = await _schedule_notification_marker(vehicle, action)
    await _send_validated_write(hass, entry_id, vehicle, action, data)
    return marker


async def _track_schedule_write[Attempt: (int, Mapping[str, Any])](
    send: Awaitable[set[datetime]],
    attempted: list[Attempt],
    marker_value: Attempt,
) -> set[datetime]:
    """Track writes once Toyota may have accepted them."""
    try:
        marker = await send
    except _ScheduleWriteUncertainError:
        attempted.append(marker_value)
        raise
    attempted.append(marker_value)
    return marker


async def _send_validated_write(
    hass: HomeAssistant,
    entry_id: str,
    vehicle: Vehicle,
    action: str,
    data: Mapping[str, Any],
) -> None:
    """Validate, send and verify one write without refreshing between writes."""
    write = _schedule_write_arguments(action, data)
    command = getattr(vehicle, action, None)
    if not callable(command):
        raise HomeAssistantError(_MISSING_SUPPORT)
    response = await _send_schedule_command(hass, entry_id, vehicle, write, command)
    _validate_schedule_response(hass, entry_id, vehicle, action, response)


async def _raw_notifications(vehicle: Vehicle) -> list[Any]:
    """Load the raw notification models directly from Toyota."""
    try:
        response = await vehicle._api.get_notifications(vehicle.vin)  # noqa: SLF001
    except Exception as err:
        msg = "Toyota schedule notification lookup failed"
        raise HomeAssistantError(msg) from err
    notifications: list[Any] = []
    for payload in response.payload or []:
        notifications.extend(payload.notifications or [])
    return notifications


async def _schedule_notification_marker(vehicle: Vehicle, action: str) -> set[datetime]:
    """Capture matching notification dates before starting a command."""
    category = _SCHEDULE_NOTIFICATION_CATEGORY[action]
    return {
        notification.notification_date
        for notification in await _raw_notifications(vehicle)
        if notification.category == category and notification.notification_date
    }


async def _wait_for_schedule_notification(
    vehicle: Vehicle, action: str, before: set[datetime]
) -> None:
    """Wait for a new Toyota notification after a schedule operation."""
    category = _SCHEDULE_NOTIFICATION_CATEGORY[action]
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _SCHEDULE_NOTIFICATION_TIMEOUT
    while loop.time() < deadline:
        await asyncio.sleep(_SCHEDULE_POLL_INTERVAL)
        notifications = [
            notification
            for notification in await _raw_notifications(vehicle)
            if notification.category == category
            and notification.notification_date
            and notification.notification_date not in before
        ]
        if notifications:
            return
    msg = f"Toyota did not confirm {category} before the next schedule write"
    raise HomeAssistantError(msg)


def _schedule_write_arguments(action: str, data: Mapping[str, Any]) -> _ScheduleWrite:
    """Validate the arguments required by a schedule write action."""
    schedule_id = _schedule_id(data) if action != _ACTIONS[0] else None
    request = _schedule_request(data) if action != _ACTIONS[2] else None
    return _ScheduleWrite(action, schedule_id, request)


async def _invoke_schedule_command(
    write: _ScheduleWrite,
    command: Callable[..., Awaitable[ElectricCommandResponseModel]],
) -> ElectricCommandResponseModel:
    """Invoke the selected pytoyoda schedule write."""
    if write.action == _ACTIONS[0]:
        return await command(write.request)
    if write.action == _ACTIONS[1]:
        return await command(write.schedule_id, write.request)
    return await command(write.schedule_id)


async def _send_schedule_command(
    hass: HomeAssistant,
    entry_id: str,
    vehicle: Vehicle,
    write: _ScheduleWrite,
    command: Callable[..., Awaitable[ElectricCommandResponseModel]],
) -> ElectricCommandResponseModel:
    """Send the selected command and record transport failures."""
    try:
        return await _invoke_schedule_command(write, command)
    except Exception as err:
        record_command_result(
            hass,
            entry_id,
            vehicle.vin,
            write.action,
            ok=False,
            detail=type(err).__name__,
        )
        msg = (
            "Toyota schedule request failed; check the vehicle's schedule "
            "before retrying"
        )
        raise _ScheduleWriteUncertainError(msg) from err


def _validate_schedule_response(
    hass: HomeAssistant,
    entry_id: str,
    vehicle: Vehicle,
    action: str,
    response: ElectricCommandResponseModel,
) -> None:
    """Record and validate Toyota's acknowledgement of a schedule write."""
    return_code = getattr(getattr(response, "payload", None), "return_code", None)
    reason = command_failure_reason(response)
    accepted = reason is None and return_code == "000000"
    record_command_result(
        hass,
        entry_id,
        vehicle.vin,
        action,
        ok=accepted,
        code=return_code,
        detail=reason,
    )
    if not accepted:
        msg = reason or (
            "Toyota did not confirm the schedule request; check the vehicle's "
            "schedule before retrying"
            if return_code is None
            else "Toyota rejected the schedule request"
        )
        if return_code is None:
            raise _ScheduleWriteUncertainError(msg)
        raise HomeAssistantError(msg)


async def async_register_schedule_services(hass: HomeAssistant) -> None:
    """Register actions for creating, replacing and deleting schedules."""

    async def handle(call: ServiceCall) -> None:
        """Send a single explicit write to the selected vehicle."""
        await _handle_schedule_service(hass, call)

    for action in _ACTIONS:
        if not hass.services.has_service(DOMAIN, action):
            hass.services.async_register(DOMAIN, action, handle)
