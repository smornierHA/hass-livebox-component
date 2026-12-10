"""Verify the HA-LOGS Livebox client services against a simulated router."""

from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceResponse
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.livebox import catalog, l217c_services
from custom_components.livebox.const import (
    CONF_KNOWN_CLIENTS,
    CONF_MANAGED_CLIENTS,
    DOMAIN,
)
from custom_components.livebox.coordinator import LiveboxDataUpdateCoordinator
from custom_components.livebox.l217c_services import async_register_l217c_services

MAC = "02:00:00:00:00:11"
OTHER_MAC = "02:00:00:00:00:12"
IP = "192.168.10.11"
OTHER_IP = "192.168.10.12"
HOME_LEASES = "dhcp_static_leases"
GUEST_LEASES = "guest_dhcp_static_leases"
SOURCES = ("inventory", "static_home", "static_guest")


@dataclass
class ClientServices:
    """Mutable router snapshot and the control commands sent to it."""

    snapshot: dict[str, Any]
    refresh: AsyncMock
    dhcp_post: AsyncMock
    devices_post: AsyncMock


def _client(mac: str = MAC, **overrides: Any) -> dict[str, Any]:
    """Build a catalog record for a connected Wi-Fi client."""
    return {
        "mac": mac,
        "name": "Salon",
        "device": {"Name": "Router default"},
        "active": True,
        "ip": IP,
        "network_type": "wifi",
        "inventory_present": True,
        "static_home": False,
        "static_guest": False,
        **overrides,
    }


@pytest.fixture
async def client_services(
    hass: HomeAssistant, config_entry: ConfigEntry, monkeypatch: pytest.MonkeyPatch
) -> ClientServices:
    """Register real HA handlers and control their router reads and writes."""
    hass.config_entries.async_update_entry(
        config_entry,
        options={
            **config_entry.options,
            CONF_KNOWN_CLIENTS: MAC,
            CONF_MANAGED_CLIENTS: OTHER_MAC,
        },
    )
    coordinator = LiveboxDataUpdateCoordinator(hass, config_entry)
    snapshot = {
        "catalog_source_health": {source: {"ok": True} for source in SOURCES},
        "canonical_catalog": {MAC: _client()},
        HOME_LEASES: [],
        GUEST_LEASES: [],
    }
    coordinator.data = snapshot
    refresh = AsyncMock()
    monkeypatch.setattr(catalog, "async_refresh_catalog", refresh)
    dhcp_post = AsyncMock()
    devices_post = AsyncMock()
    coordinator.api = SimpleNamespace(
        dhcp=SimpleNamespace(_auth=SimpleNamespace(post=dhcp_post)),
        devices=SimpleNamespace(_auth=SimpleNamespace(post=devices_post)),
    )
    config_entry.runtime_data = coordinator
    await async_register_l217c_services(hass, config_entry, coordinator)
    return ClientServices(snapshot, refresh, dhcp_post, devices_post)


async def _call(hass: HomeAssistant, service: str, **data: Any) -> ServiceResponse:
    """Call a registered service and return its structured result."""
    response = await hass.services.async_call(
        DOMAIN, service, data, blocking=True, return_response=True
    )
    assert response is not None
    return response


@pytest.mark.parametrize(
    ("network", "pool", "lease_key"),
    [("wired", "default", HOME_LEASES), ("guest_wifi", "guest", GUEST_LEASES)],
)
async def test_create_reservation_uses_correct_pool_and_verifies_readback(
    hass: HomeAssistant,
    client_services: ClientServices,
    network: str,
    pool: str,
    lease_key: str,
) -> None:
    """A default dry-run reads only, then an explicit write must read back."""
    client_services.snapshot["canonical_catalog"][MAC]["network_type"] = network
    result = await _call(hass, "create_client_lease", mac=MAC.replace(":", "-"))
    assert result["domain"] == pool
    assert result["dry_run"] is True
    assert result["will_create"] is True
    assert result["created"] is False
    client_services.refresh.assert_awaited_once()
    client_services.dhcp_post.assert_not_awaited()

    # Make the router expose the new reservation only after the POST.
    async def read_reservation(_coordinator, *, force: bool) -> None:
        assert force
        if client_services.dhcp_post.await_count:
            client_services.snapshot[lease_key] = [{"mac": MAC, "ip": IP}]

    client_services.refresh.reset_mock(side_effect=True)
    client_services.refresh.side_effect = read_reservation
    result = await _call(hass, "create_client_lease", mac=MAC, dry_run=False)
    client_services.dhcp_post.assert_awaited_once_with(
        f"DHCPv4.Server.Pool.{pool}",
        "addStaticLease",
        {"MACAddress": MAC, "IPAddress": IP},
    )
    assert client_services.refresh.await_count == 2
    assert result["created"] is True
    assert result["verified"] is True
    assert result["whitelisted"] is True
    assert result["whitelist_unchanged"] is True


