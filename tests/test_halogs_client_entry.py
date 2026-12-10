"""Verify HA-LOGS client actions through a loaded Home Assistant config entry."""

from typing import Any
from unittest.mock import AsyncMock, MagicMock, call

import pytest
import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_NOT_HOME
from homeassistant.core import HomeAssistant, ServiceResponse
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.livebox.const import (
    CONF_KNOWN_CLIENTS,
    CONF_MANAGED_CLIENTS,
    DOMAIN,
)

CLIENT_MAC = "02:00:00:00:04:AB"
OTHER_MAC = "02:00:00:00:04:CD"
CLIENT_IP = "192.168.10.44"
OTHER_IP = "192.168.10.45"
AGGREGATE_NAME = "Livebox aggregate name"
WEBUI_NAME = "Living room client"


@pytest.fixture
def inventory_client(AIOSysbus: MagicMock) -> dict[str, Any]:
    """Provide an offline remembered client with a distinct explicit Livebox name."""
    client = {
        "Key": CLIENT_MAC,
        "PhysAddress": CLIENT_MAC,
        "IPAddress": None,
        "Active": False,
        "Name": AGGREGATE_NAME,
        "Names": [{"Source": "webui", "Name": WEBUI_NAME}],
        "Tags": "lan edev mac physical wifi",
    }
    AIOSysbus.__devices["status"].append(client)
    AIOSysbus.dhcp.async_get_dhcp_staticleases.return_value = {"status": []}
    AIOSysbus.dhcp._auth.post = AsyncMock(return_value={"status": []})
    AIOSysbus.devices._auth.post = AsyncMock(return_value={"status": True})
    return client


async def _load_livebox(hass: HomeAssistant, entry: ConfigEntry) -> None:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def _service(hass: HomeAssistant, service: str, **data: Any) -> ServiceResponse:
    result = await hass.services.async_call(
        DOMAIN, service, data, blocking=True, return_response=True
    )
    assert result is not None
    return result


def _client_registry_entries(
    hass: HomeAssistant, entry: ConfigEntry
) -> tuple[er.RegistryEntry, dr.DeviceEntry]:
    entity_registry = er.async_get(hass)
    entity_id = entity_registry.async_get_entity_id(
        "device_tracker", DOMAIN, CLIENT_MAC
    )
    assert entity_id is not None
    entity = entity_registry.async_get(entity_id)
    assert entity is not None
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, CLIENT_MAC), entry.entry_id
    )
    assert device is not None
    return entity, device


@pytest.mark.usefixtures("inventory_client")
async def test_whitelist_authorize_and_revoke_an_offline_client(
    hass: HomeAssistant, config_entry: ConfigEntry, AIOSysbus: MagicMock
) -> None:
    """Whitelist changes preserve the canonical tracker and leave DHCP untouched."""
    hass.config_entries.async_update_entry(
        config_entry,
        options={
            **config_entry.options,
            CONF_KNOWN_CLIENTS: [OTHER_MAC.lower().replace(":", "-")],
        },
    )
    await _load_livebox(hass, config_entry)
    entity_before, device_before = _client_registry_entries(hass, config_entry)
    state = hass.states.get(entity_before.entity_id)
    assert state is not None and state.state == STATE_NOT_HOME

    authorization = await _service(
        hass,
        "authorize_client",
        mac=CLIENT_MAC.lower().replace(":", "-"),
        name="Fallback user name",
    )
    await hass.async_block_till_done()
    assert authorization == {
        "action": "whitelist_only",
        "mac": CLIENT_MAC,
        "whitelisted": True,
    }
    assert config_entry.options[CONF_KNOWN_CLIENTS] == f"{CLIENT_MAC},{OTHER_MAC}"

    entity, device = _client_registry_entries(hass, config_entry)
    assert entity.entity_id == entity_before.entity_id
    assert device.id == device_before.id
    assert entity.name == device.name_by_user == WEBUI_NAME
    router_name_post = AIOSysbus.devices._auth.post
    assert all(
        request == call(f"Devices.Device.{CLIENT_MAC}", "setName", {"name": WEBUI_NAME})
        for request in router_name_post.await_args_list
    )
    router_name_post.reset_mock()

    coordinator = config_entry.runtime_data
    await _service(hass, "authorize_client", mac=CLIENT_MAC)
    await hass.async_block_till_done()
    assert config_entry.runtime_data is coordinator

    await hass.services.async_call(
        DOMAIN, "revoke_client", {"mac": CLIENT_MAC}, blocking=True
    )
    await hass.async_block_till_done()
    assert config_entry.options[CONF_KNOWN_CLIENTS] == OTHER_MAC
    entity, device = _client_registry_entries(hass, config_entry)
    assert entity.entity_id == entity_before.entity_id
    assert device.id == device_before.id
    assert entity.name == device.name_by_user == WEBUI_NAME
    assert all(
        request.args[1] == "getStaticLeases"
        for request in AIOSysbus.dhcp._auth.post.await_args_list
    )
    router_name_post.assert_not_awaited()


