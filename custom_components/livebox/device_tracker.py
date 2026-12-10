"""Support for the Livebox platform."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.device_tracker import ScannerEntity, SourceType
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import (
    async_dispatcher_connect,
    async_dispatcher_send,
)
from homeassistant.helpers.entity import EntityDescription
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import (
    async_track_device_registry_updated_event,
    async_track_entity_registry_updated_event,
)

from . import LiveboxConfigEntry
from .catalog import (
    async_refresh_catalog,
    get_catalog,
    get_catalog_device,
    get_catalog_record,
    preferred_livebox_name,
)
from .const import CONF_TRACKING_TIMEOUT, DEFAULT_TRACKING_TIMEOUT, DOMAIN
from .coordinator import LiveboxDataUpdateCoordinator
from .entity import LiveboxEntity
from .helpers import get_client_tracker_entry, get_stable_client_name

_LOGGER = logging.getLogger(__name__)

_BASE_DEVICE_ATTRIBUTE_FIELDS: dict[str, str] = {
    "interface_name": "InterfaceName",
    "type": "DeviceType",
    "vendor": "VendorClassID",
    "manufacturer": "Manufacturer",
    "first_seen": "FirstSeen",
    "last_connection": "LastConnection",
    "last_changed": "LastChanged",
}


def _copy_selected_fields(
    source: dict[str, Any], fields: dict[str, str]
) -> dict[str, Any]:
    return {
        attr: value
        for attr, key in fields.items()
        if (value := source.get(key)) is not None and value != ""
    }


def _get_signal_quality(signal_strength: Any) -> str:
    if not isinstance(signal_strength, (int, float)):
        return "unknown"
    match signal_strength * -1:
        case x if x > 90:
            return "very bad"
        case x if 80 <= x < 90:
            return "bad"
        case x if 70 <= x < 80:
            return "very low"
        case x if 67 <= x < 70:
            return "low"
        case x if 60 <= x < 67:
            return "good"
        case x if 50 <= x < 60:
            return "very good"
        case x if 30 <= x < 50:
            return "excellent"
        case _:
            return "unknown"


def _valid_explicit_name(value: Any) -> str:
    text = str(value or "").strip()
    if not text or len(text) > 64:
        return ""
    if text.casefold() in {"unknown", "no name", "équipement", "equipement", "device"}:
        return ""
    return text


async def async_setup_entry(
    hass: HomeAssistant,
    entry: LiveboxConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the complete Livebox client identity mirror."""
    coordinator = entry.runtime_data

    # L2.17C: build the strict Inventory ∪ Home static ∪ Guest static catalog
    # before any platform materializes identities.
    await async_refresh_catalog(coordinator, force=True)
    tracked: set[str] = set()

    @callback
    def async_update_router() -> None:
        async_add_new_tracked_entities(hass, coordinator, async_add_entities, tracked)

    entry.async_on_unload(
        async_dispatcher_connect(
            hass, coordinator.signal_device_new, async_update_router
        )
    )

    # The upstream coordinator refreshes every minute. Refresh the strict catalog
    # immediately afterwards. This is deliberately asynchronous so a transient
    # Guest/static source issue cannot block the normal Livebox coordinator.
    catalog_refresh_pending = False

    async def _async_refresh_catalog_after_coordinator() -> None:
        nonlocal catalog_refresh_pending
        try:
            changed = await async_refresh_catalog(coordinator)
            if changed:
                async_update_router()
                # Inventory-backed identities may also need a WAN switch.
                async_dispatcher_send(hass, coordinator.signal_wan_access_new)

            # L2.17C: the upstream coordinator replaces coordinator.data before
            # this strict sidecar puts canonical_catalog back. Existing entities
            # have already received that first update and would otherwise retain
            # catalog_present=false until some unrelated later write. Notify all
            # coordinator listeners once more *after* the canonical data is back.
            # catalog_refresh_pending stays True during this callback, so our own
            # scheduling listener ignores this second notification and cannot loop.
            coordinator.async_update_listeners()
        except Exception:
            _LOGGER.exception("L2.17C canonical catalog refresh failed")
        finally:
            catalog_refresh_pending = False

    @callback
    def _schedule_catalog_refresh() -> None:
        nonlocal catalog_refresh_pending
        if catalog_refresh_pending:
            return
        catalog_refresh_pending = True
        hass.async_create_task(_async_refresh_catalog_after_coordinator())

    entry.async_on_unload(coordinator.async_add_listener(_schedule_catalog_refresh))

    async_update_router()

    # L2.17C complement to the legacy whitelist|managed listener in __init__:
    # current catalog clients outside those sets are now real HA identities too.
    # Explicit HA renames on those identities are mirrored to Livebox whenever
    # the device exists in the device inventory. DHCP-only identities are still
    # renamed consistently inside HA but do not expose a fake router write.
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)
    legacy_authority = (
        coordinator.known_client_keys() | coordinator.managed_client_keys()
    )
    mac_by_device_id: dict[str, str] = {}
    mac_by_entity_id: dict[str, str] = {}
    for mac in set(get_catalog(coordinator)) - legacy_authority:
        entity_entry = get_client_tracker_entry(entity_registry, entry.entry_id, mac)
        device_entry = device_registry.async_get_device_by_identifier(
            (DOMAIN, mac), entry.entry_id
        )
        if device_entry is not None:
            mac_by_device_id[device_entry.id] = mac
        if entity_entry is not None:
            mac_by_entity_id[entity_entry.entity_id] = mac

    rename_in_progress: set[str] = set()

    async def _async_apply_catalog_rename(mac: str, value: Any) -> None:
        desired = _valid_explicit_name(value)
        if not desired or mac in rename_in_progress:
            return
        rename_in_progress.add(mac)
        try:
            entity_entry = get_client_tracker_entry(
                entity_registry, entry.entry_id, mac
            )
            device_entry = device_registry.async_get_device_by_identifier(
                (DOMAIN, mac), entry.entry_id
            )

            if (
                device_entry is not None
                and str(device_entry.name_by_user or "").strip() != desired
            ):
                device_registry.async_update_device(
                    device_entry.id, name_by_user=desired
                )
            if (
                entity_entry is not None
                and str(entity_entry.name or "").strip() != desired
            ):
                entity_registry.async_update_entity(
                    entity_entry.entity_id, name=desired
                )

            record = get_catalog_record(coordinator, mac)
            if not record or not record.get("inventory_present"):
                return

            auth = getattr(coordinator.api.devices, "_auth", None)
            post = getattr(auth, "post", None) if auth is not None else None
            if not callable(post):
                _LOGGER.warning(
                    "Cannot mirror HA rename for %s: authenticated Devices "
                    "transport unavailable",
                    mac,
                )
                return
            await post(f"Devices.Device.{mac}", "setName", {"name": desired})
            await coordinator.async_refresh()

            livebox_device = None
            for key, candidate in (
                (coordinator.data or {}).get("device_inventory", {}) or {}
            ).items():
                if coordinator.normalize_mac(key) == mac and isinstance(
                    candidate, dict
                ):
                    livebox_device = candidate
                    break
            current = preferred_livebox_name(livebox_device)
            if current != desired:
                _LOGGER.warning(
                    "L2.17C HA rename for %s was sent but webui verification "
                    "returned %r instead of %r",
                    mac,
                    current,
                    desired,
                )
        except Exception:
            _LOGGER.exception("L2.17C automatic Livebox rename failed for %s", mac)
        finally:
            rename_in_progress.discard(mac)

    async def _device_registry_name_updated(event) -> None:
        data = event.data
        if data.get("action") != "update" or "name_by_user" not in data.get(
            "changes", {}
        ):
            return
        mac = mac_by_device_id.get(data.get("device_id"))
        if not mac:
            return
        device_entry = device_registry.async_get(data.get("device_id"))
        await _async_apply_catalog_rename(
            mac, device_entry.name_by_user if device_entry else None
        )

    async def _entity_registry_name_updated(event) -> None:
        data = event.data
        if data.get("action") != "update" or "name" not in data.get("changes", {}):
            return
        entity_id = data.get("old_entity_id", data.get("entity_id"))
        mac = mac_by_entity_id.get(entity_id)
        if not mac:
            return
        current_entity = entity_registry.async_get(data.get("entity_id") or entity_id)
        await _async_apply_catalog_rename(
            mac, current_entity.name if current_entity else None
        )

    if mac_by_device_id:
        entry.async_on_unload(
            async_track_device_registry_updated_event(
                hass, tuple(mac_by_device_id), _device_registry_name_updated
            )
        )
    if mac_by_entity_id:
        entry.async_on_unload(
            async_track_entity_registry_updated_event(
                hass, tuple(mac_by_entity_id), _entity_registry_name_updated
            )
        )


