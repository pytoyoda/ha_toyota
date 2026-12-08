"""Tests for the sensor platform helpers and entity classes."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from pytest_homeassistant.common import MockConfigEntry

from custom_components.toyota import sensor
from custom_components.toyota.const import DOMAIN

VIN = "SB1TESTVIN00000001"


def _vehicle(**overrides) -> SimpleNamespace:
    base = {
        "vin": VIN,
        "alias": "Car",
        "type": "fuel_engine",
        "_vehicle_info": SimpleNamespace(brand="T", car_model_name="Model"),
        "electric_status": None,
        "service_history": None,
        "notifications": None,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _coordinator(hass, vehicle, statistics=None):
    entry = MockConfigEntry(domain=DOMAIN, entry_id="entry-id")
    entry.add_to_hass(hass)
    coordinator = DataUpdateCoordinator(hass, Mock(), config_entry=entry, name="test")
    coordinator.data = [
        {
            "data": vehicle,
            "statistics": statistics,
            "metric_values": True,
            "last_successful_fetch": datetime(2026, 1, 1, tzinfo=timezone.utc),
        }
    ]
    return coordinator


def _entity(hass, cls, description, vehicle, statistics=None, **kwargs):
    entity = cls(
        coordinator=_coordinator(hass, vehicle, statistics),
        entry_id="entry-id",
        vehicle_index=0,
        description=description,
        **kwargs,
    )
    entity.hass = hass
    return entity


# ---------------------------------------------------------------------------
# capability helpers
# ---------------------------------------------------------------------------


def test_get_vehicle_capability_falls_back_on_errors():
    class _Broken:
        @property
        def _vehicle_info(self):
            raise RuntimeError("boom")

    assert sensor.get_vehicle_capability(_Broken(), "telemetry_capable") is False
    assert sensor.get_vehicle_capability(_Broken(), "telemetry_capable", True) is True


def test_capability_checks_use_extended_capabilities():
    info = SimpleNamespace(
        extended_capabilities=SimpleNamespace(
            telemetry_capable=True,
            fuel_level_available=False,
            fuel_range_available=True,
            econnect_vehicle_status_capable=True,
        ),
        features=SimpleNamespace(service_history=True),
    )
    vehicle = _vehicle(_vehicle_info=info, type="plug_in_hybrid")
    assert sensor._has_odometer(vehicle)
    assert sensor._has_fuel_level(vehicle)
    assert sensor._has_fuel_range(vehicle)
    assert sensor._has_electric_status(vehicle)
    assert sensor._is_plug_in_hybrid(vehicle)
    assert sensor._has_total_range(vehicle)
    assert sensor._has_service_history(vehicle)
    assert not sensor._has_fuel_level(_vehicle(_vehicle_info=info, type="electric"))


# ---------------------------------------------------------------------------
# charging schedules
# ---------------------------------------------------------------------------


def _schedule(end_time=time(6, 30)):
    return SimpleNamespace(
        id=1,
        enabled=True,
        type="CHARGE",
        start_time=time(22, 5),
        end_time=end_time,
        days=SimpleNamespace(mon=1, tue=0, sun=1),
    )


def test_charging_schedules_without_electric_status():
    vehicle = _vehicle()
    assert sensor._charging_schedules(vehicle) is None
    assert sensor._charging_schedule_attributes(vehicle) is None


def test_charging_schedule_attributes_format_times_and_days():
    vehicle = _vehicle(
        electric_status=SimpleNamespace(
            charging_schedules=[_schedule(), _schedule(end_time=None)]
        )
    )
    attrs = sensor._charging_schedule_attributes(vehicle)
    first, second = attrs["schedules"]
    assert first["start_time"] == "22:05"
    assert first["end_time"] == "06:30"
    assert first["days"] == ["mon", "sun"]
    assert second["end_time"] is None
    assert sensor.CHARGING_SCHEDULES_ENTITY_DESCRIPTION.value_fn(vehicle) == 2
    assert sensor.CHARGING_SCHEDULES_ENTITY_DESCRIPTION.value_fn(_vehicle()) is None


# ---------------------------------------------------------------------------
# service history
# ---------------------------------------------------------------------------


def _record(service_date, category="A"):
    return SimpleNamespace(
        service_date=service_date,
        service_category=category,
        odometer=1000,
        service_provider="Garage",
        customer_created_record=False,
    )


def test_latest_service_tolerates_missing_history_and_null_fields():
    assert sensor._latest_service(_vehicle()) is None
    assert sensor._last_service_state(_vehicle()) is None
    assert sensor._last_service_attributes(_vehicle()) is None

    newest = _record(date(2026, 3, 1), "B")
    vehicle = _vehicle(
        service_history=[_record(date(2025, 1, 1)), newest, _record(None, None)]
    )
    assert sensor._latest_service(vehicle) is newest
    assert sensor._last_service_state(vehicle) == date(2026, 3, 1)
    attrs = sensor._last_service_attributes(vehicle)
    assert attrs["service_count"] == 3
    assert attrs["service_category"] == "B"


# ---------------------------------------------------------------------------
# notifications
# ---------------------------------------------------------------------------


def _notification(stamp, message="Hello", read=None, is_read=False):
    return SimpleNamespace(
        date=stamp,
        category="cat",
        type="type",
        message=message,
        read=read,
        _data=SimpleNamespace(is_read=is_read),
    )


def test_notifications_unavailable_and_type_error():
    class _Raising:
        vin = VIN

        @property
        def notifications(self):
            raise TypeError("null payload")

    assert sensor._vehicle_notifications(_Raising()) is None
    assert sensor._notification_attributes(_Raising()) is None
    assert sensor._notification_count(_Raising()) is None
    assert sensor._notification_count(_vehicle(notifications=[])) == 0


def test_notification_attributes_sort_mask_and_limit():
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    notifications = [
        _notification(base + timedelta(days=i), message=f"n{i} {VIN}") for i in range(7)
    ]
    notifications.append(_notification("not-a-datetime", read=base))
    notifications.append(_notification(base, message=None, is_read=True))
    attrs = sensor._notification_attributes(_vehicle(notifications=notifications))
    latest = attrs["latest"]
    assert len(latest) == sensor.NOTIFICATION_ATTRIBUTE_LIMIT
    assert latest[0]["message"].startswith("n6 *")
    assert VIN not in latest[0]["message"]
    assert sensor._mask_vin_in_message(None, VIN) is None
    assert sensor._mask_vin_in_message("plain", None) == "plain"

    rest = sensor._notification_attributes(
        _vehicle(
            notifications=[
                _notification("string-date", read=base),
                _notification(base, is_read=True),
            ]
        )
    )["latest"]
    assert [n["read"] for n in rest] == [True, True]


# ---------------------------------------------------------------------------
# entity classes
# ---------------------------------------------------------------------------


def test_toyota_sensor_reads_value_and_attributes(hass):
    description = sensor.ToyotaSensorEntityDescription(
        key="demo",
        value_fn=lambda vehicle: vehicle.alias,
        attributes_fn=lambda vehicle: {"vin": vehicle.vin},
    )
    entity = _entity(
        hass,
        sensor.ToyotaSensor,
        description,
        _vehicle(),
        native_unit="km",
        suggested_unit="km",
    )
    assert entity.native_value == "Car"
    assert entity.extra_state_attributes == {"vin": VIN}


def test_coordinator_state_sensor_edge_cases(hass):
    description = sensor.LAST_SUCCESSFUL_FETCH_ENTITY_DESCRIPTION
    entity = _entity(hass, sensor.ToyotaCoordinatorStateSensor, description, _vehicle())
    assert entity.available is True
    assert entity.native_value is None  # no per-VIN dict on the coordinator

    entity.coordinator._diag_last_fetch_per_vin = {VIN: "2026-01-01"}
    assert entity.native_value == "2026-01-01"

    entity.coordinator._diag_last_fetch_per_vin = {}
    assert entity.native_value is None

    entity._vin = None
    entity.vehicle = _vehicle(vin=None)
    assert entity.native_value is None

    unknown = _entity(
        hass,
        sensor.ToyotaCoordinatorStateSensor,
        SimpleNamespace(key="unknown_key", translation_key=None, name=None),
        _vehicle(),
    )
    assert unknown.native_value is None


def _summary(distance):
    return SimpleNamespace(
        distance=distance,
        average_speed=40.0,
        countries=[],
        duration=None,
        hybrid_score=None,
        fuel_consumed=None,
        average_fuel_consumed=None,
        ev_distance=None,
        ev_duration=None,
        from_date=date(2026, 1, 1),
        to_date=date(2026, 1, 31),
    )


def test_statistics_sensor_value_and_attributes(hass):
    description = sensor.STATISTICS_ENTITY_DESCRIPTIONS_DAILY
    vehicle = _vehicle(
        _vehicle_info=SimpleNamespace(
            brand="T",
            car_model_name="Model",
            fuel_type=None,
            extended_capabilities=None,
        )
    )
    stats = {"day": _summary(12.345), "week": None, "month": None, "year": None}
    entity = _entity(
        hass,
        sensor.ToyotaStatisticsSensor,
        description,
        vehicle,
        stats,
        native_unit="km",
        suggested_unit="km",
    )
    assert entity.native_value == 12.3
    assert entity.extra_state_attributes["From_date"] == "2026-01-01"

    entity.period = "week"
    assert entity.native_value is None
    assert entity.extra_state_attributes is None

    entity.statistics = None
    assert entity.native_value is None
    assert entity.extra_state_attributes is None


def test_recent_trips_sensor(hass):
    entity = _entity(
        hass,
        sensor.ToyotaRecentTripsSensor,
        sensor.RECENT_TRIPS_ENTITY_DESCRIPTION,
        _vehicle(),
    )
    assert entity.available is False
    assert entity.native_value is None
    assert entity.extra_state_attributes is None

    trips = [
        {
            "id": "t1",
            "start_ts": "2026-01-01T10:00:00Z",
            "stats": {"distance_m": 1500},
            "route": [1, 2, 3],
        },
        {"id": "t2", "stats": None, "route": None},
    ]
    cache = SimpleNamespace(get=lambda vin: trips if vin == VIN else [])
    hass.data.setdefault(DOMAIN, {})["entry-id_trips_manager"] = SimpleNamespace(
        cache=cache
    )
    assert entity.available is True
    assert entity.native_value == 2
    attrs = entity.extra_state_attributes
    assert attrs["last_trip_label"] == "2026-01-01T10:00:00Z (1.50 km)"
    assert attrs["trips"][0]["route_point_count"] == 3
    assert "route" not in attrs["trips"][0]

    trips[0]["stats"] = {}
    trips[0].pop("start_ts")
    assert entity.extra_state_attributes["last_trip_label"] == "? (?)"

    trips.clear()
    assert entity.extra_state_attributes["last_trip_label"] is None

    entity._vin = None
    entity.vehicle = _vehicle(vin=None)
    assert entity.native_value is None
    assert entity.extra_state_attributes is None

    entity.coordinator.last_update_success = False
    assert entity.available is False


def test_strip_route_without_route_key():
    assert sensor._strip_route({"id": "x"}) == {"id": "x", "route_point_count": 0}


@pytest.mark.asyncio
async def test_async_setup_entry_creates_entities_per_vehicle(hass):
    info = SimpleNamespace(
        brand="T",
        car_model_name="Model",
        extended_capabilities=SimpleNamespace(
            telemetry_capable=True,
            fuel_level_available=True,
            fuel_range_available=True,
            econnect_vehicle_status_capable=False,
        ),
        features=SimpleNamespace(service_history=True),
    )
    vehicle = _vehicle(_vehicle_info=info)
    coordinator = _coordinator(hass, vehicle)
    hass.data.setdefault(DOMAIN, {})["entry-id"] = coordinator
    added: list = []

    await sensor.async_setup_entry(
        hass, SimpleNamespace(entry_id="entry-id"), added.extend
    )

    keys = {entity.entity_description.key for entity in added}
    assert {"vin", "odometer", "fuel_level", "recent_trips", "notifications"} <= keys
    assert {"current_day_statistics", "last_successful_fetch"} <= keys
    assert "battery_level" not in keys
    assert len(keys) == len(added)
