"""Per-account Toyota data fetching for the DataUpdateCoordinator.

Holds the refresh cycle that used to live as closures inside
``async_setup_entry``: account-level vehicle list, per-vehicle fetch, the
smart /status refresh strategy and the retain-on-transient-failure recovery.
"""

# pylint: disable=W0212

from __future__ import annotations

import asyncio
import asyncio.exceptions as asyncioexceptions
import contextlib
import logging
import re
from datetime import datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, TypedDict, TypeVar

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
from .refresh_strategy import (
    CycleSnapshot,
    RefreshAction,
    RefreshDecision,
    RefreshTrigger,
    StrategyOptions,
    VinState,
    decide,
    on_occurrence_advanced,
    on_post_layer1_result,
    on_post_layer1_success,
    on_wake_failed,
    transient_post_status,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from pytoyoda.client import MyT
    from pytoyoda.models.endpoints.refresh_status import RefreshStatusResponseModel
    from pytoyoda.models.summary import Summary
    from pytoyoda.models.vehicle import Vehicle

    from .trips_manager import RecentTripsManager
    from .vehicle_list_cache import VehicleListStore

_LOGGER = logging.getLogger(__name__)

_T = TypeVar("_T")


# Default wake-poll budget in seconds. Used when POST_THEN_GET fires from a
# non-service trigger (just_stopped, just_stopped_followup, idle_wake) -
# i.e. the budget the strategy itself owns. Service-call triggers carry
# their own user-supplied timeout via pending_service_calls and override
# this default. Empirically the modem wakes within ~10-25s after a POST,
# so 25s is enough for ~3 polls at 10s spacing without burning extra
# requests against the gateway.
STRATEGY_DEFAULT_WAKE_TIMEOUT_S = 25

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


# pytoyoda builds login-flow failures as "<step> <status>, <body>." - e.g.
# "Authentication Failed. 502, <html>...". Used for pytoyoda releases that
# raise a plain ToyotaLoginError for every non-success login answer.
_LOGIN_FAILURE_STATUS = re.compile(
    r"^(?:Authentication Failed|Authorization failed|Token retrieval failed"
    r"|Token refresh failed)\. (\d{3}),"
)


def _login_server_status(ex: ToyotaLoginError) -> int | None:
    """Return the HTTP status if a login failure was a Toyota server error.

    A 5xx or 429 from Toyota's login service means the service is down or
    throttling, not that the credentials were rejected, so callers retry
    instead of starting a reauth flow. Newer pytoyoda raises
    ToyotaLoginServerError carrying ``status_code``; older releases only put
    the status in the message. Returns None for a real credential failure.
    """
    status = getattr(ex, "status_code", None)
    if not isinstance(status, int):
        match = _LOGIN_FAILURE_STATUS.match(str(ex))
        status = int(match.group(1)) if match else None
    if status is None:
        return None
    if (
        status == HTTPStatus.TOO_MANY_REQUESTS
        or status >= HTTPStatus.INTERNAL_SERVER_ERROR
    ):
        return status
    return None


class StatisticsData(TypedDict):
    """Representing Statistics data."""

    day: Summary | None
    week: Summary | None
    month: Summary | None
    year: Summary | None


class VehicleData(TypedDict):
    """Representing Vehicle data."""

    data: Vehicle
    statistics: StatisticsData | None
    metric_values: bool
    # Observability fields, populated by the coordinator regardless of the
    # CONF_RETAIN_ON_TRANSIENT_FAILURE toggle. Surfaced as timestamp +
    # diagnostic sensors so users can see when their car data was last fresh
    # and what the most recent Toyota-side hiccup was.
    last_successful_fetch: datetime | None
    last_error_time: datetime | None
    last_error_code: str | None
    # True when this poll's data is a cached fallback because the live fetch
    # failed. Used by downstream sensors as a diagnostic.
    is_cached: bool


class _FleetFetchShortCircuit(Exception):  # noqa: N818
    """Carries the final async_get_vehicle_data() result out of Step 1.

    Step 1 (fetching the account-level vehicle list) has several recovery
    paths that must return immediately without running Step 2 (per-vehicle
    refresh): auth failure (None), serving cached fleet data, or serving a
    persisted fleet snapshot verbatim. Raising this from the Step 1 helper
    keeps that branching out of async_get_vehicle_data's own body.
    """

    def __init__(self, result: list[VehicleData] | None) -> None:
        """Store the value async_get_vehicle_data should return."""
        super().__init__()
        self.result = result


_EXCEPTION_CODE_MAP: list[tuple[tuple[type[BaseException], ...], str]] = [
    ((httpx.ConnectTimeout, httpcore.ConnectTimeout), "connect timeout"),
    ((httpx.ReadTimeout, asyncioexceptions.TimeoutError), "read timeout"),
    ((asyncioexceptions.CancelledError,), "cancelled"),
    ((ToyotaApiError,), "api error"),
    ((ToyotaLoginError,), "login error"),
]


class FleetDataFetcher:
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

    def _build_vin_state(self, vin: str) -> VinState:
        """Read the per-VIN diag dicts into a VinState snapshot for decide()."""
        return VinState(
            last_odometer_km=self.diag_bucket["last_odometer_km_per_vin"].get(vin),
            was_moving_last_cycle=self.diag_bucket["was_moving_last_cycle_per_vin"].get(
                vin, False
            ),
            last_status_occurrence_date=self.diag_bucket[
                "last_status_occurrence_date_per_vin"
            ].get(vin),
            last_status_fetch_at=self.diag_bucket["last_status_fetch_at_per_vin"].get(
                vin
            ),
            last_post_attempt_at=self.diag_bucket["last_post_attempt_at_per_vin"].get(
                vin
            ),
            consecutive_failed_wakes=self.diag_bucket[
                "consecutive_failed_wakes_per_vin"
            ].get(vin, 0),
            consecutive_post_rejections=self.diag_bucket[
                "consecutive_post_rejections_per_vin"
            ].get(vin, 0),
            soft_disabled=self.diag_bucket["soft_disabled_per_vin"].get(vin, False),
            remaining_post_cycles=self.diag_bucket["remaining_post_cycles_per_vin"].get(
                vin, 0
            ),
            has_cached_response=vin in self.last_good_per_vin,
        )

    def _persist_vin_state(self, vin: str, state: VinState) -> None:
        """Mirror VinState back into the diag bucket dicts."""
        self.diag_bucket["last_odometer_km_per_vin"][vin] = state.last_odometer_km
        self.diag_bucket["was_moving_last_cycle_per_vin"][vin] = (
            state.was_moving_last_cycle
        )
        self.diag_bucket["last_status_occurrence_date_per_vin"][vin] = (
            state.last_status_occurrence_date
        )
        self.diag_bucket["last_status_fetch_at_per_vin"][vin] = (
            state.last_status_fetch_at
        )
        self.diag_bucket["last_post_attempt_at_per_vin"][vin] = (
            state.last_post_attempt_at
        )
        self.diag_bucket["consecutive_failed_wakes_per_vin"][vin] = (
            state.consecutive_failed_wakes
        )
        self.diag_bucket["consecutive_post_rejections_per_vin"][vin] = (
            state.consecutive_post_rejections
        )
        self.diag_bucket["soft_disabled_per_vin"][vin] = state.soft_disabled
        self.diag_bucket["remaining_post_cycles_per_vin"][vin] = (
            state.remaining_post_cycles
        )

    def _strategy_options(
        self,
    ) -> StrategyOptions:
        return StrategyOptions(
            enable_status_refresh=self.enable_status_refresh,
            auto_disabled_status_refresh=self.auto_disabled_status_refresh,
            idle_wake_hours=self.idle_wake_hours,
            failed_wake_threshold=self.failed_wake_threshold,
            max_cache_age_minutes=self.max_cache_age_minutes,
            post_count_per_stop=self.post_count_per_stop,
        )

    async def _post_refresh_status(
        self, vehicle: Vehicle, vin: str
    ) -> tuple[RefreshStatusResponseModel | None, str | None]:
        """Issue the wake POST; classify failures as transient or counted.

        Returns (response, transient_status). response is None when the POST
        raised after pytoyoda's retries were exhausted - the caller treats
        that the same as a non-"000000" returnCode ("gateway will not process
        this POST"); _call_tagged has already logged the underlying error.
        transient_status is "403"/"429" for transient transport failures:
        429 is throttling and 403 is what Toyota returns fleet-wide when an
        endpoint's entitlement or mapping breaks (e.g. the 2026-06
        /v1/global/remote retirement). Both recover without user action, so
        they must not advance the auto-disable counter the way a persistent
        per-vehicle 5xx does. A 200 whose body fails to parse (pydantic
        ValidationError, or json.JSONDecodeError -> ValueError) is counted
        like any other rejection instead of stubbing the whole vehicle.
        """
        try:
            response = await self._call_tagged(
                "refresh_status", vin, vehicle.refresh_status()
            )
        except ToyotaApiError as err:
            status = transient_post_status(str(err))
            if status:
                _LOGGER.debug(
                    "Toyota refresh-status transient failure (%s) for "
                    "vin=...%s; not counted toward auto-disable",
                    status,
                    vin[-6:],
                )
            return None, status
        except (
            httpx.ConnectTimeout,
            httpcore.ConnectTimeout,
            asyncioexceptions.TimeoutError,
            httpx.ReadTimeout,
            ValidationError,
            ValueError,
        ):
            return None, None
        return response, None

    async def _post_failure_status_fallback(
        self, vehicle: Vehicle, vin: str, state: VinState, transient_status: str | None
    ) -> None:
        """Bare GET after a failed wake POST so /status still refreshes.

        Matches the HARD_DISABLED legacy path, with the normal GET-path
        bookkeeping (last_status_fetch_at / occurrence_date). Skipped when
        the POST failed with 429: pytoyoda already burned its 4-attempt
        backoff against a throttled gateway, and the GET would add four more.
        """
        if transient_status == "429":
            return
        await self._execute_get_only(vehicle, vin, state)

    def _clear_auto_disable(self, vin: str) -> None:
        """Lift HARD_DISABLED_AUTO; the strategy returns to ACTIVE next cycle."""
        if not self.entry.options.get(CONF_AUTO_DISABLED_STATUS_REFRESH, False):
            return
        self.hass.config_entries.async_update_entry(
            self.entry,
            options={
                **self.entry.options,
                CONF_AUTO_DISABLED_STATUS_REFRESH: False,
            },
        )
        _LOGGER.info(
            "Toyota auto-disable cleared for vin=...%s after successful "
            "service-call POST",
            vin[-6:],
        )

    async def _execute_post_then_get(
        self,
        vehicle: Vehicle,
        vin: str,
        state: VinState,
        timeout_s: int = STRATEGY_DEFAULT_WAKE_TIMEOUT_S,
        *,
        via_service_call: bool = False,
    ) -> None:
        """Issue POST /refresh-status, then poll GET /status until cache advances.

        Polls until ``occurrence_date`` advances or ``timeout_s`` seconds expire.
        Defaults to STRATEGY_DEFAULT_WAKE_TIMEOUT_S for non-service triggers;
        service-call triggers pass through the user-supplied
        ``timeout_seconds`` from services.yaml. Mutates state in place per the
        caller contract in refresh_strategy.py. Pytoyoda's controller already
        retries 429/5xx with exponential backoff, so this loop only iterates
        if the gateway returned 200 with a stale occurrence_date (legitimate
        "POST accepted but cache not yet warm").

        On POST failure (exception OR non-"000000" returnCode): record a
        Layer 1 rejection, possibly auto-disable, then fall back to a bare
        GET so /status entities still refresh this cycle. See ha_toyota#293.
        On POST success: clear any prior auto-disable flag so a service-call
        retry (or a transient-5xx recovery) restores normal operation
        without requiring the user to toggle the option manually.
        """
        opts = self._strategy_options()
        post_response, transient_status = await self._post_refresh_status(vehicle, vin)
        state.last_post_attempt_at = dt_util.now()

        # Layer 1: gateway-level acceptance. payload.return_code "000000" =
        # accepted; anything else (or no response = exception path) =
        # vehicle does not support refresh-status this cycle.
        payload = getattr(post_response, "payload", None) if post_response else None
        return_code = getattr(payload, "return_code", None) if payload else None

        if return_code != "000000":
            should_auto_disable = on_post_layer1_result(
                state, opts, transient=transient_status is not None
            )
            if post_response is not None:
                # 200 OK with non-000000 returnCode (gateway-level rejection).
                _LOGGER.warning(
                    "Toyota refresh-status rejected for vin=...%s (returnCode=%s)",
                    vin[-6:],
                    return_code,
                )
            if should_auto_disable and not self.entry.options.get(
                CONF_AUTO_DISABLED_STATUS_REFRESH, False
            ):
                # Persist auto-disable to config_entry.options. Triggers a
                # listener-driven reload, which is fine - state survives
                # via diag_bucket. Guarded against re-entrance: a service-
                # call retry that still 500s would otherwise trip the
                # threshold every cycle and trigger a redundant reload.
                self.hass.config_entries.async_update_entry(
                    self.entry,
                    options={
                        **self.entry.options,
                        CONF_AUTO_DISABLED_STATUS_REFRESH: True,
                    },
                )
                _LOGGER.warning(
                    "Toyota auto-disabled smart refresh for vin=...%s "
                    "after %d consecutive Layer 1 rejections",
                    vin[-6:],
                    state.consecutive_post_rejections,
                )
            await self._post_failure_status_fallback(
                vehicle, vin, state, transient_status
            )
            return
        on_post_layer1_success(state)
        # Auto-recovery from HARD_DISABLED_AUTO: a successful SERVICE-CALL
        # POST proves the gateway can process this endpoint. The flag is
        # entry-wide while rejection counters are per-VIN, so only the
        # explicit user retry may clear it - a healthy sibling vehicle's
        # cadence POST must not undo an auto-disable earned by a
        # persistently rejecting one.
        if via_service_call:
            self._clear_auto_disable(vin)

        # Layer 2: poll for occurrence_date advancement.
        deadline = dt_util.now() + timedelta(seconds=timeout_s)
        previous_occurrence = state.last_status_occurrence_date
        while dt_util.now() < deadline:
            await asyncio.sleep(10)
            try:
                await self._call_tagged(
                    "post_status_poll", vin, vehicle.update(only=["status"])
                )
            except (
                ToyotaApiError,
                httpx.ConnectTimeout,
                httpcore.ConnectTimeout,
                asyncioexceptions.TimeoutError,
                httpx.ReadTimeout,
            ):
                # 429s and timeouts here are expected mid-wake; loop again.
                continue
            status_data = vehicle._endpoint_data.get("status")  # noqa: SLF001
            occ = (
                getattr(getattr(status_data, "payload", None), "occurrence_date", None)
                if status_data is not None
                else None
            )
            if occ is not None:
                state.last_status_fetch_at = dt_util.now()
                if previous_occurrence is None or occ > previous_occurrence:
                    on_occurrence_advanced(state, occ)
                    return
        # Loop expired without advancement.
        on_wake_failed(state, opts)
        if state.soft_disabled:
            _LOGGER.warning(
                "Toyota soft-disabled status refresh for vin=...%s "
                "(%d consecutive failed wakes)",
                vin[-6:],
                state.consecutive_failed_wakes,
            )

    async def _enact_decision(
        self,
        vehicle: Vehicle,
        vin: str,
        state: VinState,
        decision: RefreshDecision,
        wake_timeout_s: int = STRATEGY_DEFAULT_WAKE_TIMEOUT_S,
    ) -> None:
        """Execute the per-action /status path for one VIN.

        POST_THEN_GET also manages the cycle-based followup counter per the
        strategy's caller contract: JUST_STOPPED initialises it, followup
        cycles decrement, SERVICE_CALL / IDLE_WAKE leave it alone.

        ``wake_timeout_s`` is forwarded to :func:`_execute_post_then_get` for
        the SERVICE_CALL trigger (carrying the user-supplied timeout from
        services.yaml). All other triggers fall through to the default.
        """
        if decision.action is RefreshAction.POST_THEN_GET:
            if decision.trigger is RefreshTrigger.JUST_STOPPED:
                state.remaining_post_cycles = max(0, self.post_count_per_stop - 1)
            elif decision.trigger is RefreshTrigger.JUST_STOPPED_FOLLOWUP:
                state.remaining_post_cycles = max(0, state.remaining_post_cycles - 1)
            await self._execute_post_then_get(
                vehicle,
                vin,
                state,
                wake_timeout_s,
                via_service_call=decision.trigger is RefreshTrigger.SERVICE_CALL,
            )
        elif decision.action is RefreshAction.GET_ONLY:
            await self._execute_get_only(vehicle, vin, state)
        elif decision.action is RefreshAction.HARD_DISABLED:
            # Legacy path: include /status in the standard sweep. Routed
            # through _execute_get_only (not a bare vehicle.update()) so the
            # diagnostic bookkeeping (last_status_fetch_at /
            # last_status_occurrence_date) still advances here. Without this,
            # status_last_reported_by_car never populates for the lifetime of
            # a user- or auto-disabled entry, even though /status itself
            # keeps refreshing fine every cycle.
            await self._execute_get_only(vehicle, vin, state)
        # SERVE_FROM_CACHE: no new fetch; the cached response gets re-injected
        # via _persist_status_for_cache() below.

    async def _execute_get_only(
        self, vehicle: Vehicle, vin: str, state: VinState
    ) -> None:
        """Issue GET /status only.

        Updates ``state.last_status_fetch_at`` on success and advances the
        cached occurrence_date if the gateway returned a newer one. Stale-cache
        429s and read-timeouts are swallowed: the rest of vehicle data is fresh
        and LockStatus serves from the previous cycle's cached value.
        """
        with contextlib.suppress(
            ToyotaApiError,
            httpx.ConnectTimeout,
            httpcore.ConnectTimeout,
            asyncioexceptions.TimeoutError,
            httpx.ReadTimeout,
        ):
            await self._call_tagged("status_only", vin, vehicle.update(only=["status"]))
            status_data = vehicle._endpoint_data.get("status")  # noqa: SLF001
            occ = (
                getattr(
                    getattr(status_data, "payload", None),
                    "occurrence_date",
                    None,
                )
                if status_data
                else None
            )
            if occ is not None:
                state.last_status_fetch_at = dt_util.now()
                if (
                    state.last_status_occurrence_date is None
                    or occ > state.last_status_occurrence_date
                ):
                    on_occurrence_advanced(state, occ)

    def _persist_status_for_cache(self, vehicle: Vehicle, vin: str) -> None:
        """Mirror this cycle's /status response into the diag-bucket cache.

        If the cycle fetched /status, snapshot it for future SERVE_FROM_CACHE
        cycles. If it didn't (POST flow skipped, or cache-only this cycle),
        re-inject the previously cached response into this cycle's fresh
        Vehicle so lock/door/window sensors keep their last-known values
        instead of falling to "unknown".
        """
        cached_status = vehicle._endpoint_data.get("status")  # noqa: SLF001
        if cached_status is not None:
            self.diag_bucket["last_status_response_per_vin"][vin] = cached_status
            return
        cached = self.diag_bucket["last_status_response_per_vin"].get(vin)
        if cached is not None:
            vehicle._endpoint_data["status"] = cached  # noqa: SLF001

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

        # Phase 1: fetch every endpoint EXCEPT /status. The strategy decides
        # the /status path below; calling it inside vehicle.update() risks a
        # 429+APIGW-403 from a stale cache that we can avoid entirely by
        # POSTing first OR by serving from cache. Note: vehicle.update() also
        # populates _endpoint_data["telemetry"], which we read for odometer.
        # Bounded so a slow/flaky non-status endpoint can't stall first_refresh
        # past HA's setup budget. On timeout the TimeoutError propagates to the
        # caller's per-vehicle handler, which serves cache or a stub - same
        # degrade path as any other transient Toyota failure. A climate-settings
        # (or other endpoint) HTTP 500 surfaces here as a ToyotaApiError/
        # ToyotaInternalError - swallow it so a single bad endpoint doesn't fail
        # the whole refresh; the rest of the snapshot still builds from cache.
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

        # Build snapshot for the strategy.
        current_odometer_km: float | None = None
        try:
            telemetry = vehicle._endpoint_data.get("telemetry")  # noqa: SLF001
            payload = getattr(telemetry, "payload", None)
            odo_obj = getattr(payload, "odometer", None) if payload else None
            if odo_obj is not None and odo_obj.value is not None:
                current_odometer_km = float(odo_obj.value)
        except AttributeError, TypeError, ValueError:
            current_odometer_km = None

        state = self._build_vin_state(vin) if vin else VinState()
        # pending_service_calls maps VIN to the user-supplied wake timeout
        # in seconds. Presence in the dict means "service call pending"; the
        # value is forwarded to _execute_post_then_get for the wake budget.
        service_timeout = self.pending_service_calls.pop(vin, None) if vin else None
        service_pending = service_timeout is not None
        decision = decide(
            CycleSnapshot(
                now=dt_util.now(),
                current_odometer_km=current_odometer_km,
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

        # Phase 2: enact the /status decision.
        if vin:
            wake_timeout_s = (
                service_timeout
                if service_timeout is not None
                else STRATEGY_DEFAULT_WAKE_TIMEOUT_S
            )
            await self._enact_decision(vehicle, vin, state, decision, wake_timeout_s)

        if vin:
            self._persist_status_for_cache(vehicle, vin)

        # Phase 2b: recent-trips manager.
        # No-op when CONF_MAX_RECENT_TRIPS is 0 (auto-fetch disabled).
        # Independent of the /status decision; uses the same trigger info so
        # we fetch trips only on stop-event ticks (just_stopped + conditional
        # followup).
        await self.trips_manager.async_maybe_refresh(vehicle, vin, decision)

        # Movement / sensor state.
        car_currently_moving = (
            state.last_odometer_km is not None
            and current_odometer_km is not None
            and current_odometer_km != state.last_odometer_km
        )
        state.last_odometer_km = current_odometer_km
        state.was_moving_last_cycle = car_currently_moving

        # Persist diagnostic state-name for the sensor + commit the rest.
        if vin:
            self.diag_bucket["last_status_refresh_state_per_vin"][vin] = (
                decision.refresh_state.value
            )
            self.diag_bucket["last_status_refresh_trigger_per_vin"][vin] = (
                decision.trigger.value
            )
            self._persist_vin_state(vin, state)

        statistics: StatisticsData | None = None
        if vin is not None:
            # Serialised to avoid Toyota burst rate-limit. Firing these four
            # summary calls in an asyncio.gather within the same event-loop
            # tick reliably trips a 429 with {"description": "Unauthorized"}
            # response bodies. See pytoyoda/ha_toyota#282.
            async def _fetch_summaries() -> StatisticsData:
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

            # Summaries are secondary telemetry: bound the whole block and
            # degrade gracefully rather than letting a /v1/trips outage block
            # setup or stub out the whole car. On timeout/API-error we hold the
            # last-known statistics (or None) and still return this cycle's
            # fresh status data. wait_for cancels the inner coro on timeout,
            # which _call_tagged surfaces as a per-endpoint "cancelled" log.
            try:
                statistics = await asyncio.wait_for(
                    _fetch_summaries(), SUMMARY_FETCH_BUDGET_S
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
                statistics = cached_stats
        now = dt_util.now()
        # NB: do NOT update last_fetch_time_per_vin here. We need commit
        # semantics matching coordinator.data: if a later vehicle in the loop
        # fails and we raise UpdateFailed, this vehicle's data is not visible
        # to sensors - so its fetch timestamp must also not be visible, or
        # users see the inconsistent "entity unavailable AND last fetch
        # 3 minutes ago" state. The caller updates last_fetch_time_per_vin
        # only after the whole refresh has committed.
        err = self.last_error_per_vin.get(vehicle.vin) if vehicle.vin else None
        return VehicleData(
            data=vehicle,
            statistics=statistics,
            metric_values=self.metric_values,
            last_successful_fetch=now,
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
