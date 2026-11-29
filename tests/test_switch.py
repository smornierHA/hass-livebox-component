import copy
from unittest.mock import AsyncMock

import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_ENTITY_ID, STATE_OFF, STATE_ON, Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import entity_registry as er
from sqlalchemy import false

from custom_components.livebox.const import DOMAIN

from .const import PC_408_MAC


@pytest.mark.parametrize("AIOSysbus", ["3", "5", "7", "7.1", "7.2"], indirect=True)
async def test_switch_wifi(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock,
    service_calls: list[ServiceCall],
):
    """Test that the Wi-Fi switch toggles correctly."""
    # --- Test Setup ---
    # Make a deep copy of the fixture data to allow modification in this test
    wifi_data = copy.deepcopy(await AIOSysbus.nmc.async_get_wifi())

    # Set initial state to OFF for the guest wifi
    wifi_data["status"]["Enable"] = false
    AIOSysbus.nmc.async_get_wifi.return_value = wifi_data

    # This side effect simulates the state change on the Bbox.
    async def mock_set_wireless_guest(enable):
        wifi_data["status"]["Enable"] = bool(enable)

    # Configure the mock to use the side effect
    AIOSysbus.nmc.async_set_wifi.side_effect = mock_set_wireless_guest
    AIOSysbus.nemo.async_wifi.side_effect = mock_set_wireless_guest  # Livebox 5

    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    # --- Initial State Check ---
    state = hass.states.get(f"switch.{AIOSysbus.__unique_name}_wifi")
    assert state is not None
    assert state.state == STATE_OFF

    # --- Test Turn On ---
    # Simulate a service call to turn the switch on
    data = {
        ATTR_ENTITY_ID: f"switch.{AIOSysbus.__unique_name}_wifi",
    }
    await hass.services.async_call(Platform.SWITCH, "turn_on", data, blocking=True)

    assert len(service_calls) == 1

    coordinator = config_entry.runtime_data
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    state = hass.states.get(f"switch.{AIOSysbus.__unique_name}_wifi")
    assert state is not None
    assert state.state == STATE_ON


@pytest.mark.parametrize("AIOSysbus", ["3", "5", "7", "7.1", "7.2"], indirect=True)
async def test_switch_guest_wifi(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock,
    service_calls: list[ServiceCall],
):
    """Test that the Wi-Fi switch toggles correctly."""
    # --- Test Setup ---
    # Make a deep copy of the fixture data to allow modification in this test
    wifi_data = copy.deepcopy(await AIOSysbus.nmc.async_get_guest_wifi())

    # Set initial state to OFF for the guest wifi
    wifi_data["status"]["Enable"] = false
    AIOSysbus.nmc.async_get_guest_wifi.return_value = wifi_data

    # This side effect simulates the state change on the Bbox.
    async def mock_set_wireless_guest(enable):
        wifi_data["status"]["Enable"] = bool(enable)

    # Configure the mock to use the side effect
    AIOSysbus.nmc.async_set_guest_wifi.side_effect = mock_set_wireless_guest
    AIOSysbus.nmc.async_guest_wifi.side_effect = mock_set_wireless_guest  # Livebox 5

    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    # --- Initial State Check ---
    state = hass.states.get(f"switch.{AIOSysbus.__unique_name}_guest_wifi")
    assert state is not None
    assert state.state == STATE_OFF

    # --- Test Turn On ---
    # Simulate a service call to turn the switch on
    data = {
        ATTR_ENTITY_ID: f"switch.{AIOSysbus.__unique_name}_guest_wifi",
    }
    await hass.services.async_call(Platform.SWITCH, "turn_on", data, blocking=True)

    assert len(service_calls) == 1

    coordinator = config_entry.runtime_data
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    state = hass.states.get(f"switch.{AIOSysbus.__unique_name}_guest_wifi")
    assert state is not None
    assert state.state == STATE_ON


@pytest.mark.parametrize("AIOSysbus", ["7"], indirect=True)
async def test_switch_wan_access(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock,
    service_calls: list[ServiceCall],
):
    """Read the router's WAN schedule only when the user requests a change."""
    AIOSysbus.schedule.async_get_schedule.side_effect = None
    AIOSysbus.schedule.async_get_schedule.return_value = {
        "data": {"scheduleInfo": {"override": "Enable"}}
    }
    AIOSysbus.schedule.async_set_schedule = AsyncMock(return_value={"status": True})
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    entity_id = er.async_get(hass).async_get_entity_id(
        "switch", DOMAIN, f"{config_entry.unique_id}_{PC_408_MAC}_wan_access"
    )
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == STATE_ON
    AIOSysbus.schedule.async_get_schedule.assert_not_awaited()

    await hass.services.async_call(
        Platform.SWITCH, "turn_off", {ATTR_ENTITY_ID: entity_id}, blocking=True
    )

    assert len(service_calls) == 1
    AIOSysbus.schedule.async_get_schedule.assert_awaited_once_with(
        {"type": "ToD", "ID": PC_408_MAC}
    )
    AIOSysbus.schedule.async_set_schedule.assert_awaited_once_with(
        {"type": "ToD", "ID": PC_408_MAC, "override": "Disable"}
    )


@pytest.mark.parametrize("AIOSysbus", ["7"], indirect=True)
async def test_switch_wan_access_reports_inventory_block(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock,
):
    """Reflect a WAN block from current router inventory without polling schedules."""
    device = next(
        device
        for device in AIOSysbus.__devices["status"]
        if device["Key"] == PC_408_MAC
    )
    device["WANAccess"] = {"BlockedReasons": "TimeOfDay"}
    AIOSysbus.schedule.async_get_schedule.side_effect = None
    AIOSysbus.schedule.async_get_schedule.return_value = {
        "data": {"scheduleInfo": {"override": "Disable", "value": "Enable"}}
    }

    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    entity_id = er.async_get(hass).async_get_entity_id(
        "switch", DOMAIN, f"{config_entry.unique_id}_{PC_408_MAC}_wan_access"
    )
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == STATE_OFF
    AIOSysbus.schedule.async_get_schedule.assert_not_awaited()


@pytest.mark.parametrize("AIOSysbus", ["7"], indirect=True)
async def test_wan_access_switch_unique_id_migration(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock,
) -> None:
    """Migration test for issue #287: legacy unique_id without serial prefix.

    Prior to this fix, DeviceWANAccessSwitch stored unique_id = "{mac}_wan_access"
    without the serial-number prefix. The migration in async_setup_entry must
    rename existing entries to "{serial}_{mac}_wan_access" so they are not
    orphaned after upgrade.
    """
    serial = config_entry.unique_id  # "012345678901234" from fixture
    mac = "AA:BB:CC:DD:EE:FF"
    legacy_uid = f"{mac}_wan_access"
    expected_uid = f"{serial}_{legacy_uid}"

    entity_registry = er.async_get(hass)

    # Pre-register an entity with the legacy unique_id (simulates a pre-upgrade entry)
    old_entry = entity_registry.async_get_or_create(
        domain="switch",
        platform="livebox",
        unique_id=legacy_uid,
        config_entry=config_entry,
        suggested_object_id="test_device_wan_access",
    )
    assert old_entry.unique_id == legacy_uid

    # Run integration setup — migration should happen inside async_setup_entry
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    # The entity must now carry the new prefixed unique_id
    migrated = entity_registry.async_get(old_entry.entity_id)
    assert migrated is not None
    assert migrated.unique_id == expected_uid

    # No duplicate entry should exist under the old unique_id
    assert entity_registry.async_get_entity_id("switch", "livebox", legacy_uid) is None
