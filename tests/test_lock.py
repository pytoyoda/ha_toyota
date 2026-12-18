"""Tests for Toyota's remote door lock platform."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant.core import HassJob, HassJobType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.entity_component import EntityComponent
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from pytest_homeassistant.common import MockConfigEntry
from pytoyoda.models.endpoints.common import StatusModel
from pytoyoda.models.endpoints.status import RemoteStatusResponseModel
from pytoyoda.models.lock_status import LockStatus

from custom_components.toyota.const import DOMAIN
from custom_components.toyota.lock import (
    DOOR_LOCK_DESCRIPTION,
    ToyotaDoorLock,
    _command_failure_reason,
    _door_lock_state,
    _lock_capable,
    async_setup_entry,
)


@pytest.mark.parametrize("locked", [True, False])
@pytest.mark.parametrize("outcome", ["accepted", "rejected", "exception"])
async def test_command_records_response_without_changing_error_semantics(
    hass, locked, outcome
) -> None:
    """Both door commands record acceptance or failure, not observed execution."""
    vehicle = _Vehicle(capabilities={"extended": True})
    entity = _entity(hass, vehicle)
    bucket = {}
    hass.data[DOMAIN] = {"entry-id_diag": bucket}
    if outcome == "exception":
        vehicle.post_command.side_effect = TimeoutError("private request contents")
    else:
        vehicle.post_command.return_value = StatusModel(
            code=202 if outcome == "accepted" else 403
        )
    action = entity.async_lock if locked else entity.async_unlock
    if outcome == "accepted":
        await action()
        assert entity.assumed_state is True
        entity._clear_assumption()
    else:
        with pytest.raises(HomeAssistantError):
            await action()
        entity._async_request_status_refresh.assert_not_awaited()
    result = bucket["last_command_result_per_vin"][vehicle.vin]
    assert result["command"] == ("door-lock" if locked else "door-unlock")
    assert result["ok"] is (outcome == "accepted")
    assert result["code"] == {
        "accepted": 202, "rejected": 403, "exception": None
    }[outcome]
    assert result["detail"] == {
        "accepted": None,
        "rejected": "Toyota returned HTTP 403",
        "exception": "TimeoutError",
    }[outcome]
    assert datetime.fromisoformat(result["at"]).tzinfo is not None


def _status(
    timestamp: datetime, doors: dict[str, str | None]
) -> RemoteStatusResponseModel:
    """Build a pytoyoda status model using the real endpoint payload shape."""
    payload_doors = {
        name: {"lockStatus": {"status": state}} if state is not None else {}
        for name, state in doors.items()
    }
    return RemoteStatusResponseModel.model_validate(
        {
            "payload": {
                "lastUpdateTimestamp": timestamp.isoformat(),
                "doors": payload_doors,
            }
        }
    )


class _Vehicle:
    """Minimal vehicle shaped like pytoyoda's public and status interfaces."""

    def __init__(self, *, capabilities: dict[str, bool] | None = None) -> None:
        capabilities = capabilities or {}
        self.vin = "JTDBR32E720000001"
        self.alias = "Test car"
        self._vehicle_info = SimpleNamespace(
            brand="T",
            car_model_name="Test",
            extended_capabilities=SimpleNamespace(
                door_lock_unlock_capable=capabilities.get("extended", False)
            ),
            remote_service_capabilities=SimpleNamespace(
                dlock_unlock_capable=capabilities.get("remote", False)
            ),
            features=SimpleNamespace(
                door_lock_capable=capabilities.get("features", False)
            ),
        )
        self._endpoint_data: dict[str, object] = {}
        self.post_command = AsyncMock(return_value=StatusModel())

    @property
    def lock_status(self) -> LockStatus:
        """Return pytoyoda's public lock wrapper for the status fixture."""
        return LockStatus(self._endpoint_data.get("status"))

    def set_status(self, timestamp: datetime, doors: dict[str, str | None]) -> None:
        """Replace the reported status payload."""
        self._endpoint_data["status"] = _status(timestamp, doors)


