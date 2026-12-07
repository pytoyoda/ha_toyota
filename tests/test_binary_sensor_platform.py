"""Tests for the binary sensor platform setup and the generic entity."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from pytest_homeassistant.common import MockConfigEntry

from custom_components.toyota import binary_sensor
from custom_components.toyota.const import DOMAIN

CAPABILITY_FLAGS = [
    "bonnet_status",
    "front_driver_door_lock_status",
    "front_driver_door_open_status",
    "front_driver_door_window_status",
    "front_passenger_door_lock_status",
    "front_passenger_door_open_status",
    "front_passenger_door_window_status",
    "rear_driver_door_lock_status",
    "rear_driver_door_open_status",
    "rear_driver_door_window_status",
    "rear_passenger_door_lock_status",
    "rear_passenger_door_open_status",
    "rear_passenger_door_window_status",
]
# trunk lock, trunk open, vehicle health and driving status are never gated
UNGATED = 4


def _vehicle(caps=None, dashboard=None):
    return SimpleNamespace(
        vin="VIN1",
        alias="Car",
        dashboard=dashboard,
        _vehicle_info=SimpleNamespace(
            brand="T", car_model_name="M", extended_capabilities=caps
        ),
    )


def _coordinator(hass, vehicle):
    entry = MockConfigEntry(domain=DOMAIN, entry_id="entry-id")
    entry.add_to_hass(hass)
    coordinator = DataUpdateCoordinator(hass, Mock(), config_entry=entry, name="t")
    coordinator.data = [{"data": vehicle, "statistics": None, "metric_values": True}]
    return entry, coordinator


async def _setup(hass, vehicle):
    entry, coordinator = _coordinator(hass, vehicle)
    hass.data[DOMAIN] = {entry.entry_id: coordinator}
    add = Mock()
    await binary_sensor.async_setup_entry(hass, entry, add)
    add.assert_called_once()
    return add.call_args.args[0]


async def test_setup_creates_all_entities_when_capabilities_present(hass):
    caps = SimpleNamespace(**dict.fromkeys(CAPABILITY_FLAGS, True))
    entities = await _setup(hass, _vehicle(caps))
    assert len(entities) == len(CAPABILITY_FLAGS) + UNGATED


async def test_setup_creates_only_ungated_entities_without_capabilities(hass):
    assert len(await _setup(hass, _vehicle(None))) == UNGATED
    empty = SimpleNamespace()
    assert len(await _setup(hass, _vehicle(empty))) == UNGATED


def test_health_state_helpers():
    assert binary_sensor._health_warnings(_vehicle(dashboard=None)) is None
    assert binary_sensor._health_problem_state(_vehicle(dashboard=None)) is None
    clean = _vehicle(dashboard=SimpleNamespace(warning_lights=[]))
    assert binary_sensor._health_problem_state(clean) is False
    warn = _vehicle(dashboard=SimpleNamespace(warning_lights=["oil"]))
    assert binary_sensor._health_problem_state(warn) is True


async def test_generic_entity_uses_description_functions(hass):
    vehicle = _vehicle(dashboard=SimpleNamespace(warning_lights=["oil"]))
    entry, coordinator = _coordinator(hass, vehicle)
    entity = binary_sensor.ToyotaBinarySensor(
        coordinator=coordinator,
        entry_id=entry.entry_id,
        vehicle_index=0,
        description=binary_sensor.VEHICLE_HEALTH_ENTITY_DESCRIPTION,
    )
    entity.hass = hass
    assert entity.is_on is True
    assert entity.extra_state_attributes is None or isinstance(
        entity.extra_state_attributes, dict
    )


async def test_driving_sensor_without_vin_or_bucket(hass):
    vehicle = _vehicle()
    vehicle.vin = None
    entry, coordinator = _coordinator(hass, vehicle)
    entity = binary_sensor.ToyotaDrivingStatusBinarySensor(
        coordinator=coordinator,
        entry_id=entry.entry_id,
        vehicle_index=0,
        description=binary_sensor.DRIVING_STATUS_ENTITY_DESCRIPTION,
    )
    entity.hass = hass
    assert entity.available is True
    assert entity.is_on is None
    assert "note" in entity.extra_state_attributes


async def test_driving_sensor_without_moving_bucket(hass):
    entry, coordinator = _coordinator(hass, _vehicle())
    coordinator._diag_last_odometer_km_per_vin = {"VIN1": 10.0}
    entity = binary_sensor.ToyotaDrivingStatusBinarySensor(
        coordinator=coordinator,
        entry_id=entry.entry_id,
        vehicle_index=0,
        description=binary_sensor.DRIVING_STATUS_ENTITY_DESCRIPTION,
    )
    entity.hass = hass
    assert entity.is_on is None
