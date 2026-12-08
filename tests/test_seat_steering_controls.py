"""Tests for the seat-heater / steering-wheel-heater controls (issue #54).

Covers the shared ``async_apply_climate_settings`` helper (including the
``_onoff`` bool<->wire-string bug it fixes), the seat-heater select entities,
and the steering-wheel-heater switch entity.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import yaml
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from pytest_homeassistant.common import MockConfigEntry
from pytoyoda.models.climate import ClimateSettings
from pytoyoda.models.endpoints.climate import (
    ClimateSettingsResponseModel,
    RemoteClimateControlResponseModel,
)

from custom_components.toyota.climate import (
    _onoff,
    _seat_write_value,
    async_apply_climate_settings,
)
from custom_components.toyota.const import DOMAIN
from custom_components.toyota.select import (
    SEAT_HEATER_OPTIONS,
    ToyotaSeatHeaterSelect,
)
from custom_components.toyota.select import (
    async_setup_entry as select_async_setup_entry,
)
from custom_components.toyota.switch import (
    STEERING_HEATER_DESCRIPTION,
    ToyotaSteeringHeaterSwitch,
)
from custom_components.toyota.switch import (
    async_setup_entry as switch_async_setup_entry,
)


def _climate_settings(
    *,
    front_defroster: str | None = "off",
    rear_defogger: str | None = "off",
    steering_heater: str | None = "off",
    driver_seat: str | None = "off",
    passenger_seat: str | None = "off",
    rear_driver_seat: str | None = None,
    rear_passenger_seat: str | None = None,
    temperature: float | None = 22,
) -> ClimateSettingsResponseModel:
    """Build a real climate-settings response, exercising pytoyoda's own models."""
    return ClimateSettingsResponseModel.model_validate(
        {
            "payload": {
                "duration": 15,
                "temperature": (
                    {"unit": "C", "value": temperature}
                    if temperature is not None
                    else None
                ),
                "heatingOptions": {
                    "frontDefroster": front_defroster,
                    "rearDefogger": rear_defogger,
                    "steeringHeater": steering_heater,
                },
                "seatOptions": {
                    "driverSeat": driver_seat,
                    "passengerSeat": passenger_seat,
                    "rearDriverSeat": rear_driver_seat,
                    "rearPassengerSeat": rear_passenger_seat,
                },
            }
        }
    )


def _ok_response() -> RemoteClimateControlResponseModel:
    return RemoteClimateControlResponseModel.model_validate(
        {"payload": {"appRequestNo": "1", "returnCode": "000000"}}
    )


def _rejected_response() -> RemoteClimateControlResponseModel:
    return RemoteClimateControlResponseModel.model_validate(
        {"payload": {"appRequestNo": "1", "returnCode": "118003"}}
    )


class _Vehicle:
    """Minimal vehicle shaped like pytoyoda's public climate interfaces."""

    def __init__(
        self,
        *,
        capabilities: dict[str, bool] | None = None,
        equipment: dict[str, bool] | None = None,
        climate_settings: ClimateSettingsResponseModel | None = None,
        set_climate_response: RemoteClimateControlResponseModel | None = None,
    ) -> None:
        capabilities = capabilities or {}
        self.vin = "JTDBR32E720000001"
        self.alias = "Test car"
        self._vehicle_info = SimpleNamespace(
            brand="T",
            car_model_name="Test",
            features=SimpleNamespace(
                climate_start_engine=capabilities.get("features", False)
            ),
            extended_capabilities=SimpleNamespace(
                climate_capable=capabilities.get("climate_capable", False),
                econnect_climate_capable=capabilities.get(
                    "econnect_climate_capable", False
                ),
                remote_engine_start_stop=capabilities.get(
                    "remote_engine_start_stop", False
                ),
                **(equipment or {}),
            ),
        )
        self._endpoint_data: dict[str, object] = {}
        if climate_settings is not None:
            self._endpoint_data["climate_settings"] = climate_settings
        self.set_climate = AsyncMock(
            return_value=set_climate_response or _ok_response()
        )

    @property
    def climate_settings(self) -> ClimateSettings | None:
        raw = self._endpoint_data.get("climate_settings")
        return ClimateSettings(raw) if raw is not None else None


