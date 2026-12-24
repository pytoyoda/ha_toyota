"""Toyota Connected Services Climate Control."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import EntityDescription
from pytoyoda.models.endpoints.climate import (
    HeatingOptionsModel,
    SeatOptionsModel,
    V2RemoteClimateControlRequestModel,
)
from pytoyoda.models.endpoints.common import UnitValueModel

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback
    from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
    from pytoyoda.models.vehicle import Vehicle

from .const import DOMAIN
from .entity import ToyotaBaseEntity
from .utils import (
    command_failure_reason,
    record_command_result,
    vehicle_has_climate_capability,
)

_LOGGER = logging.getLogger(__name__)
SCAN_INTERVAL = timedelta(seconds=120)
# Backend states that may still change on their own after a stop from HA. Any
# other value (stopped, None, or one we do not know) ends the polling.
_SETTLING_STATES = frozenset({"starting", "running", "stopping"})
# Polls allowed while settling after a stop: 3 x SCAN_INTERVAL is 6 minutes,
# one default coordinator cycle, which picks up the final state anyway.
_MAX_POLLS_AFTER_STOP = 3

# Command success code in the V2 climate-control response payload.
CLIMATE_COMMAND_OK = "000000"

# The /v1/vehicle/climate-settings payload no longer carries min/max/step; mirror
# the MyToyota app's fixed 18-29 degree range with a 1-degree step.
DEFAULT_MIN_TEMP = 18
DEFAULT_MAX_TEMP = 29
DEFAULT_TEMP_STEP = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Toyota climate entities."""
    coordinator = hass.data[DOMAIN][entry.entry_id]
    description = EntityDescription(
        key="climate",
        name="Climate",
    )

    entities = []
    for index, vehicle_data in enumerate(coordinator.data):
        if vehicle_has_climate_capability(vehicle_data["data"]):
            entities.append(
                ToyotaClimate(coordinator, entry.entry_id, index, description)
            )
    async_add_entities(entities)


def _climate_command_ok(response: object) -> bool:
    """Whether a V2 climate-control response reported command success.

    ``payload.return_code`` is the documented success/failure signal
    (``"000000"`` = accepted), but some vehicles (e.g. RAV4 PHEV, see
    ha_toyota#442) omit it entirely on an otherwise-successful command -
    the acceptance is only reflected in the envelope's
    ``status.messages`` (e.g. ``CTP-GENERIC-20001``/``"Success"``).
    Treating a missing return_code as an automatic rejection produced a
    false "Toyota did not accept" error even though the car actually
    started, and skipped the post-start status poll - hence the ~5 minute
    delay before Home Assistant caught up on the next scheduled poll.
    Fall back to the same envelope-based failure check every other
    command entity (lock/switch/button) already uses.
    """
    payload = getattr(response, "payload", None)
    return_code = getattr(payload, "return_code", None)
    if return_code is not None:
        return return_code == CLIMATE_COMMAND_OK
    return command_failure_reason(response) is None


def _onoff(*, value: bool | None) -> str | None:
    """Convert a read tri-state bool back to the wire "on"/"off" string.

    ``pytoyoda``'s ``HeatingOptions`` wrapper (front/rear defrost + steering
    heater) coerces the backend's raw "on"/"off" strings to ``bool | None``.
    ``HeatingOptionsModel`` (the write body) expects the original strings, so
    echoing a read value straight into a new write model silently drops it to
    ``None`` (``CustomEndpointBaseModel`` sets invalid field values to `None`
    instead of raising) - and ``model_dump(exclude_none=True)`` then omits it
    from the outgoing request entirely. Always run a read value through this
    before feeding it into a write model.
    """
    if value is None:
        return None
    return "on" if value else "off"


