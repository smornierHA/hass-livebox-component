"""Verify that Livebox polling keeps usable state and local client policies."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiosysbus.exceptions import AuthenticationFailed, TimeoutExceededError
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.livebox.const import (
    CONF_DEVICE_TRACKER_CREATION,
    CONF_KNOWN_CLIENTS,
    CONF_MANAGED_CLIENTS,
    CONF_WAN_ACCESS_SWITCH_CREATION,
    ENTITY_CREATION_DISABLED,
    ENTITY_CREATION_KNOWN_ONLY,
)
from custom_components.livebox.coordinator import (
    TOPOLOGY_SCAN_INTERVAL,
    LiveboxDataUpdateCoordinator,
)

CLIENT = "02:00:00:00:01:01"
REPEATER_A = "02:00:00:00:02:01"
REPEATER_B = "02:00:00:00:02:02"


async def test_late_timeout_defers_client_discovery_until_complete_snapshot(
    hass: HomeAssistant, config_entry: ConfigEntry, AIOSysbus: MagicMock
) -> None:
    """Keep consumers on the previous full snapshot even after a new client appears."""
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    coordinator = config_entry.runtime_data
    previous_snapshot = coordinator.data
    seen = []

    @callback
    def observe_snapshot() -> None:
        seen.append(coordinator.data)

    unsubscribe = async_dispatcher_connect(
        hass, coordinator.signal_device_new, observe_snapshot
    )
    AIOSysbus.__devices["status"].append(
        {
            "Key": CLIENT,
            "PhysAddress": CLIENT,
            "Name": "Test client",
            "IPAddress": "192.168.10.11",
            "Active": True,
            "Tags": "lan edev mac wifi",
        }
    )
    traffic = AIOSysbus.homelan.async_get_results
    traffic.side_effect = TimeoutExceededError("LAN statistics timed out")
    try:
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert not coordinator.last_update_success
        assert coordinator.data is previous_snapshot
        assert CLIENT not in coordinator.data["devices"]
        assert not seen
        AIOSysbus._auth._clear_session.assert_called_once()

        traffic.side_effect = None
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert coordinator.last_update_success
        assert seen == [coordinator.data]
        assert CLIENT in seen[0]["devices"]
        assert CLIENT in seen[0]["device_inventory"]
        assert "stats" in seen[0]
    finally:
        unsubscribe()


async def test_runtime_auth_failure_requests_reauth_and_preserves_data(
    hass: HomeAssistant, config_entry: ConfigEntry, AIOSysbus: MagicMock
) -> None:
    """Only expired or rejected credentials should open the reauthentication flow."""
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    coordinator = config_entry.runtime_data
    snapshot = coordinator.data
    AIOSysbus.nmc.async_get_wan_status.side_effect = AuthenticationFailed("Bad login")

    with patch.object(
        type(config_entry), "async_start_reauth_if_available", autospec=True
    ) as start_reauth:
        await coordinator.async_refresh()

    assert not coordinator.last_update_success
    assert coordinator.data is snapshot
    start_reauth.assert_called_once_with(config_entry, hass)
    AIOSysbus._auth._clear_session.assert_not_called()


async def test_logout_timeout_detaches_http_session_once(
    hass: HomeAssistant, config_entry: ConfigEntry, AIOSysbus: MagicMock
) -> None:
    """A box that fails to answer logout cannot leak an HTTP session at unload."""
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    coordinator = config_entry.runtime_data
    session = coordinator._http_session
    AIOSysbus.async_logout.side_effect = TimeoutError

    assert await hass.config_entries.async_unload(config_entry.entry_id)
    assert session.closed
    await coordinator.async_logout()
    AIOSysbus.async_logout.assert_awaited_once()


async def test_incomplete_identity_is_not_published(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> None:
    """Missing router identity must not produce an empty successful update."""
    coordinator = LiveboxDataUpdateCoordinator(hass, config_entry)
    with (
        patch.object(
            coordinator,
            "async_get_infos",
            AsyncMock(return_value={"ProductClass": "Livebox 7"}),
        ),
        pytest.raises(UpdateFailed, match="incomplete device info"),
    ):
        await coordinator._async_update_data()

    assert coordinator.unique_id is None
    assert coordinator.data is None


async def test_repeater_map_recovers_after_failed_build_without_router_timestamp_change(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> None:
    """Keep known parents on bad data and discover later client roaming."""
    coordinator = LiveboxDataUpdateCoordinator(hass, config_entry)
    client = {"Key": CLIENT, "PhysAddress": CLIENT}

    def topology(repeater: str) -> dict:
        return {
            "status": [
                {
                    "Key": "gateway",
                    "Children": [
                        {
                            "Key": repeater,
                            "Name": repeater,
                            "SSW": {"CurrentMode": "Slave"},
                            "Children": [client],
                        }
                    ],
                }
            ]
        }

    build = AsyncMock(
        side_effect=[topology(REPEATER_A), {"status": []}, topology(REPEATER_B)]
    )
    status = AsyncMock(return_value={"status": {"LastUpdate": "same timestamp"}})
    coordinator.api = SimpleNamespace(
        topologydiagnostics=SimpleNamespace(
            async_get_topodiags=status, async_set_topodiags_build=build
        )
    )
    initial_time = datetime(2026, 12, 10, tzinfo=UTC)
    with patch(
        "custom_components.livebox.coordinator.datetime", wraps=datetime
    ) as clock:
        clock.now.return_value = initial_time
        assert await coordinator.async_get_topology() == (
            {CLIENT: REPEATER_A},
            {REPEATER_A: REPEATER_A},
        )

        clock.now.return_value = initial_time + TOPOLOGY_SCAN_INTERVAL
        assert (await coordinator.async_get_topology())[0] == {CLIENT: REPEATER_A}
        clock.now.return_value += timedelta(seconds=1)
        assert (await coordinator.async_get_topology())[0] == {CLIENT: REPEATER_A}
        assert build.await_count == 2

        clock.now.return_value = initial_time + 2 * TOPOLOGY_SCAN_INTERVAL
        parents, repeaters = await coordinator.async_get_topology()

    assert build.await_count == 3
    coordinator.data = {"topology_via_device": parents, "topology_repeaters": repeaters}
    assert coordinator.get_repeater_name(CLIENT) == REPEATER_B
    assert coordinator.get_repeater_name(REPEATER_A) is None
    assert coordinator.get_repeater_name(None) is None


async def test_sagemcom_optical_readings_omit_missing_fields_and_keep_voltage(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> None:
    """Maintain numeric optics with Sagemcom's distinct voltage scale."""
    coordinator = LiveboxDataUpdateCoordinator(hass, config_entry)
    coordinator.model = 5656
    optical = AsyncMock(
        return_value={"status": {"PowerTx": "1.25", "PowerRx": "", "Vcc": "3.20"}}
    )
    coordinator.api = SimpleNamespace(
        sgcomci=SimpleNamespace(async_get_optical=optical)
    )

    assert await coordinator.async_get_fiber_status() == {
        "SignalTxPower": 1250,
        "Voltage": 3.2,
    }


