"""Persistent full trip history per vehicle.

Keeps every trip ever fetched (deduplicated by Toyota trip id), independent
of the rolling recent-trips cache, so history survives Toyota's ~365-day
server-side retention. Backed by Home Assistant's Store helper
(``.storage/toyota.trips_history.<entry_id>``). Route polylines are not kept.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.helpers.storage import Store

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

HISTORY_VERSION = 1
HISTORY_KEY_PREFIX = "toyota.trips_history"


def _iso(value: object) -> str | None:
    if value is None:
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def _plain(value: object) -> object:
    """Make a value JSON-friendly (pydantic models, UUIDs, datetimes)."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if hasattr(value, "model_dump"):
        return _plain(value.model_dump(mode="python"))
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def compact_trip(shape: dict) -> dict | None:
    """Reduce a card-shaped trip to what the history keeps (no route polyline)."""
    trip_id = shape.get("id")
    if trip_id is None:
        return None
    out: dict[str, Any] = {
        "id": str(trip_id),
        "start_ts": _iso(shape.get("start_ts")),
        "end_ts": _iso(shape.get("end_ts")),
        "start": _plain(shape.get("start")),
        "end": _plain(shape.get("end")),
        "stats": _plain(shape.get("stats") or {}),
    }
    scores = shape.get("scores")
    if scores:
        out["scores"] = _plain(scores)
    behaviours = shape.get("behaviours")
    if behaviours:
        out["behaviours_count"] = len(behaviours)
    return out


class TripsHistoryStore:
    """Per-config-entry permanent trip history, indexed by VIN then trip id."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Bind the store to a config entry."""
        self._store: Store[dict[str, dict[str, dict]]] = Store(
            hass, version=HISTORY_VERSION, key=f"{HISTORY_KEY_PREFIX}.{entry_id}"
        )
        self._data: dict[str, dict[str, dict]] = {}
        self._loaded = False

    @property
    def loaded(self) -> bool:
        """Whether the history was read from disk yet."""
        return self._loaded

    async def load(self) -> None:
        """Read the history from disk. Idempotent."""
        raw = await self._store.async_load()
        self._data = raw if isinstance(raw, dict) else {}
        self._loaded = True

    async def save(self) -> None:
        """Persist the history to disk."""
        await self._store.async_save(self._data)

    def merge(self, vin: str, shapes: list[dict]) -> int:
        """Add trips not yet known for VIN. Returns how many were added."""
        bucket = self._data.setdefault(vin, {})
        added = 0
        for shape in shapes or []:
            trip = compact_trip(shape)
            if trip is None or trip["id"] in bucket:
                continue
            bucket[trip["id"]] = trip
            added += 1
        return added

    def get(self, vin: str) -> list[dict]:
        """All trips for VIN, newest first."""
        trips = list((self._data.get(vin) or {}).values())
        trips.sort(key=lambda t: t.get("start_ts") or "", reverse=True)
        return trips

    def count(self, vin: str) -> int:
        """Number of trips stored for VIN."""
        return len(self._data.get(vin) or {})
