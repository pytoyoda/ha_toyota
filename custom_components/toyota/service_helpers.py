"""Helpers shared by the Toyota service handlers."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.helpers import device_registry as dr

from .const import DOMAIN
from .utils import device_config_entry_ids

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant, ServiceCall
    from pytoyoda.models.vehicle import Vehicle

    from .fleet_types import VehicleData


def _resolve_devices_to_vins_per_entry(
    hass: HomeAssistant, device_ids: list[str]
) -> dict[str, list[str]]:
    """Group VINs by config entry id for the requested device targets.

    Devices not registered, devices without a Toyota VIN identifier, and
    devices whose entry has been unloaded are silently skipped.
    """
    device_reg = dr.async_get(hass)
    per_entry_vins: dict[str, list[str]] = {}
    for device_id in device_ids:
        device = device_reg.async_get(device_id)
        if device is None:
            continue
        vin = next(
            (
                identifier
                for domain, identifier in device.identifiers
                if domain == DOMAIN
            ),
            None,
        )
        if not vin:
            continue
        for entry_id in device_config_entry_ids(device):
            if entry_id in hass.data.get(DOMAIN, {}):
                per_entry_vins.setdefault(entry_id, []).append(vin)
    return per_entry_vins


def _extract_device_ids(call: ServiceCall) -> list[str]:
    """Normalize a service call's device_id field to a list.

    device_id arrives either as a string (when called with
    data={"device_id":...}) or a list (target.device normalization).
    """
    raw = call.data.get("device_id") or []
    return [raw] if isinstance(raw, str) else list(raw)


def _find_vehicle_by_vin(vehicle_data: list[VehicleData], vin: str) -> Vehicle | None:
    """Return the vehicle matching vin in vehicle_data, or None if untracked."""
    return next(
        (
            vd["data"]
            for vd in vehicle_data
            if vd.get("data") is not None and vd["data"].vin == vin
        ),
        None,
    )