# --- _onoff -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"), [(True, "on"), (False, "off"), (None, None)]
)
def test_onoff_converts_tristate_bool_to_wire_string(
    value: bool | None, expected: str | None
) -> None:
    """The read side hands back bool | None; the write side needs the string."""
    assert _onoff(value=value) == expected


# --- _seat_write_value --------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("off", "off"),
        ("low", "heater"),
        ("medium", "heater"),
        ("high", "heater"),
        ("heater", "heater"),
        ("ventilation", "ventilation"),
        ("bogus", None),
    ],
)
def test_seat_write_value_maps_read_levels_to_write_modes(
    value: str | None, expected: str | None
) -> None:
    """Read levels translate to the wire modes; unknown values are omitted."""
    assert _seat_write_value(value) == expected


# --- async_apply_climate_settings --------------------------------------------


@pytest.mark.asyncio
async def test_apply_settings_preserves_steering_heater_when_only_seat_changes() -> (
    None
):
    """Regression test: echoing a bool read must not drop the field to None.

    Before the fix, ``HeatingOptions.steering_heater`` (bool) was passed
    straight into ``HeatingOptionsModel`` (which expects "on"/"off"),
    silently coercing to None and vanishing from the outgoing request
    (``model_dump(exclude_none=True)``).
    """
    vehicle = _Vehicle(
        climate_settings=_climate_settings(
            steering_heater="on", driver_seat="off"
        )
    )

    await async_apply_climate_settings(
        vehicle, seat_overrides={"driver_seat": "medium"}
    )

    request = vehicle.set_climate.call_args.args[0]
    assert request.heating_options.steering_heater == "on"
    assert request.seat_options.driver_seat == "heater"
    # Unrelated seats are echoed unchanged.
    assert request.seat_options.passenger_seat == "off"
    assert request.command == "start"
    assert request.save_settings is True


@pytest.mark.asyncio
async def test_apply_settings_overrides_steering_heater_explicitly() -> None:
    """An explicit steering_heater kwarg wins over the echoed read value."""
    vehicle = _Vehicle(climate_settings=_climate_settings(steering_heater="off"))

    await async_apply_climate_settings(vehicle, steering_heater="on")

    request = vehicle.set_climate.call_args.args[0]
    assert request.heating_options.steering_heater == "on"


@pytest.mark.asyncio
async def test_apply_settings_echoes_read_seat_level_as_write_mode() -> None:
    """Regression test: a seat read as a level must be echoed as a mode.

    Before the fix, every seat value was sent verbatim, so a car whose read
    reports a level (``medium`` here) 400ed the whole climate start.
    """
    vehicle = _Vehicle(
        climate_settings=_climate_settings(driver_seat="off", passenger_seat="medium")
    )

    await async_apply_climate_settings(vehicle, seat_overrides={"driver_seat": "low"})

    request = vehicle.set_climate.call_args.args[0]
    assert request.seat_options.driver_seat == "heater"
    assert request.seat_options.passenger_seat == "heater"


@pytest.mark.asyncio
async def test_apply_settings_sends_ventilation_and_heater_modes_verbatim() -> None:
    """Ventilation/heater overrides reach the wire unchanged, mixed per seat."""
    vehicle = _Vehicle(
        climate_settings=_climate_settings(driver_seat="off", passenger_seat="off")
    )

    await async_apply_climate_settings(
        vehicle,
        seat_overrides={"driver_seat": "ventilation", "passenger_seat": "heater"},
    )

    request = vehicle.set_climate.call_args.args[0]
    assert request.seat_options.driver_seat == "ventilation"
    assert request.seat_options.passenger_seat == "heater"


def test_start_climate_service_offers_seat_modes() -> None:
    """The service UI selectors expose the API's seat modes plus legacy levels."""
    services = yaml.safe_load(
        (
            Path(__file__).parent.parent / "custom_components/toyota/services.yaml"
        ).read_text()
    )
    fields = services["start_climate"]["fields"]
    for field in (
        "seat_heater_driver",
        "seat_heater_passenger",
        "seat_heater_rear_driver",
        "seat_heater_rear_passenger",
    ):
        options = fields[field]["selector"]["select"]["options"]
        assert {"off", "heater", "ventilation", "low", "medium", "high"} <= set(
            options
        ), field