@pytest.mark.parametrize("flag", ["extended", "remote", "features"])
def test_explicit_capability_flag_creates_lock(flag: str) -> None:
    """Each known positive capability flag enables the lock platform."""
    assert _lock_capable(_Vehicle(capabilities={flag: True})) is True


def test_missing_or_false_capabilities_do_not_create_lock() -> None:
    """A status payload alone must not create a control that may always fail."""
    assert _lock_capable(_Vehicle()) is False


def test_capable_vehicle_without_status_starts_unknown(hass) -> None:
    """A cold status cache must not make a capable control disappear."""
    entity = _entity(hass, _Vehicle(capabilities={"extended": True}))
    assert entity.is_locked is None


@pytest.mark.asyncio
async def test_setup_adds_only_explicitly_capable_vehicles(hass) -> None:
    """A cold cache does not hide a capable entity or expose an incapable one."""
    entry = MockConfigEntry(domain=DOMAIN, entry_id="entry-id")
    entry.add_to_hass(hass)
    coordinator = DataUpdateCoordinator(
        hass,
        Mock(),
        config_entry=entry,
        name="test",
    )
    coordinator.data = [
        {
            "data": _Vehicle(capabilities={"features": True}),
            "statistics": None,
            "metric_values": True,
        },
        {
            "data": _Vehicle(),
            "statistics": None,
            "metric_values": True,
        },
    ]
    hass.data[DOMAIN] = {entry.entry_id: coordinator}
    entities: list[ToyotaDoorLock] = []

    await async_setup_entry(hass, entry, entities.extend)

    assert len(entities) == 1
    assert entities[0].is_locked is None


def test_aggregate_state_ignores_absent_doors_but_not_unknown_doors() -> None:
    """The real pytoyoda payload distinguishes absent and stateless doors."""
    vehicle = _Vehicle()
    now = datetime.now(UTC)
    vehicle.set_status(now, {"driver": "locked", "passenger": "locked"})
    assert _door_lock_state(vehicle) is True

    vehicle.set_status(now, {"driver": "locked", "passenger": None})
    assert _door_lock_state(vehicle) is None


def test_one_reported_unlocked_door_means_vehicle_is_unlocked() -> None:
    """An unlocked passenger door cannot be masked by a locked driver door."""
    vehicle = _Vehicle()
    vehicle.set_status(datetime.now(UTC), {"driver": "locked", "passenger": "unlocked"})
    assert _door_lock_state(vehicle) is False


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"code": 403}, "Toyota returned HTTP 403"),
        ({"errors": ["denied"]}, "Toyota reported an error"),
        ({"status": "failed"}, "Toyota rejected the command"),
        (
            {
                "status": {
                    "messages": [{"responseCode": "APIGW-403"}],
                }
            },
            "Toyota rejected the command",
        ),
        ({"code": 202}, None),
    ],
)
def test_command_failure_reason_handles_real_status_shapes(
    payload: dict[str, object], expected: str | None
) -> None:
    """Only explicit negative responses turn an accepted command into an error."""
    assert _command_failure_reason(StatusModel.model_validate(payload)) == expected


def _entity(hass, vehicle: _Vehicle) -> ToyotaDoorLock:
    """Build an entity with Home Assistant's real coordinator base class."""
    entry = MockConfigEntry(domain=DOMAIN, entry_id="entry-id")
    entry.add_to_hass(hass)
    coordinator = DataUpdateCoordinator(
        hass,
        Mock(),
        config_entry=entry,
        name="test",
    )
    coordinator.data = [
        {
            "data": vehicle,
            "statistics": None,
            "metric_values": True,
            "last_successful_fetch": datetime.now(UTC),
            "is_cached": False,
        }
    ]
    entity = ToyotaDoorLock(
        coordinator=coordinator,
        entry_id="entry-id",
        vehicle_index=0,
        description=DOOR_LOCK_DESCRIPTION,
    )
    entity.hass = hass
    entity.async_write_ha_state = Mock()
    entity._async_request_status_refresh = AsyncMock()
    return entity


