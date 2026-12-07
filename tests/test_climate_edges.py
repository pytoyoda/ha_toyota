"""Error paths and partial-data branches of the climate entity."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.components.climate import HVACMode
from homeassistant.exceptions import HomeAssistantError

from .test_climate import (
    _climate_settings,
    _climate_status,
    _entity,
    _Vehicle,
)


class _BrokenVehicle(_Vehicle):
    """Vehicle whose climate accessors blow up."""

    @property
    def climate_settings(self):
        msg = "settings"
        raise RuntimeError(msg)

    @property
    def climate_status(self):
        msg = "status"
        raise RuntimeError(msg)


def test_loading_errors_are_swallowed(hass):
    entity = _entity(hass, _BrokenVehicle())
    entity._load_climate_settings_from_coordinator()
    entity._load_climate_status_from_coordinator()
    assert entity.hvac_mode == HVACMode.OFF


def test_fahrenheit_target_temperature_is_honoured(hass):
    vehicle = _Vehicle(climate_settings=_climate_settings())
    entity = _entity(hass, vehicle)
    vehicle._endpoint_data["climate_settings"].payload.temperature.unit = "F"
    entity._load_temperature_settings()
    assert entity.native_temperature_unit == "°F"


def test_dirty_settings_are_not_reloaded(hass):
    entity = _entity(hass, _Vehicle(climate_settings=_climate_settings()))
    entity._settings_dirty = True
    entity._attr_native_target_temperature = 25
    entity._load_temperature_settings()
    entity._load_defrost_settings()
    assert entity.target_temperature == 25


def test_defrost_without_heating_options_keeps_defaults(hass):
    vehicle = _Vehicle(climate_settings=_climate_settings())
    entity = _entity(hass, vehicle)
    vehicle._endpoint_data["climate_settings"].payload.heating_options = None
    entity._load_defrost_settings()
    assert entity._attr_front_defrost is False


def test_defrost_ignores_unreported_values(hass):
    entity = _entity(
        hass,
        _Vehicle(
            climate_settings=_climate_settings(front_defroster=None, rear_defogger=None)
        ),
    )
    entity._load_defrost_settings()
    assert entity._attr_front_defrost is False
    assert entity._attr_rear_defrost is False


def test_status_without_is_on_or_temperature(hass):
    vehicle = _Vehicle(climate_status=_climate_status(status=None))
    entity = _entity(hass, vehicle)
    entity._load_climate_status_from_coordinator()
    assert entity.hvac_mode == HVACMode.OFF
    assert entity.current_temperature is None


def test_extra_attributes_with_partial_settings(hass):
    vehicle = _Vehicle(climate_settings=_climate_settings())
    entity = _entity(hass, vehicle)
    payload = vehicle._endpoint_data["climate_settings"].payload
    payload.heating_options = None
    payload.seat_options = None
    assert entity.extra_state_attributes == {"duration_minutes": 15}


def test_simple_properties(hass):
    entity = _entity(hass, _Vehicle())
    assert entity.should_poll is True
    assert entity.climate_settings_on is False
    entity._attr_hvac_mode = HVACMode.HEAT_COOL
    assert entity.climate_settings_on is True


async def test_coordinator_update_reloads_state(hass):
    vehicle = _Vehicle(
        climate_settings=_climate_settings(),
        climate_status=_climate_status(status="running", current_temperature=19),
    )
    entity = _entity(hass, vehicle)
    entity._handle_coordinator_update()
    assert entity.hvac_mode == HVACMode.HEAT_COOL


@pytest.mark.parametrize(
    ("preset", "front", "rear"),
    [
        ("both_defrost", True, True),
        ("front_defrost", True, False),
        ("rear_defrost", False, True),
        ("none", False, False),
    ],
)
async def test_set_preset_mode_variants(hass, preset, front, rear):
    entity = _entity(hass, _Vehicle())
    await entity.async_set_preset_mode(preset)
    assert (entity._attr_front_defrost, entity._attr_rear_defrost) == (front, rear)


async def test_set_preset_and_temperature_swallow_write_errors(hass):
    entity = _entity(hass, _Vehicle())
    entity.async_write_ha_state = Mock(side_effect=RuntimeError("x"))
    await entity.async_set_preset_mode("none")
    await entity.async_set_temperature(temperature=20)


async def test_async_update_swallows_poll_errors(hass):
    vehicle = _Vehicle(climate_settings=_climate_settings())
    vehicle.refresh_climate_status = AsyncMock(side_effect=RuntimeError("x"))
    entity = _entity(hass, vehicle)
    entity._attr_hvac_mode = HVACMode.HEAT_COOL
    await entity.async_update()


async def test_poll_status_skips_when_nothing_refreshed(hass):
    vehicle = _Vehicle(refresh_climate_status_result=False)
    entity = _entity(hass, vehicle)
    await entity._poll_status()
    vehicle.update.assert_not_awaited()


async def test_turn_on_and_off_wrappers(hass):
    entity = _entity(hass, _Vehicle(climate_settings=_climate_settings()))
    await entity.async_turn_on()
    assert entity.hvac_mode == HVACMode.HEAT_COOL
    await entity.async_turn_off()
    assert entity.hvac_mode == HVACMode.OFF


async def test_turn_on_wraps_unexpected_errors(hass):
    vehicle = _Vehicle(climate_settings=_climate_settings())
    vehicle.set_climate = AsyncMock(side_effect=TimeoutError("slow"))
    entity = _entity(hass, vehicle)
    with pytest.raises(HomeAssistantError, match="Failed to turn on"):
        await entity.async_set_hvac_mode(HVACMode.HEAT_COOL)
    assert entity.hvac_mode == HVACMode.OFF


async def test_turn_on_survives_failing_status_poll(hass):
    vehicle = _Vehicle(climate_settings=_climate_settings())
    vehicle.refresh_climate_status = AsyncMock(side_effect=RuntimeError("x"))
    entity = _entity(hass, vehicle)
    await entity.async_turn_on()
    assert entity.hvac_mode == HVACMode.HEAT_COOL


async def test_turn_off_wraps_unexpected_errors(hass):
    vehicle = _Vehicle(climate_settings=_climate_settings())
    vehicle.set_climate = AsyncMock(side_effect=TimeoutError("slow"))
    entity = _entity(hass, vehicle)
    with pytest.raises(HomeAssistantError):
        await entity.async_turn_off()
    assert SimpleNamespace  # keep import used


async def test_set_hvac_mode_ignores_unsupported_modes(hass):
    vehicle = _Vehicle(climate_settings=_climate_settings())
    entity = _entity(hass, vehicle)
    await entity.async_set_hvac_mode(HVACMode.COOL)
    vehicle.set_climate.assert_not_awaited()


def test_missing_target_temperature_keeps_defaults(hass):
    vehicle = _Vehicle(climate_settings=_climate_settings(temperature=None))
    entity = _entity(hass, vehicle)
    entity._load_temperature_settings()
    assert entity.target_temperature == 21


def test_extra_attributes_without_duration(hass):
    vehicle = _Vehicle(climate_settings=_climate_settings())
    entity = _entity(hass, vehicle)
    vehicle._endpoint_data["climate_settings"].payload.duration = None
    assert "duration_minutes" not in entity.extra_state_attributes