@callback
def async_add_new_tracked_entities(
    hass: HomeAssistant,
    coordinator: LiveboxDataUpdateCoordinator,
    async_add_entities: AddEntitiesCallback,
    tracked: set[str],
) -> None:
    """Materialize exactly one tracker for every MAC in the canonical catalog."""
    repeater_entities = []
    client_entities = []
    repeater_keys = {
        coordinator.normalize_mac(value)
        for value in ((coordinator.data or {}).get("topology_repeaters", {}) or {})
        if coordinator.normalize_mac(value)
    }

    for mac, record in get_catalog(coordinator).items():
        normalized_mac = coordinator.normalize_mac(mac)
        if not normalized_mac or normalized_mac in tracked:
            continue
        if not isinstance(record, dict):
            continue
        device = get_catalog_device(coordinator, normalized_mac)
        livebox_initializer = (
            str(record.get("name") or "").strip()
            or preferred_livebox_name(device)
            or normalized_mac
        )
        stable_name = get_stable_client_name(
            hass, coordinator.config_entry.entry_id, normalized_mac, livebox_initializer
        )
        _LOGGER.debug("L2.17C tracker identity: %s (%s)", stable_name, normalized_mac)
        entity = LiveboxDeviceScannerEntity(
            coordinator,
            EntityDescription(
                key=f"{normalized_mac}_tracker",
                name=stable_name,
            ),
            device,
            stable_name,
            normalized_mac,
        )
        if normalized_mac in repeater_keys:
            repeater_entities.append(entity)
        else:
            client_entities.append(entity)
        tracked.add(normalized_mac)

    if repeater_entities or client_entities:
        async_add_entities(repeater_entities + client_entities)


