"""Shared types and helpers for the Toyota data fetching."""

from __future__ import annotations

import re
from http import HTTPStatus
from typing import TYPE_CHECKING, TypedDict

if TYPE_CHECKING:
    from datetime import datetime

    from pytoyoda.exceptions import ToyotaLoginError
    from pytoyoda.models.summary import Summary
    from pytoyoda.models.vehicle import Vehicle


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
