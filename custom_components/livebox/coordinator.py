"""Coordinator for Livebox."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from aiosysbus import AIOSysbus
from aiosysbus.exceptions import (
    AiosysbusException,
    AuthenticationFailed,
    HttpRequestFailed,
    InsufficientPermissionsError,
    RetrieveFailed,
    TimeoutExceededError,
    UnexpectedResponse,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util.dt import DEFAULT_TIME_ZONE, UTC

from .const import (
    CONF_DEVICE_TRACKER_CREATION,
    CONF_DISPLAY_DEVICES,
    CONF_KNOWN_CLIENTS,
    CONF_LAN_TRACKING,
    CONF_MANAGED_CLIENTS,
    CONF_USE_TLS,
    CONF_VERIFY_TLS,
    CONF_WAN_ACCESS_SWITCH_CREATION,
    CONF_WIFI_TRACKING,
    DEFAULT_DEVICE_TRACKER_CREATION,
    DEFAULT_DISPLAY_DEVICES,
    DEFAULT_LAN_TRACKING,
    DEFAULT_WAN_ACCESS_SWITCH_CREATION,
    DEFAULT_WIFI_TRACKING,
    DOMAIN,
    ENTITY_CREATION_DISABLED,
    ENTITY_CREATION_KNOWN_ONLY,
)
from .helpers import find_item

_LOGGER = logging.getLogger(__name__)
SCAN_INTERVAL = timedelta(minutes=1)
LOGOUT_TIMEOUT = 10
TOPOLOGY_SCAN_INTERVAL = timedelta(minutes=15)
TOPOLOGY_BUILD_TIMEOUT = 30


class LiveboxDataUpdateCoordinator(DataUpdateCoordinator):
    """Define an object to fetch data."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
    ) -> None:
        """Class to manage fetching data API."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=SCAN_INTERVAL,
        )
        self.config_entry: Any = config_entry
        self.api: Any

        self.unique_id: str | None = None
        self.model: int | float | None = None
        self._topology_cache: tuple[dict[str, str], dict[str, str]] = ({}, {})
        self._topology_cache_at: datetime | None = None

    async def _async_setup(self) -> None:
        """Coordinator setup."""
        self._http_session = async_create_clientsession(self.hass, auto_cleanup=False)
        self.api = AIOSysbus(
            username=self.config_entry.data[CONF_USERNAME],
            password=self.config_entry.data[CONF_PASSWORD],
            session=self._http_session,
            host=self.config_entry.data[CONF_HOST],
            port=self.config_entry.data[CONF_PORT],
            use_tls=self.config_entry.data.get(CONF_USE_TLS, False),
            verify_tls=self.config_entry.data.get(CONF_VERIFY_TLS, True),
        )

    async def async_logout(self) -> None:
        """Release the router session and detach this entry's HTTP session."""
        if not hasattr(self, "_http_session") or self._http_session.closed:
            return
        try:
            if hasattr(self, "api"):
                async with asyncio.timeout(LOGOUT_TIMEOUT):
                    await self.api.async_logout()
        except (AiosysbusException, TimeoutError) as error:
            _LOGGER.debug("Failed to release the Livebox session: %s", error)
        finally:
            self._http_session.detach()

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data."""
        try:
            # Mandatory information
            infos = await self.async_get_infos()
            serial = infos.get("SerialNumber")
            product_class = infos.get("ProductClass")
            if not serial or not product_class:
                raise UpdateFailed(
                    "Livebox returned incomplete device info "
                    f"(SerialNumber={serial!r}, ProductClass={product_class!r})"
                )
            self.unique_id = serial
            match product_class:
                case "Livebox 3":
                    self.model = 3
                case "Livebox 4":
                    self.model = 4
                case "Livebox Fibre":
                    self.model = 5
                case "Livebox 6":
                    self.model = 6
                case "Livebox 7":
                    self.model = 7
                case "Livebox W7":
                    self.model = 7.1
                case "SMBSLBFIBRA":
                    self.model = 5656  # Sagemcom f@st 5656
                case "Livebox Nautilus":
                    self.model = 7.2
                case "Funbox6":
                    self.model = 6.1
            # Optionals
            wifi_tracking = self.config_entry.options.get(
                CONF_WIFI_TRACKING, DEFAULT_WIFI_TRACKING
            )
            lan_tracking = self.config_entry.options.get(
                CONF_LAN_TRACKING, DEFAULT_LAN_TRACKING
            )
            topology_via_device, topology_repeaters = await self.async_get_topology()
            devices, device_counters = await self.async_get_devices(
                lan_tracking, wifi_tracking, set(topology_repeaters)
            )
            # HA-LOGS LIVEBOX L2.4: read the router's complete remembered
            # inventory separately from the Active-only tracking set. This data
            # never drives online counts, entity creation, or WAN schedule calls.
            device_inventory = await self.async_get_device_inventory()
            # HA-LOGS LIVEBOX L2.5: DHCP static reservations are the canonical
            # validated main network on this installation. They are read
            # separately from both Active clients and the router memory list.
            dhcp_static_leases = await self.async_get_dhcp_static_leases()

            # HA-LOGS LIVEBOX L1: classify from Livebox semantics, not ETH0 alone.
            dhcp_pools = await self._async_get_dhcp_pools()
            dhcp_leases = await self.async_get_dhcp_leases(pools=dhcp_pools)
            guest_dhcp_leases = await self.async_get_dhcp_leases(
                "guest", pools=dhcp_pools
            )
            guest_macs = {
                self.normalize_mac(lease.get("Mac Address"))
                for lease in guest_dhcp_leases
                if lease.get("Mac Address")
            }
            for device in devices.values():
                device["NetworkType"] = self.classify_network_type(device, guest_macs)
            for device in device_inventory.values():
                device["NetworkType"] = self.classify_network_type(device, guest_macs)
            device_counters = self.count_network_types(devices)
            client_summary = self.build_client_summary(devices)
            inventory_summary = self.build_inventory_summary(device_inventory, devices)
            dhcp_static_summary = self.build_dhcp_static_summary(
                dhcp_static_leases, device_inventory, devices
            )
            callers, cmissed = await self.async_get_callers()

            data = {
                "cmissed": cmissed,
                "callers": callers,
                "devices": devices,
                "device_inventory": device_inventory,
                "client_summary": client_summary,
                "inventory_summary": inventory_summary,
                "dhcp_static_leases": dhcp_static_leases,
                "dhcp_static_summary": dhcp_static_summary,
                "dsl_status": await self.async_get_dsl_status(),
                "infos": infos,
                "nmc": await self.async_get_nmc(),
                "wan_status": await self.async_get_wan_status(),
                "wifi": await self.async_is_wifi(),
                "guest_wifi": await self.async_is_guest_wifi(),
                "count_wired_devices": device_counters["wired"],
                "count_wireless_devices": device_counters["wireless"],
                # HA-LOGS LIVEBOX L2.17C-PERF: keep the legacy key for
                # compatibility, but stop polling Scheduler once per active client.
                # WAN block state now comes from Devices.WANAccess/tags, while an
                # exact Schedule read is still performed on demand by WAN actions.
                "devices_wan_access": {},
                "ddns": await self.async_get_ddns(),
                "wifi_stats": await self.async_get_wifi_stats(),
                "fiber_status": await self.async_get_fiber_status(),
                "fiber_stats": await self.async_get_fiber_stats(),
                "remote_access": await self.async_is_remote_access(),
                "topology_via_device": topology_via_device,
                "topology_repeaters": topology_repeaters,
                "lan": await self.async_get_lan(devices),
                "upnp": await self.async_get_port_forwarding(),
                "dhcp_leases": dhcp_leases,
                "guest_dhcp_leases": guest_dhcp_leases,
                "stats": await self.async_get_results(),
            }
            previous_devices = self.data.get("devices", {}) if self.data else {}
            if self.data is not None and devices.keys() - previous_devices.keys():
                # Dispatch after the coordinator has published the complete snapshot.
                self.hass.loop.call_soon(self._async_notify_new_devices)
            return data
        except AuthenticationFailed as error:
            raise ConfigEntryAuthFailed(
                "Livebox rejected the configured credentials"
            ) from error
        except AiosysbusException as error:
            if type(error) is HttpRequestFailed or isinstance(
                error, TimeoutExceededError
            ):
                # aiosysbus opens a new context on the next request.
                self.api._auth._clear_session()
            _LOGGER.error("Error while fetch data information: %s", error)
            raise UpdateFailed(error) from error

    async def async_get_infos(self) -> dict[str, Any]:
        """Get router infos."""
        return (await self.api.deviceinfo.async_get_deviceinfo()).get("status", {})

    async def async_get_devices(
        self,
        lan_tracking: bool = False,
        wifi_tracking: bool = True,
        repeater_keys: set[str] | None = None,
    ) -> tuple[dict[str, Any], dict[str, int]]:
        """Get all devices."""
        devices_tracker = {}
        device_counters = {"wireless": 0, "wired": 0}
        mode = self.config_entry.options.get(
            CONF_DISPLAY_DEVICES, DEFAULT_DISPLAY_DEVICES
        )
        if mode == "All":
            parameters = {
                "expression": {
                    "wifi": 'wifi && (edev || hnid) and .PhysAddress!=""',
                    "eth": 'eth && (edev || hnid) and .PhysAddress!=""',
                }
            }
        else:
            parameters = {
                "expression": {
                    "wifi": (
                        '.Active==true && wifi && (edev || hnid) and .PhysAddress!=""'
                    ),
                    "eth": (
                        '.Active==true && eth && (edev || hnid) and .PhysAddress!=""'
                    ),
                }
            }
        devices = (
            await self._make_request(self.api.devices.async_get_devices, parameters)
        ).get("status", {})
        _LOGGER.debug("Fetch Devices: %s", devices)
        if wifi_tracking:
            device_counters["wireless"] = len(devices.get("wifi", {}))
            for device in devices.get("wifi", {}):
                if device.get("Key"):
                    tracked_device = devices_tracker.setdefault(device.get("Key"), {})
                    if isinstance(tracked_device, dict):
                        tracked_device.update(device)

        if lan_tracking:
            device_counters["wired"] = len(devices.get("eth", {}))
            for device in devices.get("eth", {}):
                if device.get("Key"):
                    tracked_device = devices_tracker.setdefault(device.get("Key"), {})
                    if isinstance(tracked_device, dict):
                        tracked_device.update(device)
        elif wifi_tracking:
            for device in devices.get("eth", {}):
                device_key = device.get("Key")
                if not isinstance(device_key, str) or device_key not in (
                    repeater_keys or set()
                ):
                    continue
                tracked_device = devices_tracker.setdefault(device_key, {})
                if isinstance(tracked_device, dict):
                    tracked_device.update(device)

        return devices_tracker, device_counters

    async def async_get_device_inventory(self) -> dict[str, Any]:
        """Get the complete client inventory remembered by the Livebox."""
        parameters = {
            "expression": {
                "wifi": 'wifi && (edev || hnid) and .PhysAddress!=""',
                "eth": 'eth && (edev || hnid) and .PhysAddress!=""',
            }
        }
        raw_devices = (
            await self._make_request(self.api.devices.async_get_devices, parameters)
        ).get("status", {})
        inventory: dict[str, Any] = {}
        for mode in ("wifi", "eth"):
            for device in raw_devices.get(mode, {}):
                if device.get("Key"):
                    inventory.setdefault(device.get("Key"), {}).update(device)
        return inventory

    async def async_get_dhcp_static_leases(self) -> list[dict[str, Any]]:
        """Return configured DHCP static reservations, normalized by MAC."""
        response = await self._make_request(self.api.dhcp.async_get_dhcp_staticleases)
        payload: Any = response.get("status")
        if payload is None:
            payload = response.get("data", response)

        reservations: dict[str, dict[str, Any]] = {}

        def compact_key(value: Any) -> str:
            return "".join(char for char in str(value).lower() if char.isalnum())

        def first_value(item: dict[str, Any], candidates: set[str]) -> Any:
            for key, value in item.items():
                if compact_key(key) in candidates and value not in (None, ""):
                    return value
            return None

        def walk(node: Any) -> None:
            if isinstance(node, dict):
                mac_raw = first_value(
                    node, {"macaddress", "macaddr", "mac", "physaddress"}
                )
                ip_raw = first_value(node, {"ipaddress", "ipaddr", "ipv4address", "ip"})
                mac = self.normalize_mac(mac_raw)
                if mac and ip_raw:
                    name_raw = first_value(
                        node, {"friendlyname", "hostname", "devicename", "name"}
                    )
                    enabled_raw = first_value(node, {"enable", "enabled"})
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

    @staticmethod
    def normalize_mac(value: Any) -> str:
        if value is None:
            return ""
        return str(value).strip().replace("-", ":").upper()

    @classmethod
    def classify_network_type(
        cls, device: dict[str, Any], guest_macs: set[str] | None = None
    ) -> str:
        """Classify as wired, wifi, guest_wifi or unknown; Tags outrank ETH0."""
        mac = cls.normalize_mac(device.get("Key") or device.get("PhysAddress"))
        interface_name = str(device.get("InterfaceName") or "").lower()
        raw_tags = device.get("Tags", "")
        if isinstance(raw_tags, str):
            tags = {item.lower() for item in raw_tags.replace(",", " ").split()}
        elif isinstance(raw_tags, (list, tuple, set)):
            tags = {str(item).lower() for item in raw_tags}
        else:
            tags = set()
        if (
            (mac and guest_macs and mac in guest_macs)
            or "guest" in tags
            or "guest" in interface_name
        ):
            return "guest_wifi"
        if (
            "wifi" in tags
            or interface_name.startswith(("vap", "wlan", "wl"))
            or bool(device.get("OperatingFrequencyBand"))
        ):
            return "wifi"
        if "eth" in tags or interface_name.startswith("eth"):
            return "wired"
        return "unknown"

    @staticmethod
    def is_locally_administered_mac(value: Any) -> bool:
        try:
            first_octet = int(str(value).replace("-", ":").split(":")[0], 16)
        except (TypeError, ValueError, IndexError):
            return False
        return bool(first_octet & 0x02)

    @staticmethod
    def wan_block_state(device: dict[str, Any] | None) -> tuple[bool, str]:
        if not isinstance(device, dict):
            return False, ""
        wan = device.get("WANAccess", {}) or {}
        raw_reason = wan.get("BlockedReasons") if isinstance(wan, dict) else ""
        if isinstance(raw_reason, (list, tuple, set)):
            reason = ",".join(
                str(value).strip() for value in raw_reason if str(value).strip()
            )
        else:
            reason = str(raw_reason or "").strip()
        raw_tags = device.get("Tags", "")
        if isinstance(raw_tags, str):
            tags = {item.casefold() for item in raw_tags.replace(",", " ").split()}
        elif isinstance(raw_tags, (list, tuple, set)):
            tags = {str(item).casefold() for item in raw_tags}
        else:
            tags = set()
        blocked = bool(reason) or "wan-blocked" in tags
        if blocked and not reason and "wan-blocked" in tags:
            reason = "TimeOfDay"
        return blocked, reason

    @classmethod
    def wan_block_fields(cls, device: dict[str, Any] | None) -> dict[str, Any]:
        blocked, reason = cls.wan_block_state(device)
        return {"wan_blocked": blocked, "wan_block_reason": reason or None}

    def known_client_keys(self) -> set[str]:
        raw = self.config_entry.options.get(CONF_KNOWN_CLIENTS, "")
        if isinstance(raw, str):
            values = raw.replace("\n", ",").replace(";", ",").split(",")
        elif isinstance(raw, (list, tuple, set)):
            values = list(raw)
        else:
            values = []
        return {
            normalized for value in values if (normalized := self.normalize_mac(value))
        }

    def managed_client_keys(self) -> set[str]:
        raw = self.config_entry.options.get(CONF_MANAGED_CLIENTS, "")
        if isinstance(raw, str):
            values = raw.replace("\n", ",").replace(";", ",").split(",")
        elif isinstance(raw, (list, tuple, set)):
            values = list(raw)
        else:
            values = []
        return {
            normalized for value in values if (normalized := self.normalize_mac(value))
        }

    def should_create_client_entity(self, device_key: str, option_key: str) -> bool:
        if option_key == CONF_DEVICE_TRACKER_CREATION:
            default_mode = DEFAULT_DEVICE_TRACKER_CREATION
        elif option_key == CONF_WAN_ACCESS_SWITCH_CREATION:
            default_mode = DEFAULT_WAN_ACCESS_SWITCH_CREATION
        else:
            default_mode = "all"
        mode = self.config_entry.options.get(option_key, default_mode)
        if mode == ENTITY_CREATION_DISABLED:
            return False
        if mode == ENTITY_CREATION_KNOWN_ONLY:
            normalized = self.normalize_mac(device_key)
            return (
                normalized in self.known_client_keys()
                or normalized in self.managed_client_keys()
            )
        return True

    def count_network_types(self, devices: dict[str, dict[str, Any]]) -> dict[str, int]:
        counts = {"wireless": 0, "wired": 0}
        for device in devices.values():
            network_type = device.get("NetworkType", "unknown")
            if network_type in ("wifi", "guest_wifi"):
                counts["wireless"] += 1
            elif network_type == "wired":
                counts["wired"] += 1
        return counts

    def build_client_summary(
        self, devices: dict[str, dict[str, Any]]
    ) -> dict[str, Any]:
        known = self.known_client_keys()
        counts = {
            "online": len(devices),
            "wifi": 0,
            "ethernet": 0,
            "guest": 0,
            "known": 0,
            "unknown": 0,
        }
        unknown_clients: list[dict[str, Any]] = []
        guest_clients: list[dict[str, Any]] = []
        for key, device in devices.items():
            network_type = device.get("NetworkType", "unknown")
            normalized = self.normalize_mac(key)
            is_known = normalized in known
            client = {
                "name": device.get("Name") or "Unknown",
                "mac": normalized or key,
                "ip": device.get("IPAddress"),
                "network_type": network_type,
                "private_mac": self.is_locally_administered_mac(key),
                "known": is_known,
                **self.wan_block_fields(device),
            }
            if network_type == "wifi":
                counts["wifi"] += 1
            elif network_type == "guest_wifi":
                counts["wifi"] += 1
                counts["guest"] += 1
                if len(guest_clients) < 25:
                    guest_clients.append(client)
            elif network_type == "wired":
                counts["ethernet"] += 1
            if is_known:
                counts["known"] += 1
            else:
                counts["unknown"] += 1
                if len(unknown_clients) < 25:
                    unknown_clients.append(client)
        return {
            **counts,
            "unknown_clients": unknown_clients,
            "guest_clients": guest_clients,
        }

    def build_inventory_summary(
        self,
        inventory: dict[str, dict[str, Any]],
        active_devices: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        known = self.known_client_keys()
        active_macs = {
            normalized
            for key in active_devices
            if (normalized := self.normalize_mac(key))
        }
        inventory_macs: set[str] = set()
        unwhitelisted_clients: list[dict[str, Any]] = []
        for key, device in inventory.items():
            normalized = self.normalize_mac(key)
            if not normalized:
                continue
            inventory_macs.add(normalized)
            if normalized in known:
                continue
            unwhitelisted_clients.append(
                {
                    "name": device.get("Name") or "Unknown",
                    "mac": normalized,
                    "active": normalized in active_macs or device.get("Active") is True,
                    "network_type": device.get("NetworkType", "unknown"),
                    "private_mac": self.is_locally_administered_mac(normalized),
                    **self.wan_block_fields(device),
                }
            )
        unwhitelisted_clients.sort(
            key=lambda item: (
                not item["active"],
                str(item["name"]).casefold(),
                item["mac"],
            )
        )
        return {
            "total": len(inventory_macs),
            "macs": sorted(inventory_macs),
            "unwhitelisted": len(unwhitelisted_clients),
            "unwhitelisted_clients": unwhitelisted_clients,
        }

    def build_dhcp_static_summary(
        self,
        static_leases: list[dict[str, Any]],
        inventory: dict[str, dict[str, Any]],
        active_devices: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        known = self.known_client_keys()
        active_by_mac = {
            self.normalize_mac(key): value
            for key, value in active_devices.items()
            if self.normalize_mac(key)
        }
        inventory_by_mac = {
            self.normalize_mac(key): value
            for key, value in inventory.items()
            if self.normalize_mac(key)
        }
        static_clients: list[dict[str, Any]] = []
        static_macs: set[str] = set()
        reservations: dict[str, str] = {}
        generic_names = {"", "équipement", "equipement", "unknown", "no name"}
        for lease in static_leases:
            mac = self.normalize_mac(lease.get("mac"))
            if not mac:
                continue
            static_macs.add(mac)
            reservations[mac] = str(lease.get("ip") or "")
            source = active_by_mac.get(mac) or inventory_by_mac.get(mac) or {}
            configured_name = str(lease.get("name") or "").strip()
            source_name = str(source.get("Name") or "").strip()
            display_name = configured_name
            if display_name.casefold() in generic_names and source_name:
                display_name = source_name
            if not display_name:
                display_name = source_name or "Équipement"
            static_clients.append(
                {
                    "name": display_name,
                    "mac": mac,
                    "ip": reservations[mac],
                    "active": mac in active_by_mac,
                    "network_type": source.get("NetworkType", "unknown"),
                    "known": mac in known,
                    "enabled": lease.get("enabled"),
                    **self.wan_block_fields(source),
                }
            )
        static_clients.sort(
            key=lambda item: (
                not item["active"],
                str(item["name"]).casefold(),
                item["mac"],
            )
        )
        static_only_clients = [item for item in static_clients if not item["known"]]
        whitelist_only_clients: list[dict[str, Any]] = []
        for mac in sorted(known - static_macs):
            source = active_by_mac.get(mac) or inventory_by_mac.get(mac) or {}
            whitelist_only_clients.append(
                {
                    "name": source.get("Name") or mac,
                    "mac": mac,
                    "active": mac in active_by_mac,
                    "network_type": source.get("NetworkType", "unknown"),
                    **self.wan_block_fields(source),
                }
            )
        memory_outside_static_clients: list[dict[str, Any]] = []
        for mac, device in inventory_by_mac.items():
            if mac in static_macs:
                continue
            memory_outside_static_clients.append(
                {
                    "name": device.get("Name") or "Unknown",
                    "mac": mac,
                    "active": mac in active_by_mac or device.get("Active") is True,
                    "network_type": device.get("NetworkType", "unknown"),
                    "private_mac": self.is_locally_administered_mac(mac),
                    "known": mac in known,
                    **self.wan_block_fields(device),
                }
            )
        memory_outside_static_clients.sort(
            key=lambda item: (
                not item["active"],
                str(item["name"]).casefold(),
                item["mac"],
            )
        )
        return {
            "total": len(static_macs),
            "macs": sorted(static_macs),
            "reservations": reservations,
            "aligned": len(static_macs & known),
            "static_only": len(static_only_clients),
            "static_only_clients": static_only_clients,
            "whitelist_only": len(whitelist_only_clients),
            "whitelist_only_clients": whitelist_only_clients,
            "memory_outside_static": len(memory_outside_static_clients),
            "memory_outside_static_clients": memory_outside_static_clients,
        }

    async def async_get_topology(self) -> tuple[dict[str, str], dict[str, str]]:
        """Refresh the repeater map periodically, retaining it after a failed build."""
        now = datetime.now(tz=UTC)
        if (
            self._topology_cache_at is not None
            and now - self._topology_cache_at < TOPOLOGY_SCAN_INTERVAL
        ):
            return self._topology_cache
        # LastUpdate only changes after a build and cannot reveal a roaming client.
        self._topology_cache_at = now
        topo_status = (
            await self._make_request(self.api.topologydiagnostics.async_get_topodiags)
        ).get("status", {})
        if not isinstance(topo_status, dict):
            return self._topology_cache
        data = (
            await self._make_request(
                self.api.topologydiagnostics.async_set_topodiags_build,
                {
                    "Timeout": TOPOLOGY_BUILD_TIMEOUT,
                    "LLTDIcon": False,
                    "SendXmlFile": False,
                },
            )
        ).get("status", [])
        if not data or not isinstance(data, list) or not isinstance(data[0], dict):
            return self._topology_cache
        topology_via_device: dict[str, str] = {}
        topology_repeaters: dict[str, str] = {}

        def _is_repeater(node: dict[str, Any]) -> bool:
            ssw = node.get("SSW", {})
            return isinstance(ssw, dict) and ssw.get("CurrentMode") == "Slave"

        def _walk(node: dict[str, Any], repeater_key: str | None = None) -> None:
            key = node.get("Key")
            current_repeater = repeater_key
            if isinstance(key, str) and _is_repeater(node):
                current_repeater = key
                topology_repeaters[key] = node.get("Name", key)
            elif repeater_key and isinstance(key, str) and node.get("PhysAddress"):
                topology_via_device[key] = repeater_key
            for child in node.get("Children", []) or []:
                if isinstance(child, dict):
                    _walk(child, current_repeater)

        _walk(data[0])
        self._topology_cache = (topology_via_device, topology_repeaters)
        return self._topology_cache

    def get_parent_device_identifier(self, device_key: str | None) -> tuple[str, str]:
        unique_id = self.unique_id or DOMAIN
        data = self.data or {}
        if isinstance(device_key, str):
            parent_key = data.get("topology_via_device", {}).get(device_key)
            if isinstance(parent_key, str):
                return (DOMAIN, parent_key)
        return (DOMAIN, unique_id)

    def get_repeater_name(self, device_key: str | None) -> str | None:
        data = self.data or {}
        if not isinstance(device_key, str):
            return None
        parent_key = data.get("topology_via_device", {}).get(device_key)
        if not isinstance(parent_key, str):
            return None
        return data.get("topology_repeaters", {}).get(parent_key)

    async def async_get_callers(
        self,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        callers = []
        cmisseds = []
        calls = (
            await self._make_request(self.api.voiceservice.async_get_calllist)
        ).get("status")
        if not isinstance(calls, list):
            return callers, cmisseds
        for call in calls:
            if not isinstance(call, dict):
                continue
            start_time = call.get("startTime")
            if not start_time:
                continue
            try:
                utc_dt = datetime.strptime(start_time, "%Y-%m-%dT%H:%M:%SZ")
            except (ValueError, TypeError):
                _LOGGER.debug("Skipping call with unparsable startTime: %s", start_time)
                continue
            local_dt = utc_dt.replace(tzinfo=UTC).astimezone(tz=DEFAULT_TIME_ZONE)
            caller = {
                "phone_number": call.get("remoteNumber"),
                "date": str(local_dt),
                "status": call.get("callType"),
                "duration": call.get("duration"),
                "id": call.get("callId"),
                "origin": call.get("callOrigin"),
            }
            callers.append(caller)
            if call.get("callType") == "missed":
                cmisseds.append(caller)
        return callers, cmisseds

    async def async_get_dsl_status(self) -> dict[str, Any]:
        parameters = {"mibs": "dsl", "flag": "", "traverse": "down"}
        dsl0 = (
            await self._make_request(self.api.nemo.async_get_MIBs, "data", parameters)
        ).get("status", {})
        return find_item(dsl0, "dsl.dsl0", {})

    async def async_get_fiber_status(self):
        if self.model in [4, 3]:
            return {}
        if self.model == 5656:
            optical = (
                await self._make_request(self.api.sgcomci.async_get_optical)
            ).get("status") or {}
            readings = {
                "SignalTxPower": ("PowerTx", 1000),
                "SignalRxPower": ("PowerRx", 1000),
                "Temperature": ("Temperature", 1),
                "Voltage": ("Vcc", 1),
                "Bias": ("BiasCurrent", 1),
            }
            result = {}
            for key, (source, scale) in readings.items():
                try:
                    result[key] = float(optical.get(source)) * scale
                except (TypeError, ValueError):
                    continue
            return result
        parameters = {"mibs": "gpon"}
        veip0 = (
            await self._make_request(self.api.nemo.async_get_MIBs, "veip0", parameters)
        ).get("status", {})
        fiber_status = dict(find_item(veip0, "gpon.veip0", {}))
        # GPON reports 100 µV units. Convert only the GPON reading, not Sagemcom Vcc.
        if isinstance(voltage := fiber_status.get("Voltage"), (int, float)):
            fiber_status["Voltage"] = round(voltage / 10000, 4)
        return fiber_status

    async def async_get_lan(self, lan_devices):
        self_devices = (
            await self._make_request(
                self.api.devices.async_get_devices,
                {"expression": {"wifi": "vap && lan", "eth": "eth && lan"}},
            )
        ).get("status", {})
        wlanvap_data = (
            await self._make_request(
                self.api.nemo.async_get_MIBs, "lan", {"mibs": "wlanvap"}
            )
        ).get("status", {})
        devices = []
        for mode, items in self_devices.items():
            for item in items:
                if mode == "wifi":
                    intf = item.get("Name", "Unknown")
                    band = item.get("OperatingFrequencyBand", intf)
                    ess_identifier = item.get("EssIdentifier", "guest").lower()
                    wlanvap = wlanvap_data.get(intf, {})
                    devices.append(
                        {
                            "name": f"{band} ({ess_identifier})",
                            "status": item.get("Active"),
                            "type": "Wireless",
                            "extra_attributes": {
                                "last_change": item.get("LastChanged"),
                                "channel": item.get("Channel"),
                                "ssid": item.get("SSID"),
                                "associated_devices": wlanvap.get("AssociatedDevice"),
                            },
                        }
                    )
                if mode == "eth":
                    devices.append(
                        {
                            "name": item.get("Name", "Unknown"),
                            "status": item.get("Active"),
                            "type": "Ethernet",
                            "extra_attributes": {
                                "current_bitrate": item.get("CurrentBitRate"),
                                "last_change": item.get("LastChanged"),
                                "port_state": item.get("PortState"),
                            },
                        }
                    )
        return devices

    async def async_get_wifi_stats(self) -> bool:
        return (await self._make_request(self.api.nmc.async_get_wifi_stats)).get(
            "data", {}
        )

    async def async_get_fiber_stats(self) -> bool:
        if self.model == 4:
            intf = "eth0"
        elif self.model == 3:
            intf = "bridge_vmulti"
        elif self.model == 5656:
            intf = "bridge"
        else:
            intf = "veip0"
        return (
            await self._make_request(self.api.nemo.async_get_net_dev_stats, intf)
        ).get("status", {})

    async def async_get_wan_status(self) -> dict[str, Any]:
        return (await self._make_request(self.api.nmc.async_get_wan_status)).get(
            "data", {}
        )

    async def async_get_nmc(self) -> dict[str, Any]:
        return (await self._make_request(self.api.nmc.async_get)).get("status", {})

    async def async_is_wifi(self) -> bool:
        wifi = (await self._make_request(self.api.nmc.async_get_wifi)).get("status", {})
        return wifi.get("Enable") is True

    async def async_is_guest_wifi(self) -> bool:
        guest_wifi = (await self._make_request(self.api.nmc.async_get_guest_wifi)).get(
            "status", {}
        )
        return guest_wifi.get("Enable") is True

    async def async_get_ddns(self) -> list[Any]:
        ddns = (await self._make_request(self.api.dyndns.async_get_hosts)).get(
            "status", {}
        )
        return ddns if isinstance(ddns, list) else []

    async def async_get_device_schedule(self, device_key):
        parameters = {"type": "ToD", "ID": device_key}
        data = (
            await self._make_request(self.api.schedule.async_get_schedule, parameters)
        ).get("data", {})
        return data.get("scheduleInfo", {})

    async def async_is_remote_access(self) -> bool:
        ra = (await self._make_request(self.api.remoteaccess.async_get)).get(
            "status", {}
        )
        return ra.get("Enable", False) is True

    def _async_notify_new_devices(self) -> None:
        """Notify platforms after a new client appears in the published snapshot."""
        async_dispatcher_send(self.hass, self.signal_device_new)
        async_dispatcher_send(self.hass, self.signal_wan_access_new)

    async def async_get_port_forwarding(self) -> list[dict[str, Any]]:
        port_forwarding = (
            await self._make_request(self.api.firewall.async_get_port_forwarding)
        ).get("status", {})
        ports = []
        for port in port_forwarding.values():
            if not port.get("Enable"):
                continue
            ports.append(
                {
                    "id": port.get("Id"),
                    "WAN Ip": port.get("DestinationIPAddress"),
                    "WAN Port": port.get("ExternalPort"),
                    "Port": port.get("InternalPort"),
                }
            )
        return ports

    async def _async_get_dhcp_pools(self) -> dict[str, Any]:
        """Read DHCP configuration once for both Home and Guest lease queries."""
        if self.model == 5656:
            return {}
        return (await self._make_request(self.api.dhcp.async_get_dhcp_pool)).get(
            "status"
        ) or {}

    async def async_get_dhcp_leases(
        self, domain: str = "default", *, pools: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        if pools is None:
            pools = await self._async_get_dhcp_pools()
        if pools.get(domain, {}).get("Enable", False) is False:
            return []
        data = (
            await self._make_request(self.api.dhcp.async_get_dhcp_leases, None, domain)
        ).get("status", {})
        return [
            {
                "IP Address": item.get("IPAddress"),
                "Mac Address": item.get("MACAddress"),
                "Name": item.get("FriendlyName", "No name"),
                "Time (s)": item.get("LeaseTime"),
                "Enable": item.get("Active"),
                "Reserved": item.get("Reserved"),
            }
            for item in data.get(domain, {}).values()
        ]

    async def async_get_results(self) -> dict[str, Any]:
        results = {}
        data = (await self._make_request(self.api.homelan.async_get_interface)).get(
            "status", {}
        )
        interfaces = {
            item["FriendlyName"]: item
            for item in data.values()
            if "Name" in item and "FriendlyName" in item and "vlan" not in item["Name"]
        }
        data = (
            await self._make_request(
                self.api.homelan.async_get_results,
                {"InterfaceName": list(interfaces.keys()), "NumberOfReadings": 1},
            )
        ).get("status", {})
        for key, item in interfaces.items():
            traffic = data.get(key, {}).get("Traffic", [])
            stats = traffic[0] if traffic else {}
            # HomeLan returns bit counts over a 30-second window.
            bits_to_mbit_per_second = 1 / 30 / 1_000_000
            results.update(
                {
                    item["Name"]: {
                        "friendly_name": key,
                        "alias": item.get("alias"),
                        "rate_rx": round(
                            stats.get("Rx_Counter", 0) * bits_to_mbit_per_second, 2
                        ),
                        "rate_tx": round(
                            stats.get("Tx_Counter", 0) * bits_to_mbit_per_second, 2
                        ),
                    }
                }
            )
        return results

    async def _make_request(
        self, func: Callable[..., Any], *args: Any
    ) -> dict[str, Any]:
        try:
            return await func(*args)
        except (
            RetrieveFailed,
            InsufficientPermissionsError,
            UnexpectedResponse,
        ) as error:
            _LOGGER.debug(
                "Optional Livebox request %s failed: %s", func.__name__, error
            )
        except (AuthenticationFailed, HttpRequestFailed, TimeoutExceededError):
            raise
        except AiosysbusException as error:
            _LOGGER.error("Error while execute: %s (%s)", func.__name__, error)
        return {}

    @property
    def signal_device_new(self) -> str:
        return f"{DOMAIN}-{self.unique_id}-device-new"

    @property
    def signal_wan_access_new(self) -> str:
        return f"{DOMAIN}-{self.unique_id}-wan-accessnew"


# HA-LOGS LIVEBOX L2.17B — autonomous Internet control metadata enabled.