@pytest.mark.asyncio
async def test_apply_settings_raises_on_rejection() -> None:
    """A rejected command must surface as a HomeAssistantError, not silently fail."""
    vehicle = _Vehicle(
        climate_settings=_climate_settings(),
        set_climate_response=_rejected_response(),
    )

    with pytest.raises(HomeAssistantError):
        await async_apply_climate_settings(vehicle, steering_heater="on")


# --- select.py (seat-heater level) --------------------------------------------


def _coordinator_with(
    hass, vehicle: _Vehicle
) -> tuple[MockConfigEntry, DataUpdateCoordinator]:
    entry = MockConfigEntry(domain=DOMAIN, entry_id="entry-id")
    entry.add_to_hass(hass)
    coordinator = DataUpdateCoordinator(
        hass, Mock(), config_entry=entry, name="test"
    )
    coordinator.data = [
        {"data": vehicle, "statistics": None, "metric_values": True}
    ]
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    return entry, coordinator


@pytest.mark.asyncio
async def test_select_setup_only_adds_seats_present_on_the_vehicle(hass) -> None:
    """A vehicle reporting only two seat heaters must not get four entities."""
    vehicle = _Vehicle(
        capabilities={"features": True},
        climate_settings=_climate_settings(
            driver_seat="off",
            passenger_seat="low",
            rear_driver_seat=None,
            rear_passenger_seat=None,
        ),
    )
    entry, _coord = _coordinator_with(hass, vehicle)
    entities: list[ToyotaSeatHeaterSelect] = []

    await select_async_setup_entry(
        hass,
        entry,
        entities.extend,
    )

    assert {e._seat_field for e in entities} == {"driver_seat", "passenger_seat"}


@pytest.mark.asyncio
async def test_select_setup_skips_vehicle_without_climate_capability(hass) -> None:
    """An incapable vehicle must not get seat-heater controls at all."""
    vehicle = _Vehicle(
        climate_settings=_climate_settings(driver_seat="off"),
    )
    entry, _coord = _coordinator_with(hass, vehicle)
    entities: list[ToyotaSeatHeaterSelect] = []

    await select_async_setup_entry(hass, entry, entities.extend)

    assert entities == []


@pytest.mark.asyncio
async def test_select_setup_skips_seats_not_remotely_heatable(hass) -> None:
    """Seats echoed as "off" but flagged not remotely heatable get no entity."""
    vehicle = _Vehicle(
        capabilities={"features": True},
        equipment={
            "front_driver_seat_heater": True,
            "front_passenger_seat_heater": False,
            "rear_driver_seat_heater": False,
            "rear_passenger_seat_heater": False,
        },
        climate_settings=_climate_settings(
            driver_seat="off",
            passenger_seat="off",
            rear_driver_seat="off",
            rear_passenger_seat="off",
        ),
    )
    entry, _coord = _coordinator_with(hass, vehicle)
    entities: list[ToyotaSeatHeaterSelect] = []

    await select_async_setup_entry(hass, entry, entities.extend)

    assert [e._seat_field for e in entities] == ["driver_seat"]


@pytest.mark.asyncio
async def test_select_setup_keeps_seats_when_the_flag_is_not_reported(hass) -> None:
    """Without the equipment flags, presence in the settings still decides."""
    vehicle = _Vehicle(
        capabilities={"features": True},
        climate_settings=_climate_settings(
            rear_driver_seat="off", rear_passenger_seat="off"
        ),
    )
    entry, _coord = _coordinator_with(hass, vehicle)
    entities: list[ToyotaSeatHeaterSelect] = []

    await select_async_setup_entry(hass, entry, entities.extend)

    assert len(entities) == 4


