"""Constants for the Toyota Connected Services integration."""

from homeassistant.const import Platform

# PLATFORMS SUPPORTED
PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.DEVICE_TRACKER,
    Platform.SENSOR,
    Platform.CLIMATE,
    Platform.LOCK,
    Platform.SELECT,
    Platform.SWITCH,
]

# CONFIG ENTRY SCHEMA
# 1.2 repairs entries whose title was stored as a 1-tuple; the migration
# lives in async_migrate_entry.
CONFIG_ENTRY_VERSION = 1
CONFIG_ENTRY_MINOR_VERSION = 2

# INTEGRATION ATTRIBUTES
DOMAIN = "toyota"
NAME = "Toyota Connected Services"
ISSUES_URL = "https://github.com/pytoyoda/ha_toyota/issues"

# RemoteDisplayStatus enum (reverse-engineered from the MyToyota app, where the
# ordinal == backendValue). The app gates ALL remote commands on this being
# ACTIVATED (7); in any other state the gateway may ACCEPT a command while the
# car silently does nothing. Surfaced in diagnostics so a "command ran but
# nothing happened" report is explainable without a debug-log round-trip.
REMOTE_DISPLAY_NAMES = {
    0: "UNKNOWN",
    1: "AUTH_REQUIRED",
    2: "SUBSCRIPTION_CANCELLED_REMOTE_USER",
    3: "SUBSCRIPTION_CANCELLED_PRIMARY_USER",
    4: "FAILED",
    5: "PENDING",
    6: "ERROR",
    7: "ACTIVATED",
    8: "SUBSCRIPTION_EXPIRED_REMOTE_USER",
    9: "SUBSCRIPTION_EXPIRED_PRIMARY_USER",
    10: "STOLEN_LOST_VEHICLE",
}

# CONF
CONF_BRAND = "Brand"
CONF_BRAND_MAPPING = {"T": "Toyota", "L": "Lexus", "S": "Subaru"}
CONF_METRIC_VALUES = "use_metric_values"
# When True, per-vehicle cached data is returned on transient coordinator
# failures (Toyota 429, connection timeouts, read timeouts) instead of
# flipping entities to unavailable. Off by default for backward compatibility.
CONF_RETAIN_ON_TRANSIENT_FAILURE = "retain_on_transient_failure"
DEFAULT_RETAIN_ON_TRANSIENT_FAILURE = False

# Smart status refresh strategy. POSTs /v1/global/remote/refresh-status to
# wake the car's modem before reading /status, mimicking the Toyota mobile
# app's two-stage protocol. Reduces stuck-stale lock/door state and 429s.
# Off = stop the automatic cadence; explicit refresh_vehicle_status service
# calls still go through (per HA polling-toggle convention). See
# rate-limit-remediation-plan.md Addendum 4.
CONF_ENABLE_STATUS_REFRESH = "enable_status_refresh"
DEFAULT_ENABLE_STATUS_REFRESH = True
# Set automatically when the gateway repeatedly rejects the POST (vehicle
# does not support refresh-status). Cleared by either: (a) a successful
# service-call POST proving the gateway works, or (b) the user toggling
# CONF_ENABLE_STATUS_REFRESH OFF then ON. Hidden in the UI.
CONF_AUTO_DISABLED_STATUS_REFRESH = "auto_disabled_status_refresh"
DEFAULT_AUTO_DISABLED_STATUS_REFRESH = False
CONF_IDLE_WAKE_HOURS = "idle_wake_hours"
# Hours between idle-wake POSTs. 0 disables the feature entirely (off by
# default); 1-72 = wake every N hours when the car has not moved. Combines
# what was previously a separate boolean toggle plus a sub-interval.
DEFAULT_IDLE_WAKE_HOURS = 0
CONF_FAILED_WAKE_THRESHOLD = "failed_wake_threshold"
DEFAULT_FAILED_WAKE_THRESHOLD = 3
CONF_MAX_CACHE_AGE_MINUTES = "max_cache_age_minutes"
DEFAULT_MAX_CACHE_AGE_MINUTES = 30
CONF_POLLING_INTERVAL_MINUTES = "polling_interval_minutes"
DEFAULT_POLLING_INTERVAL_MINUTES = 6
# 0 disables automatic polling entirely (coordinator update_interval=None);
# data still populates once on startup and via the manual refresh services/
# buttons. 1440 (24h) is a generous ceiling for infrequently-driven vehicles.
MIN_POLLING_INTERVAL_MINUTES = 0
MAX_POLLING_INTERVAL_MINUTES = 1440
# How many wake POSTs to fire when a stop event is detected. Cycle-count based
# (one POST per cycle), independent of polling interval. 1 = single POST on
# the just-stopped cycle. 2 (default) = an additional POST on the next cycle,
# which typically catches state the user changes shortly after stopping
# (locking the doors, opening the trunk). Those post-park events trigger
# fresh modem reports; the followup POST's poll loop picks them up.
CONF_POST_COUNT_PER_STOP = "post_count_per_stop"
DEFAULT_POST_COUNT_PER_STOP = 2

