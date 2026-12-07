"""Per-account Toyota data fetching for the DataUpdateCoordinator.

Holds the refresh cycle that used to live as closures inside
``async_setup_entry``: account-level vehicle list, per-vehicle fetch, the
smart /status refresh strategy and the retain-on-transient-failure recovery.
"""

# pylint: disable=W0212

from __future__ import annotations

import asyncio
import asyncio.exceptions as asyncioexceptions
import logging
from typing import TYPE_CHECKING, Any, TypeVar

import httpcore
import httpx
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from pydantic import ValidationError
from pytoyoda.exceptions import (
    ToyotaApiError,
    ToyotaInternalError,
    ToyotaLoginError,
)

from .const import (
    CONF_AUTO_DISABLED_STATUS_REFRESH,
    CONF_ENABLE_STATUS_REFRESH,
    CONF_FAILED_WAKE_THRESHOLD,
    CONF_IDLE_WAKE_HOURS,
    CONF_MAX_CACHE_AGE_MINUTES,
    CONF_METRIC_VALUES,
    CONF_POST_COUNT_PER_STOP,
    CONF_RETAIN_ON_TRANSIENT_FAILURE,
    DEFAULT_AUTO_DISABLED_STATUS_REFRESH,
    DEFAULT_ENABLE_STATUS_REFRESH,
    DEFAULT_FAILED_WAKE_THRESHOLD,
    DEFAULT_IDLE_WAKE_HOURS,
    DEFAULT_MAX_CACHE_AGE_MINUTES,
    DEFAULT_POST_COUNT_PER_STOP,
    DEFAULT_RETAIN_ON_TRANSIENT_FAILURE,
)
from .fleet_types import (
    StatisticsData,
    VehicleData,
    _FleetFetchShortCircuit,
    _login_server_status,
)
from .refresh_strategy import (
    CycleSnapshot,
    RefreshDecision,
    VinState,
    decide,
)
from .status_refresh import StatusRefreshMixin

if TYPE_CHECKING:
    from collections.abc import Awaitable
    from datetime import datetime

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from pytoyoda.client import MyT
    from pytoyoda.models.vehicle import Vehicle

    from .trips_manager import RecentTripsManager
    from .vehicle_list_cache import VehicleListStore

_LOGGER = logging.getLogger(__name__)

_T = TypeVar("_T")


# Per-cycle wall-clock budgets that keep a single Toyota-side outage from
# blocking config-entry setup. The /v1/trips summary endpoints are the slowest
# + flakiest Toyota surface (each call retries 4x with 2/4/8s backoff inside
# pytoyoda on a 5xx), so an unbounded summary fetch can stall first_refresh
# ~45s+ - long enough to overrun HA's bootstrap setup budget, get the setup
# cancelled mid platform-forward, and leave the platforms half-registered
# ("... has already been setup"). Bounding both the status fetch and the
# summary fetch makes first_refresh complete (or fail cleanly) in bounded time
# so HA can do its own backoff retry instead of wedging the entry.
STATUS_FETCH_BUDGET_S = 20
SUMMARY_FETCH_BUDGET_S = 12


_EXCEPTION_CODE_MAP: list[tuple[tuple[type[BaseException], ...], str]] = [
    ((httpx.ConnectTimeout, httpcore.ConnectTimeout), "connect timeout"),
    ((httpx.ReadTimeout, asyncioexceptions.TimeoutError), "read timeout"),
    ((asyncioexceptions.CancelledError,), "cancelled"),
    ((ToyotaApiError,), "api error"),
    ((ToyotaLoginError,), "login error"),
]


def _read_odometer_km(vehicle: Vehicle) -> float | None:
    """Return this cycle's odometer reading in km, or None if unavailable."""
    try:
        telemetry = vehicle._endpoint_data.get("telemetry")  # noqa: SLF001
        payload = getattr(telemetry, "payload", None)
        odo_obj = getattr(payload, "odometer", None) if payload else None
        if odo_obj is not None and odo_obj.value is not None:
            return float(odo_obj.value)
    except AttributeError, TypeError, ValueError:
        return None
    return None


