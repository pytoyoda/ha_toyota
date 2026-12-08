"""Tests for the small pure helpers in utils."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest

from custom_components.toyota import utils


def test_td_to_hoursminutes():
    assert utils.td_to_hoursminutes(None) is None
    assert utils.td_to_hoursminutes(timedelta(hours=2, minutes=5)) == "2:5"


def test_round_number():
    assert utils.round_number(None) is None
    assert utils.round_number(1.26, 1) == 1.3


def test_mask_string():
    assert utils.mask_string(None) is None
    assert utils.mask_string("") == ""
    assert utils.mask_string("abc") == "*****"
    assert utils.mask_string("1234567890") == "*****67890"


def test_charging_status_key():
    assert utils.charging_status_key("chargeComplete") == "charge_complete"
    assert utils.charging_status_key("charging") == "charging"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (True, "<non-status True>"),
        (7, utils.REMOTE_DISPLAY_NAMES[7]),
        (12345, "<unknown 12345>"),
        ("7", utils.REMOTE_DISPLAY_NAMES[7]),
        ("12345", "<unknown 12345>"),
        ("ACTIVATED", "ACTIVATED"),
        (None, "<missing>"),
        (1.5, "<non-status, see raw>"),
    ],
)
def test_decode_remote_display(value, expected):
    assert utils.decode_remote_display(value) == expected


def _vehicle(features=None, caps=None):
    info = SimpleNamespace(features=features, extended_capabilities=caps)
    return SimpleNamespace(_vehicle_info=info)


def test_vehicle_has_climate_capability():
    assert utils.vehicle_has_climate_capability(
        _vehicle(SimpleNamespace(climate_start_engine=True))
    )
    assert utils.vehicle_has_climate_capability(
        _vehicle(None, SimpleNamespace(econnect_climate_capable=True))
    )
    assert not utils.vehicle_has_climate_capability(
        _vehicle(None, SimpleNamespace(climate_capable=False))
    )
    assert not utils.vehicle_has_climate_capability(SimpleNamespace())


def test_vehicle_denies_extended_capability():
    assert utils.vehicle_denies_extended_capability(
        _vehicle(None, SimpleNamespace(flag=False)), "flag"
    )
    assert not utils.vehicle_denies_extended_capability(
        _vehicle(None, SimpleNamespace(flag=True)), "flag"
    )
    assert not utils.vehicle_denies_extended_capability(
        _vehicle(None, SimpleNamespace()), "flag"
    )
    assert not utils.vehicle_denies_extended_capability(SimpleNamespace(), "flag")


@pytest.mark.parametrize(
    ("ext", "features", "expected"),
    [
        (
            dict(climate_capable=True, climate_temperature_control_full=True),
            None,
            "FULL_CLIMATE",
        ),
        (dict(climate_capable=True), None, "CLIMATE_NO_TEMP"),
        (dict(remote_engine_start_stop=True), None, "ENGINE_PREHEAT"),
        (dict(econnect_climate_capable=True), None, "ECONNECT"),
        ({}, SimpleNamespace(climate_start_engine=True), "LEGACY_FLAG"),
        ({}, None, "NO_CLIMATE"),
    ],
)
def test_predict_climate_class(ext, features, expected):
    assert utils.predict_climate_class(features, SimpleNamespace(**ext))[0] == expected