def _seat_write_value(value: str | None) -> str | None:
    """Translate a read seat level into the wire's seat *mode*.

    Toyota's seat control uses two value spaces: the climate-settings read
    reports a seat *level* (``off``/``low``/``medium``/``high``), while the V2
    climate-control write body only accepts a seat *mode*
    (``off``/``heater``/``ventilation``) and rejects anything else with HTTP
    400 ``CTP-REMOTE-40005``. A non-off level therefore means the seat heater
    is on, so it maps to the ``heater`` mode; the level the car then applies is
    not observable when the vehicle reports no seat read-back. Unknown values
    return ``None`` so the caller omits the field instead of sending a value
    the API will reject (requests use ``exclude_none=True``).
    """
    if value is None:
        return None
    if value == "off":
        return "off"
    if value in ("low", "medium", "high"):
        return "heater"
    if value in ("heater", "ventilation"):
        return value
    return None


def _heating_value(override: str | None, *, read_value: bool | None) -> str | None:
    """Return an explicit override, or the tri-state read value as a wire string."""
    return override if override is not None else _onoff(value=read_value)


def _build_seat_options(
    read_seats: object, seat_overrides: dict[str, str] | None
) -> SeatOptionsModel:
    """Echo the vehicle's current seat levels as write modes, applying overrides.

    Every echoed read and every override goes through :func:`_seat_write_value`
    so a select handing over ``"high"`` sends ``"heater"`` (see
    :func:`async_apply_climate_settings`).
    """
    seat_values = {
        "driver_seat": _seat_write_value(getattr(read_seats, "driver_seat", None)),
        "passenger_seat": _seat_write_value(
            getattr(read_seats, "passenger_seat", None)
        ),
        "rear_driver_seat": _seat_write_value(
            getattr(read_seats, "rear_driver_seat", None)
        ),
        "rear_passenger_seat": _seat_write_value(
            getattr(read_seats, "rear_passenger_seat", None)
        ),
    }
    if seat_overrides:
        seat_values.update(
            {field: _seat_write_value(value) for field, value in seat_overrides.items()}
        )
    return SeatOptionsModel(**seat_values)


def _resolve_temperature(
    override: float | None, read_temp: object
) -> tuple[float, str]:
    """Resolve the wire temperature value + unit from an override or the last read."""
    value = (
        override
        if override is not None
        else (
            read_temp.value if read_temp is not None else DEFAULT_MIN_TEMP + 3  # type: ignore[attr-defined]
        )
    )
    unit = (read_temp.unit if read_temp is not None else "C") or "C"  # type: ignore[attr-defined]
    return value, unit