@pytest.mark.parametrize(
    ("product_class", "model", "fiber_interface"),
    [
        ("Livebox 4", 4, "eth0"),
        ("Livebox 6", 6, "veip0"),
        ("SMBSLBFIBRA", 5656, "bridge"),
        ("Funbox6", 6.1, "veip0"),
    ],
)
async def test_poll_preserves_model_specific_fiber_queries(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: MagicMock,
    product_class: str,
    model: int | float,
    fiber_interface: str,
) -> None:
    """Keep the per-model optical path and avoid querying unsupported DHCP pools."""
    AIOSysbus.deviceinfo.async_get_deviceinfo.return_value["status"]["ProductClass"] = (
        product_class
    )
    net_stats = AIOSysbus.nemo.async_get_net_dev_stats
    net_stats.side_effect = None
    net_stats.return_value = {"status": {"TxBytes": 32, "RxBytes": 16}}
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    coordinator = config_entry.runtime_data
    assert coordinator.model == model
    net_stats.assert_awaited_once_with(fiber_interface)
    assert coordinator.data["fiber_stats"] == {"TxBytes": 32, "RxBytes": 16}
    if model == 5656:
        AIOSysbus.dhcp.async_get_dhcp_pool.assert_not_awaited()
    else:
        AIOSysbus.dhcp.async_get_dhcp_pool.assert_awaited_once()


