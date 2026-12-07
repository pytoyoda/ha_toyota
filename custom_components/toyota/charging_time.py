"""Home Assistant action for a one-time Toyota charging schedule."""

from __future__ import annotations

from datetime import time
from typing import TYPE_CHECKING

from homeassistant.exceptions import HomeAssistantError
from pytoyoda.models.endpoints.electric import (
    ChargeCommandType,
    ChargeTime,
    NextChargeSettings,
    ReservationCharge,
)

from .const import DOMAIN
from .service_helpers import (
    _extract_device_ids,
    _find_vehicle_by_vin,
    _resolve_devices_to_vins_per_entry,
)
from .utils import command_failure_reason, record_command_result

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant, ServiceCall
    from pytoyoda.models.vehicle import Vehicle

SERVICE_SET_CHARGING_TIME = "set_charging_time"
ATTR_CHARGING_DAY = "day"
ATTR_CHARGING_TYPE = "charge_type"
ATTR_CHARGING_START_TIME = "start_time"
ATTR_CHARGING_END_TIME = "end_time"


def _parse_charging_time(value: object, field: str) -> ChargeTime:
    """Parse a service time as the hour/minute pair expected by Toyota."""
    if isinstance(value, time):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = time.fromisoformat(value)
        except ValueError as err:
            msg = f"{field} must be a valid time"
            raise HomeAssistantError(msg) from err
    else:
        msg = f"{field} must be a valid time"
        raise HomeAssistantError(msg)

    if parsed.second or parsed.microsecond:
        msg = f"{field} must have minute precision"
        raise HomeAssistantError(msg)
    return ChargeTime(hour=parsed.hour, minute=parsed.minute)


def _build_charging_time_settings(call: ServiceCall) -> NextChargeSettings:
    """Validate the service fields and build pytoyoda's charging command."""
    day = _charging_day(call)
    charge_type = _charging_type(call)
    start_time, end_time = _charging_time_window(call, charge_type)

    return NextChargeSettings(
        command=ChargeCommandType.SET_CHARGING_TIME,
        reservationCharge=ReservationCharge(
            chargeType=charge_type,
            day=day,
            startTime=start_time,
            endTime=end_time,
        ),
    )


def _charging_day(call: ServiceCall) -> str:
    """Validate and normalize the selected weekday."""
    day = call.data.get(ATTR_CHARGING_DAY)
    if not isinstance(day, str) or day.upper() not in {
        "MONDAY",
        "TUESDAY",
        "WEDNESDAY",
        "THURSDAY",
        "FRIDAY",
        "SATURDAY",
        "SUNDAY",
    }:
        msg = "day must be a weekday"
        raise HomeAssistantError(msg)
    return day.upper()


def _charging_type(call: ServiceCall) -> str:
    """Validate the selected charging-window type."""
    charge_type = call.data.get(ATTR_CHARGING_TYPE)
    if not isinstance(charge_type, str) or charge_type not in {
        "startOnly",
        "startEnd",
    }:
        msg = "charge_type must be startOnly or startEnd"
        raise HomeAssistantError(msg)
    return charge_type


def _charging_time_window(
    call: ServiceCall, charge_type: str
) -> tuple[ChargeTime, ChargeTime | None]:
    """Validate and parse the charging window times."""
    start_time = _parse_charging_time(
        call.data.get(ATTR_CHARGING_START_TIME), ATTR_CHARGING_START_TIME
    )
    raw_end_time = call.data.get(ATTR_CHARGING_END_TIME)
    if charge_type == "startEnd" and raw_end_time is None:
        msg = "end_time is required for startEnd charging"
        raise HomeAssistantError(msg)
    if charge_type == "startOnly" and raw_end_time is not None:
        msg = "end_time must be omitted for startOnly charging"
        raise HomeAssistantError(msg)

    end_time = (
        None
        if raw_end_time is None
        else _parse_charging_time(raw_end_time, ATTR_CHARGING_END_TIME)
    )
    return start_time, end_time


async def _send_charging_time(
    hass: HomeAssistant,
    entry_id: str,
    vehicle: Vehicle,
    settings: NextChargeSettings,
) -> None:
    """Send and validate one charging-time command for a vehicle."""
    electric_status = vehicle.electric_status
    if (
        electric_status is None
        or electric_status.can_set_next_charging_event is not True
    ):
        msg = "Toyota does not report support for setting a charging time"
        raise HomeAssistantError(msg)

    try:
        response = await vehicle.send_next_charging_command(settings)
    except Exception as err:
        record_command_result(
            hass,
            entry_id,
            vehicle.vin,
            "set_charging_time",
            ok=False,
            detail=type(err).__name__,
        )
        msg = "Failed to set the Toyota charging time"
        raise HomeAssistantError(msg) from err

    return_code = getattr(getattr(response, "payload", None), "return_code", None)
    failure_reason = command_failure_reason(response)
    accepted = failure_reason is None and return_code in (None, "000000")
    record_command_result(
        hass,
        entry_id,
        vehicle.vin,
        "set_charging_time",
        ok=accepted,
        code=return_code,
        detail=failure_reason,
    )
    if not accepted:
        raise HomeAssistantError(failure_reason or "Toyota rejected the charging time")


async def _set_charging_time(hass: HomeAssistant, call: ServiceCall) -> None:
    """Set a one-day charging time using Toyota's supported command."""
    device_ids = _extract_device_ids(call)
    if not device_ids:
        msg = "Select at least one Toyota vehicle"
        raise HomeAssistantError(msg)
    settings = _build_charging_time_settings(call)
    per_entry_vins = _resolve_devices_to_vins_per_entry(hass, device_ids)
    if not per_entry_vins:
        msg = "No selected Toyota vehicle is available"
        raise HomeAssistantError(msg)

    for entry_id, vins in per_entry_vins.items():
        coordinator = hass.data[DOMAIN].get(entry_id)
        if coordinator is None or coordinator.data is None:
            msg = "Toyota vehicle data is not available"
            raise HomeAssistantError(msg)
        for vin in vins:
            vehicle = _find_vehicle_by_vin(coordinator.data, vin)
            if vehicle is None:
                msg = "Toyota vehicle data is not available"
                raise HomeAssistantError(msg)
            await _send_charging_time(hass, entry_id, vehicle, settings)
        hass.async_create_task(coordinator.async_request_refresh())


async def async_register_charging_time_service(hass: HomeAssistant) -> None:
    """Register the one-day charging-time action."""
    if hass.services.has_service(DOMAIN, SERVICE_SET_CHARGING_TIME):
        return

    async def handle(call: ServiceCall) -> None:
        """Set a one-day charging time for the selected vehicles."""
        await _set_charging_time(hass, call)

    hass.services.async_register(DOMAIN, SERVICE_SET_CHARGING_TIME, handle)
