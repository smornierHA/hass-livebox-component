"""Diagnostics support for Livebox."""

from __future__ import annotations

import logging
import re
from ipaddress import ip_address
from time import time
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import CONF_KNOWN_CLIENTS, CONF_MANAGED_CLIENTS

TO_REDACT = {
    CONF_KNOWN_CLIENTS,
    CONF_MANAGED_CLIENTS,
    "2.4GHz-Guest_SSID",
    "2.4GHz-Private_SSID",
    "5GHz-Guest_SSID",
    "5GHz-Private_SSID",
    "accessURL",
    "address",
    "Address",
    "alias",
    "api_key",
    "AuthenticationInformation",
    "BaseMAC",
    "BSSID",
    "callDestination",
    "callOrigin",
    "city",
    "ClientID",
    "CommonName",
    "ConnectionIPv4Address",
    "ConnectionIPv6Address",
    "ControlURL",
    "country",
    "date",
    "dateOfBirth",
    "DestinationIPAddress",
    "DestinationMACAddress",
    "DHCPMaxAddress",
    "DHCPMinAddress",
    "DHCPServer",
    "DHCPv4ServerMaxAddress",
    "DHCPv4ServerMinAddress",
    "DHCPv4ServerNetmask",
    "DeviceName",
    "Dst",
    "DUID",
    "email",
    "EventSubURL",
    "ExternalIPAddress",
    "firstName",
    "FirstName",
    "friendly_name",
    "friendlyname",
    "FriendlyName",
    "Gateway",
    "host",
    "hostname",
    "Id",
    "imei",
    "ip",
    "ip4_addr",
    "ip6_addr",
    "IP Address",
    "IPAddress",
    "IPRouters",
    "IPv4Address",
    "IPv6Address",
    "IPv6DelegatedPrefix",
    "Key",
    "KeyPassPhrase",
    "lastName",
    "LastName",
    "lat",
    "latitude",
    "LeasePath",
    "linux_user",
    "LLAddress",
    "LocalIPAddress",
    "lon",
    "longitude",
    "mac",
    "macs",
    "Mac Address",
    "MacAddress",
    "MACAddress",
    "MACADDRESS",
    "MACFilterAddressList",
    "MACVendor",
    "ManagementURL",
    "Master",
    "MaxAddress",
    "MinAddress",
    "MobilePhoneNumber",
    "name",
    "Name",
    "Netmask",
    "nickname",
    "Owner",
    "password",
    "Password",
    "Peer",
    "phone_number",
    "phone",
    "PhysAddress",
    "placeOfBirth",
    "PresentationURL",
    "PreSharedKey",
    "ProvisioningCode",
    "RadiusSecret",
    "RadiusServerIPAddr",
    "RemoteIPAddress",
    "RemoteGateway",
    "remoteName",
    "remoteNumber",
    "R0KHKey",
    "SAEPassphrase",
    "SCPDURL",
    "SelfPIN",
    "serial",
    "SerialNumber",
    "ServerHostName",
    "ServerURL",
    "SourceMACAddress",
    "SSID",
    "ssid",
    "Ssid",
    "startTime",
    "SSLPrivateKey",
    "SSLPrivateKeyPassword",
    "SubnetMask",
    "system_serial",
    "terminal",
    "topology_repeaters",
    "TR064ServiceURL",
    "trunkLineNumber",
    "UniqueID",
    "username",
    "Username",
    "users",
    "UUID",
    "VLANID",
    "WAN Ip",
    "WEPKey",
}

_MAC_ADDRESS = re.compile(r"[0-9a-f]{2}([:-])[0-9a-f]{2}(?:\1[0-9a-f]{2}){4}", re.I)
_LOGGER = logging.getLogger(__name__)