@callback
class LiveboxDeviceScannerEntity(  # pyrefly: ignore[inconsistent-inheritance]
    LiveboxEntity, ScannerEntity
):
    """Represent a canonical Livebox client identity."""

    _attr_name = None
    # HA 2026.11 disables new scanner entities by default.
    _attr_entity_registry_enabled_default = True

    def __init__(
        self,
        coordinator: LiveboxDataUpdateCoordinator,
        description: EntityDescription,
        device: dict[str, Any],
        stable_name: str,
        normalized_mac: str,
    ) -> None:
        super().__init__(coordinator, description)
        self._device = device
        self._stable_name = stable_name
        self._device_key = normalized_mac
        self._via_device = coordinator.get_parent_device_identifier(self._device_key)
        self._old_status = datetime.today()
        self._attr_is_connected = device.get("Active", False)
        self._attr_source_type = SourceType.ROUTER
        self._attr_mac_address = normalized_mac
        self._attr_ip_address = device.get("IPAddress")

        # Critical L2.17C identity rule: the tracker registry unique_id is the MAC.
        # This matches the existing 195 registry shells and reclaims the 39 current
        # restored entities instead of creating serial/MAC duplicates.
        self._attr_unique_id = normalized_mac

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs = _copy_selected_fields(self._device, _BASE_DEVICE_ATTRIBUTE_FIELDS)
        record = get_catalog_record(self.coordinator, self._device_key) or {}
        network_type = (
            record.get("network_type")
            or self._device.get("NetworkType")
            or self.coordinator.classify_network_type(self._device)
        )
        attrs.update(
            {
                "network_type": network_type,
                "catalog_present": bool(record),
                "inventory_present": bool(record.get("inventory_present")),
                "static_home": bool(record.get("static_home")),
                "static_guest": bool(record.get("static_guest")),
                "dhcp_domain": record.get("dhcp_domain"),
                "wan_control_supported": bool(record.get("wan_control_supported")),
            }
        )

        wan_blocked, wan_reason = self.coordinator.wan_block_state(self._device)
        attrs["wan_blocked"] = wan_blocked
        if wan_reason:
            attrs["wan_block_reason"] = wan_reason

        if network_type == "wired":
            attrs.update(
                {
                    "connection": "ethernet",
                    "band": "Wired",
                    "frequency_band": "Wired",
                }
            )
        elif network_type in ("wifi", "guest_wifi") and record.get("inventory_present"):
            signal_strength = self._device.get("SignalStrength")
            frequency_band = self._device.get("OperatingFrequencyBand")
            attrs.update(
                {
                    "band": frequency_band,
                    "frequency_band": frequency_band,
                    "frenquency_band": frequency_band,
                    "signal_strength": signal_strength,
                    "signal_quality": _get_signal_quality(signal_strength),
                    "connection": (
                        "guestwifi" if network_type == "guest_wifi" else "wifi"
                    ),
                }
            )
        elif network_type == "guest_wifi":
            attrs["connection"] = "guestwifi"
        return attrs

    @property
    def icon(self) -> str:
        match self._device.get("DeviceType"):
            case "Computer" | "Desktop iOS" | "Desktop Windows" | "Desktop Linux":
                return "mdi:desktop-tower-monitor"
            case "Laptop" | "Laptop iOS" | "Laptop Windows" | "Laptop Linux":
                return "mdi:laptop"
            case "Switch4" | "Switch8" | "Switch":
                return "mdi:switch"
            case "Access Point":
                return "mdi:access-point-network"
            case "TV" | "TVKey" | "Apple TV":
                return "mdi:television"
            case "HomePlug":
                return "mdi:network"
            case "Printer":
                return "mdi:printer"
            case "Set-top Box TV UHD" | "Set-top Box":
                return "mdi:dlna"
            case "Mobile iOS" | "Mobile" | "Mobile Android":
                return "mdi:cellphone"
            case "Tablet iOS" | "Tablet" | "Tablet Android" | "Tablet Windows":
                return "mdi:tablet"
            case "Game Console":
                return "mdi:gamepad-square"
            case "Homepoint":
                return "mdi:home-automation"
            case "Nas":
                return "mdi:nas"
            case _:
                return "mdi:devices"

    @property
    def is_connected(self) -> bool:
        timeout_tracking = self.coordinator.config_entry.options.get(
            CONF_TRACKING_TIMEOUT, DEFAULT_TRACKING_TIMEOUT
        )
        status = self._device.get("Active", False) is True
        if status:
            self._old_status = datetime.today() + timedelta(seconds=timeout_tracking)
        if not status and self._old_status > datetime.today():
            _LOGGER.debug("%s will be disconnected at %s", self.name, self._old_status)
            return True
        return status

    @property
    def device_info(self) -> DeviceInfo | None:  # pyrefly: ignore
        return DeviceInfo(
            name=self._stable_name,
            identifiers={(DOMAIN, self._device_key)},
            via_device=self._via_device,
        )

    @callback
    def _handle_coordinator_update(self) -> None:
        self._device = get_catalog_device(self.coordinator, self._device_key)
        self._attr_ip_address = self._device.get("IPAddress")
        via_device = self.coordinator.get_parent_device_identifier(self._device_key)
        if via_device != self._via_device and self.device_entry is not None:
            self._via_device = via_device
            self.device_entry = dr.async_get(self.hass).async_get_or_create(
                config_entry_id=self.coordinator.config_entry.entry_id,
                name=self._stable_name,
                identifiers={(DOMAIN, self._device_key)},
                via_device=via_device,
            )
        else:
            self._via_device = via_device
        self.async_write_ha_state()
