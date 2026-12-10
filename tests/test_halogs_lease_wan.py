"""Verify the Livebox lease and WAN safeguards through HA service calls."""

from unittest.mock import AsyncMock, patch

import pytest
import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

from custom_components.livebox.const import CONF_KNOWN_CLIENTS, DOMAIN

from .const import PC_408_MAC

MAC = PC_408_MAC
IP = "192.168.1.82"
NAME = "Client domotique"
OTHER_MAC = "02:00:00:00:04:09"


@pytest.fixture
async def router_services(hass: HomeAssistant, config_entry: ConfigEntry, AIOSysbus):
    """Set up the real entry and replace only the appliance state and RPCs."""
    hass.config_entries.async_update_entry(
        config_entry,
        options={**config_entry.options, CONF_KNOWN_CLIENTS: MAC},
    )
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    coordinator = config_entry.runtime_data
    client = {
        "Key": MAC,
        "Name": NAME,
        "Names": [{"Source": "webui", "Name": NAME}],
        "Active": True,
        "IPAddress": IP,
        "IPv4Address": [{"Address": IP, "Reserved": True}],
    }
    coordinator.data.update(
        {"devices": {MAC: client}, "device_inventory": {MAC: client}}
    )
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, MAC), config_entry.entry_id
    )
    assert device is not None
    dr.async_get(hass).async_update_device(device.id, name=NAME)

    records: list[dict[str, str]] = []
    as_schedule: dict[str, str] = {}
    operations: list[str] = []

    async def read_reservations():
        return [dict(lease) for lease in records]

    async def delete_lease(params):
        assert params == {"MACAddress": MAC}
        operations.append("delete")
        records[:] = [lease for lease in records if lease["mac"] != MAC]

    async def add_lease(object_path, method, params):
        assert object_path == "DHCPv4.Server.Pool.default"
        assert method == "addStaticLease"
        assert params == {"MACAddress": MAC, "IPAddress": IP}
        operations.append("add")
        records.append({"mac": MAC, "ip": IP})

    async def update_schedule(params):
        assert params["ID"] == MAC
        override = params.get("override") or params["info"]["override"]
        as_schedule["override"] = override
        client["WANAccess"] = {
            "BlockedReasons": "TimeOfDay" if override == "Disable" else ""
        }
        return {"status": True}

    coordinator.async_get_dhcp_static_leases = AsyncMock(side_effect=read_reservations)
    coordinator.async_refresh = AsyncMock()
    coordinator.async_get_device_schedule = AsyncMock(
        side_effect=lambda mac: dict(as_schedule)
    )
    AIOSysbus.dhcp.async_del_dhcp_staticlease = AsyncMock(side_effect=delete_lease)
    AIOSysbus.dhcp._auth.post = AsyncMock(side_effect=add_lease)
    AIOSysbus.schedule.async_set_schedule = AsyncMock(side_effect=update_schedule)
    AIOSysbus.schedule.async_add_schedule = AsyncMock(side_effect=update_schedule)

    async def call(service: str, **kwargs):
        return await hass.services.async_call(
            DOMAIN, service, {"mac": MAC, **kwargs}, blocking=True, return_response=True
        )

    return coordinator, AIOSysbus, client, records, as_schedule, operations, call


async def test_ensure_lease_is_additive_verified_and_idempotent(router_services):
    """A matching runtime IP can be added once and subsequent calls are read-only."""
    coordinator, api, _, records, _, operations, call = router_services

    preview = await call("ensure_static_lease", ip=IP)
    assert preview["will_create"] and not preview["created"]
    assert operations == []

    applied = await call("ensure_static_lease", ip=IP, dry_run=False)
    assert applied["created"] and applied["verified"]
    assert records == [{"mac": MAC, "ip": IP}]
    assert operations == ["add"]
    coordinator.async_refresh.assert_awaited_once()

    again = await call("ensure_static_lease", ip=IP, dry_run=False)
    assert again["already_present"] and not again["created"]
    api.dhcp.async_del_dhcp_staticlease.assert_not_awaited()
    assert operations == ["add"]


@pytest.mark.parametrize(
    ("ip", "reservation", "message"),
    [
        ("8.8.8.8", None, "Refusing non-private IPv4"),
        ("bad-ip", None, "Invalid IP address"),
        ("192.168.1.83", None, "does not confirm"),
        (IP, {"mac": OTHER_MAC, "ip": IP}, "reserved for"),
        (IP, {"mac": MAC, "ip": "192.168.1.83"}, "destructive move"),
    ],
)
async def test_ensure_lease_rejects_unsafe_requests(
    router_services, ip, reservation, message
):
    """Reject wrong or ambiguous assignments before touching the router."""
    _, api, _, records, _, operations, call = router_services
    if reservation is not None:
        records.append(reservation)

    with pytest.raises(vol.Invalid, match=message):
        await call("ensure_static_lease", ip=ip, dry_run=False)

    assert operations == []
    api.dhcp._auth.post.assert_not_awaited()
    api.dhcp.async_del_dhcp_staticlease.assert_not_awaited()


