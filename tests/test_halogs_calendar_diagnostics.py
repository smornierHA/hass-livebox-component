"""Regression tests for HA-LOGS Livebox calendar and diagnostics."""

from unittest.mock import AsyncMock, MagicMock

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.components.diagnostics import (
    get_diagnostics_for_config_entry,
)
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator

from custom_components.livebox.const import CONF_KNOWN_CLIENTS, CONF_MANAGED_CLIENTS


async def test_call_log_returns_overlapping_calls(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: MagicMock,
) -> None:
    """A partial call is returned and a bad record does not break the calendar."""
    phone = "0102030405"
    call = {
        "remoteNumber": phone,
        "startTime": "2026-10-10T10:00:00Z",
        "duration": "600",
        "callType": "succeeded",
        "callOrigin": "local",
    }
    AIOSysbus.voiceservice.async_get_calllist.return_value = {
        "status": [
            {**call, "callId": "1", "duration": 300},
            {**call, "callId": "2"},
            {**call, "callId": None},
            {
                **call,
                "callId": "3",
                "remoteNumber": "0607080910",
                "startTime": "2026-10-10T10:05:00Z",
                "duration": "unknown",
            },
            {**call, "callId": "4", "startTime": "2026-10-10T11:00:00Z"},
        ],
    }
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    (entity_id,) = hass.states.async_entity_ids("calendar")
    response = await hass.services.async_call(
        "calendar",
        "get_events",
        {
            "start_date_time": "2026-10-10T10:05:00+00:00",
            "end_date_time": "2026-10-10T11:00:00+00:00",
        },
        target={"entity_id": entity_id},
        blocking=True,
        return_response=True,
    )
    assert response is not None
    events = response[entity_id]["events"]
    assert [event["summary"] for event in events] == [
        f"Call to {phone}",
        "Call to 0607080910",
    ]


async def test_diagnostics_redact_livebox_and_halogs_data(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    config_entry: ConfigEntry,
    AIOSysbus: MagicMock,
) -> None:
    """The diagnostics response redacts client identity, addresses and credentials."""
    client_mac = "02:00:00:00:00:04"
    repeater_mac = "02:00:00:00:00:05"
    client_ip = "192.0.2.54"
    password = "fixture-private-password"
    hass.config_entries.async_update_entry(
        config_entry,
        options={
            **config_entry.options,
            CONF_KNOWN_CLIENTS: client_mac,
            CONF_MANAGED_CLIENTS: repeater_mac,
        },
    )
    device_info = AIOSysbus.deviceinfo.async_get_deviceinfo
    device_info.__qualname__ = "DeviceInfo.async_get_deviceinfo"
    device_info.return_value["status"]["Password"] = password

    AIOSysbus.time.async_get_time = AsyncMock(side_effect=RuntimeError(password))
    AIOSysbus.time.async_get_time.__qualname__ = "Time.async_get_time"
    AIOSysbus.time.async_get_status = AsyncMock(
        return_value={
            "status": {
                client_mac: {"Peer": repeater_mac},
                repeater_mac: client_mac.replace(":", "-"),
                client_ip: client_ip,
                "credential_data": ({"R0KHKey": password},),
            },
        },
    )
    AIOSysbus.time.async_get_status.__qualname__ = "Time.async_get_status"
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    AIOSysbus.topologydiagnostics.async_set_topodiags_build.reset_mock()

    result = await get_diagnostics_for_config_entry(hass, hass_client, config_entry)

    assert result["entry"]["data"]["password"] == "**REDACTED**"
    options = result["entry"]["options"]
    assert options[CONF_KNOWN_CLIENTS] == "**REDACTED**"
    assert options[CONF_MANAGED_CLIENTS] == "**REDACTED**"
    assert result["data"]["infos"]["SerialNumber"] == "**REDACTED**"
    assert result["data"]["infos"]["ProductClass"] == "Livebox 7"
    raw = result["api_raw"]
    device_data = raw["DeviceInfo.async_get_deviceinfo"]["status"]
    assert device_data["Password"] == "**REDACTED**"
    assert raw["Time.async_get_time"] == "Exception: RuntimeError"
    status = raw["Time.async_get_status"]["status"]
    client_key, repeater_key, ip_key = [
        key for key in status if key.startswith("**REDACTED_ADDRESS_")
    ]
    assert status[client_key]["Peer"] == "**REDACTED**"
    assert status[repeater_key] == client_key
    assert status[ip_key] == ip_key
    assert status["credential_data"] == [{"R0KHKey": "**REDACTED**"}]
    AIOSysbus.topologydiagnostics.async_set_topodiags_build.assert_not_awaited()
    AIOSysbus.nmc.async_update_versioninfo.assert_not_awaited()
