"""Smart /status refresh (POST wake, GET poll, cache re-injection).

The part of the fetch cycle that decides how a vehicle's /status is refreshed.
See refresh_strategy.py for the decision logic itself.
"""

# pylint: disable=W0212

from __future__ import annotations

import asyncio
import asyncio.exceptions as asyncioexceptions
import contextlib
import logging
from datetime import timedelta
from typing import TYPE_CHECKING

import httpcore
import httpx
from homeassistant.util import dt as dt_util
from pydantic import ValidationError
from pytoyoda.exceptions import ToyotaApiError

from .const import (
    CONF_AUTO_DISABLED_STATUS_REFRESH,
)
from .refresh_strategy import (
    RefreshAction,
    RefreshDecision,
    RefreshTrigger,
    StrategyOptions,
    VinState,
    on_occurrence_advanced,
    on_post_layer1_result,
    on_post_layer1_success,
    on_wake_failed,
    transient_post_status,
)

if TYPE_CHECKING:
    from datetime import datetime

    from pytoyoda.models.endpoints.refresh_status import RefreshStatusResponseModel
    from pytoyoda.models.vehicle import Vehicle

_LOGGER = logging.getLogger(__name__)

# Default wake-poll budget in seconds. Used when POST_THEN_GET fires from a
# non-service trigger (just_stopped, just_stopped_followup, idle_wake) -
# i.e. the budget the strategy itself owns. Service-call triggers carry
# their own user-supplied timeout via pending_service_calls and override
# this default. Empirically the modem wakes within ~10-25s after a POST,
# so 25s is enough for ~3 polls at 10s spacing without burning extra
# requests against the gateway.
STRATEGY_DEFAULT_WAKE_TIMEOUT_S = 25

# Transient transport failures of the /status endpoint: 429s and timeouts are
# expected while the modem wakes up and must not fail the cycle.
_TRANSIENT_FETCH_ERRORS = (
    ToyotaApiError,
    httpx.ConnectTimeout,
    httpcore.ConnectTimeout,
    asyncioexceptions.TimeoutError,
    httpx.ReadTimeout,
)


def _post_return_code(post_response: RefreshStatusResponseModel | None) -> str | None:
    """Return the gateway returnCode of a refresh-status POST, if any."""
    payload = getattr(post_response, "payload", None) if post_response else None
    return getattr(payload, "return_code", None) if payload else None


def _status_occurrence_date(vehicle: Vehicle) -> datetime | None:
    """Return the occurrence_date of the vehicle's cached /status response."""
    status_data = vehicle._endpoint_data.get("status")  # noqa: SLF001
    payload = getattr(status_data, "payload", None)
    return getattr(payload, "occurrence_date", None)


class StatusRefreshMixin:
    """The /status refresh steps of FleetDataFetcher.

    Relies on the host class for ``hass``, ``entry``, ``diag_bucket``,
    ``last_good_per_vin``, the strategy option attributes and ``_call_tagged``.
    """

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
        return_code = _post_return_code(post_response)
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
            if should_auto_disable:
                self._auto_disable_status_refresh(vin, state)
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
        if not await self._poll_for_occurrence_advance(vehicle, vin, state, timeout_s):
            self._record_failed_wake(vin, state, opts)

    def _auto_disable_status_refresh(self, vin: str, state: VinState) -> None:
        """Persist the auto-disable flag to the config entry options.

        Triggers a listener-driven reload, which is fine - state survives via
        diag_bucket. Guarded against re-entrance: a service-call retry that
        still 500s would otherwise trip the threshold every cycle and trigger
        a redundant reload.
        """
        if self.entry.options.get(CONF_AUTO_DISABLED_STATUS_REFRESH, False):
            return
        self.hass.config_entries.async_update_entry(
            self.entry,
            options={**self.entry.options, CONF_AUTO_DISABLED_STATUS_REFRESH: True},
        )
        _LOGGER.warning(
            "Toyota auto-disabled smart refresh for vin=...%s "
            "after %d consecutive Layer 1 rejections",
            vin[-6:],
            state.consecutive_post_rejections,
        )

    async def _poll_for_occurrence_advance(
        self, vehicle: Vehicle, vin: str, state: VinState, timeout_s: int
    ) -> bool:
        """Poll GET /status until the occurrence_date advances or time runs out.

        Returns True once the occurrence_date advanced.
        """
        deadline = dt_util.now() + timedelta(seconds=timeout_s)
        previous_occurrence = state.last_status_occurrence_date
        while dt_util.now() < deadline:
            await asyncio.sleep(10)
            try:
                await self._call_tagged(
                    "post_status_poll", vin, vehicle.update(only=["status"])
                )
            except _TRANSIENT_FETCH_ERRORS:
                # 429s and timeouts here are expected mid-wake; loop again.
                continue
            occ = _status_occurrence_date(vehicle)
            if occ is not None:
                state.last_status_fetch_at = dt_util.now()
                if previous_occurrence is None or occ > previous_occurrence:
                    on_occurrence_advanced(state, occ)
                    return True
        return False

    def _record_failed_wake(
        self, vin: str, state: VinState, opts: StrategyOptions
    ) -> None:
        """Count a wake that did not advance the occurrence_date."""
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
        wake_timeout_s: int | None = None,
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
                STRATEGY_DEFAULT_WAKE_TIMEOUT_S
                if wake_timeout_s is None
                else wake_timeout_s,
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
        with contextlib.suppress(*_TRANSIENT_FETCH_ERRORS):
            await self._call_tagged("status_only", vin, vehicle.update(only=["status"]))
            occ = _status_occurrence_date(vehicle)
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
