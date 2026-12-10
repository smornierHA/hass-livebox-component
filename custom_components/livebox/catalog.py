"""HA-LOGS Livebox canonical client catalog (L2.17C).

Canonical membership = remembered Devices inventory ∪ Home static DHCP ∪ Guest
static DHCP. Platform setup bootstraps from coordinator data without extra I/O;
after that, strict reads are fail-closed and retain last-good values on errors.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from homeassistant.util.dt import UTC

_LOGGER = logging.getLogger(__name__)

_CATALOG_CACHE_ATTR = "_ha_logs_l217c_catalog_cache"
_CATALOG_HEALTH_ATTR = "_ha_logs_l217c_catalog_health"
_CATALOG_LOCK_ATTR = "_ha_logs_l217c_catalog_lock"
_CATALOG_SIGNATURE_ATTR = "_ha_logs_l217c_catalog_signature"
_CANONICAL_CATALOG_ATTR = "_ha_logs_l217c_canonical_catalog"

_GENERIC_NAMES = {
    "",
    "unknown",
    "none",
    "n/a",
    "no name",
    "device",
    "équipement",
    "equipement",
}


def _now_iso() -> str:
    return datetime.now(tz=UTC).isoformat()


def _compact_key(value: Any) -> str:
    return "".join(char for char in str(value).lower() if char.isalnum())


def _first_value(item: dict[str, Any], candidates: set[str]) -> Any:
    for key, value in item.items():
        if _compact_key(key) in candidates and value not in (None, ""):
            return value
    return None


def _useful_name(value: Any) -> str:
    text = str(value or "").strip()
    return "" if not text or text.casefold() in _GENERIC_NAMES else text


def preferred_livebox_name(device: dict[str, Any] | None) -> str:
    """Prefer the explicit Livebox webui source over the aggregate name."""
    if not isinstance(device, dict):
        return ""
    names = device.get("Names", []) or []
    if isinstance(names, list):
        for item in names:
            if (
                isinstance(item, dict)
                and str(item.get("Source") or "").strip().casefold() == "webui"
                and (value := _useful_name(item.get("Name")))
            ):
                return value
    return _useful_name(device.get("Name"))


def parse_static_leases(
    payload: Any, normalize_mac: Callable[[Any], str]
) -> list[dict[str, Any]]:
    """Normalize the loose getStaticLeases payload used by Livebox firmwares."""
    reservations: dict[str, dict[str, Any]] = {}

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            mac_raw = _first_value(
                node, {"macaddress", "macaddr", "mac", "physaddress"}
            )
            ip_raw = _first_value(node, {"ipaddress", "ipaddr", "ipv4address", "ip"})
            mac = normalize_mac(mac_raw)
            if mac and ip_raw:
                name_raw = _first_value(
                    node, {"friendlyname", "hostname", "devicename", "name"}
                )
                enabled_raw = _first_value(node, {"enable", "enabled"})
                current = reservations.get(mac, {})
                name = str(name_raw or current.get("name") or "").strip()
                reservations[mac] = {
                    "mac": mac,
                    "ip": str(ip_raw).strip(),
                    "name": name or None,
                    "enabled": (
                        enabled_raw
                        if isinstance(enabled_raw, bool)
                        else current.get("enabled")
                    ),
                }
            for value in node.values():
                walk(value)
        elif isinstance(node, (list, tuple, set)):
            for value in node:
                walk(value)

    walk(payload)
    return sorted(reservations.values(), key=lambda item: item["mac"])


async def _strict_inventory(coordinator) -> dict[str, dict[str, Any]]:
    params = {
        "expression": {
            "wifi": 'wifi && (edev || hnid) and .PhysAddress!=""',
            "eth": 'eth && (edev || hnid) and .PhysAddress!=""',
        }
    }
    response = await coordinator.api.devices.async_get_devices(params)
    raw = response.get("status", {}) if isinstance(response, dict) else {}
    inventory: dict[str, dict[str, Any]] = {}
    if not isinstance(raw, dict):
        return inventory
    for mode in ("wifi", "eth"):
        values = raw.get(mode, []) or []
        if not isinstance(values, (list, tuple)):
            continue
        for device in values:
            if not isinstance(device, dict):
                continue
            mac = coordinator.normalize_mac(
                device.get("Key") or device.get("PhysAddress")
            )
            if not mac:
                continue
            merged = inventory.setdefault(mac, {})
            merged.update(device)
            merged["Key"] = mac
            merged["PhysAddress"] = mac
    return inventory


async def _static_response(coordinator, domain: str) -> Any:
    """Read getStaticLeases with aiosysbus variants plus Guest Sysbus fallback."""
    method = coordinator.api.dhcp.async_get_dhcp_staticleases
    call_with_domain = False
    try:
        parameters = list(inspect.signature(method).parameters.values())
        call_with_domain = any(
            p.kind
            in (
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
            )
            for p in parameters
        )
    except (TypeError, ValueError):
        call_with_domain = domain == "default"

    if call_with_domain:
        try:
            return await method(domain)
        except TypeError:
            if domain == "default":
                return await method()

    if domain == "default":
        return await method()

    auth = getattr(coordinator.api.dhcp, "_auth", None)
    post = getattr(auth, "post", None) if auth is not None else None
    if not callable(post):
        raise RuntimeError("Authenticated DHCP Sysbus transport is unavailable")
    return await post(f"DHCPv4.Server.Pool.{domain}", "getStaticLeases", {})


async def _strict_static(coordinator, domain: str) -> list[dict[str, Any]]:
    response = await _static_response(coordinator, domain)
    if isinstance(response, dict):
        payload = response.get("status")
        if payload is None:
            payload = response.get("data", response)
    else:
        payload = response
    return parse_static_leases(payload, coordinator.normalize_mac)


async def _read_source(
    coordinator,
    name: str,
    fetcher: Callable[[], Awaitable[Any]],
    empty_value: Any,
) -> tuple[Any, bool]:
    cache = getattr(coordinator, _CATALOG_CACHE_ATTR, None)
    if not isinstance(cache, dict):
        cache = {}
        setattr(coordinator, _CATALOG_CACHE_ATTR, cache)
    health = getattr(coordinator, _CATALOG_HEALTH_ATTR, None)
    if not isinstance(health, dict):
        health = {}
        setattr(coordinator, _CATALOG_HEALTH_ATTR, health)

    attempted_at = _now_iso()
    try:
        value = await fetcher()
    except Exception as err:
        previous = cache.get(name, empty_value)
        prior = health.get(name, {}) if isinstance(health.get(name), dict) else {}
        health[name] = {
            "ok": False,
            "attempted_at": attempted_at,
            "last_success": prior.get("last_success"),
            "using_last_good": name in cache,
            "error": f"{type(err).__name__}: {err}",
            "count": len(previous) if hasattr(previous, "__len__") else None,
        }
        _LOGGER.warning(
            "L2.17C source %s failed; retaining last-good catalog value: %s",
            name,
            err,
        )
        return previous, False

    cache[name] = value
    health[name] = {
        "ok": True,
        "attempted_at": attempted_at,
        "last_success": attempted_at,
        "using_last_good": False,
        "error": None,
        "count": len(value) if hasattr(value, "__len__") else None,
    }
    return value, True


def _active_by_mac(coordinator) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for key, device in ((coordinator.data or {}).get("devices", {}) or {}).items():
        if not isinstance(device, dict):
            continue
        mac = coordinator.normalize_mac(
            key or device.get("Key") or device.get("PhysAddress")
        )
        if mac:
            result[mac] = device
    return result


def _dynamic_guest_macs(coordinator) -> set[str]:
    return {
        mac
        for lease in ((coordinator.data or {}).get("guest_dhcp_leases", []) or [])
        if isinstance(lease, dict)
        and (mac := coordinator.normalize_mac(lease.get("Mac Address")))
    }


def _lease_map(coordinator, leases: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {
        mac: lease
        for lease in leases
        if isinstance(lease, dict)
        and (mac := coordinator.normalize_mac(lease.get("mac")))
    }


def _catalog_device(
    coordinator,
    mac: str,
    source: dict[str, Any] | None,
    *,
    active: bool,
    inventory_present: bool,
    home_lease: dict[str, Any] | None,
    guest_lease: dict[str, Any] | None,
    guest_macs: set[str],
) -> dict[str, Any]:
    device = dict(source or {})
    device["Key"] = mac
    device["PhysAddress"] = mac
    device["Active"] = active
    static_home = home_lease is not None
    static_guest = guest_lease is not None
    if static_home and static_guest:
        domain = "ambiguous"
    elif static_guest:
        domain = "guest"
    elif static_home:
        domain = "default"
    else:
        domain = None

    lease = guest_lease or home_lease
    if not device.get("IPAddress") and lease:
        device["IPAddress"] = lease.get("ip")
    network_type = (
        "guest_wifi"
        if mac in guest_macs or static_guest
        else coordinator.classify_network_type(device, guest_macs)
    )
    name = (
        preferred_livebox_name(device) or _useful_name((lease or {}).get("name")) or mac
    )
    if not _useful_name(device.get("Name")):
        device["Name"] = name
    device.update(
        {
            "NetworkType": network_type,
            "CatalogPresent": True,
            "InventoryPresent": inventory_present,
            "StaticHome": static_home,
            "StaticGuest": static_guest,
            "DhcpDomain": domain,
            "WanControlSupported": inventory_present,
            "CatalogSynthetic": not inventory_present,
        }
    )
    return device


def build_catalog(
    coordinator,
    inventory: dict[str, dict[str, Any]],
    home_leases: list[dict[str, Any]],
    guest_leases: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    active = _active_by_mac(coordinator)
    home = _lease_map(coordinator, home_leases)
    guest = _lease_map(coordinator, guest_leases)
    guest_macs = _dynamic_guest_macs(coordinator) | set(guest)
    known = coordinator.known_client_keys()
    managed = coordinator.managed_client_keys()
    result: dict[str, dict[str, Any]] = {}

    for mac in sorted(set(inventory) | set(home) | set(guest)):
        active_device = active.get(mac)
        inventory_device = inventory.get(mac)
        source = active_device or inventory_device
        device = _catalog_device(
            coordinator,
            mac,
            source,
            active=bool(active_device and active_device.get("Active") is True),
            inventory_present=inventory_device is not None,
            home_lease=home.get(mac),
            guest_lease=guest.get(mac),
            guest_macs=guest_macs,
        )
        result[mac] = {
            "mac": mac,
            "name": (
                preferred_livebox_name(source)
                or _useful_name((guest.get(mac) or home.get(mac) or {}).get("name"))
                or mac
            ),
            "active": device.get("Active") is True,
            "ip": device.get("IPAddress"),
            "network_type": device.get("NetworkType", "unknown"),
            "inventory_present": inventory_device is not None,
            "static_home": mac in home,
            "static_guest": mac in guest,
            "dhcp_domain": device.get("DhcpDomain"),
            "wan_control_supported": inventory_device is not None,
            "known": mac in known,
            "managed": mac in managed,
            "device": device,
        }
    return result


def catalog_signature(catalog: dict[str, dict[str, Any]]) -> tuple[Any, ...]:
    return tuple(
        (
            mac,
            item.get("name"),
            bool(item.get("active")),
            item.get("ip"),
            item.get("network_type"),
            bool(item.get("inventory_present")),
            bool(item.get("static_home")),
            bool(item.get("static_guest")),
            item.get("dhcp_domain"),
        )
        for mac, item in sorted(catalog.items())
    )


def _publish_catalog(
    coordinator,
    inventory: dict[str, dict[str, Any]],
    home_static: list[dict[str, Any]],
    guest_static: list[dict[str, Any]],
) -> bool:
    data = coordinator.data or {}
    data["device_inventory"] = inventory
    data["dhcp_static_leases"] = home_static
    data["guest_dhcp_static_leases"] = guest_static

    guest_macs = _dynamic_guest_macs(coordinator) | {
        coordinator.normalize_mac(lease.get("mac"))
        for lease in guest_static
        if coordinator.normalize_mac(lease.get("mac"))
    }
    for device in (data.get("devices", {}) or {}).values():
        if isinstance(device, dict):
            device["NetworkType"] = coordinator.classify_network_type(
                device, guest_macs
            )
    for device in inventory.values():
        device["NetworkType"] = coordinator.classify_network_type(device, guest_macs)

    catalog = build_catalog(coordinator, inventory, home_static, guest_static)
    health = getattr(coordinator, _CATALOG_HEALTH_ATTR, {})
    setattr(coordinator, _CANONICAL_CATALOG_ATTR, catalog)
    data["canonical_catalog"] = catalog
    data["catalog_source_health"] = dict(health) if isinstance(health, dict) else {}
    data["catalog_summary"] = {
        "total": len(catalog),
        "active": sum(1 for item in catalog.values() if item.get("active")),
        "inventory": sum(
            1 for item in catalog.values() if item.get("inventory_present")
        ),
        "static_home": sum(1 for item in catalog.values() if item.get("static_home")),
        "static_guest": sum(1 for item in catalog.values() if item.get("static_guest")),
        "wan_control_supported": sum(
            1 for item in catalog.values() if item.get("wan_control_supported")
        ),
        "known": sum(1 for item in catalog.values() if item.get("known")),
        "unknown": sum(1 for item in catalog.values() if not item.get("known")),
        "sources_all_fresh": all(
            isinstance(health, dict)
            and isinstance(health.get(name), dict)
            and health[name].get("ok") is True
            for name in ("inventory", "static_home", "static_guest")
        ),
    }
    coordinator.data = data

    signature = catalog_signature(catalog)
    previous = getattr(coordinator, _CATALOG_SIGNATURE_ATTR, None)
    setattr(coordinator, _CATALOG_SIGNATURE_ATTR, signature)
    return previous != signature


def _normalized_inventory_from_data(coordinator) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for key, device in (
        (coordinator.data or {}).get("device_inventory", {}) or {}
    ).items():
        if not isinstance(device, dict):
            continue
        mac = coordinator.normalize_mac(
            key or device.get("Key") or device.get("PhysAddress")
        )
        if not mac:
            continue
        copy = dict(device)
        copy["Key"] = mac
        copy["PhysAddress"] = mac
        result[mac] = copy
    return result


def bootstrap_catalog_from_coordinator(coordinator) -> bool:
    """I/O-free first catalog using data already fetched by the main coordinator."""
    data = coordinator.data or {}
    cache = getattr(coordinator, _CATALOG_CACHE_ATTR, None)
    if not isinstance(cache, dict):
        cache = {}
        setattr(coordinator, _CATALOG_CACHE_ATTR, cache)
    health = getattr(coordinator, _CATALOG_HEALTH_ATTR, None)
    if not isinstance(health, dict):
        health = {}
        setattr(coordinator, _CATALOG_HEALTH_ATTR, health)

    inv_candidate = _normalized_inventory_from_data(coordinator)
    if inv_candidate or "inventory" not in cache:
        cache["inventory"] = inv_candidate
    inventory = cache.get("inventory", inv_candidate)

    raw_home = data.get("dhcp_static_leases", [])
    home_candidate = (
        [dict(item) for item in raw_home if isinstance(item, dict)]
        if isinstance(raw_home, list)
        else []
    )
    if home_candidate or "static_home" not in cache:
        cache["static_home"] = home_candidate
    home_static = cache.get("static_home", home_candidate)

    raw_guest = data.get("guest_dhcp_static_leases")
    if isinstance(raw_guest, list):
        guest_candidate = [dict(item) for item in raw_guest if isinstance(item, dict)]
        if guest_candidate or "static_guest" not in cache:
            cache["static_guest"] = guest_candidate
    guest_static = cache.get("static_guest", [])

    bootstrap_at = _now_iso()
    for name, value in (
        ("inventory", inventory),
        ("static_home", home_static),
        ("static_guest", guest_static),
    ):
        if isinstance(health.get(name), dict) and health[name].get("ok") is True:
            continue
        health[name] = {
            "ok": False,
            "attempted_at": None,
            "last_success": None,
            "using_last_good": False,
            "bootstrap": True,
            "bootstrap_at": bootstrap_at,
            "error": None,
            "count": len(value),
        }

    return _publish_catalog(coordinator, inventory, home_static, guest_static)


async def async_refresh_catalog(coordinator, *, force: bool = False) -> bool:
    """Bootstrap once, then perform strict fail-closed Inventory/Home/Guest reads.

    Device-tracker setup is the first caller on a new coordinator and passes
    force=True: that one call is deliberately I/O-free. Any later force=True
    (notably service write preflights) sees an existing canonical catalog and is
    therefore strict, preserving the previous safety contract.
    """
    existing = getattr(coordinator, _CANONICAL_CATALOG_ATTR, None)
    if force and not isinstance(existing, dict):
        bootstrap_catalog_from_coordinator(coordinator)
        return True

    lock = getattr(coordinator, _CATALOG_LOCK_ATTR, None)
    if not isinstance(lock, asyncio.Lock):
        lock = asyncio.Lock()
        setattr(coordinator, _CATALOG_LOCK_ATTR, lock)

    async with lock:
        inventory, _ = await _read_source(
            coordinator, "inventory", lambda: _strict_inventory(coordinator), {}
        )
        home_static, _ = await _read_source(
            coordinator,
            "static_home",
            lambda: _strict_static(coordinator, "default"),
            [],
        )
        guest_static, _ = await _read_source(
            coordinator,
            "static_guest",
            lambda: _strict_static(coordinator, "guest"),
            [],
        )
        return _publish_catalog(coordinator, inventory, home_static, guest_static)


def get_catalog(coordinator) -> dict[str, dict[str, Any]]:
    cached = getattr(coordinator, _CANONICAL_CATALOG_ATTR, None)
    if isinstance(cached, dict):
        return cached
    value = (coordinator.data or {}).get("canonical_catalog", {})
    return value if isinstance(value, dict) else {}


def get_catalog_record(coordinator, mac: str) -> dict[str, Any] | None:
    item = get_catalog(coordinator).get(coordinator.normalize_mac(mac))
    return item if isinstance(item, dict) else None


def get_catalog_device(coordinator, mac: str) -> dict[str, Any]:
    """Overlay the freshest active/inventory payload on the canonical record."""
    normalized = coordinator.normalize_mac(mac)
    record = get_catalog_record(coordinator, normalized) or {}
    base = record.get("device", {}) if isinstance(record.get("device"), dict) else {}
    active = _active_by_mac(coordinator).get(normalized)
    inventory = {
        coordinator.normalize_mac(key): value
        for key, value in (
            (coordinator.data or {}).get("device_inventory", {}) or {}
        ).items()
        if isinstance(value, dict) and coordinator.normalize_mac(key)
    }.get(normalized)
    source = active or inventory
    if not isinstance(source, dict):
        return dict(base)

    device = dict(base)
    device.update(source)
    device["Key"] = normalized
    device["PhysAddress"] = normalized
    device["Active"] = bool(active and active.get("Active") is True)
    for source_key, target_key in (
        ("network_type", "NetworkType"),
        ("inventory_present", "InventoryPresent"),
        ("static_home", "StaticHome"),
        ("static_guest", "StaticGuest"),
        ("dhcp_domain", "DhcpDomain"),
        ("wan_control_supported", "WanControlSupported"),
    ):
        if source_key in record:
            device[target_key] = record[source_key]
    if record:
        device["CatalogPresent"] = True
        device["CatalogSynthetic"] = not bool(record.get("inventory_present"))
    return device