async def async_apply_climate_settings(  # noqa: PLR0913
    vehicle: Vehicle,
    *,
    steering_heater: str | None = None,
    seat_overrides: dict[str, str] | None = None,
    front_defroster: str | None = None,
    rear_defogger: str | None = None,
    temperature: float | None = None,
    duration_minutes: int | None = None,
    hass: HomeAssistant | None = None,
    entry_id: str | None = None,
) -> None:
    """Send a V2 climate-control ``start``, echoing current settings + overrides.

    Toyota's remote API has no settings-only write: the only way to change a
    seat-heater level or the steering-wheel heater is a ``start`` command that
    carries the full desired body (this mirrors the MyToyota app, which also
    starts climate control when these controls are touched). Any of
    front/rear defrost, steering heater, seat levels and target temperature
    that isn't explicitly overridden here is echoed unchanged from the last
    climate-settings read so this can't clobber values the climate entity or
    user has already set. Used by the seat-heater select entities, the
    steering-heater switch, and the ``toyota.start_climate`` service.

    Toyota enforces a strict per-ignition-cycle quota on remote climate
    starts (2 starts / 20 cumulative minutes between two READY-mode cycles -
    see ha_toyota#424). Every call here is one ``start`` / one quota unit, so
    callers wanting to change several settings at once (e.g. the
    ``toyota.start_climate`` service) should pass them all in a single call
    rather than calling this once per setting.

    Seat values need translating before they go on the wire: the write body
    can only express a seat *mode* (``off``/``heater``/``ventilation``), while
    the read reports a seat *level* (``off``/``low``/``medium``/``high``).
    Every read echo and every ``seat_overrides`` value goes through
    :func:`_seat_write_value`, so a select handing over ``"high"`` sends
    ``"heater"``.

    Given ``hass`` and ``entry_id``, the outcome is recorded for diagnostics
    as ``climate_start``, as the climate entity's own start does.

    Raises:
        HomeAssistantError: if Toyota rejects the command.

    """
    settings = getattr(vehicle, "climate_settings", None)
    read_heating = getattr(settings, "heating_options", None)
    read_seats = getattr(settings, "seat_options", None)
    read_temp = getattr(settings, "temperature", None)

    heating = HeatingOptionsModel(
        front_defroster=_heating_value(
            front_defroster, read_value=getattr(read_heating, "front_defroster", None)
        ),
        rear_defogger=_heating_value(
            rear_defogger, read_value=getattr(read_heating, "rear_defogger", None)
        ),
        steering_heater=_heating_value(
            steering_heater, read_value=getattr(read_heating, "steering_heater", None)
        ),
    )
    seats = _build_seat_options(read_seats, seat_overrides)
    temp_value, temp_unit = _resolve_temperature(temperature, read_temp)

    request = V2RemoteClimateControlRequestModel(
        command="start",
        duration=duration_minutes,
        temperature=UnitValueModel(unit=temp_unit, value=temp_value),
        heating_options=heating,
        seat_options=seats,
        save_settings=True,
    )
    try:
        response = await vehicle.set_climate(request)
    except Exception as err:
        if hass is not None and entry_id is not None:
            record_command_result(
                hass,
                entry_id,
                vehicle.vin,
                "climate_start",
                ok=False,
                detail=type(err).__name__,
            )
        raise
    ok = _climate_command_ok(response)
    if hass is not None and entry_id is not None:
        record_command_result(
            hass,
            entry_id,
            vehicle.vin,
            "climate_start",
            ok=ok,
            code=getattr(getattr(response, "payload", None), "return_code", None),
        )
    if not ok:
        msg = (
            "Toyota did not accept the climate-control update. Common causes: "
            "the car is unlocked, a door/window/trunk is open, or a key is inside."
        )
        raise HomeAssistantError(msg)


