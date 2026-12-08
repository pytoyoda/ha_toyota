"""Tests for the module-level helpers in the integration package."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components import toyota
from custom_components.toyota.const import CONF_BRAND, DOMAIN


@pytest.mark.parametrize(
    ("level", "method"),
    [
        ("DEBUG", "debug"),
        ("INFO", "info"),
        ("WARNING", "warning"),
        ("ERROR", "error"),
        ("CRITICAL", "critical"),
    ],
)
def test_loguru_to_hass_maps_levels(level, method):
    message = SimpleNamespace(record={"level": SimpleNamespace(name=level)})
    with patch.object(toyota, "_LOGGER") as log:
        toyota.loguru_to_hass(message)
    getattr(log, method).assert_called_once_with(message)


async def _migrate(hass, title, data=None):
    entry = MockConfigEntry(
        domain=DOMAIN, version=1, minor_version=1, title=title, data=data or {}
    )
    entry.add_to_hass(hass)
    assert await toyota.async_migrate_entry(hass, entry) is True
    return entry


async def test_migrate_keeps_string_title(hass):
    entry = await _migrate(hass, "Toyota - a@b.c")
    assert entry.title == "Toyota - a@b.c"
    assert entry.minor_version == 2


async def test_migrate_unwraps_list_title(hass):
    entry = await _migrate(hass, ["Toyota - a@b.c"])
    assert entry.title == "Toyota - a@b.c"
    assert entry.minor_version == 2


async def test_migrate_rebuilds_empty_title(hass):
    entry = await _migrate(hass, [], {CONF_BRAND: "subaru", "email": "a@b.c"})
    assert entry.title.startswith("Subaru - ")
    assert entry.minor_version == 2


async def test_migrate_current_version_is_untouched(hass):
    entry = MockConfigEntry(domain=DOMAIN, version=1, minor_version=2, title="t")
    entry.add_to_hass(hass)
    assert await toyota.async_migrate_entry(hass, entry) is True
    assert entry.title == "t"


async def test_update_listener_reloads_entry(hass):
    hass.config_entries.async_reload = AsyncMock()
    await toyota._async_update_listener(hass, SimpleNamespace(entry_id="e1"))
    hass.config_entries.async_reload.assert_awaited_once_with("e1")


@pytest.mark.parametrize("unload_ok", [True, False])
async def test_unload_entry(hass, unload_ok):
    hass.data[DOMAIN] = {"e1": object(), "e1_trips_manager": object()}
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=unload_ok)
    assert await toyota.async_unload_entry(hass, Mock(entry_id="e1")) is unload_ok
    assert ("e1" not in hass.data[DOMAIN]) is unload_ok
    assert ("e1_trips_manager" not in hass.data[DOMAIN]) is unload_ok
