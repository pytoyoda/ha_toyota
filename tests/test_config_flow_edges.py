"""Remaining config-flow branches: invalid username, reauth without entry, options."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant.common import MockConfigEntry
from pytoyoda.exceptions import ToyotaInvalidUsernameError

from custom_components.toyota.config_flow import ToyotaConfigFlow
from custom_components.toyota.const import (
    CONF_BRAND,
    CONF_METRIC_VALUES,
    DOMAIN,
)

_DATA = {
    CONF_BRAND: "toyota",
    CONF_EMAIL: "user@example.com",
    CONF_PASSWORD: "dummy",
    CONF_METRIC_VALUES: True,
}


async def test_invalid_username_shows_form_error(hass) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    with patch(
        "custom_components.toyota.config_flow.MyT.login",
        new=AsyncMock(side_effect=ToyotaInvalidUsernameError("nope")),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input=_DATA
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_username"}


async def test_reauth_without_entry_id_starts_user_step(hass) -> None:
    flow = ToyotaConfigFlow()
    flow.hass = hass
    flow.context = {"source": "reauth"}
    flow.async_step_user = AsyncMock(return_value={"type": "form"})
    result = await flow.async_step_reauth(dict(_DATA))
    assert result == {"type": "form"}
    assert flow._reauth_entry is None


async def test_options_flow_without_reenable_keeps_input(hass) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, data=_DATA, options={"enable_status_refresh": True}
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"enable_status_refresh": True}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert "auto_disabled_status_refresh" not in result["data"]