class ToyotaClimate(ToyotaBaseEntity, ClimateEntity):
    """Representation of a Toyota climate control."""

    _attr_translation_key = "climate"
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_hvac_modes = (HVACMode.OFF, HVACMode.HEAT_COOL)
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.TURN_OFF
        | ClimateEntityFeature.PRESET_MODE
    )

    _attr_preset_modes = ("none", "front_defrost", "rear_defrost", "both_defrost")

    def __init__(
        self,
        coordinator: DataUpdateCoordinator,
        entry_id: str,
        vehicle_index: int,
        description: EntityDescription,
    ) -> None:
        """Initialize the climate entity."""
        super().__init__(coordinator, entry_id, vehicle_index, description)

        # Initialize with defaults first
        self._attr_native_target_temperature = 21
        self._attr_min_temp = 18
        self._attr_max_temp = 29
        self._attr_target_temperature_step = 1
        self._attr_hvac_mode = HVACMode.OFF
        self._attr_front_defrost = False
        self._attr_rear_defrost = False
        self._attr_native_current_temperature = None
        self._attr_climate_status = False
        self._polls_after_stop = 0

        # User-set target-temp / defrost are applied on the next climate START
        # (Tier A sends the full desired body). This flag marks them dirty so a
        # coordinator poll can't overwrite them with the car's saved values before
        # the start lands; it's cleared once a start is confirmed.
        self._settings_dirty = False

        # Load settings from coordinator if available
        self._load_climate_settings_from_coordinator()

    def _load_climate_settings_from_coordinator(self) -> None:
        """Load climate settings from coordinator data if available."""
        try:
            if not self.vehicle or not getattr(self.vehicle, "climate_settings", None):
                _LOGGER.debug("Vehicle climate_settings not yet available")
                return

            # Update temperature settings
            self._load_temperature_settings()

            # Read defrost settings from operations
            self._load_defrost_settings()

            _LOGGER.debug(
                "Loaded climate settings for %s: temp=%s, min=%s, max=%s",
                getattr(self.vehicle, "alias", "vehicle"),
                self._attr_native_target_temperature,
                self._attr_min_temp,
                self._attr_max_temp,
            )
        except Exception:  # pylint: disable=W0718
            _LOGGER.exception("Error loading climate settings from coordinator")

    def _load_temperature_settings(self) -> None:
        """Load target temperature + unit from climate_settings."""
        # Don't clobber a user-set target the user hasn't started yet.
        if self._settings_dirty:
            return
        climate_settings = self.vehicle.climate_settings
        target_temperature = climate_settings.temperature
        if target_temperature is not None and target_temperature.value is not None:
            self._attr_native_target_temperature = target_temperature.value
            # Honor the unit the car reports rather than assuming Celsius.
            unit = (target_temperature.unit or "").upper()
            self._attr_native_temperature_unit = (
                UnitOfTemperature.FAHRENHEIT
                if unit.startswith("F")
                else UnitOfTemperature.CELSIUS
            )
        # The new climate-settings payload no longer carries min/max/step; use the
        # app's fixed bounds (a None min/max would make HA core's set_temperature
        # validation do `float < None` -> TypeError).
        self._attr_min_temp = DEFAULT_MIN_TEMP
        self._attr_max_temp = DEFAULT_MAX_TEMP
        self._attr_target_temperature_step = DEFAULT_TEMP_STEP

    def _load_defrost_settings(self) -> None:
        """Load defrost/defogger state from climate_settings heating options."""
        # Don't clobber a user-set preset the user hasn't started yet.
        if self._settings_dirty:
            return
        # Migrated 2026-07: defrost state moved from the old acOperations list to
        # the new heatingOptions map. heating_options can be None (climate-settings
        # 403/500), so guard before reading.
        heating = getattr(self.vehicle.climate_settings, "heating_options", None)
        if heating is None:
            return
        if heating.front_defroster is not None:
            self._attr_front_defrost = heating.front_defroster
        if heating.rear_defogger is not None:
            self._attr_rear_defrost = heating.rear_defogger

    def _load_climate_status_from_coordinator(self) -> None:
        """Reflect the car's live climate state (on/off + cabin temp) if available.

        The coordinator fetches climate_status each cycle; reading it here keeps the
        entity truthful even when climate is started/stopped from the Toyota app.
        """
        try:
            climate_status = getattr(self.vehicle, "climate_status", None)
            if climate_status is None:
                return
            is_on = climate_status.is_on
            if is_on is not None:
                self._attr_climate_status = is_on
                self._attr_hvac_mode = HVACMode.HEAT_COOL if is_on else HVACMode.OFF
            current = climate_status.current_temperature
            self._attr_native_current_temperature = (
                current.value if current is not None else None
            )
        except Exception:  # pylint: disable=W0718
            _LOGGER.exception("Error loading climate status from coordinator")

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Surface the climate capabilities as read-only attributes here too.

        Seat heaters are multi-level (off/low/medium/high); steering heater and the
        defroster/defogger are on/off. Seat heaters and the steering heater are also
        independently controllable via ``select.*_seat_heater`` and
        ``switch.*_steering_wheel_heater`` entities (see select.py/switch.py).
        """
        attrs: dict[str, Any] = {}
        # The backend's own state (stopped/starting/running/stopping). The HVAC
        # mode folds starting and running into "on", but a start the car never
        # confirms sits in "starting" until Toyota drops it (about 2 minutes)
        # and falls back to "stopped"; only "running" means the car is heating.
        status = getattr(getattr(self.vehicle, "climate_status", None), "status", None)
        if status is not None:
            attrs["remote_status"] = status
        settings = getattr(self.vehicle, "climate_settings", None)
        if settings is None:
            return attrs or None
        heating = settings.heating_options
        seats = settings.seat_options
        if heating is not None:
            attrs["steering_heater"] = heating.steering_heater
        if seats is not None:
            attrs["seat_heater_driver"] = seats.driver_seat
            attrs["seat_heater_passenger"] = seats.passenger_seat
            attrs["seat_heater_rear_driver"] = seats.rear_driver_seat
            attrs["seat_heater_rear_passenger"] = seats.rear_passenger_seat
        if settings.duration is not None:
            attrs["duration_minutes"] = int(settings.duration.total_seconds() // 60)
        return attrs or None

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._load_climate_settings_from_coordinator()
        self._load_climate_status_from_coordinator()
        super()._handle_coordinator_update()

    @property
    def should_poll(self) -> bool:
        """Return True to enable polling."""
        return True

    @property
    def climate_settings_on(self) -> bool | None:
        """Return settingsOn based on HVACMode."""
        return self.hvac_mode == HVACMode.HEAT_COOL

    @property
    def hvac_mode(self) -> HVACMode:
        """Return current operation mode."""
        return self._attr_hvac_mode

    @property
    def native_current_temperature(self) -> float | None:
        """Return the current temperature."""
        return self._attr_native_current_temperature

    @property
    def native_target_temperature(self) -> float | None:
        """Return the temperature we try to reach."""
        return self._attr_native_target_temperature

    @property
    def front_defrost(self) -> bool:
        """Return front_defrost."""
        return self._attr_front_defrost

    @property
    def rear_defrost(self) -> bool:
        """Return rear_defrost."""
        return self._attr_rear_defrost

    @property
    def preset_mode(self) -> str:
        """Return the current preset mode."""
        if self.front_defrost and self.rear_defrost:
            return "both_defrost"
        if self.front_defrost:
            return "front_defrost"
        if self.rear_defrost:
            return "rear_defrost"
        return "none"

    def _build_start_request(self) -> V2RemoteClimateControlRequestModel:
        """Assemble the V2 ``start`` body from current entity + read state.

        Front/rear defroster come from the entity's preset state; steering + per-seat
        heaters are **echoed** from the current climate-settings read (never invented)
        so a start doesn't change them.
        """
        settings = getattr(self.vehicle, "climate_settings", None)
        read_heating = getattr(settings, "heating_options", None)
        read_seats = getattr(settings, "seat_options", None)

        def _wire(*, flag: bool | None) -> str | None:
            return None if flag is None else ("on" if flag else "off")

        heating = HeatingOptionsModel(
            front_defroster=_wire(flag=self.front_defrost),
            rear_defogger=_wire(flag=self.rear_defrost),
            # Steering: echo the car's current value so a start doesn't change it.
            # ``HeatingOptions.steering_heater`` reads back as bool | None (see
            # _onoff's docstring), so it must go through _onoff() before being
            # fed into the write model - passing the bool straight through
            # silently drops it to None and omits it from the request.
            steering_heater=_onoff(
                value=getattr(read_heating, "steering_heater", None)
            ),
        )
        seats = None
        if read_seats is not None:
            # Seats read as a level (off/low/medium/high) but the write body only
            # accepts a mode (off/heater/ventilation), so translate the echo -
            # otherwise a car reporting a level 400s every start (issue #423).
            seats = SeatOptionsModel(
                driver_seat=_seat_write_value(read_seats.driver_seat),
                passenger_seat=_seat_write_value(read_seats.passenger_seat),
                rear_driver_seat=_seat_write_value(read_seats.rear_driver_seat),
                rear_passenger_seat=_seat_write_value(read_seats.rear_passenger_seat),
            )

        unit = (
            "F"
            if self._attr_native_temperature_unit == UnitOfTemperature.FAHRENHEIT
            else "C"
        )
        # Only persist defaults when we have a full read to echo — a null-options
        # body with save_settings=True could clear the car's saved seat/steering.
        save = read_seats is not None and read_heating is not None
        return V2RemoteClimateControlRequestModel(
            command="start",
            temperature=UnitValueModel(unit=unit, value=self.native_target_temperature),
            heating_options=heating,
            seat_options=seats,
            save_settings=save,
        )

    @staticmethod
    def _command_ok(response: object) -> bool:
        """Whether a V2 climate-control response reported command success."""
        return _climate_command_ok(response)

    async def _poll_status(self) -> None:
        """Wake + refetch climate_status and reflect it on the entity."""
        if await self.vehicle.refresh_climate_status():
            await self.vehicle.update(only=["climate_status"])
            self._load_climate_status_from_coordinator()
            self.async_write_ha_state()

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Set new preset mode."""
        try:
            # Update the underlying defrost attributes based on preset mode
            if preset_mode == "both_defrost":
                self._attr_front_defrost = True
                self._attr_rear_defrost = True
            elif preset_mode == "front_defrost":
                self._attr_front_defrost = True
                self._attr_rear_defrost = False
            elif preset_mode == "rear_defrost":
                self._attr_front_defrost = False
                self._attr_rear_defrost = True
            else:  # "none"
                self._attr_front_defrost = False
                self._attr_rear_defrost = False

            # Applied on the next start (V2 sends the full desired body); no
            # standalone settings write in Tier A. Mark dirty so a coordinator poll
            # doesn't revert it before the start.
            self._settings_dirty = True
            self.async_write_ha_state()

        except Exception:  # pylint: disable=W0718
            _LOGGER.exception("Error setting preset mode")

    async def async_update(self) -> None:
        """Poll the car for fresh climate status until it settles.

        Polls while climate is on. After a stop from HA the mode turns off at
        once, but ``remote_status`` would otherwise keep the pre-stop value until
        the next coordinator cycle, so polling continues while the backend still
        reports a settling state (case-insensitive), at most
        ``_MAX_POLLS_AFTER_STOP`` times. A stopped, missing or unknown state ends
        it, so a parked car is never polled on a loop.
        """
        if self.climate_settings_on:
            self._polls_after_stop = 0
        else:
            status = getattr(
                getattr(self.vehicle, "climate_status", None), "status", None
            )
            settling = isinstance(status, str) and status.lower() in _SETTLING_STATES
            if not settling or self._polls_after_stop >= _MAX_POLLS_AFTER_STOP:
                return
            self._polls_after_stop += 1
        try:
            await self._poll_status()
        except Exception:  # pylint: disable=W0718
            _LOGGER.exception("Error updating climate status")

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set new target hvac mode."""
        if hvac_mode == HVACMode.OFF:
            await self._turn_off_climate()
        elif hvac_mode == HVACMode.HEAT_COOL:
            await self._turn_on_climate()

    async def async_set_temperature(self, **kwargs: Any) -> None:  # noqa: ANN401
        """Set new target temperature."""
        temperature = kwargs.get(ATTR_TEMPERATURE)
        if temperature is None:
            return

        try:
            # Local desired state; applied on the next start (V2 sends the full body).
            # Mark dirty so a coordinator poll doesn't revert it before the start.
            self._attr_native_target_temperature = temperature
            self._settings_dirty = True
            self.async_write_ha_state()

        except Exception:  # pylint: disable=W0718
            _LOGGER.exception("Error setting climate temperature")

    async def async_turn_on(self) -> None:
        """Turn on climate control."""
        await self._turn_on_climate()

    async def async_turn_off(self) -> None:
        """Turn off climate control."""
        await self._turn_off_climate()

    async def _send_start(self) -> None:
        """Send one V2 ``start`` with the current desired body; raise on rejection.

        Keeps the request-build + success-check in one place.
        """
        try:
            response = await self.vehicle.set_climate(self._build_start_request())
        except Exception as err:
            record_command_result(
                self.hass,
                self._entry_id,
                self.vehicle.vin,
                "climate_start",
                ok=False,
                detail=type(err).__name__,
            )
            raise
        ok = self._command_ok(response)
        record_command_result(
            self.hass,
            self._entry_id,
            self.vehicle.vin,
            "climate_start",
            ok=ok,
            code=getattr(getattr(response, "payload", None), "return_code", None),
        )
        if not ok:
            _LOGGER.debug("Climate start rejected: %s", response)
            msg = (
                "Toyota did not start the climate. Common causes: the car is "
                "unlocked, a door/window/trunk is open, or a key is inside. "
                "(Re-issuing a start while climate is already running is also "
                "rejected.)"
            )
            raise HomeAssistantError(msg)
        # The desired settings were accepted (and saved) — safe to resume seeding
        # target-temp / defrost from the coordinator read again.
        self._settings_dirty = False

    async def _turn_on_climate(self) -> None:
        """Turn on climate via a single V2 ``start`` command."""
        # Optimistically turn on; rolled back if the car rejects the start.
        self._attr_hvac_mode = HVACMode.HEAT_COOL
        self.async_write_ha_state()

        _LOGGER.debug("Attempting to turn on climate for %s", self.vehicle.alias)
        try:
            await self._send_start()
        except Exception as err:  # pylint: disable=W0718
            # Roll back the optimistic "on" so the tile reflects reality.
            self._attr_hvac_mode = HVACMode.OFF
            self.async_write_ha_state()
            if isinstance(err, HomeAssistantError):
                raise
            msg = f"Failed to turn on Toyota climate: {err}"
            raise HomeAssistantError(msg) from err

        _LOGGER.debug("Climate control turned on for %s", self.vehicle.alias)
        # Confirm the actual state (stopped -> starting/running) best-effort.
        try:
            await self._poll_status()
        except Exception:  # best-effort poll; any failure is non-fatal
            _LOGGER.debug("Post-start status poll failed (non-fatal)", exc_info=True)

    async def _turn_off_climate(self) -> None:
        """Turn off climate via a single V2 ``stop`` command."""
        # Optimistically turn off; the coordinator reconciles actual state on poll.
        self._attr_hvac_mode = HVACMode.OFF
        self.async_write_ha_state()

        _LOGGER.debug("Attempting to turn off climate for %s", self.vehicle.alias)
        try:
            response = await self.vehicle.set_climate(
                V2RemoteClimateControlRequestModel(command="stop"),
            )
        except Exception as err:  # pylint: disable=W0718
            # The stop may not have landed — revert to "on" rather than falsely off.
            record_command_result(
                self.hass,
                self._entry_id,
                self.vehicle.vin,
                "climate_stop",
                ok=False,
                detail=type(err).__name__,
            )
            self._attr_hvac_mode = HVACMode.HEAT_COOL
            self.async_write_ha_state()
            msg = f"Failed to turn off Toyota climate: {err}"
            raise HomeAssistantError(msg) from err

        # A non-000000 on stop is usually benign ("already stopped"); don't error the
        # tile — the next coordinator poll reconciles the real state via is_on.
        ok = self._command_ok(response)
        record_command_result(
            self.hass,
            self._entry_id,
            self.vehicle.vin,
            "climate_stop",
            ok=ok,
            code=getattr(getattr(response, "payload", None), "return_code", None),
        )
        if not ok:
            _LOGGER.debug("Climate stop returned non-success: %s", response)
        _LOGGER.debug("Climate control turned off for %s", self.vehicle.alias)