def _select_entity(hass, vehicle: _Vehicle, seat_field: str) -> ToyotaSeatHeaterSelect:
    from homeassistant.components.select import SelectEntityDescription

    _entry, coordinator = _coordinator_with(hass, vehicle)
    entity = ToyotaSeatHeaterSelect(
        coordinator=coordinator,
        entry_id="entry-id",
        vehicle_index=0,
        description=SelectEntityDescription(key=seat_field, name=seat_field),
        seat_field=seat_field,
    )
    entity.hass = hass
    entity.async_write_ha_state = Mock()
    return entity


def test_select_current_option_reflects_the_read_value(hass) -> None:
    """With no pending write, the select must reflect the live read."""
    vehicle = _Vehicle(climate_settings=_climate_settings(driver_seat="medium"))
    entity = _select_entity(hass, vehicle, "driver_seat")
    assert entity.current_option == "medium"


def test_select_options_are_the_backend_levels_and_ventilation(hass) -> None:
    """The select must expose the heater levels plus ``ventilation``."""
    vehicle = _Vehicle(climate_settings=_climate_settings())
    entity = _select_entity(hass, vehicle, "driver_seat")
    assert entity.options == list(SEAT_HEATER_OPTIONS)
    assert "ventilation" in entity.options


def test_select_current_option_reflects_a_ventilation_read(hass) -> None:
    """A seat the car reports as ventilated must not read as unknown."""
    vehicle = _Vehicle(climate_settings=_climate_settings(driver_seat="ventilation"))
    entity = _select_entity(hass, vehicle, "driver_seat")
    assert entity.current_option == "ventilation"


@pytest.mark.asyncio
async def test_select_sends_heater_mode_for_a_non_off_level(hass) -> None:
    """Regression test: a level selection must go out as the ``heater`` mode."""
    vehicle = _Vehicle(climate_settings=_climate_settings(driver_seat="off"))
    entity = _select_entity(hass, vehicle, "driver_seat")

    await entity.async_select_option("high")

    request = vehicle.set_climate.call_args.args[0]
    assert request.seat_options.driver_seat == "heater"


@pytest.mark.asyncio
async def test_select_sends_ventilation_mode_verbatim(hass) -> None:
    """Selecting ``ventilation`` must go out as the ``ventilation`` mode."""
    vehicle = _Vehicle(climate_settings=_climate_settings(driver_seat="off"))
    entity = _select_entity(hass, vehicle, "driver_seat")

    await entity.async_select_option("ventilation")

    request = vehicle.set_climate.call_args.args[0]
    assert request.seat_options.driver_seat == "ventilation"


@pytest.mark.asyncio
async def test_select_off_sends_off_mode(hass) -> None:
    """Selecting ``off`` must still go out as the ``off`` mode."""
    vehicle = _Vehicle(climate_settings=_climate_settings(driver_seat="high"))
    entity = _select_entity(hass, vehicle, "driver_seat")

    await entity.async_select_option("off")

    request = vehicle.set_climate.call_args.args[0]
    assert request.seat_options.driver_seat == "off"


@pytest.mark.asyncio
async def test_select_pending_clears_on_a_different_non_off_read(hass) -> None:
    """Any non-off read confirms a non-off request; the car picks the level."""
    vehicle = _Vehicle(climate_settings=_climate_settings(driver_seat="off"))
    entity = _select_entity(hass, vehicle, "driver_seat")

    await entity.async_select_option("low")
    assert entity._pending_option == "low"

    # The car reports a different level than requested (the write only said
    # "heater"), so the pending override must still clear.
    vehicle._endpoint_data["climate_settings"] = _climate_settings(driver_seat="high")
    entity.async_write_ha_state.reset_mock()
    entity._handle_coordinator_update()

    assert entity._pending_option is None
    assert entity.current_option == "high"
    # ``super()`` writes once while the pending value still masks the read; a
    # second write must follow clearing it, so the confirmed level is
    # published immediately rather than one coordinator cycle late.
    assert entity.async_write_ha_state.call_count == 2


@pytest.mark.asyncio
async def test_select_pending_survives_an_absent_read(hass) -> None:
    """A None read must never clear the optimistic selection."""
    vehicle = _Vehicle(climate_settings=_climate_settings(driver_seat="off"))
    entity = _select_entity(hass, vehicle, "driver_seat")

    await entity.async_select_option("high")

    vehicle._endpoint_data["climate_settings"] = _climate_settings(
        driver_seat=None, passenger_seat=None
    )
    entity._handle_coordinator_update()

    assert entity._pending_option == "high"
    assert entity.current_option == "high"


