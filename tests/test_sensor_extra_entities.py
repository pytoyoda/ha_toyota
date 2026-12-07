"""Tests for the extra sensors (trip score, warning lights, service detail, ...)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from pytest_homeassistant.common import MockConfigEntry

from custom_components.toyota import sensor, sensor_extra
from custom_components.toyota.const import DOMAIN

VIN = "SB1TESTVIN00000001"


def _vehicle(**overrides) -> SimpleNamespace:
    base = {
        "vin": VIN,
        "alias": "Car",
        "_vehicle_info": SimpleNamespace(brand="T", car_model_name="Model"),
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _entity(hass, key, vehicle=None, statistics=None, metric=True):
    entry = MockConfigEntry(domain=DOMAIN, entry_id="entry-id")
    entry.add_to_hass(hass)
    coordinator = DataUpdateCoordinator(hass, Mock(), config_entry=entry, name="test")
    coordinator.data = [
        {
            "data": vehicle or _vehicle(),
            "statistics": statistics,
            "metric_values": metric,
        }
    ]
    entity = sensor_extra._CLASSES[key](
        coordinator=coordinator,
        entry_id="entry-id",
        vehicle_index=0,
        description=sensor_extra.DESCRIPTIONS[key],
    )
    entity.hass = hass
    return entity


def _set_trips(hass, trips):
    cache = SimpleNamespace(get=lambda vin: trips if vin == VIN else None)
    hass.data.setdefault(DOMAIN, {})["entry-id_trips_manager"] = SimpleNamespace(
        cache=cache
    )


def test_attr_reads_mappings_and_objects():
    assert sensor_extra._attr({"a": 1}, "a") == 1
    assert sensor_extra._attr({}, "a", 5) == 5
    assert sensor_extra._attr(SimpleNamespace(a=2), "a") == 2
    assert sensor_extra._attr(SimpleNamespace(), "a", 7) == 7


def test_cabin_temperature_unwraps_value():
    hot = _vehicle(
        climate_status=SimpleNamespace(current_temperature=SimpleNamespace(value=21.5))
    )
    assert sensor_extra._cabin_temperature(hot) == 21.5
    assert sensor_extra._cabin_temperature(_vehicle()) is None
    assert (
        sensor_extra._cabin_temperature(
            _vehicle(climate_status=SimpleNamespace(current_temperature=None))
        )
        is None
    )


def test_last_trip_score_without_manager_or_trips(hass):
    entity = _entity(hass, "last_trip_score")
    assert entity.native_value is None
    assert entity.extra_state_attributes is None

    _set_trips(hass, [])
    assert entity.native_value is None
    assert entity.extra_state_attributes is None

    entity._vin = None
    entity.vehicle = _vehicle(vin=None)
    assert entity.native_value is None


def test_last_trip_score_value_and_attributes(hass):
    entity = _entity(hass, "last_trip_score")
    _set_trips(
        hass,
        [
            {
                "start_ts": "s",
                "end_ts": "e",
                "stats": {"distance_m": 1200},
                "scores": {
                    "global": 87.46,
                    "acceleration": 80,
                    "braking": 90,
                    "constantSpeed": 70,
                    "advice": None,
                },
            }
        ],
    )
    assert entity.native_value == 87.5
    attrs = entity.extra_state_attributes
    assert attrs["score"] == 87.46
    assert attrs["constant_speed"] == 70
    assert attrs["distance_m"] == 1200
    assert "advice" not in attrs

    _set_trips(hass, [{"scores": None}])
    assert entity.native_value is None
    assert entity.extra_state_attributes == {
        "start_ts": None,
        "end_ts": None,
        "distance_m": None,
    }


def test_cabin_temperature_sensor(hass):
    vehicle = _vehicle(
        climate_status=SimpleNamespace(current_temperature=SimpleNamespace(value=18.0))
    )
    assert _entity(hass, "cabin_temperature", vehicle).native_value == 18.0


def test_warning_lights_sensor(hass):
    none = _entity(hass, "warning_lights")
    assert none.native_value == 0
    assert none.extra_state_attributes is None

    vehicle = _vehicle(
        dashboard=SimpleNamespace(
            warning_lights=[
                {"name": "oil", "status": "on", "category": "engine"},
                SimpleNamespace(name="tyre", status="off", category="wheels"),
                {"name": "abs", "status": None},
            ]
        )
    )
    entity = _entity(hass, "warning_lights", vehicle)
    assert entity.native_value == 1
    lights = entity.extra_state_attributes["lights"]
    assert [light["name"] for light in lights] == ["oil", "tyre", "abs"]

    empty = _entity(hass, "warning_lights", _vehicle(dashboard=None))
    assert empty.native_value == 0


def test_service_detail_sensor(hass):
    assert _entity(hass, "last_service_detail").native_value is None
    assert _entity(hass, "last_service_detail").extra_state_attributes is None

    record = SimpleNamespace(
        service_date=date(2026, 2, 3),
        odometer=1000,
        service_category="A",
        operations_performed="oil",
        notes="n",
        service_provider="p",
        servicing_dealer="d",
        ro_number="1",
        customer_created_record=False,
    )
    entity = _entity(hass, "last_service_detail", _vehicle(service_history=[record]))
    assert entity.native_value == "2026-02-03"
    assert entity.extra_state_attributes["services"][0]["category"] == "A"

    undated = _entity(
        hass,
        "last_service_detail",
        _vehicle(service_history=[SimpleNamespace(service_date=None)]),
    )
    assert undated.native_value is None
    assert undated.extra_state_attributes["services"][0]["date"] == ""


def test_average_speed_week_sensor(hass):
    assert _entity(hass, "average_speed_week").native_value is None

    week = SimpleNamespace(average_speed=48.2)
    metric = _entity(hass, "average_speed_week", statistics={"week": week})
    assert metric.native_value == 48.2
    assert metric.native_unit_of_measurement == "km/h"

    imperial = _entity(
        hass, "average_speed_week", statistics={"week": None}, metric=False
    )
    assert imperial.native_value is None
    assert imperial.native_unit_of_measurement == "mph"


# ---------------------------------------------------------------------------
# next scheduled charging start
# ---------------------------------------------------------------------------


def test_next_scheduled_charging_start():
    assert (
        sensor._next_scheduled_charging_start(SimpleNamespace(electric_status=None))
        is None
    )

    now = datetime.now(timezone.utc)
    soon = SimpleNamespace(
        next_occurrence=lambda ref: SimpleNamespace(start=now + timedelta(hours=1))
    )
    later = SimpleNamespace(
        next_occurrence=lambda ref: SimpleNamespace(start=now + timedelta(hours=5))
    )
    never = SimpleNamespace(next_occurrence=lambda ref: None)
    vehicle = SimpleNamespace(
        electric_status=SimpleNamespace(charging_schedules=[later, never, soon])
    )
    assert sensor._next_scheduled_charging_start(vehicle) == now + timedelta(hours=1)

    nothing = SimpleNamespace(
        electric_status=SimpleNamespace(charging_schedules=[never])
    )
    assert sensor._next_scheduled_charging_start(nothing) is None