@pytest.mark.asyncio
async def test_rejected_command_is_visible_to_the_service_caller(hass) -> None:
    """A gateway rejection must not look like a successful lock action."""
    vehicle = _Vehicle(capabilities={"extended": True})
    vehicle.post_command.return_value = StatusModel(code=403)
    entity = _entity(hass, vehicle)

    with pytest.raises(HomeAssistantError, match="HTTP 403"):
        await entity.async_lock()

    entity._async_request_status_refresh.assert_not_awaited()
    assert entity._attr_is_locking is False
    assert entity._attr_is_unlocking is False


@pytest.mark.asyncio
async def test_optimistic_state_requires_a_new_lock_timestamp(hass) -> None:
    """A fresh general coordinator cycle cannot falsely confirm a command."""
    vehicle = _Vehicle(capabilities={"extended": True})
    before = datetime.now(UTC) - timedelta(minutes=1)
    vehicle.set_status(before, {"driver": "unlocked", "passenger": "unlocked"})
    entity = _entity(hass, vehicle)

    await entity.async_lock()
    assert entity.assumed_state is True
    assert entity.is_locked is True

    entity._handle_coordinator_update()
    assert entity.assumed_state is True

    vehicle.set_status(
        datetime.now(UTC) + timedelta(seconds=1),
        {"driver": "locked", "passenger": "locked"},
    )
    entity._handle_coordinator_update()
    assert entity.assumed_state is False
    assert entity.is_locked is True


@pytest.mark.asyncio
async def test_new_conflicting_lock_telemetry_wins_over_assumption(hass) -> None:
    """A car-reported contradiction is never hidden by the optimistic window."""
    vehicle = _Vehicle(capabilities={"extended": True})
    before = datetime.now(UTC) - timedelta(minutes=1)
    vehicle.set_status(before, {"driver": "unlocked"})
    entity = _entity(hass, vehicle)

    await entity.async_lock()
    vehicle.set_status(datetime.now(UTC) + timedelta(seconds=1), {"driver": "unlocked"})
    entity._handle_coordinator_update()

    assert entity.assumed_state is False
    assert entity.is_locked is False


@pytest.mark.asyncio
async def test_second_command_invalidates_the_first_expiry_callback(hass) -> None:
    """A stale expiry callback must not clear a newer command's state."""
    vehicle = _Vehicle(capabilities={"extended": True})
    entity = _entity(hass, vehicle)
    callbacks: list[object] = []

    def schedule(_hass, _seconds, callback):
        callbacks.append(callback)
        return Mock()

    with patch("custom_components.toyota.lock.async_call_later", side_effect=schedule):
        await entity.async_lock()
        await entity.async_unlock()

    callbacks[0](datetime.now(UTC))
    assert entity.assumed_state is True
    assert entity.is_locked is False


@pytest.mark.asyncio
async def test_expiry_callback_runs_on_the_event_loop(hass) -> None:
    """The expiry writes entity state, so it must not run in an executor."""
    vehicle = _Vehicle(capabilities={"extended": True})
    entity = _entity(hass, vehicle)
    callbacks: list[object] = []

    def schedule(_hass, _seconds, callback):
        callbacks.append(callback)
        return Mock()

    with patch("custom_components.toyota.lock.async_call_later", side_effect=schedule):
        await entity.async_lock()

    assert HassJob(callbacks[0]).job_type is HassJobType.Callback