@pytest.mark.asyncio
async def test_select_option_is_optimistic_then_confirmed(hass) -> None:
    """Picking a level shows immediately and survives a stale coordinator poll."""
    vehicle = _Vehicle(climate_settings=_climate_settings(driver_seat="off"))
    entity = _select_entity(hass, vehicle, "driver_seat")

    await entity.async_select_option("high")
    assert entity.current_option == "high"

    # A coordinator update that hasn't caught up yet must not revert it.
    entity._handle_coordinator_update()
    assert entity.current_option == "high"

    # Once the backend read catches up, the pending override clears.
    vehicle._endpoint_data["climate_settings"] = _climate_settings(driver_seat="high")
    entity._handle_coordinator_update()
    assert entity.current_option == "high"
    assert entity._pending_option is None


@pytest.mark.asyncio
async def test_select_option_rejection_reverts_and_raises(hass) -> None:
    """A rejected command must not leave the tile showing the failed value."""
    vehicle = _Vehicle(
        climate_settings=_climate_settings(driver_seat="off"),
        set_climate_response=_rejected_response(),
    )
    entity = _select_entity(hass, vehicle, "driver_seat")

    with pytest.raises(HomeAssistantError):
        await entity.async_select_option("high")

    assert entity.current_option == "off"


# --- switch.py (steering-wheel heater) ---------------------------------------


@pytest.mark.asyncio
async def test_switch_setup_adds_entity_only_when_steering_heater_present(
    hass,
) -> None:
    """A vehicle without steering-heater data must not get the switch."""
    vehicle = _Vehicle(
        capabilities={"features": True},
        climate_settings=_climate_settings(steering_heater=None),
    )
    entry, _coord = _coordinator_with(hass, vehicle)
    entities: list[ToyotaSteeringHeaterSwitch] = []

    await switch_async_setup_entry(hass, entry, entities.extend)

    assert entities == []


@pytest.mark.asyncio
async def test_switch_setup_adds_entity_when_capable_and_present(hass) -> None:
    """A capable vehicle reporting a steering-heater state gets the switch."""
    vehicle = _Vehicle(
        capabilities={"features": True},
        climate_settings=_climate_settings(steering_heater="off"),
    )
    entry, _coord = _coordinator_with(hass, vehicle)
    entities: list[ToyotaSteeringHeaterSwitch] = []

    await switch_async_setup_entry(hass, entry, entities.extend)

    assert len(entities) == 1
    assert entities[0].entity_description == STEERING_HEATER_DESCRIPTION


@pytest.mark.asyncio
async def test_switch_setup_skips_steering_heater_not_remotely_controllable(
    hass,
) -> None:
    """steering_heater=False wins over an "off" echoed in the settings (#501)."""
    vehicle = _Vehicle(
        capabilities={"features": True},
        equipment={"steering_heater": False},
        climate_settings=_climate_settings(steering_heater="off"),
    )
    entry, _coord = _coordinator_with(hass, vehicle)
    entities: list[ToyotaSteeringHeaterSwitch] = []

    await switch_async_setup_entry(hass, entry, entities.extend)

    assert entities == []


def _switch_entity(hass, vehicle: _Vehicle) -> ToyotaSteeringHeaterSwitch:
    _entry, coordinator = _coordinator_with(hass, vehicle)
    entity = ToyotaSteeringHeaterSwitch(
        coordinator=coordinator,
        entry_id="entry-id",
        vehicle_index=0,
        description=STEERING_HEATER_DESCRIPTION,
    )
    entity.hass = hass
    entity.async_write_ha_state = Mock()
    return entity


def test_switch_is_on_reflects_the_read_value(hass) -> None:
    """With no pending write, is_on must reflect the live read."""
    vehicle = _Vehicle(climate_settings=_climate_settings(steering_heater="on"))
    entity = _switch_entity(hass, vehicle)
    assert entity.is_on is True


