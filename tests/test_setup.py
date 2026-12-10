"""Tests pour l'intégration Bbox2 utilisant config_entries."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from aiosysbus.exceptions import HttpRequestFailed, RetrieveFailed
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant


@pytest.mark.parametrize("AIOSysbus", ["3", "5", "7", "7.1", "7.2"], indirect=True)
async def test_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock | MagicMock,
) -> None:
    """Test du setup via une config entry."""

    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state == ConfigEntryState.LOADED


@pytest.mark.parametrize("AIOSysbus", ["3", "5", "7", "7.1", "7.2"], indirect=True)
async def test_coordinator_refresh(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock | MagicMock,
) -> None:
    """Test du setup via une config entry."""

    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state == ConfigEntryState.LOADED

    coordinator = config_entry.runtime_data
    await coordinator.async_request_refresh()
    await hass.async_block_till_done()


@pytest.mark.parametrize("AIOSysbus", ["7"], indirect=True)
async def test_transport_failure_renews_session_and_recovers(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: MagicMock,
) -> None:
    """A transport failure invalidates the context and preserves the last data."""
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    coordinator = config_entry.runtime_data
    previous_data = coordinator.data
    get_device_info = AIOSysbus.deviceinfo.async_get_deviceinfo
    get_device_info.side_effect = HttpRequestFailed("Connection lost")

    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert coordinator.data is previous_data
    AIOSysbus._auth._clear_session.assert_called_once()

    get_device_info.side_effect = None
    await coordinator.async_refresh()
    assert coordinator.last_update_success


@pytest.mark.parametrize("AIOSysbus", ["7"], indirect=True)
async def test_unload_releases_livebox_and_http_sessions(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: MagicMock,
) -> None:
    """Successful unload releases the context and detaches the HTTP session."""
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    session = config_entry.runtime_data._http_session
    assert not session.closed

    assert await hass.config_entries.async_unload(config_entry.entry_id)

    AIOSysbus.async_logout.assert_awaited_once()
    assert session.closed


@pytest.mark.parametrize("AIOSysbus", ["7"], indirect=True)
async def test_unsupported_optional_request_keeps_other_data(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: MagicMock,
) -> None:
    """A router capability error leaves DHCP and inventory polling intact."""
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    coordinator = config_entry.runtime_data
    previous_inventory = coordinator.data["device_inventory"]
    previous_dhcp = coordinator.data["dhcp_static_leases"]
    AIOSysbus.voiceservice.async_get_calllist.side_effect = RetrieveFailed("No VoIP")

    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success
    assert coordinator.data["callers"] == []
    assert coordinator.data["device_inventory"] == previous_inventory
    assert coordinator.data["dhcp_static_leases"] == previous_dhcp
    AIOSysbus._auth._clear_session.assert_not_called()