@pytest.mark.asyncio
async def test_expired_assumption_is_unknown_until_new_telemetry_arrives(hass) -> None:
    """An old lock payload cannot be presented as the command's result."""
    vehicle = _Vehicle(capabilities={"extended": True})
    old_status = datetime.now(UTC) - timedelta(minutes=1)
    vehicle.set_status(old_status, {"driver": "unlocked"})
    entity = _entity(hass, vehicle)

    await entity.async_lock()
    entity._expire_assumption(datetime.now(UTC), entity._command_generation)

    assert entity.assumed_state is False
    assert entity.is_locked is None

    vehicle.set_status(datetime.now(UTC) + timedelta(seconds=1), {"driver": "unlocked"})
    entity._handle_coordinator_update()
    assert entity.is_locked is False


@pytest.mark.asyncio
async def test_lock_uses_existing_vehicle_wake_service(hass) -> None:
    """An accepted command requests the established per-device status wake."""
    vehicle = _Vehicle(capabilities={"extended": True})
    entity = _entity(hass, vehicle)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id="entry-id",
        identifiers={(DOMAIN, vehicle.vin)},
    )
    calls: list[dict[str, object]] = []

    async def handle_refresh(call) -> None:
        calls.append(dict(call.data))

    hass.services.async_register(DOMAIN, "refresh_vehicle_status", handle_refresh)
    entity._async_request_status_refresh = (
        ToyotaDoorLock._async_request_status_refresh.__get__(entity)
    )

    await entity.async_lock()
    await hass.async_block_till_done()

    assert calls == [{"device_id": [device.id]}]
    entity._clear_assumption()


def test_door_lock_state_without_usable_payload() -> None:
    """Missing, malformed or lock-less door payloads read as unknown."""
    vehicle = _Vehicle()
    vehicle._endpoint_data = "not a dict"  # type: ignore[assignment]
    assert _door_lock_state(vehicle) is None

    vehicle = _Vehicle()
    assert _door_lock_state(vehicle) is None

    vehicle.set_status(datetime.now(UTC), {})
    assert _door_lock_state(vehicle) is None


def test_lock_timestamp_normalisation() -> None:
    """Naive timestamps are treated as UTC, non-datetimes are ignored."""
    from custom_components.toyota import lock as lock_module

    naive = datetime(2026, 1, 1, 12, 0)
    aware = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    for value, expected in ((naive, aware), (aware, aware), ("x", None)):
        vehicle = SimpleNamespace(lock_status=SimpleNamespace(last_updated=value))
        assert lock_module._lock_timestamp(vehicle) == expected
    assert lock_module._lock_timestamp(SimpleNamespace()) is None


async def test_icon_follows_state(hass) -> None:
    """The icon switches to the open lock only when explicitly unlocked."""
    entity = _entity(hass, _Vehicle(capabilities={"extended": True}))
    entity._assumed_locked = False
    assert entity.icon == "mdi:car-door-lock-open"
    entity._assumed_locked = True
    assert entity.icon == "mdi:car-door-lock"


async def test_status_freshness_rules(hass) -> None:
    """A status counts as new only relative to the command's reference point."""
    vehicle = _Vehicle(capabilities={"extended": True})
    entity = _entity(hass, vehicle)
    now = datetime.now(UTC).replace(microsecond=0)

    assert entity._status_is_new_since_command(vehicle) is False  # no timestamp

    vehicle.set_status(now, {"driver": "locked"})
    assert entity._status_is_new_since_command(vehicle) is False  # no reference

    entity._command_status_timestamp = now
    assert entity._status_is_new_since_command(vehicle) is False
    entity._command_status_timestamp = now - timedelta(minutes=1)
    assert entity._status_is_new_since_command(vehicle) is True

    entity._command_status_timestamp = None
    entity._command_started_at = now + timedelta(minutes=1)
    assert entity._status_is_new_since_command(vehicle) is False
    entity._command_started_at = now
    assert entity._status_is_new_since_command(vehicle) is True


