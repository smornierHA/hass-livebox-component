"""Helpers functions."""

import re
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .const import DOMAIN

# HA-LOGS L2.17C: router/integration-generated defaults are not durable identity.
# Explicit HA registry names remain authoritative, but a current useful Livebox
# webui name must beat an old integration default when a restored shell is reclaimed.
_GENERIC_CLIENT_NAME = re.compile(
    r"^(?:device(?:[-_ ]?[0-9a-z]+)?|pc[-_ ]?[0-9a-f]+|iphone[-_ ]?\d+)$",
    re.IGNORECASE,
)
_MAC_CLIENT_NAME = re.compile(r"^[0-9A-F]{2}(?::[0-9A-F]{2}){5}$", re.IGNORECASE)
_INVALID_CLIENT_NAMES = {
    "",
    "unknown",
    "none",
    "n/a",
    "no name",
    "device",
    "équipement",
    "equipement",
}


def _clean_client_name(value: Any) -> str | None:
    """Normalize a router/registry client name."""
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def _is_meaningful_client_name(value: Any) -> bool:
    """Return whether a name is safe to keep as a durable client identity."""
    name = _clean_client_name(value)
    if not name or name.casefold() in _INVALID_CLIENT_NAMES:
        return False
    if _MAC_CLIENT_NAME.fullmatch(name):
        return False
    return _GENERIC_CLIENT_NAME.fullmatch(name) is None


def get_client_tracker_entry(
    registry: er.EntityRegistry, entry_id: str, mac: str
) -> er.RegistryEntry | None:
    """Find a MAC-based tracker only if it belongs to this router."""
    entity_id = registry.async_get_entity_id("device_tracker", DOMAIN, mac)
    if entity_id is None:
        return None
    entry = registry.async_get(entity_id)
    return entry if entry is not None and entry.config_entry_id == entry_id else None


def get_stable_client_name(
    hass: HomeAssistant, entry_id: str, mac: str, livebox_name: Any = None
) -> str:
    """Resolve HA-authoritative client identity with a safe initializer.

    Priority for L2.17C:
    1. explicit entity user name;
    2. explicit device user name;
    3. current meaningful Livebox webui/aggregate name;
    4. meaningful old integration registry names;
    5. MAC address.

    This deliberately lets a current useful Livebox name replace stale defaults such
    as Device-123, PC-72 or iPhone-7 when no explicit HA rename exists, while never
    overwriting a real HA user rename.
    """
    mac = str(mac or "").strip().upper()
    entity_entry = get_client_tracker_entry(er.async_get(hass), entry_id, mac)
    device_entry = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, mac), entry_id
    )

    # Explicit Home Assistant user choices are absolute authority.
    if entity_entry and _clean_client_name(entity_entry.name):
        return _clean_client_name(entity_entry.name)  # type: ignore[return-value]
    if device_entry and _clean_client_name(device_entry.name_by_user):
        return _clean_client_name(device_entry.name_by_user)  # type: ignore[return-value]

    # A restored integration shell is not a user choice. Initialize/reclaim it
    # from what the Livebox currently calls the client whenever that is useful.
    if _is_meaningful_client_name(livebox_name):
        return _clean_client_name(livebox_name)  # type: ignore[return-value]

    durable_candidates = [
        device_entry.name if device_entry else None,
        entity_entry.original_name if entity_entry else None,
    ]
    for candidate in durable_candidates:
        if _is_meaningful_client_name(candidate):
            return _clean_client_name(candidate)  # type: ignore[return-value]

    return mac


def find_item(data: dict[str, Any], key_chain: str, default: Any = None) -> Any:
    """Get recursive key and return value.

    Parameters:
        data (dict[str, Any]) : dictionary to search
        key (str): searched string with dot for key delimited (ex: "key.key.key")
            It is possible to integrate an element of an array
            by indicating its index number
        default (Any): default value to return if key not found
    Returns:
        Any: value of the key or default if not found
    Example:
        >>> find_item({"a": {"b": [{"c": "value_a"},{"d": "value_b"}]}}, "a.b.0.c")
        "value_a"
        >>> find_item({"a": {"b": [{"c": "value"}]}}, "a.b.1.c", "default")
        "default"
    """
    current: Any = data
    for key in key_chain.split("."):
        if isinstance(current, dict):
            current = current.get(key)
        elif isinstance(current, list) and key.isdecimal() and int(key) < len(current):
            current = current[int(key)]
        else:
            return default
        if current is None:
            return default
    return current