class FleetDataFetcher(StatusRefreshMixin):
    """Fetch and cache Toyota data for all vehicles of one config entry.

    ``async_get_vehicle_data`` is the coordinator's update method. The per-VIN
    state lives in ``diag_bucket`` (owned by ``hass.data``) so that it survives
    a config entry reload.
    """

    def __init__(  # noqa: PLR0913
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        *,
        client: MyT,
        diag_bucket: dict[str, Any],
        vehicle_list_store: VehicleListStore,
        trips_manager: RecentTripsManager,
    ) -> None:
        """Bind the fetcher to its entry and read the per-entry options."""
        self.hass = hass
        self.entry = entry
        self.client = client
        self.diag_bucket = diag_bucket
        self.vehicle_list_store = vehicle_list_store
        self.trips_manager = trips_manager
        self.metric_values: bool = entry.data[CONF_METRIC_VALUES]

        # Per-vehicle retain state. Keyed by VIN. The latest successful
        # VehicleData for each car is kept so that when ONE car's refresh
        # fails (e.g. Toyota 429s partway through the fleet sweep) we can
        # keep that car visible with its last fresh data + a diagnostic
        # last_error timestamp/code, while the other cars get fresh data.
        # Without this, any single transient Toyota failure flips the
        # entire fleet to unavailable.
        #
        # Three additional pieces of state are surfaced as HA sensors:
        # - last_successful_fetch: when this car's data was last fresh
        # - last_error_time: when this car last hit a Toyota-side error
        # - last_error_code: the HTTP status or exception class of that error
        #
        # Gated behind CONF_RETAIN_ON_TRANSIENT_FAILURE so users who rely
        # on "unavailable" state transitions in their automations can opt
        # out. Default off for backward compatibility.
        self.retain_on_transient: bool = entry.options.get(
            CONF_RETAIN_ON_TRANSIENT_FAILURE, DEFAULT_RETAIN_ON_TRANSIENT_FAILURE
        )
        # Smart-refresh strategy options. See refresh_strategy.py for the design.
        self.enable_status_refresh: bool = entry.options.get(
            CONF_ENABLE_STATUS_REFRESH, DEFAULT_ENABLE_STATUS_REFRESH
        )
        self.auto_disabled_status_refresh: bool = entry.options.get(
            CONF_AUTO_DISABLED_STATUS_REFRESH, DEFAULT_AUTO_DISABLED_STATUS_REFRESH
        )
        self.idle_wake_hours: int = entry.options.get(
            CONF_IDLE_WAKE_HOURS, DEFAULT_IDLE_WAKE_HOURS
        )
        self.failed_wake_threshold: int = entry.options.get(
            CONF_FAILED_WAKE_THRESHOLD, DEFAULT_FAILED_WAKE_THRESHOLD
        )
        self.max_cache_age_minutes: int = entry.options.get(
            CONF_MAX_CACHE_AGE_MINUTES, DEFAULT_MAX_CACHE_AGE_MINUTES
        )
        self.post_count_per_stop: int = entry.options.get(
            CONF_POST_COUNT_PER_STOP, DEFAULT_POST_COUNT_PER_STOP
        )

        # Pending service-call requests, keyed by VIN. The service handler sets a
        # value here and reload-triggers the coordinator; the next cycle picks it
        # up via the strategy's user_service_call_pending input. The dict value is
        # the user-supplied wake-poll budget in seconds (services.yaml exposes
        # `timeout_seconds`, default 60); non-service triggers (just_stopped,
        # idle_wake, ...) fall through to STRATEGY_DEFAULT_WAKE_TIMEOUT_S.
        self.pending_service_calls: dict[str, int] = diag_bucket.setdefault(
            "pending_service_calls", {}
        )
        self.last_good_per_vin: dict[str, VehicleData] = diag_bucket[
            "last_good_per_vin"
        ]
        self.last_fetch_time_per_vin: dict[str, datetime] = diag_bucket[
            "last_fetch_time_per_vin"
        ]
        self.last_error_per_vin: dict[str, tuple[datetime, str]] = diag_bucket[
            "last_error_per_vin"
        ]

    def _error_code(self, exc: BaseException) -> str:
        """Derive a short error-code string for the last_error sensor."""
        if isinstance(exc, ToyotaLoginError) and (status := _login_server_status(exc)):
            return f"HTTP {status}"
        msg = str(exc)
        # Toyota 429s embed the status code in the ToyotaApiError message:
        # "Request Failed. 429, {...}." Extract it when present.
        for code in ("403", "429", "500", "502", "503", "504"):
            if f"Request Failed. {code}," in msg:
                return f"HTTP {code}"
        for exc_types, label in _EXCEPTION_CODE_MAP:
            if isinstance(exc, exc_types):
                return label
        return type(exc).__name__

    def _build_vehicle_data_from_cache(self, vin: str) -> VehicleData:
        """Return a copy of the last-good VehicleData for a vin.

        Refreshes error/timestamp fields. The Vehicle object itself is the
        cached one, so all downstream sensors see the last good values.
        """
        cached = self.last_good_per_vin[vin]
        err = self.last_error_per_vin.get(vin)
        return VehicleData(
            data=cached["data"],
            statistics=cached["statistics"],
            metric_values=cached["metric_values"],
            last_successful_fetch=self.last_fetch_time_per_vin.get(vin),
            last_error_time=err[0] if err else None,
            last_error_code=err[1] if err else None,
            is_cached=True,
        )

    def _rebuild_persisted_vehicles(self, code: str) -> list[Vehicle] | None:
        """Rebuild a cold-start fallback fleet from the persisted GUID cache."""
        if self.last_good_per_vin:
            return None
        if not self.vehicle_list_store.get():
            return None
        try:
            vehicles = self.vehicle_list_store.rebuild_vehicles(
                self.client._api,  # noqa: SLF001
                metric=self.metric_values,
            )
        except TypeError, ValidationError:
            _LOGGER.exception("Toyota persisted vehicle list validation error")
            return None
        _LOGGER.warning(
            "Toyota get_vehicles failed on cold start (%s); using persisted "
            "vehicle list from last successful run",
            code,
        )
        # This account-level snapshot can lag add/remove events while `/guid`
        # is flaky; the next successful live get_vehicles() call overwrites it
        # and self-heals the cache.
        return vehicles

    async def _call_tagged(
        self, endpoint_name: str, vin: str | None, coro: Awaitable[_T]
    ) -> _T:
        """Await a pytoyoda call, tagging any exception with the endpoint name.

        Lets us see per-endpoint 429 distribution in the HA log, e.g.
        ``Toyota 429 on week_summary for vin=...012600``. Needed to interpret
        the inter-call spacing sweep - if one endpoint 429s disproportionately,
        spacing alone won't fix it and we pivot.
        """
        try:
            return await coro
        except BaseException as ex:
            code = self._error_code(ex)
            vin_tail = f"...{vin[-6:]}" if vin else "<no-vin>"
            _LOGGER.warning("Toyota %s on %s for vin=%s", code, endpoint_name, vin_tail)
            raise

    async def _refresh_one_vehicle(self, vehicle: Vehicle) -> VehicleData:
        """Fetch one vehicle's full data.

        Does NOT catch exceptions; caller decides retain-vs-propagate policy
        based on config toggle. Each pytoyoda call is tagged via _call_tagged
        so per-endpoint failure distribution is visible in the log.

        Smart-refresh strategy (see refresh_strategy.py) gates whether we
        issue a POST /refresh-status and how we fetch /status. The strategy
        is consulted AFTER vehicle.update() runs so it can see this cycle's
        odometer for movement detection.
        """
        vin = vehicle.vin
        await self._update_non_status_endpoints(vehicle, vin)
        odometer_km = _read_odometer_km(vehicle)

        state = self._build_vin_state(vin) if vin else VinState()
        # pending_service_calls maps VIN to the user-supplied wake timeout
        # in seconds. Presence in the dict means "service call pending"; the
        # value is forwarded to _execute_post_then_get for the wake budget.
        service_timeout = self.pending_service_calls.pop(vin, None) if vin else None
        decision = self._decide(vin, state, odometer_km, service_timeout)

        # Enact the /status decision.
        if vin:
            await self._enact_decision(vehicle, vin, state, decision, service_timeout)
            self._persist_status_for_cache(vehicle, vin)

        # Recent-trips manager. No-op when CONF_MAX_RECENT_TRIPS is 0
        # (auto-fetch disabled). Independent of the /status decision; uses the
        # same trigger info so we fetch trips only on stop-event ticks
        # (just_stopped + conditional followup).
        await self.trips_manager.async_maybe_refresh(vehicle, vin, decision)

        # Movement / sensor state.
        state.was_moving_last_cycle = (
            state.last_odometer_km is not None
            and odometer_km is not None
            and odometer_km != state.last_odometer_km
        )
        state.last_odometer_km = odometer_km
        if vin:
            self._persist_cycle_state(vin, state, decision)

        statistics = await self._fetch_statistics(vehicle, vin) if vin else None
        return self._build_fresh_vehicle_data(vehicle, statistics)

    async def _update_non_status_endpoints(
        self, vehicle: Vehicle, vin: str | None
    ) -> None:
        """Fetch every endpoint EXCEPT /status.

        The strategy decides the /status path later; calling it inside
        vehicle.update() risks a 429+APIGW-403 from a stale cache that we can
        avoid entirely by POSTing first OR by serving from cache. Note:
        vehicle.update() also populates _endpoint_data["telemetry"], which we
        read for odometer.

        Bounded so a slow/flaky non-status endpoint can't stall first_refresh
        past HA's setup budget. On timeout the TimeoutError propagates to the
        caller's per-vehicle handler, which serves cache or a stub - same
        degrade path as any other transient Toyota failure. A climate-settings
        (or other endpoint) HTTP 500 surfaces here as a ToyotaApiError/
        ToyotaInternalError - swallow it so a single bad endpoint doesn't fail
        the whole refresh; the rest of the snapshot still builds from cache.
        """
        try:
            await asyncio.wait_for(
                self._call_tagged(
                    "vehicle.update", vin, vehicle.update(skip=["status"])
                ),
                STATUS_FETCH_BUDGET_S,
            )
        except (ToyotaApiError, ToyotaInternalError) as ex:
            _LOGGER.warning(
                "vehicle.update partial failure for vin=...%s (%s), continuing",
                (vin or "")[-6:],
                self._error_code(ex),
            )

    def _decide(
        self,
        vin: str | None,
        state: VinState,
        odometer_km: float | None,
        service_timeout: int | None,
    ) -> RefreshDecision:
        """Ask the refresh strategy how to refresh /status this cycle."""
        service_pending = service_timeout is not None
        decision = decide(
            CycleSnapshot(
                now=dt_util.now(),
                current_odometer_km=odometer_km,
                state=state,
                options=self._strategy_options(),
                user_service_call_pending=service_pending,
            )
        )
        _LOGGER.debug(
            "smart_strategy vin=...%s action=%s trigger=%s service_pending=%s "
            "soft_disabled=%s pending_keys=%s",
            (vin or "")[-6:],
            decision.action.value,
            decision.trigger.value,
            service_pending,
            state.soft_disabled,
            list(self.pending_service_calls.keys()),
        )
        return decision

    def _persist_cycle_state(
        self, vin: str, state: VinState, decision: RefreshDecision
    ) -> None:
        """Persist the diagnostic state-name for the sensor + the VIN state."""
        self.diag_bucket["last_status_refresh_state_per_vin"][vin] = (
            decision.refresh_state.value
        )
        self.diag_bucket["last_status_refresh_trigger_per_vin"][vin] = (
            decision.trigger.value
        )
        self._persist_vin_state(vin, state)

    async def _fetch_statistics(
        self, vehicle: Vehicle, vin: str
    ) -> StatisticsData | None:
        """Fetch the day/week/month/year summaries, degrading on failure.

        Summaries are secondary telemetry: bound the whole block and degrade
        gracefully rather than letting a /v1/trips outage block setup or stub
        out the whole car. On timeout/API-error we hold the last-known
        statistics (or None) and still return this cycle's fresh status data.
        wait_for cancels the inner coro on timeout, which _call_tagged
        surfaces as a per-endpoint "cancelled" log.
        """
        try:
            return await asyncio.wait_for(
                self._fetch_summaries(vehicle, vin), SUMMARY_FETCH_BUDGET_S
            )
        except (
            asyncioexceptions.TimeoutError,
            ToyotaApiError,
            ToyotaInternalError,
            httpx.ConnectTimeout,
            httpcore.ConnectTimeout,
            httpx.ReadTimeout,
            ValidationError,
        ) as ex:
            # Degrade on ANY transient summary failure (matches the family
            # the per-vehicle handler treats as recoverable). NOT
            # CancelledError: a real outer cancel must propagate, and
            # wait_for already surfaces its own timeout as TimeoutError.
            cached_stats = (
                self.last_good_per_vin[vin]["statistics"]
                if vin in self.last_good_per_vin
                else None
            )
            _LOGGER.warning(
                "Toyota summary fetch for vin=...%s degraded (%s); "
                "holding %s statistics",
                vin[-6:],
                self._error_code(ex),
                "last-known" if cached_stats is not None else "no",
            )
            return cached_stats

    async def _fetch_summaries(self, vehicle: Vehicle, vin: str) -> StatisticsData:
        """Fetch the four summaries one after another.

        Serialised to avoid Toyota burst rate-limit. Firing these four summary
        calls in an asyncio.gather within the same event-loop tick reliably
        trips a 429 with {"description": "Unauthorized"} response bodies. See
        pytoyoda/ha_toyota#282.
        """
        return StatisticsData(
            day=await self._call_tagged(
                "day_summary", vin, vehicle.get_current_day_summary()
            ),
            week=await self._call_tagged(
                "week_summary", vin, vehicle.get_current_week_summary()
            ),
            month=await self._call_tagged(
                "month_summary", vin, vehicle.get_current_month_summary()
            ),
            year=await self._call_tagged(
                "year_summary", vin, vehicle.get_current_year_summary()
            ),
        )

    def _build_fresh_vehicle_data(
        self, vehicle: Vehicle, statistics: StatisticsData | None
    ) -> VehicleData:
        """Wrap this cycle's fresh vehicle data.

        NB: do NOT update last_fetch_time_per_vin here. We need commit
        semantics matching coordinator.data: if a later vehicle in the loop
        fails and we raise UpdateFailed, this vehicle's data is not visible
        to sensors - so its fetch timestamp must also not be visible, or
        users see the inconsistent "entity unavailable AND last fetch
        3 minutes ago" state. The caller updates last_fetch_time_per_vin
        only after the whole refresh has committed.
        """
        err = self.last_error_per_vin.get(vehicle.vin) if vehicle.vin else None
        return VehicleData(
            data=vehicle,
            statistics=statistics,
            metric_values=self.metric_values,
            last_successful_fetch=dt_util.now(),
            last_error_time=err[0] if err else None,
            last_error_code=err[1] if err else None,
            is_cached=False,
        )

    async def _fetch_vehicle_list(
        self,
    ) -> list[Vehicle]:
        """Step 1: fetch the account-level vehicle list, with recovery.

        On success returns the live (or persisted-fallback) vehicle list to
        hand off to Step 2. On a recovery path that already has the final
        answer (served cached/persisted fleet data as-is), raises
        _FleetFetchShortCircuit so the caller returns immediately without
        running Step 2. An auth failure raises ConfigEntryAuthFailed
        directly (not _FleetFetchShortCircuit) so that a token/credential
        failure discovered during a *periodic* refresh - not just initial
        setup - triggers Home Assistant's reauth flow instead of silently
        leaving every entity unavailable with no actionable prompt. See
        https://github.com/pytoyoda/ha_toyota/issues/269.
        """
        try:
            vehicles = await asyncio.wait_for(self.client.get_vehicles(), 15)
            self.vehicle_list_store.replace_from_vehicles(vehicles or [])
            await self.vehicle_list_store.save()
        except ToyotaLoginError as ex:
            if _login_server_status(ex) is not None:
                # Toyota's login service failed (5xx/429) while renewing the
                # token: transient, so recover like any other API outage.
                vehicles = self._recover_fleet_fetch_failure(
                    code=self._error_code(ex), ex=ex
                )
            else:
                # Credentials/token invalid - not transient, surface as auth
                # error so HA prompts the user to reauthenticate, whether this
                # happens during initial setup or a later periodic refresh.
                _LOGGER.exception("Toyota login error")
                raise ConfigEntryAuthFailed(ex) from ex
        except (
            ToyotaApiError,
            httpx.ConnectTimeout,
            httpcore.ConnectTimeout,
            asyncioexceptions.CancelledError,
            asyncioexceptions.TimeoutError,
            httpx.ReadTimeout,
        ) as ex:
            vehicles = self._recover_fleet_fetch_failure(
                code=self._error_code(ex), ex=ex
            )
        except ValidationError:
            _LOGGER.exception("Toyota validation error on get_vehicles")
            vehicles = self._recover_fleet_fetch_failure(
                code="validation error", ex=None
            )
        return vehicles or []

    def _recover_fleet_fetch_failure(
        self, *, code: str, ex: BaseException | None
    ) -> list[Vehicle]:
        """Choose a recovery path for a failed Step 1 get_vehicles() call.

        Raises _FleetFetchShortCircuit when recovery already produced (or is)
        the final result. Otherwise returns a persisted-fallback vehicle list
        for Step 2 to refresh normally.
        """
        now = dt_util.now()
        for vin in self.last_good_per_vin:
            self.last_error_per_vin[vin] = (now, code)
        if self.retain_on_transient and self.last_good_per_vin:
            _LOGGER.warning(
                "Toyota get_vehicles failed (%s); using cached fleet data", code
            )
            raise _FleetFetchShortCircuit(
                [
                    self._build_vehicle_data_from_cache(vin)
                    for vin in self.last_good_per_vin
                ]
            )
        if persisted_vehicles := self._rebuild_persisted_vehicles(code):
            return persisted_vehicles
        if ex is None:
            raise _FleetFetchShortCircuit(None)
        msg = f"Toyota get_vehicles failed: {ex}"
        raise UpdateFailed(msg) from ex

    async def _fetch_one_vehicle_data(self, vehicle: Vehicle) -> VehicleData:
        """Step 2 per-vehicle: refresh one vehicle, isolating its failures.

        A failure here becomes cached or stub VehicleData instead of
        aborting the whole refresh, so one bad car doesn't take down its
        siblings. Recovery honors the retain-on-transient toggle.
        """
        vin = vehicle.vin
        try:
            vehicle_data = await self._refresh_one_vehicle(vehicle)
            self.last_good_per_vin[vin] = vehicle_data
        except ToyotaLoginError as ex:
            if _login_server_status(ex) is not None:
                # Toyota's login service failed (5xx/429) while renewing the
                # token mid-sweep: transient, same as an API outage.
                return self._recover_one_vehicle_failure(vehicle, ex)
            # Token/credentials died mid-fleet-sweep (not just at the
            # initial get_vehicles() call). Same as the Step 1 case: this is
            # not transient, so surface it as an auth failure that triggers
            # HA's reauth flow instead of leaving this (and every later)
            # vehicle silently stuck unavailable. See
            # https://github.com/pytoyoda/ha_toyota/issues/269.
            _LOGGER.exception(
                "Toyota login error for vin=...%s", vin[-6:] if vin else "?"
            )
            raise ConfigEntryAuthFailed(ex) from ex
        except (
            ToyotaApiError,
            ToyotaInternalError,
            httpx.ConnectTimeout,
            httpcore.ConnectTimeout,
            asyncioexceptions.CancelledError,
            asyncioexceptions.TimeoutError,
            httpx.ReadTimeout,
            ValidationError,
            TypeError,
        ) as ex:
            return self._recover_one_vehicle_failure(vehicle, ex)
        return vehicle_data

    def _recover_one_vehicle_failure(
        self, vehicle: Vehicle, ex: BaseException
    ) -> VehicleData:
        """Record a transient per-vehicle failure and choose what to serve."""
        vin = vehicle.vin
        code = self._error_code(ex)
        self.last_error_per_vin[vin] = (dt_util.now(), code)
        _LOGGER.warning("Toyota refresh failed for vin=...%s (%s)", vin[-6:], code)
        if self.retain_on_transient and vin in self.last_good_per_vin:
            # retain=ON + cache available: serve stale cached data.
            return self._build_vehicle_data_from_cache(vin)
        # retain=OFF OR retain=ON with no cache yet: emit a stub
        # VehicleData. The Vehicle object came from get_vehicles() so it
        # has identity (vin, alias, device info) but no endpoint data
        # because vehicle.update() failed. Data sensors read through a
        # ToyotaBaseEntity.available override that checks
        # last_successful_fetch, so stubs render as unavailable without
        # raising UpdateFailed for the whole refresh. Siblings that
        # succeeded this cycle keep their fresh data - per-vehicle fault
        # isolation.
        return VehicleData(
            data=vehicle,
            statistics=None,
            metric_values=self.metric_values,
            last_successful_fetch=None,
            last_error_time=dt_util.now(),
            last_error_code=code,
            is_cached=False,
        )

    def _commit_fetch_timestamps(self, vehicle_informations: list[VehicleData]) -> None:
        """Record per-VIN fetch timestamps once a refresh cycle has survived.

        This is the only place last_fetch_time_per_vin is written, so it
        stays consistent with coordinator.data: both are updated iff the
        whole refresh succeeds. Cached entries (from the retain=ON path)
        carry None last_successful_fetch and are skipped.
        """
        for vd in vehicle_informations:
            if vd.get("is_cached"):
                continue
            vin = vd["data"].vin if vd.get("data") else None
            fetched = vd.get("last_successful_fetch")
            if vin and fetched is not None:
                self.last_fetch_time_per_vin[vin] = fetched

    async def async_get_vehicle_data(
        self,
    ) -> list[VehicleData] | None:
        """Fetch vehicle data from Toyota API, per-car error handling."""
        try:
            vehicles = await self._fetch_vehicle_list()
        except _FleetFetchShortCircuit as short_circuit:
            return short_circuit.result

        vehicle_informations = [
            await self._fetch_one_vehicle_data(vehicle)
            for vehicle in vehicles
            if vehicle and vehicle.vin is not None
        ]

        # If nothing useful to serve (no fresh fetch anywhere, no cache either),
        # match upstream behaviour: raise UpdateFailed so the coordinator flips
        # last_update_success=False and all data sensors become unavailable.
        # Diag sensors stay visible via their own always_available override.
        any_served = any(
            vd.get("is_cached") or vd.get("last_successful_fetch") is not None
            for vd in vehicle_informations
        )
        if not any_served:
            msg = "Toyota refresh failed for all vehicles"
            raise UpdateFailed(msg)

        self._commit_fetch_timestamps(vehicle_informations)
        _LOGGER.debug(vehicle_informations)
        return vehicle_informations
