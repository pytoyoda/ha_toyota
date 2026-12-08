"""Validation and vehicle-resolution edges of the recurring schedule actions."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.toyota import charging_schedule as cs
from custom_components.toyota.const import DOMAIN


def _call(**data):
    return SimpleNamespace(data=data)


def test_schedule_charge_type_validation():
    assert cs._schedule_charge_type({"charge_type": "startOnly"}) == "startOnly"
    with pytest.raises(HomeAssistantError, match="charge_type"):
        cs._schedule_charge_type({"charge_type": "weekly"})


def test_schedule_request_wraps_model_validation_errors():
    data = {
        "days": ["mon"],
        "enabled": True,
        "charge_type": "startOnly",
        "start_time": "07:00",
    }
    request = cs._schedule_request(data)
    assert request.enabled is True

    from pydantic import ValidationError

    with (
        patch(
            "pytoyoda.models.endpoints.electric.ChargingScheduleRequest.model_validate",
            side_effect=ValidationError.from_exception_data("x", []),
        ),
        pytest.raises(HomeAssistantError, match="Invalid recurring"),
    ):
        cs._schedule_request(data)


@pytest.mark.parametrize(
    ("device_ids", "targets", "match"),
    [
        ([], {}, "exactly one"),
        (["a", "b"], {}, "exactly one"),
        (["a"], {}, "not available"),
        (["a"], {"e": ["V1", "V2"]}, "ambiguous"),
    ],
)
def test_resolve_vehicle_target_errors(hass, device_ids, targets, match):
    with (
        patch.object(cs, "_extract_device_ids", return_value=device_ids),
        patch.object(cs, "_resolve_devices_to_vins_per_entry", return_value=targets),
        pytest.raises(HomeAssistantError, match=match),
    ):
        cs._resolve_vehicle(hass, _call())


@pytest.mark.parametrize("coordinator", [None, SimpleNamespace(data=None)])
def test_resolve_vehicle_without_data(hass, coordinator):
    hass.data[DOMAIN] = {"e": coordinator} if coordinator else {}
    with (
        patch.object(cs, "_extract_device_ids", return_value=["a"]),
        patch.object(
            cs, "_resolve_devices_to_vins_per_entry", return_value={"e": ["V1"]}
        ),
        pytest.raises(HomeAssistantError, match="not available"),
    ):
        cs._resolve_vehicle(hass, _call())


def test_resolve_vehicle_unknown_vin_and_success(hass):
    coordinator = SimpleNamespace(data=[1])
    hass.data[DOMAIN] = {"e": coordinator}
    patches = (
        patch.object(cs, "_extract_device_ids", return_value=["a"]),
        patch.object(
            cs, "_resolve_devices_to_vins_per_entry", return_value={"e": ["V1"]}
        ),
    )
    with patches[0], patches[1]:
        with (
            patch.object(cs, "_find_vehicle_by_vin", return_value=None),
            pytest.raises(HomeAssistantError, match="not available"),
        ):
            cs._resolve_vehicle(hass, _call())
        with patch.object(cs, "_find_vehicle_by_vin", return_value="car"):
            assert cs._resolve_vehicle(hass, _call()) == ("e", "car", coordinator)


async def test_register_schedule_services_is_idempotent(hass):
    await cs.async_register_schedule_services(hass)
    await cs.async_register_schedule_services(hass)
    for action in cs._ACTIONS:
        assert hass.services.has_service(DOMAIN, action)
    with patch.object(cs, "_handle_schedule_service", new=AsyncMock()) as handler:
        await hass.services.async_call(DOMAIN, cs._ACTIONS[0], {}, blocking=True)
    handler.assert_awaited_once()