# Recent-trips sensor: rolling cache of the most recent N trips per vehicle,
# fetched on-demand when the smart-strategy detects a stop event. Surfaces as
# `sensor.<alias>_recent_trips` with attributes.trips[] in the
# journey-viewer-card data contract shape. 0 disables the feature entirely
# (no extra API calls). 1-20 enables auto-fetch + caches that many
# most-recent trips per VIN. The service `toyota.refresh_recent_trips` works
# regardless of this setting. Default is 1 (not 0): the sensor is always
# created (see sensor.py's ToyotaRecentTripsSensor), so leaving auto-fetch
# off by default made it permanently read "0 trips" for anyone who never
# discovered the option - confusing enough to look like a bug (ha_toyota,
# reported by a user whose car does support trips just fine).
CONF_MAX_RECENT_TRIPS = "max_recent_trips"
DEFAULT_MAX_RECENT_TRIPS = 1
MAX_RECENT_TRIPS_LIMIT = 20

# Opt-in permanent trip history (toyota.fetch_trip_history / get_trip_history).
# Off by default: it keeps trip timestamps and start/end coordinates on disk
# indefinitely, which nobody should get without asking for it.
CONF_ENABLE_TRIP_HISTORY = "enable_trip_history"
DEFAULT_ENABLE_TRIP_HISTORY = False

# DEFAULTS
DEFAULT_LOCALE = "en-gb"

# DATA COORDINATOR ATTRIBUTES
BUCKET = "bucket"
DATA = "data"
ENGINE = "engine"
FUEL_TYPE = "fuel"
HYBRID = "hybrid"
LAST_UPDATED = "last_updated"
VIN = "vin"
PERIODE_START = "periode_start"
STATISTICS = "statistics"
WARNING = "warning"

# ICONS
ICON_BATTERY = "mdi:car-battery"
ICON_CAR = "mdi:car-info"
ICON_CAR_DOOR = "mdi:car-door"
ICON_CAR_DOOR_LOCK = "mdi:car-door-lock"
ICON_CAR_LIGHTS = "mdi:car-parking-lights"
ICON_EV = "mdi:car-electric"
ICON_FRONT_DEFOGGER = "mdi:car-defrost-front"
ICON_FUEL = "mdi:gas-station"
ICON_HISTORY = "mdi:history"
ICON_KEY = "mdi:car-key"
ICON_ODOMETER = "mdi:counter"
ICON_PARKING = "mdi:map-marker"
ICON_RANGE = "mdi:map-marker-distance"
ICON_REAR_DEFOGGER = "mdi:car-defrost-rear"

# STARTUP LOG MESSAGE
STARTUP_MESSAGE = f"""
-------------------------------------------------------------------
{NAME}
This is a custom integration!
If you have any issues with this you need to open an issue here:
{ISSUES_URL}
-------------------------------------------------------------------
"""
