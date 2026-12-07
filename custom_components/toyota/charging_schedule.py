"""Home Assistant actions for Toyota recurring charging schedules."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import time
from typing import TYPE_CHECKING, Any

from homeassistant.exceptions import HomeAssistantError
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
    from collections.abc import Awaitable, Callable, Mapping

    from homeassistant.core import HomeAssistant, ServiceCall
    from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
    from pytoyoda.models.endpoints.electric import (
        ChargeTime,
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
)
_MISSING_SUPPORT = (
    "Recurring schedule actions require a pytoyoda version with schedule write support"
)


@dataclass(frozen=True)
class _ScheduleWrite:
    action: str
    schedule_id: int | None
    request: ChargingScheduleRequest | None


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
    """Validate the schedule charge type."""
    charge_type = data.get("charge_type")
    if charge_type not in ("startOnly", "startEnd"):
        msg = "charge_type must be startOnly or startEnd"
        raise HomeAssistantError(msg)

    return charge_type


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
    device_ids = _extract_device_ids(call)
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


async def _handle_schedule_service(hass: HomeAssistant, call: ServiceCall) -> None:
    """Send a single explicit write to the selected vehicle."""
    entry_id, vehicle, coordinator = _resolve_vehicle(hass, call)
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
        raise HomeAssistantError(msg) from err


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
        raise HomeAssistantError(msg)


async def async_register_schedule_services(hass: HomeAssistant) -> None:
    """Register actions for creating, replacing and deleting schedules."""
    if hass.services.has_service(DOMAIN, _ACTIONS[0]):
        return

    async def handle(call: ServiceCall) -> None:
        """Send a single explicit write to the selected vehicle."""
        await _handle_schedule_service(hass, call)

    for action in _ACTIONS:
        hass.services.async_register(DOMAIN, action, handle)
