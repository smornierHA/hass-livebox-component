"""L2.17C canonical Livebox services.

These service handlers are registered by a platform during the config-entry setup,
before the legacy handlers in __init__.py.  They deliberately keep the old code on
disk as a rollback path while making the public services follow the complete
canonical HA mirror.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
from typing import Any

import voluptuous as vol
from homeassistant.core import HomeAssistant, SupportsResponse
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .const import DOMAIN
from .coordinator import LiveboxDataUpdateCoordinator
from .helpers import get_client_tracker_entry

_LOGGER = logging.getLogger(__name__)

_MAC_RE = re.compile(r"^[0-9A-F]{2}(?::[0-9A-F]{2}){5}$")
_GENERATED_NAME_RE = re.compile(
    r"^(?:device(?:[-_ ]?[0-9a-z]+)?|pc[-_ ][0-9a-f]+|iphone[-_ ]?\d+)$",
    re.IGNORECASE,
)
_INVALID_NAMES = {
    "",
    "unknown",
    "none",
    "n/a",
    "no name",
    "device",
    "équipement",
    "equipement",
}

_MAC_SCHEMA = vol.Schema({vol.Required("mac"): str})
_LEASE_SCHEMA = vol.Schema(
    {
        vol.Required("mac"): str,
        vol.Optional("dry_run", default=True): bool,
    }
)
_SYNC_NAME_SCHEMA = vol.Schema(
    {
        vol.Required("mac"): str,
        vol.Optional("dry_run", default=True): bool,
    }
)
_SYNC_NAMES_SCHEMA = vol.Schema({vol.Optional("dry_run", default=True): bool})
_PREVIEW_SCHEMA = vol.Schema({})


def _normalize_mac(value: Any) -> str:
    mac = LiveboxDataUpdateCoordinator.normalize_mac(value)
    if not _MAC_RE.fullmatch(mac):
        raise vol.Invalid(f"Invalid MAC address: {value}")
    return mac


def _active_coordinator(hass: HomeAssistant, entry_id: str):
    entry = hass.config_entries.async_get_entry(entry_id)
    coordinator = getattr(entry, "runtime_data", None) if entry else None
    if coordinator is None:
        raise RuntimeError("Livebox config entry has no active runtime coordinator")
    return coordinator


def _source_health(coordinator) -> dict[str, Any]:
    value = (coordinator.data or {}).get("catalog_source_health", {})
    return value if isinstance(value, dict) else {}


def _require_fresh_sources(coordinator) -> None:
    health = _source_health(coordinator)
    failed = []
    for source in ("inventory", "static_home", "static_guest"):
        item = health.get(source, {}) if isinstance(health.get(source), dict) else {}
        if item.get("ok") is not True:
            failed.append(
                {
                    "source": source,
                    "error": item.get("error"),
                    "last_success": item.get("last_success"),
                    "using_last_good": item.get("using_last_good"),
                }
            )
    if failed:
        raise RuntimeError(
            "Canonical Livebox source preflight is not fully fresh; refusing write: "
            + repr(failed)
        )


async def _fresh_catalog(coordinator):
    from .catalog import async_refresh_catalog, get_catalog

    await async_refresh_catalog(coordinator, force=True)
    _require_fresh_sources(coordinator)
    return get_catalog(coordinator)


def _domain_leases(coordinator, domain: str) -> list[dict[str, Any]]:
    key = "guest_dhcp_static_leases" if domain == "guest" else "dhcp_static_leases"
    value = (coordinator.data or {}).get(key, [])
    return value if isinstance(value, list) else []


def _lease_for(coordinator, domain: str, mac: str) -> dict[str, Any] | None:
    for lease in _domain_leases(coordinator, domain):
        if not isinstance(lease, dict):
            continue
        if LiveboxDataUpdateCoordinator.normalize_mac(lease.get("mac")) == mac:
            return lease
    return None


def _reservation_domain(record: dict[str, Any] | None) -> str | None:
    if not isinstance(record, dict):
        return None
    home = record.get("static_home") is True
    guest = record.get("static_guest") is True
    if home and guest:
        return "ambiguous"
    if guest:
        return "guest"
    if home:
        return "default"
    return None


def _connected_domain(record: dict[str, Any]) -> str:
    if record.get("active") is not True:
        raise vol.Invalid(
            f"Client {record.get('mac')} is not currently connected; refusing static "
            f"lease creation"
        )
    network_type = str(record.get("network_type") or "").strip().lower()
    if network_type == "guest_wifi":
        return "guest"
    if network_type in {"wifi", "wired"}:
        return "default"
    raise vol.Invalid(
        f"Client {record.get('mac')} active network {network_type!r} cannot be mapped "
        f"safely to Home/Guest DHCP"
    )


def _private_ipv4(value: Any) -> str:
    try:
        parsed = ipaddress.ip_address(str(value or "").strip())
    except ValueError as err:
        raise vol.Invalid(f"Invalid Livebox IPv4 address: {value}") from err
    if parsed.version != 4 or not parsed.is_private:
        raise vol.Invalid(f"Refusing non-private IPv4 reservation: {parsed}")
    return str(parsed)


async def _dhcp_post(
    coordinator, domain: str, action: str, payload: dict[str, Any]
) -> Any:
    auth = getattr(coordinator.api.dhcp, "_auth", None)
    post = getattr(auth, "post", None) if auth is not None else None
    if not callable(post):
        raise RuntimeError("Authenticated DHCP Sysbus transport is unavailable")
    object_path = f"DHCPv4.Server.Pool.{domain}"
    return await post(object_path, action, payload)


def _useful_registry_name(value: Any, mac: str) -> str:
    text = str(value or "").strip()
    if not text or text.casefold() in _INVALID_NAMES:
        return ""
    if _GENERATED_NAME_RE.fullmatch(text):
        return ""
    if LiveboxDataUpdateCoordinator.normalize_mac(text) == mac:
        return ""
    return text


def _ha_authoritative_name(
    hass: HomeAssistant, entry_id: str, mac: str, record: dict[str, Any]
) -> str:
    entity_entry = get_client_tracker_entry(er.async_get(hass), entry_id, mac)
    device_entry = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, mac), entry_id
    )

    # Explicit HA user choices first, then the stable integration/device identity
    # that was initialized when L2.17C reclaimed the MAC. Current Livebox naming is
    # only a final initializer, never allowed to regress an established HA identity.
    candidates = [
        entity_entry.name if entity_entry else None,
        device_entry.name_by_user if device_entry else None,
        device_entry.name if device_entry else None,
        entity_entry.original_name if entity_entry else None,
    ]
    state = hass.states.get(entity_entry.entity_id) if entity_entry else None
    if state is not None:
        candidates.append(state.attributes.get("friendly_name"))

    for value in candidates:
        if result := _useful_registry_name(value, mac):
            return result

    current = str(record.get("name") or "").strip()
    return _useful_registry_name(current, mac)


async def _strict_name_refresh(coordinator) -> None:
    from .catalog import async_refresh_catalog

    await async_refresh_catalog(coordinator, force=True)
    _require_fresh_sources(coordinator)


async def async_register_l217c_services(
    hass: HomeAssistant,
    entry,
    coordinator,
) -> None:
    """Register canonical services once, before legacy registrations run."""
    marker = f"{DOMAIN}_l217c_services_{entry.entry_id}"
    if hass.data.get(marker):
        return

    entry_id = entry.entry_id
    name_lock = hass.data.setdefault(
        f"{DOMAIN}_name_sync_lock_{entry_id}", asyncio.Lock()
    )

    async def create_client_lease(call):
        mac = _normalize_mac(call.data.get("mac"))
        dry_run = bool(call.data.get("dry_run", True))
        active = _active_coordinator(hass, entry_id)
        catalog = await _fresh_catalog(active)
        record = catalog.get(mac)
        if not isinstance(record, dict):
            raise vol.Invalid(
                f"Client {mac} is not present in the canonical Livebox catalog"
            )
        if record.get("inventory_present") is not True:
            raise vol.Invalid(
                f"Client {mac} has no Livebox Devices inventory object; refusing lease "
                f"creation"
            )

        target_domain = _connected_domain(record)
        ip = _private_ipv4(record.get("ip"))
        current_domain = _reservation_domain(record)
        if current_domain == "ambiguous":
            raise vol.Invalid(
                f"Client {mac} appears reserved in both Home and Guest; refusing "
                f"ambiguous write"
            )

        if current_domain:
            existing = _lease_for(active, current_domain, mac)
            existing_ip = str((existing or {}).get("ip") or "").strip()
            if current_domain != target_domain:
                raise vol.Invalid(
                    f"Client {mac} is connected on "
                    f"{'Guest' if target_domain == 'guest' else 'Home'} "
                    f"but already has a "
                    f"{'Guest' if current_domain == 'guest' else 'Home'} reservation. "
                    "Refusing implicit migration; remove the old reservation "
                    "explicitly first."
                )
            if existing_ip and existing_ip != ip:
                raise vol.Invalid(
                    f"Client {mac} already has static IP {existing_ip}; refusing "
                    f"destructive move to {ip}"
                )
            return {
                "mac": mac,
                "ip": ip,
                "domain": target_domain,
                "domain_label": "Guest" if target_domain == "guest" else "Home",
                "dry_run": dry_run,
                "already_present": True,
                "will_create": False,
                "created": False,
                "verified": True,
                "whitelisted": mac in active.known_client_keys(),
                "whitelist_unchanged": True,
            }

        for lease in _domain_leases(active, target_domain):
            if not isinstance(lease, dict):
                continue
            owner = LiveboxDataUpdateCoordinator.normalize_mac(lease.get("mac"))
            lease_ip = str(lease.get("ip") or "").strip()
            if lease_ip == ip and owner and owner != mac:
                raise vol.Invalid(
                    f"IP {ip} is already statically reserved for {owner} in "
                    f"{'Guest' if target_domain == 'guest' else 'Home'}"
                )

        response = {
            "mac": mac,
            "ip": ip,
            "domain": target_domain,
            "domain_label": "Guest" if target_domain == "guest" else "Home",
            "dry_run": dry_run,
            "already_present": False,
            "will_create": True,
            "created": False,
            "verified": False,
            "whitelisted": mac in active.known_client_keys(),
            "whitelist_unchanged": True,
        }
        if dry_run:
            return response

        await _dhcp_post(
            active,
            target_domain,
            "addStaticLease",
            {"MACAddress": mac, "IPAddress": ip},
        )

        verified = False
        for attempt in range(5):
            if attempt:
                await asyncio.sleep(0.6)
            await _strict_name_refresh(active)
            lease = _lease_for(active, target_domain, mac)
            if lease and str(lease.get("ip") or "").strip() == ip:
                verified = True
                break
        if not verified:
            raise RuntimeError(
                f"Static reservation {mac} -> {ip} in {target_domain} could not be "
                f"verified"
            )
        response.update({"created": True, "verified": True})
        return response

    async def remove_static_lease(call):
        mac = _normalize_mac(call.data.get("mac"))
        dry_run = bool(call.data.get("dry_run", True))
        active = _active_coordinator(hass, entry_id)
        catalog = await _fresh_catalog(active)
        record = catalog.get(mac)
        current_domain = _reservation_domain(record)
        whitelisted = mac in active.known_client_keys()

        if current_domain == "ambiguous":
            raise vol.Invalid(
                f"Client {mac} has Home and Guest reservations; refusing ambiguous "
                f"deletion"
            )
        if current_domain is None:
            return {
                "mac": mac,
                "dry_run": dry_run,
                "already_absent": True,
                "deleted": False,
                "verified": True,
                "whitelisted": whitelisted,
                "whitelist_unchanged": True,
            }

        lease = _lease_for(active, current_domain, mac)
        ip = str((lease or {}).get("ip") or "").strip()
        response = {
            "mac": mac,
            "ip": ip or None,
            "domain": current_domain,
            "domain_label": "Guest" if current_domain == "guest" else "Home",
            "dry_run": dry_run,
            "already_absent": False,
            "will_delete": True,
            "deleted": False,
            "verified": False,
            "whitelisted": whitelisted,
            "whitelist_unchanged": True,
        }
        if dry_run:
            return response

        await _dhcp_post(
            active,
            current_domain,
            "deleteStaticLease",
            {"MACAddress": mac},
        )
        verified = False
        for attempt in range(5):
            if attempt:
                await asyncio.sleep(0.6)
            await _strict_name_refresh(active)
            if _lease_for(active, current_domain, mac) is None:
                verified = True
                break
        if not verified:
            raise RuntimeError(
                f"Static reservation for {mac} in {current_domain} could not be "
                f"verified as deleted"
            )
        response.update({"deleted": True, "verified": True})
        return response

    async def manage_client(call):
        # Backward-compatible no-op. The full mirror already owns this identity;
        # never mutate managed_clients and never reload the config entry on click.
        mac = _normalize_mac(call.data.get("mac"))
        active = _active_coordinator(hass, entry_id)
        catalog = await _fresh_catalog(active)
        record = catalog.get(mac)
        if not isinstance(record, dict):
            raise vol.Invalid(
                f"Client {mac} is not present in the canonical Livebox catalog"
            )
        tracker = get_client_tracker_entry(er.async_get(hass), entry_id, mac)
        entity_id = tracker.entity_id if tracker else None
        state = hass.states.get(entity_id) if entity_id else None
        return {
            "mac": mac,
            "canonical_identity": True,
            "managed": True,
            "legacy_managed_option_changed": False,
            "entity_id": entity_id,
            "entity_available": bool(
                state is not None
                and state.state != "unavailable"
                and state.attributes.get("restored") is not True
            ),
            "whitelisted": mac in active.known_client_keys(),
            "inventory_present": bool(record.get("inventory_present")),
            "entity_reload_expected": False,
        }

    async def sync_client_name(call):
        mac = _normalize_mac(call.data.get("mac"))
        dry_run = bool(call.data.get("dry_run", True))
        active = _active_coordinator(hass, entry_id)
        async with name_lock:
            catalog = await _fresh_catalog(active)
            record = catalog.get(mac)
            if (
                not isinstance(record, dict)
                or record.get("inventory_present") is not True
            ):
                raise vol.Invalid(
                    f"Client {mac} has no current Livebox inventory object; refusing "
                    f"name sync"
                )
            desired = _ha_authoritative_name(hass, entry_id, mac, record)
            if not desired:
                raise vol.Invalid(f"Client {mac} has no stable non-generic HA name")
            if len(desired) > 64:
                raise vol.Invalid(
                    "Home Assistant client name is longer than 64 characters"
                )

            from .catalog import get_catalog_record, preferred_livebox_name

            current = preferred_livebox_name(record.get("device"))
            response = {
                "mac": mac,
                "ha_name": desired,
                "livebox_name_before": current or None,
                "dry_run": dry_run,
                "will_change": current != desired,
                "changed": False,
                "verified": current == desired,
            }
            if dry_run or current == desired:
                return response

            auth = getattr(active.api.devices, "_auth", None)
            post = getattr(auth, "post", None) if auth is not None else None
            if not callable(post):
                raise RuntimeError(
                    "Authenticated Devices Sysbus transport is unavailable"
                )
            await post(f"Devices.Device.{mac}", "setName", {"name": desired})
            await _strict_name_refresh(active)
            after = get_catalog_record(active, mac)
            after_name = preferred_livebox_name((after or {}).get("device"))
            verified = after_name == desired
            if not verified:
                raise RuntimeError(
                    f"Livebox name verification failed for {mac}: {after_name!r} != "
                    f"{desired!r}"
                )
            response.update(
                {
                    "changed": True,
                    "verified": True,
                    "livebox_name_after": after_name,
                }
            )
            return response

    async def sync_client_names(call):
        dry_run = bool(call.data.get("dry_run", True))
        active = _active_coordinator(hass, entry_id)
        async with name_lock:
            catalog = await _fresh_catalog(active)
            from .catalog import get_catalog, preferred_livebox_name

            changes = []
            skipped = []
            for mac, record in sorted(catalog.items()):
                if (
                    not isinstance(record, dict)
                    or record.get("inventory_present") is not True
                ):
                    skipped.append({"mac": mac, "reason": "no_inventory"})
                    continue
                desired = _ha_authoritative_name(hass, entry_id, mac, record)
                if not desired:
                    skipped.append({"mac": mac, "reason": "no_stable_ha_name"})
                    continue
                current = preferred_livebox_name(record.get("device"))
                if current != desired:
                    changes.append(
                        {
                            "mac": mac,
                            "ha_name": desired,
                            "livebox_name_before": current or None,
                        }
                    )

            report = {
                "dry_run": dry_run,
                "catalog_total": len(catalog),
                "inventory_total": sum(
                    1
                    for item in catalog.values()
                    if isinstance(item, dict) and item.get("inventory_present") is True
                ),
                "eligible": len(catalog) - len(skipped),
                "changes_needed": len(changes),
                "changed": 0,
                "verified": 0,
                "verification_failed": 0,
                "skipped": len(skipped),
                "changes": changes,
                "skips": skipped,
            }
            if dry_run or not changes:
                report["ok"] = True
                return report

            auth = getattr(active.api.devices, "_auth", None)
            post = getattr(auth, "post", None) if auth is not None else None
            if not callable(post):
                raise RuntimeError(
                    "Authenticated Devices Sysbus transport is unavailable"
                )

            write_errors = []
            written = []
            for change in changes:
                try:
                    await post(
                        f"Devices.Device.{change['mac']}",
                        "setName",
                        {"name": change["ha_name"]},
                    )
                    written.append(change)
                except Exception as err:
                    write_errors.append(
                        {
                            "mac": change["mac"],
                            "reason": f"{type(err).__name__}: {err}",
                        }
                    )

            await _strict_name_refresh(active)
            refreshed = get_catalog(active)
            failures = []
            for change in written:
                record = refreshed.get(change["mac"], {})
                actual = (
                    preferred_livebox_name(record.get("device"))
                    if isinstance(record, dict)
                    else ""
                )
                if actual == change["ha_name"]:
                    report["verified"] += 1
                else:
                    failures.append(
                        {
                            "mac": change["mac"],
                            "expected": change["ha_name"],
                            "actual": actual or None,
                        }
                    )
            report["changed"] = len(written)
            report["verification_failed"] = len(failures)
            report["write_errors"] = write_errors
            report["verification_errors"] = failures
            report["ok"] = not write_errors and not failures
            return report

    async def reconciliation_preview(call):
        active = _active_coordinator(hass, entry_id)
        catalog = await _fresh_catalog(active)
        catalog_macs = set(catalog)
        entity_registry = er.async_get(hass)
        device_registry = dr.async_get(hass)

        tracker_by_mac: dict[str, Any] = {}
        wan_by_mac: dict[str, list[str]] = {}
        for entity in er.async_entries_for_config_entry(entity_registry, entry_id):
            if entity.platform != DOMAIN:
                continue
            if entity.domain == "device_tracker":
                normalized = LiveboxDataUpdateCoordinator.normalize_mac(
                    entity.unique_id
                )
                if _MAC_RE.fullmatch(normalized):
                    tracker_by_mac[normalized] = entity
            elif entity.domain == "switch" and str(entity.unique_id or "").endswith(
                "_wan_access"
            ):
                match = re.search(
                    r"([0-9A-F]{2}(?::[0-9A-F]{2}){5})", str(entity.unique_id).upper()
                )
                if match:
                    wan_by_mac.setdefault(match.group(1), []).append(entity.entity_id)

        registry_macs = set(tracker_by_mac)
        stale_macs = sorted(registry_macs - catalog_macs)
        missing_macs = sorted(catalog_macs - registry_macs)
        reactivate = []
        for mac in sorted(catalog_macs & registry_macs):
            entity = tracker_by_mac[mac]
            state = hass.states.get(entity.entity_id)
            if (
                state is None
                or state.state == "unavailable"
                or state.attributes.get("restored") is True
            ):
                reactivate.append(
                    {
                        "mac": mac,
                        "entity_id": entity.entity_id,
                        "state": state.state if state else None,
                        "restored": bool(
                            state and state.attributes.get("restored") is True
                        ),
                    }
                )

        stale = []
        for mac in stale_macs:
            tracker = tracker_by_mac[mac]
            device = device_registry.async_get_device_by_identifier(
                (DOMAIN, mac), entry_id
            )
            stale.append(
                {
                    "mac": mac,
                    "tracker": tracker.entity_id,
                    "wan_switches": wan_by_mac.get(mac, []),
                    "device_id": device.id if device else None,
                    "device_name": device.name if device else None,
                    "device_name_by_user": device.name_by_user if device else None,
                    "area_id": device.area_id if device else None,
                }
            )

        known_stale = sorted(active.known_client_keys() - catalog_macs)
        managed_stale = sorted(active.managed_client_keys() - catalog_macs)
        health = _source_health(active)
        return {
            "catalog_count": len(catalog_macs),
            "inventory_count": sum(
                1 for item in catalog.values() if item.get("inventory_present")
            ),
            "static_home_count": sum(
                1 for item in catalog.values() if item.get("static_home")
            ),
            "static_guest_count": sum(
                1 for item in catalog.values() if item.get("static_guest")
            ),
            "registry_tracker_count": len(registry_macs),
            "missing_tracker_count": len(missing_macs),
            "missing_trackers": missing_macs,
            "reactivate_count": len(reactivate),
            "reactivate": reactivate,
            "stale_count": len(stale),
            "stale": stale,
            "stale_whitelist_macs": known_stale,
            "stale_managed_macs": managed_stale,
            "source_health": health,
            "sources_all_fresh": all(
                isinstance(health.get(name), dict) and health[name].get("ok") is True
                for name in ("inventory", "static_home", "static_guest")
            ),
            "purge_performed": False,
            "purge_supported_by_this_service": False,
        }

    registrations = (
        (
            "create_client_lease",
            create_client_lease,
            _LEASE_SCHEMA,
            SupportsResponse.OPTIONAL,
        ),
        (
            "remove_static_lease",
            remove_static_lease,
            _LEASE_SCHEMA,
            SupportsResponse.OPTIONAL,
        ),
        ("manage_client", manage_client, _MAC_SCHEMA, SupportsResponse.OPTIONAL),
        (
            "sync_client_name",
            sync_client_name,
            _SYNC_NAME_SCHEMA,
            SupportsResponse.OPTIONAL,
        ),
        (
            "sync_client_names",
            sync_client_names,
            _SYNC_NAMES_SCHEMA,
            SupportsResponse.OPTIONAL,
        ),
        (
            "reconciliation_preview",
            reconciliation_preview,
            _PREVIEW_SCHEMA,
            SupportsResponse.OPTIONAL,
        ),
    )
    for service, handler, schema, response in registrations:
        if not hass.services.has_service(DOMAIN, service):
            hass.services.async_register(
                DOMAIN,
                service,
                handler,
                schema=schema,
                supports_response=response,
            )

    hass.data[marker] = True
    _LOGGER.info("L2.17C canonical Livebox services registered")