@pytest.mark.parametrize(
    ("record_changes", "existing_leases", "message"),
    [
        ({"inventory_present": False}, [], "no Livebox Devices inventory object"),
        ({"active": False}, [], "not currently connected"),
        ({"network_type": "unknown"}, [], "cannot be mapped safely"),
        ({"ip": "not-an-address"}, [], "Invalid Livebox IPv4 address"),
        ({"ip": "8.8.8.8"}, [], "Refusing non-private IPv4 reservation"),
        ({"ip": "fd00::1"}, [], "Refusing non-private IPv4 reservation"),
        ({"static_home": True, "static_guest": True}, [], "ambiguous write"),
        ({"static_guest": True}, [], "Refusing implicit migration"),
        (
            {"static_home": True},
            [{"mac": MAC, "ip": OTHER_IP}],
            "refusing destructive move",
        ),
        ({}, [{"mac": OTHER_MAC, "ip": IP}], "already statically reserved"),
    ],
)
async def test_create_reservation_rejects_unsafe_requests(
    hass: HomeAssistant,
    client_services: ClientServices,
    record_changes: dict[str, Any],
    existing_leases: list[dict[str, Any]],
    message: str,
) -> None:
    """The write path fails closed on uncertain ownership or destination."""
    client_services.snapshot["canonical_catalog"][MAC].update(record_changes)
    client_services.snapshot[HOME_LEASES] = existing_leases
    with pytest.raises(vol.Invalid, match=message):
        await _call(hass, "create_client_lease", mac=MAC, dry_run=False)
    client_services.dhcp_post.assert_not_awaited()


async def test_create_reservation_is_idempotent_for_same_address(
    hass: HomeAssistant, client_services: ClientServices
) -> None:
    """An existing reservation in the correct pool never goes through POST."""
    client_services.snapshot["canonical_catalog"][MAC]["static_home"] = True
    client_services.snapshot[HOME_LEASES] = [{"mac": MAC, "ip": IP}]

    result = await _call(hass, "create_client_lease", mac=MAC, dry_run=False)

    assert result["already_present"] is True
    assert result["verified"] is True
    assert result["will_create"] is False
    client_services.dhcp_post.assert_not_awaited()


@pytest.mark.parametrize(
    ("reservation", "pool", "lease_key"),
    [
        ("static_home", "default", HOME_LEASES),
        ("static_guest", "guest", GUEST_LEASES),
    ],
)
async def test_delete_reservation_uses_the_reserved_pool_and_supports_retry(
    hass: HomeAssistant,
    client_services: ClientServices,
    reservation: str,
    pool: str,
    lease_key: str,
) -> None:
    """Removal follows the reservation and does not alter the whitelist."""
    record = client_services.snapshot["canonical_catalog"][MAC]
    record.update({reservation: True, "active": False})
    client_services.snapshot[lease_key] = [{"mac": MAC, "ip": IP}]

    preview = await _call(hass, "remove_static_lease", mac=MAC)
    assert preview["domain"] == pool
    assert preview["will_delete"] is True
    assert preview["deleted"] is False
    client_services.dhcp_post.assert_not_awaited()

    async def remove_reservation(*_args) -> None:
        record[reservation] = False
        client_services.snapshot[lease_key].clear()

    client_services.dhcp_post.side_effect = remove_reservation
    result = await _call(hass, "remove_static_lease", mac=MAC, dry_run=False)
    assert result["deleted"] is True
    assert result["verified"] is True
    assert result["whitelisted"] is True
    assert result["whitelist_unchanged"] is True
    retry = await _call(hass, "remove_static_lease", mac=MAC, dry_run=False)
    assert retry["already_absent"] is True
    assert retry["deleted"] is False
    client_services.dhcp_post.assert_awaited_once_with(
        f"DHCPv4.Server.Pool.{pool}",
        "deleteStaticLease",
        {"MACAddress": MAC},
    )


async def test_delete_reservation_rejects_duplicate_pool_membership(
    hass: HomeAssistant, client_services: ClientServices
) -> None:
    """A reservation in both pools needs an explicit resolution."""
    client_services.snapshot["canonical_catalog"][MAC].update(
        static_home=True, static_guest=True
    )

    with pytest.raises(vol.Invalid, match="ambiguous deletion"):
        await _call(hass, "remove_static_lease", mac=MAC, dry_run=False)
    client_services.dhcp_post.assert_not_awaited()