async def test_call_lists_ignore_bad_entries_without_losing_valid_calls(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> None:
    """A malformed record from a router must not make any missed calls disappear."""
    coordinator = LiveboxDataUpdateCoordinator(hass, config_entry)
    valid_call = {
        "callId": "valid",
        "callType": "missed",
        "startTime": "2026-12-10T12:05:00Z",
        "duration": 12,
    }
    coordinator.api = SimpleNamespace(
        voiceservice=SimpleNamespace(
            async_get_calllist=AsyncMock(
                return_value={
                    "status": [
                        None,
                        {"callId": "no_time"},
                        {"callId": "invalid_time", "startTime": "yesterday"},
                        valid_call,
                        {**valid_call, "callId": "dialled", "callType": "outgoing"},
                    ]
                }
            )
        )
    )

    callers, missed = await coordinator.async_get_callers()
    assert [call["id"] for call in callers] == ["valid", "dialled"]
    assert [(call["id"], call["duration"]) for call in missed] == [("valid", 12)]


def test_client_creation_and_wan_summary_keep_distinct_policies(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> None:
    """Keep known and managed identities while respecting creation policies."""
    hass.config_entries.async_update_entry(
        config_entry,
        options={
            CONF_KNOWN_CLIENTS: [REPEATER_A.lower()],
            CONF_MANAGED_CLIENTS: [CLIENT.replace(":", "-")],
            CONF_DEVICE_TRACKER_CREATION: ENTITY_CREATION_KNOWN_ONLY,
            CONF_WAN_ACCESS_SWITCH_CREATION: ENTITY_CREATION_DISABLED,
        },
    )
    coordinator = LiveboxDataUpdateCoordinator(hass, config_entry)
    assert coordinator.should_create_client_entity(CLIENT, CONF_DEVICE_TRACKER_CREATION)
    assert coordinator.should_create_client_entity(
        REPEATER_A, CONF_DEVICE_TRACKER_CREATION
    )
    assert not coordinator.should_create_client_entity(
        REPEATER_B, CONF_DEVICE_TRACKER_CREATION
    )
    assert not coordinator.should_create_client_entity(
        CLIENT, CONF_WAN_ACCESS_SWITCH_CREATION
    )

    devices = {
        CLIENT: {
            "Name": "Guest",
            "Tags": ["wifi", "wan-blocked"],
            "InterfaceName": "vap0",
        },
        REPEATER_A: {"Name": "Wired", "Tags": None, "InterfaceName": "ETH2"},
        REPEATER_B: {"Name": "Unclassified", "Tags": None},
    }
    for mac, device in devices.items():
        device["NetworkType"] = coordinator.classify_network_type(
            {"Key": mac, **device}, guest_macs={CLIENT}
        )

    summary = coordinator.build_client_summary(devices)
    assert coordinator.count_network_types(devices) == {"wireless": 1, "wired": 1}
    assert summary["guest"] == 1
    assert summary["ethernet"] == 1
    assert summary["known"] == 1
    assert summary["unknown"] == 2
    assert summary["guest_clients"] == [
        {
            "name": "Guest",
            "mac": CLIENT,
            "ip": None,
            "network_type": "guest_wifi",
            "private_mac": True,
            "known": False,
            "wan_blocked": True,
            "wan_block_reason": "TimeOfDay",
        }
    ]
