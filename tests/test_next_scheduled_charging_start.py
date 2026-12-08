"""Tests for the next scheduled charging start sensor."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.components.sensor import SensorDeviceClass
from pytoyoda.models.endpoints.electric import ChargingSchedule

from custom_components.toyota.sensor import (
    NEXT_SCHEDULED_CHARGING_START_ENTITY_DESCRIPTION,
)

TIME_ZONE = ZoneInfo("Europe/Berlin")
NOW = datetime(2026, 11, 19, 10, 0, tzinfo=TIME_ZONE)


def _schedule(identifier, day, hour, minute, *, enabled=True):
    return ChargingSchedule.model_validate(
        {
            "id": identifier,
            "enabled": enabled,
            "type": "startOnly",
            "startTime": {"hour": hour, "minute": minute},
            "days": {day: 1},
        }
    )


def _value(schedules):
    vehicle = SimpleNamespace(
        electric_status=SimpleNamespace(charging_schedules=schedules)
    )
    with patch("custom_components.toyota.sensor.dt_util.now", return_value=NOW):
        return NEXT_SCHEDULED_CHARGING_START_ENTITY_DESCRIPTION.value_fn(vehicle)


def test_sensor_uses_earliest_enabled_schedule_and_home_timezone():
    schedules = [
        _schedule(1, "fri", 8, 30),
        _schedule(2, "thu", 11, 0),
        _schedule(3, "thu", 10, 30, enabled=False),
    ]

    assert _value(schedules) == datetime(2026, 11, 19, 11, 0, tzinfo=TIME_ZONE)
    assert (
        NEXT_SCHEDULED_CHARGING_START_ENTITY_DESCRIPTION.device_class
        == SensorDeviceClass.TIMESTAMP
    )


def test_sensor_rolls_past_start_to_next_week():
    assert _value([_schedule(1, "thu", 9, 0)]) == datetime(
        2026, 11, 26, 9, 0, tzinfo=TIME_ZONE
    )


@pytest.mark.parametrize("schedules", [None, [], [_schedule(1, "thu", 11, 0, enabled=False)]])
def test_sensor_unknown_when_no_enabled_schedule(schedules):
    assert _value(schedules) is None


def test_sensor_unknown_without_electric_status():
    vehicle = SimpleNamespace(electric_status=None)
    assert NEXT_SCHEDULED_CHARGING_START_ENTITY_DESCRIPTION.value_fn(vehicle) is None
