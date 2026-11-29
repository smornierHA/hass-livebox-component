"""Compatibility tests for the Livebox missed-call action."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from custom_components.livebox import async_setup
from custom_components.livebox.const import DOMAIN


@pytest.fixture
def livebox_entries():
    """Return two loaded entries with independent voice services."""
    return [
        SimpleNamespace(
            entry_id=entry_id,
            runtime_data=SimpleNamespace(
                api=SimpleNamespace(
                    voiceservice=SimpleNamespace(async_clear_calllist=AsyncMock())
                ),
                async_refresh=AsyncMock(),
            ),
        )
        for entry_id in ("first", "second")
    ]


@pytest.mark.parametrize("field", ["call_id", "callId"])
async def test_clear_one_call_on_target(hass: HomeAssistant, livebox_entries, field):
    """Send either spelling to the requested Livebox only."""
    first, second = livebox_entries
    await async_setup(hass, {})

    with patch.object(
        hass.config_entries, "async_loaded_entries", return_value=livebox_entries
    ):
        await hass.services.async_call(
            DOMAIN,
            "remove_call_missed",
            {field: "666", "config_entry_id": second.entry_id},
            blocking=True,
        )

    first.runtime_data.api.voiceservice.async_clear_calllist.assert_not_awaited()
    first.runtime_data.async_refresh.assert_not_awaited()
    second.runtime_data.api.voiceservice.async_clear_calllist.assert_awaited_once_with(
        {"callId": "666"}
    )
    second.runtime_data.async_refresh.assert_awaited_once()


async def test_clear_all_calls(hass: HomeAssistant, livebox_entries):
    """Omitting the call and target clears the loaded Liveboxes."""
    await async_setup(hass, {})

    with patch.object(
        hass.config_entries, "async_loaded_entries", return_value=livebox_entries
    ):
        await hass.services.async_call(DOMAIN, "remove_call_missed", {}, blocking=True)

    for entry in livebox_entries:
        entry.runtime_data.api.voiceservice.async_clear_calllist.assert_awaited_once_with(
            {"callId": None}
        )
        entry.runtime_data.async_refresh.assert_awaited_once()


async def test_missing_target_is_rejected(hass: HomeAssistant, livebox_entries):
    """A stale target must never clear another Livebox's call list."""
    await async_setup(hass, {})

    with (
        patch.object(
            hass.config_entries, "async_loaded_entries", return_value=livebox_entries
        ),
        pytest.raises(ServiceValidationError, match="is not loaded"),
    ):
        await hass.services.async_call(
            DOMAIN, "remove_call_missed", {"config_entry_id": "unloaded"}, blocking=True
        )

    for entry in livebox_entries:
        entry.runtime_data.api.voiceservice.async_clear_calllist.assert_not_awaited()