@pytest.mark.parametrize(
    ("service", "args"),
    [
        ("create_client_lease", {"mac": MAC, "dry_run": False}),
        ("remove_static_lease", {"mac": MAC, "dry_run": False}),
        ("sync_client_name", {"mac": MAC, "dry_run": False}),
        ("sync_client_names", {"dry_run": False}),
        ("reconciliation_preview", {}),
    ],
)
@pytest.mark.parametrize("source", SOURCES)
async def test_services_reject_last_good_sources_before_any_write(
    hass: HomeAssistant,
    client_services: ClientServices,
    source: str,
    service: str,
    args: dict[str, Any],
) -> None:
    """A cached last-good result cannot authorize changes or identify stale clients."""
    client_services.snapshot["catalog_source_health"][source] = {
        "ok": False,
        "using_last_good": True,
        "error": "fixture fetch failure",
    }

    with pytest.raises(RuntimeError, match=rf"not fully fresh.*{source}"):
        await _call(hass, service, **args)
    client_services.refresh.assert_awaited_once()
    client_services.dhcp_post.assert_not_awaited()
    client_services.devices_post.assert_not_awaited()


async def test_failed_post_write_read_never_reports_reservation_verified(
    hass: HomeAssistant, client_services: ClientServices
) -> None:
    """A failed authoritative read aborts verification without repeating the POST."""
    call_number = 0

    async def refresh(_coordinator, *, force: bool) -> None:
        nonlocal call_number
        assert force
        call_number += 1
        if call_number == 2:
            client_services.snapshot["catalog_source_health"]["static_guest"] = {
                "ok": False,
                "using_last_good": True,
            }

    client_services.refresh.side_effect = refresh
    with pytest.raises(RuntimeError, match="not fully fresh.*static_guest"):
        await _call(hass, "create_client_lease", mac=MAC, dry_run=False)
    assert call_number == 2
    client_services.dhcp_post.assert_awaited_once()


@pytest.mark.parametrize(
    ("service", "already_reserved"),
    [("create_client_lease", False), ("remove_static_lease", True)],
)
async def test_unverified_reservation_write_exhausts_reads_without_reposting(
    hass: HomeAssistant,
    client_services: ClientServices,
    monkeypatch: pytest.MonkeyPatch,
    service: str,
    already_reserved: bool,
) -> None:
    """A router acknowledgement is insufficient when readback never changes."""
    if already_reserved:
        client_services.snapshot["canonical_catalog"][MAC]["static_home"] = True
        client_services.snapshot[HOME_LEASES] = [{"mac": MAC, "ip": IP}]
    client_services.dhcp_post.return_value = {"status": True}
    retry_wait = AsyncMock()
    monkeypatch.setattr(l217c_services, "asyncio", SimpleNamespace(sleep=retry_wait))

    with pytest.raises(RuntimeError, match="could not be verified"):
        await _call(hass, service, mac=MAC, dry_run=False)

    client_services.dhcp_post.assert_awaited_once()
    assert client_services.refresh.await_count == 6
    assert retry_wait.await_count == 4


async def test_reconciliation_previews_stale_wan_and_restored_trackers(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    client_services: ClientServices,
) -> None:
    """Preview identifies stale IDs without deleting trackers, switches or devices."""
    missing_mac = "02:00:00:00:00:13"
    client_services.snapshot["canonical_catalog"][missing_mac] = _client(
        missing_mac, inventory_present=False, static_guest=True
    )
    device_registry = dr.async_get(hass)
    stale_device = device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={(DOMAIN, OTHER_MAC)},
        name="Stale client",
    )
    entity_registry = er.async_get(hass)
    stale = entity_registry.async_get_or_create(
        "device_tracker", DOMAIN, OTHER_MAC, config_entry=config_entry
    )
    restored = entity_registry.async_get_or_create(
        "device_tracker", DOMAIN, MAC, config_entry=config_entry
    )
    wan = entity_registry.async_get_or_create(
        "switch", DOMAIN, f"{OTHER_MAC}_wan_access", config_entry=config_entry
    )
    hass.states.async_set(restored.entity_id, "unavailable", {"restored": True})

    result = await _call(hass, "reconciliation_preview")

    assert result["catalog_count"] == 2
    assert result["sources_all_fresh"] is True
    assert result["missing_trackers"] == [missing_mac]
    assert result["reactivate"] == [
        {
            "mac": MAC,
            "entity_id": restored.entity_id,
            "state": "unavailable",
            "restored": True,
        }
    ]
    assert result["stale_count"] == 1
    assert result["stale"][0]["tracker"] == stale.entity_id
    assert result["stale"][0]["wan_switches"] == [wan.entity_id]
    assert result["stale"][0]["device_id"] == stale_device.id
    assert result["stale_managed_macs"] == [OTHER_MAC]
    assert result["purge_performed"] is False
    assert result["purge_supported_by_this_service"] is False
    assert entity_registry.async_get(stale.entity_id) == stale
    assert entity_registry.async_get(wan.entity_id) == wan
    assert device_registry.async_get(stale_device.id) == stale_device
    client_services.dhcp_post.assert_not_awaited()
    client_services.devices_post.assert_not_awaited()