@pytest.mark.parametrize("online", [True, False])
async def test_refresh_lease_preserves_exact_mac_ip_and_whitelist(
    router_services, online
):
    """Only a validated Home lease may be rebuilt for the same MAC and IP."""
    coordinator, _, client, records, _, operations, call = router_services
    client["Active"] = online
    if not online:
        client["IPAddress"] = None
    records.append({"mac": MAC, "ip": IP})

    preview = await call("refresh_client_lease")
    assert preview["ip_verification_source"] == (
        "runtime" if online else "device_inventory"
    )
    assert preview["will_rebuild"] and operations == []

    actual = await call("refresh_client_lease", dry_run=False)
    assert actual["rebuilt"] and actual["verified_same_ip"] and actual["name_verified"]
    assert actual["whitelist_unchanged"] and coordinator.known_client_keys() == {MAC}
    assert operations == ["delete", "add"]
    assert records == [{"mac": MAC, "ip": IP}]


@pytest.mark.parametrize(
    ("client_changes", "duplicate", "message"),
    [
        ({"IPAddress": "192.168.1.83"}, None, "does not match static IP"),
        (
            {"Active": False, "IPAddress": None, "IPv4Address": []},
            None,
            "does not retain static IP",
        ),
        ({}, {"mac": OTHER_MAC, "ip": IP}, "also reserved for"),
        ({}, {"mac": MAC, "ip": "192.168.1.83"}, "ambiguous static reservations"),
    ],
)
async def test_refresh_lease_stops_before_an_unverified_delete(
    router_services, client_changes, duplicate, message
):
    """A mismatched or ambiguous witness cannot authorize rebuilding a lease."""
    _, _, client, records, _, operations, call = router_services
    client.update(client_changes)
    records.append({"mac": MAC, "ip": IP})
    if duplicate is not None:
        records.append(duplicate)

    with pytest.raises(vol.Invalid, match=message):
        await call("refresh_client_lease", dry_run=False)

    assert operations == []


async def test_refresh_lease_does_not_add_until_removal_is_verified(router_services):
    """An ambiguous delete result must stop the replacement operation."""
    _, api, _, records, _, operations, call = router_services
    records.append({"mac": MAC, "ip": IP})
    api.dhcp.async_del_dhcp_staticlease.side_effect = None

    with (
        patch("custom_components.livebox.asyncio.sleep", new=AsyncMock()),
        pytest.raises(RuntimeError, match="deleteStaticLease could not be verified"),
    ):
        await call("refresh_client_lease", dry_run=False)

    api.dhcp.async_del_dhcp_staticlease.assert_awaited_once_with({"MACAddress": MAC})
    api.dhcp._auth.post.assert_not_awaited()
    assert records == [{"mac": MAC, "ip": IP}]
    assert operations == []


@pytest.mark.parametrize("existing_schedule", [True, False])
async def test_wan_service_acts_only_on_target_and_verifies_override(
    router_services, existing_schedule
):
    """Check both existing and new schedules, including the read-only preview."""
    coordinator, api, _, _, schedule, _, call = router_services
    if existing_schedule:
        schedule["override"] = "Enable"

    preview = await call("set_client_internet_access", allowed=False)
    assert preview["will_change"] and not preview["changed"]
    api.schedule.async_add_schedule.assert_not_awaited()
    api.schedule.async_set_schedule.assert_not_awaited()

    blocked = await call("set_client_internet_access", allowed=False, dry_run=False)
    assert blocked["changed"] and blocked["verified"] and blocked["blocked_after"]
    assert schedule == {"override": "Disable"}
    if existing_schedule:
        api.schedule.async_set_schedule.assert_awaited_once_with(
            {"type": "ToD", "ID": MAC, "override": "Disable"}
        )
        api.schedule.async_add_schedule.assert_not_awaited()
    else:
        api.schedule.async_add_schedule.assert_awaited_once()
        assert api.schedule.async_add_schedule.call_args.args[0]["ID"] == MAC

    released = await call("set_client_internet_access", allowed=True, dry_run=False)
    assert released["verified"] and not released["blocked_after"]
    assert schedule == {"override": "Enable"}
    assert coordinator.async_refresh.await_count == 2


@pytest.mark.parametrize("failure", ["policy", "router", "verification"])
async def test_wan_service_reports_failure_without_claiming_success(
    router_services, failure
):
    """Unexpected policy, rejected writes and stale rereads stay distinct."""
    coordinator, api, client, _, schedule, _, call = router_services
    schedule["override"] = "Enable"
    if failure == "policy":
        client["WANAccess"] = {"BlockedReasons": "Firewall"}
        with pytest.raises(vol.Invalid, match="unsupported reason"):
            await call("set_client_internet_access", allowed=True, dry_run=False)
        api.schedule.async_set_schedule.assert_not_awaited()
    else:
        api.schedule.async_set_schedule.side_effect = None
        api.schedule.async_set_schedule.return_value = {"status": failure != "router"}
        message = "rejected" if failure == "router" else "verification failed"
        with (
            patch("custom_components.livebox.asyncio.sleep", new=AsyncMock()),
            pytest.raises(RuntimeError, match=message),
        ):
            await call("set_client_internet_access", allowed=False, dry_run=False)
        api.schedule.async_set_schedule.assert_awaited_once()
    coordinator.async_refresh.assert_not_awaited()
