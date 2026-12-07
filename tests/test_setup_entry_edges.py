"""Setup-entry branches around a pre-existing domain bucket and empty data."""

from __future__ import annotations

from unittest.mock import AsyncMock

from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from pytest_homeassistant.common import MockConfigEntry

from custom_components.toyota.const import CONF_METRIC_VALUES, DOMAIN

from .test_polling_interval import _setup_common_mocks


def _entry(entry_id: str) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        data={
            "email": "test@example.com",
            "password": "dummy",
            CONF_METRIC_VALUES: True,
        },
        entry_id=entry_id,
        title="Toyota test",
    )


async def test_setup_reuses_existing_domain_bucket(hass, monkeypatch) -> None:
    hass.data[DOMAIN] = {"marker": True}
    entry = _entry("entry_existing_bucket")
    entry.add_to_hass(hass)
    _setup_common_mocks(hass, monkeypatch)

    assert await hass.config_entries.async_setup(entry.entry_id) is True
    await hass.async_block_till_done()

    assert hass.data[DOMAIN]["marker"] is True
    assert entry.entry_id in hass.data[DOMAIN]


async def test_setup_without_initial_data_skips_orphan_pruning(
    hass, monkeypatch
) -> None:
    entry = _entry("entry_no_data")
    entry.add_to_hass(hass)
    _setup_common_mocks(hass, monkeypatch)
    monkeypatch.setattr(
        DataUpdateCoordinator, "async_config_entry_first_refresh", AsyncMock()
    )

    assert await hass.config_entries.async_setup(entry.entry_id) is True
    await hass.async_block_till_done()

    assert hass.data[DOMAIN][entry.entry_id].data is None