def _redact_network_addresses(value: Any, aliases: dict[str, str]) -> Any:
    """Protect addresses used as mapping keys while retaining relationships."""
    if isinstance(value, dict):
        return {
            _redact_network_addresses(key, aliases): _redact_network_addresses(
                item, aliases
            )
            for key, item in value.items()
        }
    if isinstance(value, (list, set, tuple)):
        return [_redact_network_addresses(item, aliases) for item in value]
    if not isinstance(value, str):
        return value

    if _MAC_ADDRESS.fullmatch(value):
        address = value.upper().replace("-", ":")
    elif ":" in value or "." in value:
        try:
            address = str(ip_address(value))
        except ValueError:
            return value
    else:
        return value

    return aliases.setdefault(address, f"**REDACTED_ADDRESS_{len(aliases) + 1}**")


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator = entry.runtime_data

    api_methods = [
        coordinator.api.async_get_permissions,
        coordinator.api.deviceinfo.async_get_deviceinfo,
        coordinator.api.voiceservice.async_get_calllist,
        (coordinator.api.nemo.async_lucky_addr_address, ["lan"]),
        (coordinator.api.nemo.async_lucky_addr_address, ["data"]),
        (coordinator.api.nemo.async_get_MIBs, ["data"]),
        (coordinator.api.nemo.async_get_MIBs, ["lan"]),
        (coordinator.api.nemo.async_get_MIBs, ["veip0"]),
        (
            coordinator.api.nemo.async_get_MIBs,
            ["lan", {"mibs": "base eth"}],
        ),
        (
            coordinator.api.nemo.async_get_MIBs,
            ["guest", {"mibs": "base wlanradio wlanvap"}],
        ),
        (
            coordinator.api.nemo.async_get_MIBs,
            ["lan", {"mibs": "base wlanradio wlanvap"}],
        ),
        (coordinator.api.nemo.async_get_net_dev_stats, ["ETH0"]),
        (coordinator.api.nemo.async_get_net_dev_stats, ["ETH1"]),
        (coordinator.api.nemo.async_get_net_dev_stats, ["ETH2"]),
        (coordinator.api.nemo.async_get_net_dev_stats, ["veip0"]),
        (coordinator.api.nemo.async_get_net_dev_stats, ["vap2g0priv"]),
        (coordinator.api.nemo.async_get_net_dev_stats, ["vap5g0priv"]),
        coordinator.api.nemo.async_get_dsl0_line_stats,
        coordinator.api.sfp.async_get,
        coordinator.api.firewall.async_get_protocol_forwarding,
        coordinator.api.firewall.async_get_port_forwarding,
        coordinator.api.upnpigd.async_get,
        coordinator.api.schedule.async_get_scheduletypes,
        coordinator.api.dhcp.async_get_dhcp_pool,
        coordinator.api.dhcp.async_get_dhcp_leases,
        (coordinator.api.dhcp.async_get_dhcp_leases, [None, "guest"]),
        coordinator.api.dhcp.async_get_dhcp_staticleases,
        # coordinator.api.dhcp.async_get_dhcp_stats,
        coordinator.api.dhcp.async_get_dhcp6_status,
        coordinator.api.dyndns.async_get_hosts,
        coordinator.api.dyndns.async_get_services,
        coordinator.api.dyndns.async_get_global_enable,
        # coordinator.api.event.async_get_events,  # take 10s
        coordinator.api.userinterface.async_get_language,
        coordinator.api.userinterface.async_get_state,
        coordinator.api.upnpigd.async_get,
        coordinator.api.homelan.async_get_interface,
        # coordinator.api.homelan.async_get_results,  # take 5s
        # coordinator.api.homelan.async_get_devices_results,  # take 13s
        coordinator.api.homelan.async_get_maxnumber_records,
        coordinator.api.homelan.async_get_reading_interval,
        coordinator.api.homelan.async_get_devices_reading_interval,
        coordinator.api.homelan.async_get_devices_status,
        coordinator.api.screen.async_get_show_wifi_password,
        coordinator.api.pnp.async_get,
        coordinator.api.iotservice.async_get_status,
        coordinator.api.time.async_get_time,
        coordinator.api.time.async_get_utctime,
        coordinator.api.time.async_get_status,
        coordinator.api.time.async_get_ntp,
        coordinator.api.time.async_get_localtime_zonename,
        coordinator.api.nmc.async_get,
        coordinator.api.nmc.async_get_wifi,
        coordinator.api.nmc.async_get_guest_wifi,
        coordinator.api.nmc.async_get_wifi_stats,
        coordinator.api.nmc.async_get_lan_ip,
        coordinator.api.nmc.async_get_wanmodelist,
        coordinator.api.nmc.async_get_wan_status,
        coordinator.api.nmc.async_get_network,
        coordinator.api.nmc.async_get_iptv_status,
        coordinator.api.nmc.async_get_iptv_config,
        coordinator.api.nmc.async_get_iptv_multi_screens,
        coordinator.api.nmc.async_autodetect,
        coordinator.api.nmc.async_get_wan_status,
        coordinator.api.nmc.async_get_remote_access,
        coordinator.api.usermanagement.async_get_users,
        coordinator.api.usermanagement.async_get_groups,
        coordinator.api.remoteaccess.async_get,
        coordinator.api.orangeremoteaccess.async_get,
        coordinator.api.speedtest.async_get_wan_results,
        coordinator.api.devices.async_get_devices,
        (
            coordinator.api.devices.async_get_devices,
            [
                {
                    "expression": {
                        "wifi": 'wifi && (edev || hnid) and .PhysAddress!=""',
                        "eth": 'eth && (edev || hnid) and .PhysAddress!=""',
                    }
                }
            ],
        ),
        (
            coordinator.api.devices.async_get_devices,
            [
                {
                    "expression": {
                        "wifi": "lan && vap && .Active==True",
                        "eth": "lan && eth && .Active==True",
                    }
                }
            ],
        ),
        coordinator.api.topologydiagnostics.async_get_topodiags,
    ]

    _LOGGER.debug("Start building diagnostics data...")
    start_time = time()
    api_raw: dict[str, Any] = {}
    for api_method in api_methods:
        call_args: list[Any] = []
        qualified_name = "unknown"
        try:
            if isinstance(api_method, tuple):
                api_method, call_args = api_method
                str_p = "_".join(str(e) for e in call_args)
                qualified_name = f"{api_method.__qualname__}::{str_p}"
            else:
                qualified_name = api_method.__qualname__

            _LOGGER.debug("Call API %s method...", qualified_name)
            result = await api_method(*call_args)
            api_raw[qualified_name] = (
                result
                if isinstance(result, (dict, list, set, float, int, str, tuple))
                or result is None
                else (
                    vars(result)
                    if hasattr(result, "__dict__")
                    else f"Can't dump {type(result)!s} data"
                )
            )
        except Exception as err:  # pylint: disable=broad-exception-caught
            api_raw[qualified_name] = f"Exception: {type(err).__name__}"
    _LOGGER.debug("Diagnostics data built in %0.1fs", time() - start_time)

    lucky_address = api_raw.get("NeMo.async_lucky_addr_address::lan", {})
    if isinstance(lucky_address, dict) and lucky_address.get("status"):
        api_raw["NeMo.async_lucky_addr_address::lan"] = {
            **lucky_address,
            "status": "**REDACTED**",
        }

    lucky_address = api_raw.get("NeMo.async_lucky_addr_address::data", {})
    if isinstance(lucky_address, dict) and lucky_address.get("status"):
        api_raw["NeMo.async_lucky_addr_address::data"] = {
            **lucky_address,
            "status": "**REDACTED**",
        }

    result = {
        "entry": {
            "data": dict(entry.data),
            "options": dict(entry.options),
        },
        "data": coordinator.data,
        "api_raw": api_raw,
    }
    return async_redact_data(_redact_network_addresses(result, {}), TO_REDACT)