async def test_status_refresh_service(hass) -> None:
    """The lock asks the per-device wake service, or skips when unregistered."""
    vehicle = _Vehicle(capabilities={"extended": True})
    entity = _entity(hass, vehicle)
    entity._async_request_status_refresh = (
        ToyotaDoorLock._async_request_status_refresh.__get__(entity)
    )
    handler = AsyncMock()
    hass.services.async_register(DOMAIN, "refresh_vehicle_status", handler)

    await entity._async_request_status_refresh()
    await hass.async_block_till_done()
    handler.assert_not_awaited()

    entry = hass.config_entries.async_entries(DOMAIN)[0]
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, vehicle.vin)}
    )
    await entity._async_request_status_refresh()
    await hass.async_block_till_done()
    handler.assert_awaited_once()
    assert handler.await_args.args[0].data == {"device_id": [device.id]}


async def _publish_to_hass(entity: ToyotaDoorLock) -> None:
    """Exercise HA's real state writer rather than only checking properties."""
    entity.entity_id = "lock.test_car"
    del entity.async_write_ha_state
    # This test platform exercises state publication, not device registration.
    entity._attr_device_info = None
    component = EntityComponent(Mock(), "lock", entity.hass)
    await component.async_add_entities([entity])


@pytest.mark.parametrize("locked", [True, False])
async def test_new_contradictory_report_is_published_immediately(hass, locked):
    """The first incoming report must replace the optimistic HA state."""
    before = datetime.now(UTC) - timedelta(minutes=1)
    reported = "unlocked" if locked else "locked"
    vehicle = _Vehicle(capabilities={"extended": True})
    vehicle.set_status(before, {"driver": reported})
    entity = _entity(hass, vehicle)
    await _publish_to_hass(entity)
    await (entity.async_lock() if locked else entity.async_unlock())
    assert hass.states.get(entity.entity_id).state == (
        "locked" if locked else "unlocked"
    )

    incoming = _Vehicle(capabilities={"extended": True})
    incoming.set_status(before + timedelta(seconds=1), {"driver": reported})
    entity.coordinator.data = [{**entity.coordinator.data[0], "data": incoming}]
    entity._handle_coordinator_update()

    state = hass.states.get(entity.entity_id)
    assert state.state == reported
    assert not state.attributes.get("assumed_state", False)
    assert entity._cancel_assumption is None


@pytest.mark.parametrize("expired", [False, True])
@pytest.mark.parametrize("locked", [True, False])
@pytest.mark.parametrize("timestamped", [False, True])
async def test_changed_report_without_new_timestamp_confirms_command(
    hass, locked, expired, timestamped
):
    """Actual lock-state movement supersedes the assumption, even after expiry."""
    before = datetime.now(UTC) - timedelta(minutes=1)
    vehicle = _Vehicle(capabilities={"extended": True})
    vehicle.set_status(before, {"driver": "unlocked" if locked else "locked"})
    if not timestamped:
        vehicle._endpoint_data["status"].payload.last_update_timestamp = None
    entity = _entity(hass, vehicle)
    await _publish_to_hass(entity)
    await (entity.async_lock() if locked else entity.async_unlock())
    if expired:
        entity._expire_assumption(datetime.now(UTC), entity._command_generation)
        assert hass.states.get(entity.entity_id).state == "unknown"

    incoming = _Vehicle(capabilities={"extended": True})
    incoming.set_status(before, {"driver": "locked" if locked else "unlocked"})
    if not timestamped:
        incoming._endpoint_data["status"].payload.last_update_timestamp = None
    entity.coordinator.data = [{**entity.coordinator.data[0], "data": incoming}]
    entity._handle_coordinator_update()

    state = hass.states.get(entity.entity_id)
    assert state.state == ("locked" if locked else "unlocked")
    assert not state.attributes.get("assumed_state", False)
    assert entity._requires_fresh_status is False