async def test_manage_client_does_not_change_config_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    client_services: ClientServices,
) -> None:
    """The compatibility action does not change the canonical client's options."""
    options_before = dict(config_entry.options)
    entity_registry = er.async_get(hass)
    tracker = entity_registry.async_get_or_create(
        "device_tracker", DOMAIN, MAC, config_entry=config_entry
    )
    hass.states.async_set(tracker.entity_id, "home")

    result = await _call(hass, "manage_client", mac=MAC)

    assert result["entity_id"] == tracker.entity_id
    assert result["entity_available"] is True
    assert result["whitelisted"] is True
    assert result["legacy_managed_option_changed"] is False
    assert result["entity_reload_expected"] is False
    assert config_entry.options == options_before
    client_services.dhcp_post.assert_not_awaited()
    client_services.devices_post.assert_not_awaited()


async def test_sync_client_name_prefers_explicit_ha_entity_name(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    client_services: ClientServices,
) -> None:
    """A user-chosen entity name wins over the device and router names."""
    device_registry = dr.async_get(hass)
    device = device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={(DOMAIN, MAC)},
        name="Original device name",
    )
    device_registry.async_update_device(device.id, name_by_user="HA device name")
    entity_registry = er.async_get(hass)
    tracker = entity_registry.async_get_or_create(
        "device_tracker", DOMAIN, MAC, config_entry=config_entry
    )
    entity_registry.async_update_entity(tracker.entity_id, name="HA entity name")
    record = client_services.snapshot["canonical_catalog"][MAC]
    record["device"]["Names"] = [{"Source": "webui", "Name": "Router web name"}]

    preview = await _call(hass, "sync_client_name", mac=MAC)
    assert preview["ha_name"] == "HA entity name"
    assert preview["livebox_name_before"] == "Router web name"
    assert preview["will_change"] is True
    assert preview["changed"] is False
    client_services.devices_post.assert_not_awaited()

    async def rename(_path, _action, payload) -> None:
        record["device"]["Names"][0]["Name"] = payload["name"]

    writes_and_reads = Mock()
    writes_and_reads.attach_mock(client_services.refresh, "refresh")
    writes_and_reads.attach_mock(client_services.devices_post, "write")
    client_services.devices_post.side_effect = rename
    result = await _call(hass, "sync_client_name", mac=MAC, dry_run=False)

    assert [item[0] for item in writes_and_reads.mock_calls] == [
        "refresh",
        "write",
        "refresh",
    ]
    client_services.devices_post.assert_awaited_once_with(
        f"Devices.Device.{MAC}", "setName", {"name": "HA entity name"}
    )
    assert result["changed"] is True
    assert result["verified"] is True
    assert result["livebox_name_after"] == "HA entity name"


async def test_sync_client_names_reports_write_and_verification_failures(
    hass: HomeAssistant, client_services: ClientServices
) -> None:
    """Batch rename reports rejected writes and stale readback independently."""
    verification_mac = "02:00:00:00:00:13"
    unattached = "02:00:00:00:00:14"
    unnamed = "02:00:00:00:00:15"
    records = client_services.snapshot["canonical_catalog"]
    records.update(
        {
            OTHER_MAC: _client(OTHER_MAC, name="Veranda"),
            verification_mac: _client(verification_mac, name="Kitchen"),
            unattached: _client(unattached, inventory_present=False),
            unnamed: _client(unnamed, name="Device-95"),
        }
    )

    async def rename(path: str, _action: str, payload: dict[str, str]) -> None:
        mac = path.removeprefix("Devices.Device.")
        if mac == OTHER_MAC:
            raise RuntimeError("fixture rejected the write")
        if mac == MAC:
            records[mac]["device"]["Name"] = payload["name"]

    client_services.devices_post.side_effect = rename
    report = await _call(hass, "sync_client_names", dry_run=False)

    assert report["changes_needed"] == 3
    assert report["changed"] == 2
    assert report["verified"] == 1
    assert report["verification_failed"] == 1
    assert report["write_errors"][0]["mac"] == OTHER_MAC
    assert report["verification_errors"] == [
        {"mac": verification_mac, "expected": "Kitchen", "actual": "Router default"}
    ]
    assert report["skips"] == [
        {"mac": unattached, "reason": "no_inventory"},
        {"mac": unnamed, "reason": "no_stable_ha_name"},
    ]
    assert report["ok"] is False
    assert client_services.devices_post.await_count == 3