@pytest.mark.usefixtures("inventory_client")
async def test_reject_invalid_mac_without_altering_whitelist(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> None:
    """The whitelist service validates the full MAC before updating options."""
    await _load_livebox(hass, config_entry)
    options = dict(config_entry.options)

    with pytest.raises(vol.Invalid, match="Invalid MAC address"):
        await _service(hass, "authorize_client", mac="02:00:00:00:04:ZZ")

    assert config_entry.options == options


@pytest.mark.usefixtures("inventory_client")
async def test_manage_reuses_canonical_client_without_reloading(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> None:
    """Manage returns the existing tracker without granting privileges or reloading."""
    await _load_livebox(hass, config_entry)
    entity, _ = _client_registry_entries(hass, config_entry)
    options = dict(config_entry.options)
    coordinator = config_entry.runtime_data

    result = await _service(hass, "manage_client", mac=CLIENT_MAC)
    await hass.async_block_till_done()
    assert result["entity_id"] == entity.entity_id
    assert result["entity_available"]
    assert result["canonical_identity"]
    assert result["inventory_present"]
    assert result["managed"]
    assert result["whitelisted"] is False
    assert result["entity_reload_expected"] is False
    assert config_entry.options == options
    assert config_entry.runtime_data is coordinator


@pytest.mark.parametrize(
    ("name_source", "legacy_option"),
    [("device", CONF_KNOWN_CLIENTS), ("tracker", CONF_MANAGED_CLIENTS)],
)
async def test_explicit_ha_rename_updates_both_registries_and_livebox(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: MagicMock,
    inventory_client: dict[str, Any],
    name_source: str,
    legacy_option: str,
) -> None:
    """User renames are propagated once using the explicit Livebox web UI name."""
    desired = "HA living room device"
    hass.config_entries.async_update_entry(
        config_entry, options={**config_entry.options, legacy_option: CLIENT_MAC}
    )

    def change_router_name(path: str, action: str, payload: dict[str, str]) -> dict:
        inventory_client["Names"][0]["Name"] = payload["name"]
        return {"status": True}

    post = AIOSysbus.devices._auth.post
    post.side_effect = change_router_name
    await _load_livebox(hass, config_entry)
    entity, device = _client_registry_entries(hass, config_entry)

    if name_source == "device":
        dr.async_get(hass).async_update_device(device.id, name_by_user=desired)
    else:
        er.async_get(hass).async_update_entity(entity.entity_id, name=desired)
    await hass.async_block_till_done()

    updated_entity, updated_device = _client_registry_entries(hass, config_entry)
    assert updated_entity.name == updated_device.name_by_user == desired
    post.assert_awaited_once_with(
        f"Devices.Device.{CLIENT_MAC}", "setName", {"name": desired}
    )
    assert inventory_client["Name"] == AGGREGATE_NAME
    assert inventory_client["Names"][0]["Name"] == desired


@pytest.mark.usefixtures("inventory_client")
async def test_generic_ha_rename_does_not_change_livebox(
    hass: HomeAssistant, config_entry: ConfigEntry, AIOSysbus: MagicMock
) -> None:
    """An explicit but generic tracker name never becomes the router identity."""
    hass.config_entries.async_update_entry(
        config_entry, options={**config_entry.options, CONF_KNOWN_CLIENTS: CLIENT_MAC}
    )
    await _load_livebox(hass, config_entry)
    entity, device = _client_registry_entries(hass, config_entry)

    er.async_get(hass).async_update_entity(entity.entity_id, name="Device 42")
    await hass.async_block_till_done()

    _, updated_device = _client_registry_entries(hass, config_entry)
    assert updated_device.name_by_user == device.name_by_user
    AIOSysbus.devices._auth.post.assert_not_awaited()


async def test_wan_block_dry_run_and_verified_apply(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: MagicMock,
    inventory_client: dict[str, Any],
) -> None:
    """WAN control sets a single per-client schedule only on explicit apply."""
    schedule: dict[str, Any] = {}

    def get_schedule(params: dict[str, str]) -> dict[str, Any]:
        assert params == {"type": "ToD", "ID": CLIENT_MAC}
        return {"data": {"scheduleInfo": dict(schedule)}}

    def add_schedule(params: dict[str, Any]) -> dict[str, Any]:
        schedule.update(params["info"])
        inventory_client["WANAccess"] = {"BlockedReasons": ["TimeOfDay"]}
        return {"status": True}

    AIOSysbus.schedule.async_get_schedule = AsyncMock(side_effect=get_schedule)
    AIOSysbus.schedule.async_add_schedule = AsyncMock(side_effect=add_schedule)
    AIOSysbus.schedule.async_set_schedule = AsyncMock()
    await _load_livebox(hass, config_entry)
    data = {"mac": CLIENT_MAC, "allowed": False}

    preview = await _service(hass, "set_client_internet_access", **data)
    assert preview["dry_run"] and preview["will_change"] and not preview["changed"]
    AIOSysbus.schedule.async_add_schedule.assert_not_awaited()
    AIOSysbus.schedule.async_set_schedule.assert_not_awaited()

    result = await _service(hass, "set_client_internet_access", dry_run=False, **data)
    await hass.async_block_till_done()
    assert result["changed"] and result["verified"] and result["blocked_after"]
    assert result["override_after"] == "Disable"
    assert result["blocked_reason_after"] == "TimeOfDay"
    assert not result["whitelisted"]
    AIOSysbus.schedule.async_add_schedule.assert_awaited_once()
    AIOSysbus.schedule.async_set_schedule.assert_not_awaited()


async def test_refresh_offline_reservation_preserves_exact_mac_and_ip(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: MagicMock,
    inventory_client: dict[str, Any],
) -> None:
    """Rebuild the same reservation only after verifying the retained offline IP."""
    inventory_client["IPv4Address"] = [{"Address": CLIENT_IP, "Reserved": True}]
    lease = {"MACAddress": CLIENT_MAC, "IPAddress": CLIENT_IP}
    leases = [lease]
    writes = []

    def delete_reservation(value: dict[str, str]) -> dict[str, bool]:
        writes.append(("delete", value))
        leases.clear()
        return {"status": True}

    def dhcp_post(path: str, action: str, payload: dict[str, str]) -> dict:
        if action == "getStaticLeases":
            assert path == "DHCPv4.Server.Pool.guest"
            return {"status": []}
        assert path == "DHCPv4.Server.Pool.default"
        assert action == "addStaticLease"
        assert not leases
        writes.append(("add", payload))
        leases.append(payload)
        return {"status": True}

    AIOSysbus.dhcp.async_get_dhcp_staticleases.return_value = {"status": leases}
    AIOSysbus.dhcp.async_del_dhcp_staticlease = AsyncMock(
        side_effect=delete_reservation
    )
    AIOSysbus.dhcp._auth.post.side_effect = dhcp_post
    hass.config_entries.async_update_entry(
        config_entry, options={**config_entry.options, CONF_KNOWN_CLIENTS: CLIENT_MAC}
    )
    await _load_livebox(hass, config_entry)

    preview = await _service(hass, "refresh_client_lease", mac=CLIENT_MAC)
    assert preview["dry_run"] and preview["will_rebuild"] and not preview["rebuilt"]
    assert preview["ip_verification_source"] == "device_inventory"
    assert not preview["client_active"]
    assert writes == []

    result = await _service(hass, "refresh_client_lease", mac=CLIENT_MAC, dry_run=False)
    await hass.async_block_till_done()
    assert result["rebuilt"] and result["verified_same_ip"] and result["name_verified"]
    assert result["reserved_before"] and result["reserved_after"]
    assert result["ip"] == CLIENT_IP and result["whitelist_unchanged"]
    assert config_entry.options[CONF_KNOWN_CLIENTS] == CLIENT_MAC
    assert writes == [("delete", {"MACAddress": CLIENT_MAC}), ("add", lease)]
    assert leases == [lease]
    AIOSysbus.devices._auth.post.assert_not_awaited()


@pytest.mark.parametrize(
    ("known", "lease", "reason"),
    [
        (False, None, "not authorized"),
        (True, {"MACAddress": OTHER_MAC, "IPAddress": CLIENT_IP}, "reserved for"),
        (True, {"MACAddress": CLIENT_MAC, "IPAddress": OTHER_IP}, "destructive move"),
    ],
)
async def test_ensure_reservation_refuses_unsafe_client_changes(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: MagicMock,
    inventory_client: dict[str, Any],
    known: bool,
    lease: dict[str, str] | None,
    reason: str,
) -> None:
    """An unauthorized or conflicting pair cannot add or move a reservation."""
    inventory_client.update({"Active": True, "IPAddress": CLIENT_IP})
    AIOSysbus.dhcp.async_get_dhcp_staticleases.return_value = {
        "status": [lease] if lease else []
    }
    AIOSysbus.dhcp.async_del_dhcp_staticlease = AsyncMock()
    if known:
        hass.config_entries.async_update_entry(
            config_entry,
            options={**config_entry.options, CONF_KNOWN_CLIENTS: CLIENT_MAC},
        )
    await _load_livebox(hass, config_entry)
    AIOSysbus.dhcp._auth.post.reset_mock()

    with pytest.raises(vol.Invalid, match=reason):
        await _service(
            hass, "ensure_static_lease", mac=CLIENT_MAC, ip=CLIENT_IP, dry_run=False
        )

    AIOSysbus.dhcp._auth.post.assert_not_awaited()
    AIOSysbus.dhcp.async_del_dhcp_staticlease.assert_not_awaited()