@pytest.mark.parametrize(
    "initial,incoming_state",
    [("unlocked", "unlocked"), ("unlocked", None), (None, "locked")],
)
async def test_unchanged_or_unknown_report_keeps_assumption(
    hass, initial, incoming_state
):
    """Neither a fetch nor an unknown-to-known transition proves lock movement."""
    before = datetime.now(UTC) - timedelta(minutes=1)
    vehicle = _Vehicle(capabilities={"extended": True})
    vehicle.set_status(before, {"driver": initial})
    entity = _entity(hass, vehicle)
    await _publish_to_hass(entity)
    await entity.async_lock()
    incoming = _Vehicle(capabilities={"extended": True})
    incoming.set_status(before, {"driver": incoming_state})
    entity.coordinator.data = [{**entity.coordinator.data[0], "data": incoming}]
    entity._handle_coordinator_update()
    state = hass.states.get(entity.entity_id)
    assert state.state == "locked"
    assert state.attributes["assumed_state"] is True
    entity._clear_assumption()


@pytest.mark.parametrize("newer", [True, False])
async def test_change_between_poll_and_command_matching_the_baseline(hass, newer):
    """The car was unlocked by key after the last poll, then locked from HA.

    The baseline is the polled "locked", so the first report ("locked" again)
    shows no movement. A newer report timestamp still confirms the command;
    without one the assumption is kept until it expires, and the entity then
    reads unknown rather than republishing the pre-command poll, until a
    report newer than the command arrives.
    """
    polled = datetime.now(UTC) - timedelta(minutes=5)
    vehicle = _Vehicle(capabilities={"extended": True})
    vehicle.set_status(polled, {"driver": "locked"})
    entity = _entity(hass, vehicle)
    await _publish_to_hass(entity)
    await entity.async_lock()

    incoming = _Vehicle(capabilities={"extended": True})
    reported_at = datetime.now(UTC) + timedelta(seconds=5) if newer else polled
    incoming.set_status(reported_at, {"driver": "locked"})
    entity.coordinator.data = [{**entity.coordinator.data[0], "data": incoming}]
    entity._handle_coordinator_update()

    state = hass.states.get(entity.entity_id)
    assert state.state == "locked"
    assert bool(state.attributes.get("assumed_state", False)) is not newer
    if not newer:
        entity._expire_assumption(datetime.now(UTC), entity._command_generation)
        state = hass.states.get(entity.entity_id)
        assert state.state == "unknown"
        assert not state.attributes.get("assumed_state", False)
        entity._clear_assumption()


@pytest.mark.parametrize("missing", [False, True])
async def test_reconciliation_uses_only_matching_vin(hass, missing):
    """Another car's newer status must not clear this car's assumption."""
    before = datetime.now(UTC) - timedelta(minutes=1)
    vehicle = _Vehicle(capabilities={"extended": True})
    vehicle.set_status(before, {"driver": "unlocked"})
    entity = _entity(hass, vehicle)
    await _publish_to_hass(entity)
    await entity.async_lock()
    other = _Vehicle(capabilities={"extended": True})
    other.vin = "JTDBR32E720000002"
    other.set_status(before + timedelta(seconds=1), {"driver": "locked"})
    original = entity.coordinator.data[0]
    entity.coordinator.data = [{**original, "data": other}]
    if not missing:
        entity.coordinator.data.append(original)
    entity._handle_coordinator_update()
    assert entity.assumed_state is True
    assert hass.states.get(entity.entity_id).state == (
        "unavailable" if missing else "locked"
    )
    # Our car returns in a different position with a newer contradictory report.
    incoming = _Vehicle(capabilities={"extended": True})
    incoming.set_status(before + timedelta(seconds=1), {"driver": "unlocked"})
    entity.coordinator.data = [
        {**original, "data": other},
        {**original, "data": incoming},
    ]
    entity._handle_coordinator_update()
    assert hass.states.get(entity.entity_id).state == "unlocked"
    assert not hass.states.get(entity.entity_id).attributes.get("assumed_state", False)