@pytest.mark.asyncio
async def test_switch_turn_on_is_optimistic_then_confirmed(hass) -> None:
    """Turning it on shows immediately and survives a stale coordinator poll."""
    vehicle = _Vehicle(climate_settings=_climate_settings(steering_heater="off"))
    entity = _switch_entity(hass, vehicle)

    await entity.async_turn_on()
    assert entity.is_on is True

    entity._handle_coordinator_update()
    assert entity.is_on is True

    vehicle._endpoint_data["climate_settings"] = _climate_settings(
        steering_heater="on"
    )
    entity._handle_coordinator_update()
    assert entity.is_on is True
    assert entity._pending_state is None


@pytest.mark.asyncio
async def test_switch_turn_on_rejection_reverts_and_raises(hass) -> None:
    """A rejected command must not leave the switch showing the failed state."""
    vehicle = _Vehicle(
        climate_settings=_climate_settings(steering_heater="off"),
        set_climate_response=_rejected_response(),
    )
    entity = _switch_entity(hass, vehicle)

    with pytest.raises(HomeAssistantError):
        await entity.async_turn_on()

    assert entity.is_on is False


@pytest.mark.asyncio
async def test_switch_sends_the_correct_wire_value(hass) -> None:
    """turn_on/turn_off must send "on"/"off" strings, not Python bools."""
    vehicle = _Vehicle(climate_settings=_climate_settings(steering_heater="off"))
    entity = _switch_entity(hass, vehicle)

    await entity.async_turn_on()
    request = vehicle.set_climate.call_args.args[0]
    assert request.heating_options.steering_heater == "on"

    await entity.async_turn_off()
    request = vehicle.set_climate.call_args.args[0]
    assert request.heating_options.steering_heater == "off"


# --- remaining edge branches -------------------------------------------------


@pytest.mark.asyncio
async def test_select_setup_skips_capable_vehicle_without_settings(hass) -> None:
    """A climate-capable car that has not reported settings gets no seats."""
    entry, _coord = _coordinator_with(hass, _Vehicle(capabilities={"features": True}))
    entities: list[ToyotaSeatHeaterSelect] = []
    await select_async_setup_entry(hass, entry, entities.extend)
    assert entities == []


@pytest.mark.asyncio
async def test_select_unexpected_error_is_wrapped_and_reverts(hass) -> None:
    vehicle = _Vehicle(climate_settings=_climate_settings(driver_seat="off"))
    vehicle.set_climate = AsyncMock(side_effect=TimeoutError("slow"))
    entity = _select_entity(hass, vehicle, "driver_seat")

    with pytest.raises(HomeAssistantError, match="Failed to set"):
        await entity.async_select_option("high")

    assert entity.current_option == "off"


@pytest.mark.asyncio
async def test_select_pending_stays_when_read_disagrees(hass) -> None:
    """An ``off`` read does not confirm a pending non-off request."""
    vehicle = _Vehicle(climate_settings=_climate_settings(driver_seat="off"))
    entity = _select_entity(hass, vehicle, "driver_seat")
    entity._pending_option = "high"
    entity._handle_coordinator_update()
    assert entity._pending_option == "high"


@pytest.mark.asyncio
async def test_switch_unexpected_error_is_wrapped_and_reverts(hass) -> None:
    vehicle = _Vehicle(climate_settings=_climate_settings(steering_heater="off"))
    vehicle.set_climate = AsyncMock(side_effect=TimeoutError("slow"))
    entity = _switch_entity(hass, vehicle)

    with pytest.raises(HomeAssistantError, match="Failed to set"):
        await entity.async_turn_on()

    assert entity.is_on is False


@pytest.mark.asyncio
async def test_switch_setup_skips_vehicle_without_climate_capability(hass) -> None:
    entry, _coord = _coordinator_with(hass, _Vehicle())
    entities: list = []
    await switch_async_setup_entry(hass, entry, entities.extend)
    assert entities == []


@pytest.mark.asyncio
async def test_select_update_without_pending_value_is_a_noop(hass) -> None:
    entity = _select_entity(hass, _Vehicle(climate_settings=_climate_settings()), "driver_seat")
    entity._handle_coordinator_update()
    assert entity._pending_option is None
