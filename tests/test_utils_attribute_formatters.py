"""Tests for the attribute formatters in utils."""

from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace

from custom_components.toyota.utils import (
    format_statistics_attributes,
    format_vin_sensor_attributes,
)


class _Model(SimpleNamespace):
    """Stand-in for a pydantic model that exposes ``model_dump``."""

    def model_dump(self) -> dict:
        return dict(vars(self))


def _vehicle_info(**overrides) -> SimpleNamespace:
    base = {
        "contract_id": "1234567890",
        "imei": "123",
        "katashiki_code": "K1",
        "asi_code": "A1",
        "brand": "T",
        "car_line_name": "Line",
        "car_model_year": "2024",
        "car_model_name": "Model",
        "color": "red",
        "generation": "2",
        "manufactured_date": date(2024, 1, 2),
        "date_of_first_use": date(2024, 3, 4),
        "transmission_type": "CVT",
        "fuel_type": "hybrid",
        "electrical_platform_code": "E1",
        "ev_vehicle": False,
        "features": _Model(a=True, b=False, c=True),
        "extended_capabilities": _Model(x=True, y=False),
        "remote_service_capabilities": _Model(r=False, s=True),
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _statistics(**overrides) -> SimpleNamespace:
    base = {
        "average_speed": 47.26,
        "countries": ["DE"],
        "duration": timedelta(hours=1),
        "hybrid_score": 0.0,
        "fuel_consumed": 3.14159,
        "average_fuel_consumed": 5.55555,
        "ev_distance": 12.34,
        "ev_duration": timedelta(minutes=10),
        "from_date": date(2024, 5, 1),
        "to_date": date(2024, 5, 31),
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def test_vin_attributes_full() -> None:
    attrs = format_vin_sensor_attributes(_vehicle_info())
    assert attrs["Contract_id"] == "*****67890"
    assert attrs["IMEI"] == "*****"
    assert attrs["Manufactured_date"] == "2024-01-02"
    assert attrs["Date_of_first_use"] == "2024-03-04"
    assert attrs["Features"] == {"a": True, "c": True}
    assert attrs["Extended_capabilities"] == {"x": True}
    assert attrs["Remote_service_capabilities"] == {"s": True}
    assert attrs["Fuel_type"] == "hybrid"
    assert len(attrs) == 19


def test_vin_attributes_missing_optional_parts() -> None:
    attrs = format_vin_sensor_attributes(
        _vehicle_info(
            brand=None,
            manufactured_date=None,
            date_of_first_use=None,
            features=None,
            extended_capabilities=None,
            remote_service_capabilities=None,
        )
    )
    assert attrs["Brand"] is None
    assert attrs["Manufactured_date"] is None
    assert attrs["Date_of_first_use"] is None
    assert attrs["Features"] is None
    assert attrs["Extended_capabilities"] is None
    assert attrs["Remote_service_capabilities"] is None


def test_statistics_attributes_hybrid() -> None:
    attrs = format_statistics_attributes(
        _statistics(), _vehicle_info(extended_capabilities=_Model(hybrid_pulse=True))
    )
    assert attrs == {
        "Average_speed": 47.3,
        "Countries": ["DE"],
        "Duration": "1:00:00",
        "Hybrid_score": 0.0,
        "Total_fuel_consumed": 3.142,
        "Average_fuel_consumed": 5.556,
        "EV_distance": 12.3,
        "EV_duration": "0:10:00",
        "From_date": "2024-05-01",
        "To_date": "2024-05-31",
    }


def test_statistics_attributes_no_fuel_no_ev() -> None:
    attrs = format_statistics_attributes(
        _statistics(), _vehicle_info(fuel_type=None, extended_capabilities=_Model())
    )
    assert "Total_fuel_consumed" not in attrs
    assert "EV_distance" not in attrs
    assert attrs["Hybrid_score"] == 0.0


def test_statistics_attributes_falsy_values_become_none() -> None:
    attrs = format_statistics_attributes(
        _statistics(
            average_speed=0,
            countries=None,
            duration=None,
            hybrid_score=None,
            fuel_consumed=0,
            average_fuel_consumed=None,
            ev_distance=0,
            ev_duration=None,
        ),
        _vehicle_info(
            extended_capabilities=_Model(econnect_vehicle_status_capable=True)
        ),
    )
    assert attrs["Average_speed"] is None
    assert attrs["Countries"] == []
    assert attrs["Duration"] is None
    assert attrs["Hybrid_score"] is None
    assert attrs["Total_fuel_consumed"] is None
    assert attrs["Average_fuel_consumed"] is None
    assert attrs["EV_distance"] is None
    assert attrs["EV_duration"] is None


def test_statistics_attributes_without_extended_capabilities() -> None:
    attrs = format_statistics_attributes(
        _statistics(), _vehicle_info(extended_capabilities=None)
    )
    assert "EV_distance" not in attrs
