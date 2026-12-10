"""Orange Livebox."""

import asyncio
import logging
import re

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_CONFIG_ENTRY_ID, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import (
    async_track_device_registry_updated_event,
    async_track_entity_registry_updated_event,
)

from .const import (
    ATTR_CALL_ID,
    CALLID,
    CONF_KNOWN_CLIENTS,
    CONF_MANAGED_CLIENTS,
    DOMAIN,
    PLATFORMS,
)
from .coordinator import LiveboxDataUpdateCoordinator
from .helpers import get_client_tracker_entry

type LiveboxConfigEntry = ConfigEntry[LiveboxDataUpdateCoordinator]

CALLMISSED_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CALL_ID): str,
        vol.Optional(CALLID): str,
        vol.Optional(ATTR_CONFIG_ENTRY_ID): str,
    }
)
CLIENT_SCHEMA = vol.Schema({vol.Required("mac"): str, vol.Optional("name"): str})
MANAGE_CLIENT_SCHEMA = vol.Schema({vol.Required("mac"): str})
CLIENT_INTERNET_ACCESS_SCHEMA = vol.Schema(
    {
        vol.Required("mac"): str,
        vol.Required("allowed"): bool,
        vol.Optional("dry_run", default=True): bool,
    }
)
SYNC_NAME_SCHEMA = vol.Schema(
    {
        vol.Required("mac"): str,
        vol.Optional("dry_run", default=True): bool,
    }
)
SYNC_NAMES_SCHEMA = vol.Schema({vol.Optional("dry_run", default=True): bool})
REFRESH_LEASE_SCHEMA = vol.Schema(
    {
        vol.Required("mac"): str,
        vol.Optional("dry_run", default=True): bool,
    }
)
ENSURE_STATIC_LEASE_SCHEMA = vol.Schema(
    {
        vol.Required("mac"): str,
        vol.Required("ip"): str,
        vol.Optional("dry_run", default=True): bool,
    }
)
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

_LOGGER = logging.getLogger(__name__)

# Matches the legacy format: "{mac}_wan_access" where mac contains colons/hyphens.
# e.g. "AA:BB:CC:DD:EE:FF_wan_access"
_LEGACY_WAN_ACCESS_RE = re.compile(
    r"^([0-9A-Fa-f]{2}[:\-]){5}[0-9A-Fa-f]{2}_wan_access$"
)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Set up the Livebox integration."""

    async def async_remove_missed_call(call: ServiceCall) -> None:
        """Clear calls from one loaded Livebox, or all loaded Liveboxes."""
        entry_id = call.data.get(ATTR_CONFIG_ENTRY_ID)
        entries = [
            entry
            for entry in hass.config_entries.async_loaded_entries(DOMAIN)
            if entry_id is None or entry.entry_id == entry_id
        ]
        if entry_id is not None and not entries:
            raise ServiceValidationError(
                f"Livebox config entry {entry_id} is not loaded"
            )

        call_id = call.data.get(ATTR_CALL_ID, call.data.get(CALLID))
        for entry in entries:
            coordinator = entry.runtime_data
            await coordinator.api.voiceservice.async_clear_calllist({CALLID: call_id})
            await coordinator.async_refresh()

    hass.services.async_register(
        DOMAIN, "remove_call_missed", async_remove_missed_call, schema=CALLMISSED_SCHEMA
    )
    return True


def _migrate_wan_access_unique_ids(
    hass: HomeAssistant,
    entry: LiveboxConfigEntry,
    serial: str,
) -> None:
    """Migrate WAN access switch unique_ids from legacy {mac}_wan_access format.

    Prior to this fix (item 2b / issue #287), DeviceWANAccessSwitch set
    unique_id = description.key = "{mac}_wan_access" — without the serial-number
    prefix used by every other entity. This caused collisions when two Livebox
    boxes were configured.

    Migration: rename to "{serial}_{mac}_wan_access" so existing entities are
    not orphaned after the upgrade.
    """
    entity_registry = er.async_get(hass)
    migrated = 0
    for entity_entry in er.async_entries_for_config_entry(
        entity_registry, entry.entry_id
    ):
        uid = entity_entry.unique_id
        if uid and _LEGACY_WAN_ACCESS_RE.match(uid):
            new_uid = f"{serial}_{uid}"
            _LOGGER.info(
                "Migrating WAN access switch unique_id: %s → %s (issue #287)",
                uid,
                new_uid,
            )
            entity_registry.async_update_entity(
                entity_entry.entity_id, new_unique_id=new_uid
            )
            migrated += 1
    if migrated:
        _LOGGER.info(
            "Migrated %d WAN access switch unique_id(s) for entry %s",
            migrated,
            entry.entry_id,
        )


async def async_setup_entry(hass: HomeAssistant, entry: LiveboxConfigEntry) -> bool:
    """Set up Livebox as config entry."""
    coordinator = LiveboxDataUpdateCoordinator(hass, entry)
    entry.async_on_unload(coordinator.async_logout)
    await coordinator.async_config_entry_first_refresh()

    # HA-LOGS: repair legacy boolean/empty unique_id, while preserving 2.5.5 migration.
    if (
        not isinstance(entry.unique_id, str) or not entry.unique_id
    ) and coordinator.unique_id:
        hass.config_entries.async_update_entry(entry, unique_id=coordinator.unique_id)

    # 2.5.5: migrate legacy WAN access switch unique_ids (issue #287).
    if coordinator.unique_id:
        _migrate_wan_access_unique_ids(hass, entry, coordinator.unique_id)

    entry.runtime_data = coordinator

    async def async_logout_on_stop(event: Event) -> None:
        """Close the router session before Home Assistant stops."""
        await coordinator.async_logout()

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, async_logout_on_stop)
    )
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # HA-LOGS LIVEBOX L2.1 — explicit whitelist management through HA APIs.
    # Services are intentionally idempotent and never delete registry objects.
    async def async_update_known_client(call, *, authorize: bool) -> None:
        mac = LiveboxDataUpdateCoordinator.normalize_mac(call.data.get("mac"))
        parts = mac.split(":")
        if (
            len(parts) != 6
            or any(len(part) != 2 for part in parts)
            or any(
                any(char not in "0123456789ABCDEF" for char in part) for part in parts
            )
        ):
            raise vol.Invalid(f"Invalid MAC address: {call.data.get('mac')}")

        current_entry = hass.config_entries.async_get_entry(entry.entry_id)
        if current_entry is None:
            raise vol.Invalid("Livebox config entry is no longer available")

        raw = current_entry.options.get(CONF_KNOWN_CLIENTS, "")
        if isinstance(raw, str):
            values = raw.replace("\n", ",").replace(";", ",").split(",")
        elif isinstance(raw, (list, tuple, set)):
            values = list(raw)
        else:
            values = []

        known = {
            normalized
            for value in values
            if (normalized := LiveboxDataUpdateCoordinator.normalize_mac(value))
        }
        before = set(known)

        # HA-LOGS LIVEBOX L2.4: while a client is unknown, its Livebox name is
        # authoritative and may evolve. At the first authorization only, capture
        # the current Livebox identity into HA user-facing registry names. From
        # that point on L2.3 stable naming protects it from later router regressions.
        if authorize and mac not in before:
            current_coordinator = getattr(current_entry, "runtime_data", None)
            runtime_data = (
                getattr(current_coordinator, "data", {}) if current_coordinator else {}
            )
            livebox_device = None
            for source_name in ("devices", "device_inventory"):
                for key, item in runtime_data.get(source_name, {}).items():
                    if LiveboxDataUpdateCoordinator.normalize_mac(key) == mac:
                        livebox_device = item
                        break
                if livebox_device is not None:
                    break

            livebox_name = ""
            if isinstance(livebox_device, dict):
                for name_item in livebox_device.get("Names", []) or []:
                    if (
                        isinstance(name_item, dict)
                        and str(name_item.get("Source") or "").strip().casefold()
                        == "webui"
                    ):
                        livebox_name = str(name_item.get("Name") or "").strip()
                        if livebox_name:
                            break
                if not livebox_name:
                    livebox_name = str(livebox_device.get("Name") or "").strip()
            requested_name = str(call.data.get("name") or "").strip()
            candidate_name = livebox_name or requested_name

            entity_registry = er.async_get(hass)
            device_registry = dr.async_get(hass)
            entity_entry, device_entry = _client_registry_context(mac)

            explicit_name = ""
            if entity_entry and entity_entry.name:
                explicit_name = str(entity_entry.name).strip()
            elif device_entry and device_entry.name_by_user:
                explicit_name = str(device_entry.name_by_user).strip()

            frozen_name = explicit_name or candidate_name
            if frozen_name:
                if device_entry and not device_entry.name_by_user:
                    device_registry.async_update_device(
                        device_entry.id, name_by_user=frozen_name
                    )
                if entity_entry and not entity_entry.name:
                    entity_registry.async_update_entity(
                        entity_entry.entity_id, name=frozen_name
                    )

        if authorize:
            known.add(mac)
        else:
            known.discard(mac)

        if known == before:
            return

        options = dict(current_entry.options)
        options[CONF_KNOWN_CLIENTS] = ",".join(sorted(known))
        hass.config_entries.async_update_entry(current_entry, options=options)

    async def async_authorize_client(call):
        # HA-LOGS LIVEBOX L2.16 — authorization and DHCP reservation are independent.
        # "Authorize" now means whitelist-only and must work for both connected
        # and offline remembered clients. DHCP reservation is handled by the
        # separate create_client_lease service when the client is connected.
        await async_update_known_client(call, authorize=True)
        mac = LiveboxDataUpdateCoordinator.normalize_mac(call.data.get("mac"))
        return {
            "mac": mac,
            "whitelisted": True,
            "action": "whitelist_only",
        }

    async def async_revoke_client(call) -> None:
        await async_update_known_client(call, authorize=False)

    # HA-LOGS LIVEBOX L2.16 — independent DHCP lease management.
    def _validated_service_mac(value) -> str:
        mac = LiveboxDataUpdateCoordinator.normalize_mac(value)
        parts = mac.split(":")
        if (
            len(parts) != 6
            or any(len(part) != 2 for part in parts)
            or any(
                any(char not in "0123456789ABCDEF" for char in part) for part in parts
            )
        ):
            raise vol.Invalid(f"Invalid MAC address: {value}")
        return mac

    async def async_create_client_lease(call):
        # This action is intentionally independent from whitelist membership.
        # It is only allowed for a currently connected client whose exact runtime
        # IPv4 address is known by the Livebox.
        mac = _validated_service_mac(call.data.get("mac"))
        dry_run = bool(call.data.get("dry_run", True))
        active_coordinator = _active_coordinator()
        livebox_device = _runtime_device(mac, active_coordinator)
        if not isinstance(livebox_device, dict):
            raise vol.Invalid(
                f"Client {mac} is not present in the Livebox device inventory"
            )
        if livebox_device.get("Active") is not True:
            raise vol.Invalid(
                f"Client {mac} is not currently connected; refusing DHCP static lease "
                f"creation"
            )
        runtime_ip = str(livebox_device.get("IPAddress") or "").strip()
        if not runtime_ip:
            raise vol.Invalid(
                f"Client {mac} has no current Livebox IPv4 address; refusing DHCP "
                f"static lease creation"
            )

        result = await _async_ensure_static_lease(
            mac,
            runtime_ip,
            dry_run=dry_run,
            require_known=False,
        )
        result.update(
            {
                "client_active": True,
                "whitelisted": mac in active_coordinator.known_client_keys(),
                "action": "create_static_lease",
            }
        )
        return result

    async def async_remove_static_lease(call):
        # Safe cleanup primitive for the "DHCP static outside whitelist" block.
        # A whitelisted MAC is never allowed through this service: revoke first.
        mac = _validated_service_mac(call.data.get("mac"))
        dry_run = bool(call.data.get("dry_run", True))
        active_coordinator = _active_coordinator()
        whitelisted = mac in active_coordinator.known_client_keys()

        leases = await active_coordinator.async_get_dhcp_static_leases()
        matches = [
            lease
            for lease in leases
            if LiveboxDataUpdateCoordinator.normalize_mac(lease.get("mac")) == mac
        ]
        if len(matches) > 1:
            raise vol.Invalid(
                f"Client {mac} has multiple static reservations; refusing ambiguous "
                f"deletion"
            )
        if not matches:
            return {
                "mac": mac,
                "dry_run": dry_run,
                "already_absent": True,
                "deleted": False,
                "verified": True,
                "whitelisted": whitelisted,
                "whitelist_unchanged": True,
                "action": "remove_static_lease",
            }

        old_ip = str(matches[0].get("ip") or "").strip()
        response = {
            "mac": mac,
            "ip": old_ip,
            "dry_run": dry_run,
            "already_absent": False,
            "will_delete": True,
            "deleted": False,
            "verified": False,
            "whitelisted": whitelisted,
            "whitelist_unchanged": True,
            "action": "remove_static_lease",
        }
        if dry_run:
            return response

        await active_coordinator.api.dhcp.async_del_dhcp_staticlease(
            {"MACAddress": mac}
        )

        remaining = matches[0]
        for attempt in range(5):
            if attempt:
                await asyncio.sleep(0.6)
            refreshed = await active_coordinator.async_get_dhcp_static_leases()
            remaining = next(
                (
                    lease
                    for lease in refreshed
                    if LiveboxDataUpdateCoordinator.normalize_mac(lease.get("mac"))
                    == mac
                ),
                None,
            )
            if remaining is None:
                break

        if remaining is not None:
            raise RuntimeError(
                f"Static reservation for {mac} could not be verified as deleted"
            )

        response.update({"deleted": True, "verified": True})
        try:
            await active_coordinator.async_refresh()
        except Exception as err:
            response["coordinator_refresh_error"] = f"{type(err).__name__}: {err}"
            _LOGGER.warning(
                "Static lease for %s deleted, but coordinator refresh failed: %s",
                mac,
                err,
            )
        return response

    # HA-LOGS LIVEBOX L2.17B — autonomous per-MAC Internet access control.
    # This is independent from whitelist, DHCP and current connection state.
    async def async_set_client_internet_access(call):
        mac = _validated_service_mac(call.data.get("mac"))
        allowed = bool(call.data.get("allowed"))
        dry_run = bool(call.data.get("dry_run", True))
        active_coordinator = _active_coordinator()
        livebox_device = _runtime_device(mac, active_coordinator)
        if not isinstance(livebox_device, dict):
            raise vol.Invalid(
                f"Client {mac} is not present in the Livebox device inventory"
            )

        blocked_before, reason_before = active_coordinator.wan_block_state(
            livebox_device
        )
        schedule_before = await active_coordinator.async_get_device_schedule(mac)
        override_before = str((schedule_before or {}).get("override") or "").strip()
        target_blocked = not allowed

        if (
            allowed
            and blocked_before
            and reason_before
            and "timeofday" not in reason_before.casefold()
        ):
            raise vol.Invalid(
                f"Client {mac} is blocked for unsupported reason {reason_before!r}; "
                f"refusing Scheduler override"
            )

        response = {
            "mac": mac,
            "allowed": allowed,
            "dry_run": dry_run,
            "blocked_before": blocked_before,
            "blocked_reason_before": reason_before or None,
            "schedule_exists_before": bool(schedule_before),
            "override_before": override_before or None,
            "will_change": blocked_before != target_blocked,
            "changed": False,
            "verified": blocked_before == target_blocked,
            "whitelisted": mac in active_coordinator.known_client_keys(),
            "managed": mac in active_coordinator.managed_client_keys(),
        }
        if dry_run or blocked_before == target_blocked:
            return response

        if target_blocked:
            if schedule_before:
                result = await active_coordinator.api.schedule.async_set_schedule(
                    {"type": "ToD", "ID": mac, "override": "Disable"}
                )
            else:
                result = await active_coordinator.api.schedule.async_add_schedule(
                    {
                        "type": "ToD",
                        "ID": mac,
                        "info": {
                            "base": "Weekly",
                            "def": "Enable",
                            "ID": mac,
                            "schedule": [],
                            "enable": True,
                            "override": "Disable",
                        },
                    }
                )
        else:
            if not schedule_before:
                response.update({"verified": True})
                return response
            result = await active_coordinator.api.schedule.async_set_schedule(
                {"type": "ToD", "ID": mac, "override": "Enable"}
            )

        if not isinstance(result, dict) or not result.get("status"):
            raise RuntimeError(
                f"Livebox Scheduler rejected Internet access change for {mac}"
            )

        schedule_after = None
        for attempt in range(5):
            if attempt:
                await asyncio.sleep(0.5)
            schedule_after = await active_coordinator.async_get_device_schedule(mac)
            override_after = str((schedule_after or {}).get("override") or "").strip()
            if target_blocked and override_after == "Disable":
                break
            if not target_blocked and override_after != "Disable":
                break

        override_after = str((schedule_after or {}).get("override") or "").strip()
        verified = (
            override_after == "Disable"
            if target_blocked
            else override_after != "Disable"
        )
        if not verified:
            raise RuntimeError(
                f"Livebox Scheduler verification failed for {mac}: "
                f"override={override_after!r}"
            )

        try:
            await active_coordinator.async_refresh()
        except Exception as err:
            response["coordinator_refresh_error"] = f"{type(err).__name__}: {err}"
            _LOGGER.warning(
                "Internet access change for %s verified in Scheduler, but coordinator "
                "refresh failed: %s",
                mac,
                err,
            )

        device_after = _runtime_device(mac, _active_coordinator())
        blocked_after, reason_after = _active_coordinator().wan_block_state(
            device_after
        )
        response.update(
            {
                "changed": True,
                "verified": True,
                "override_after": override_after or None,
                "blocked_after": blocked_after,
                "blocked_reason_after": reason_after or None,
            }
        )
        return response

    # Keep one service registration across config-entry reloads. The closure only
    # captures the stable entry_id; it resolves fresh options on each invocation.
    if not hass.services.has_service(DOMAIN, "set_client_internet_access"):
        hass.services.async_register(
            DOMAIN,
            "set_client_internet_access",
            async_set_client_internet_access,
            schema=CLIENT_INTERNET_ACCESS_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )

    if not hass.services.has_service(DOMAIN, "authorize_client"):
        hass.services.async_register(
            DOMAIN,
            "authorize_client",
            async_authorize_client,
            schema=CLIENT_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )
    if not hass.services.has_service(DOMAIN, "revoke_client"):
        hass.services.async_register(
            DOMAIN, "revoke_client", async_revoke_client, schema=CLIENT_SCHEMA
        )

    if not hass.services.has_service(DOMAIN, "create_client_lease"):
        hass.services.async_register(
            DOMAIN,
            "create_client_lease",
            async_create_client_lease,
            schema=REFRESH_LEASE_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )
    if not hass.services.has_service(DOMAIN, "remove_static_lease"):
        hass.services.async_register(
            DOMAIN,
            "remove_static_lease",
            async_remove_static_lease,
            schema=REFRESH_LEASE_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )

    # HA-LOGS LIVEBOX L2.7 — HA is authoritative for names after authorization.
    # LiveboxMonitor confirms the device-specific Sysbus object is
    # Devices.Device.<MAC>, with setName({"name": ...}). The public aiosysbus
    # wrapper omits the device key, so we deliberately use its authenticated
    # transport with the fully-qualified object path.
    def _is_generic_client_name(value) -> bool:
        import re

        text = str(value or "").strip()
        return (
            not text
            or bool(
                re.fullmatch(r"device[\s_-]*\d+(?:\s+device[\s_-]*\d+)?", text, re.I)
            )
            or text.casefold() in {"unknown", "no name", "équipement", "equipement"}
        )

    def _client_registry_context(mac: str):
        entity_registry = er.async_get(hass)
        device_registry = dr.async_get(hass)
        entity_entry = get_client_tracker_entry(entity_registry, entry.entry_id, mac)
        device_entry = device_registry.async_get_device_by_identifier(
            (DOMAIN, mac), entry.entry_id
        )
        return entity_entry, device_entry

    def _resolve_ha_client_name(mac: str) -> str:
        entity_entry, device_entry = _client_registry_context(mac)
        # L2.8: the HA device name is the primary user-facing authority.
        # The device_tracker custom name remains a fallback for clients with no
        # explicit device name, followed by the integration-provided device name.
        candidates = [
            device_entry.name_by_user if device_entry else None,
            entity_entry.name if entity_entry else None,
            device_entry.name if device_entry else None,
        ]
        for value in candidates:
            text = str(value or "").strip()
            if not _is_generic_client_name(text):
                return text
        return ""

    # HA-LOGS LIVEBOX L2.7.1 — service registrations intentionally survive
    # config-entry reloads, so never capture/use the coordinator instance that
    # existed when the service was first registered. Resolve runtime_data fresh
    # for every invocation to avoid using a closed aiosysbus/aiohttp session.
    def _active_coordinator():
        current_entry = hass.config_entries.async_get_entry(entry.entry_id)
        active = getattr(current_entry, "runtime_data", None) if current_entry else None
        if active is None:
            raise RuntimeError("Livebox config entry has no active runtime coordinator")
        return active

    # HA-LOGS LIVEBOX L2.7.2 — setName writes the explicit "webui" name
    # source immediately, while the aggregate device "Name" field can lag behind
    # until a later inventory refresh/reload. Compare and verify against webui
    # when available; keep aggregate Name in service responses for observability.
    def _livebox_webui_name(device) -> str:
        if not isinstance(device, dict):
            return ""
        names = device.get("Names", []) or []
        if not isinstance(names, list):
            return ""
        for item in names:
            if (
                isinstance(item, dict)
                and str(item.get("Source") or "").strip().casefold() == "webui"
            ):
                return str(item.get("Name") or "").strip()
        return ""

    def _livebox_sync_name(device):
        webui_name = _livebox_webui_name(device)
        if webui_name:
            return webui_name, "webui"
        aggregate_name = (
            str(device.get("Name") or "").strip() if isinstance(device, dict) else ""
        )
        return aggregate_name, "aggregate"

    def _runtime_device(mac: str, active_coordinator=None):
        current = active_coordinator or _active_coordinator()
        data = current.data or {}
        for source_name in ("devices", "device_inventory"):
            source = data.get(source_name, {}) or {}
            for key, item in source.items():
                if LiveboxDataUpdateCoordinator.normalize_mac(key) == mac:
                    return item
        return None

    # HA-LOGS LIVEBOX L2.17A — explicit managed identity. This is the lazy
    # materialization
    # primitive used by the dashboard when a user opens more-info on a client
    # that is not yet represented by a live HA entity. It does NOT whitelist the
    # client and does NOT create/remove any DHCP lease.
    async def async_manage_client(call):
        mac = LiveboxDataUpdateCoordinator.normalize_mac(call.data.get("mac"))
        parts = mac.split(":")
        if (
            len(parts) != 6
            or any(len(part) != 2 for part in parts)
            or any(
                any(char not in "0123456789ABCDEF" for char in part) for part in parts
            )
        ):
            raise vol.Invalid(f"Invalid MAC address: {call.data.get('mac')}")

        active_coordinator = _active_coordinator()
        livebox_device = _runtime_device(mac, active_coordinator)
        if not isinstance(livebox_device, dict):
            raise vol.Invalid(
                f"Client {mac} is not present in the Livebox device inventory"
            )

        current_entry = hass.config_entries.async_get_entry(entry.entry_id)
        if current_entry is None:
            raise RuntimeError("Livebox config entry is no longer available")

        webui_name = _livebox_webui_name(livebox_device)
        initial_name = (
            webui_name or str(livebox_device.get("Name") or "").strip() or mac
        )
        already_managed = mac in active_coordinator.managed_client_keys()

        if not already_managed:
            managed = set(active_coordinator.managed_client_keys())
            managed.add(mac)
            options = dict(current_entry.options)
            options[CONF_MANAGED_CLIENTS] = ",".join(sorted(managed))

            # If an old/restored registry object already exists for this MAC,
            # reset its user-facing identity from the CURRENT Livebox webui name
            # before the config-entry reload reclaims it as a live tracker.
            entity_entry, device_entry = _client_registry_context(mac)
            if device_entry is not None:
                dr.async_get(hass).async_update_device(
                    device_entry.id, name_by_user=initial_name
                )
            if entity_entry is not None:
                er.async_get(hass).async_update_entity(
                    entity_entry.entity_id, name=initial_name
                )

            hass.config_entries.async_update_entry(current_entry, options=options)

        return {
            "mac": mac,
            "managed": True,
            "already_managed": already_managed,
            "initial_name": initial_name,
            "initializer_source": "webui" if webui_name else "aggregate",
            "whitelisted": mac in active_coordinator.known_client_keys(),
            "active": livebox_device.get("Active") is True,
            "entity_reload_expected": not already_managed,
        }

    async def _async_sync_client_name(
        mac: str,
        dry_run: bool = True,
        desired_name_override: str | None = None,
    ):
        mac = LiveboxDataUpdateCoordinator.normalize_mac(mac)
        parts = mac.split(":")
        if (
            len(parts) != 6
            or any(len(part) != 2 for part in parts)
            or any(
                any(char not in "0123456789ABCDEF" for char in part) for part in parts
            )
        ):
            raise vol.Invalid(f"Invalid MAC address: {mac}")

        active_coordinator = _active_coordinator()

        known_macs = active_coordinator.known_client_keys()
        managed_macs = active_coordinator.managed_client_keys()
        if mac not in (known_macs | managed_macs):
            raise vol.Invalid(
                f"Client {mac} has no Home Assistant authoritative identity"
            )

        data = active_coordinator.data or {}
        static_macs = {
            LiveboxDataUpdateCoordinator.normalize_mac(value)
            for value in (data.get("dhcp_static_summary", {}) or {}).get("macs", [])
        }

        livebox_device = _runtime_device(mac, active_coordinator)
        if not isinstance(livebox_device, dict):
            raise vol.Invalid(
                f"Client {mac} is not present in the Livebox device inventory; "
                f"refusing name sync"
            )

        # HA-LOGS LIVEBOX L2.11 — registry rename events may carry a
        # newer explicit name than the other HA registry object. Allow the event
        # handler to pass that name directly while normal service/bulk calls keep
        # resolving the stable HA name from the registries.
        if desired_name_override is not None:
            desired_name = str(desired_name_override or "").strip()
            if _is_generic_client_name(desired_name):
                raise vol.Invalid(
                    f"Client {mac} rename is empty or generic; refusing name sync"
                )
        else:
            desired_name = _resolve_ha_client_name(mac)
        if not desired_name:
            raise vol.Invalid(
                f"Client {mac} has no stable non-generic Home Assistant name"
            )
        if len(desired_name) > 64:
            raise vol.Invalid("Home Assistant client name is longer than 64 characters")

        before_name = str(livebox_device.get("Name") or "").strip()
        before_sync_name, before_source = _livebox_sync_name(livebox_device)
        response = {
            "mac": mac,
            "ha_name": desired_name,
            "livebox_name_before": before_name,
            "livebox_sync_name_before": before_sync_name,
            "verification_source": before_source,
            "dhcp_static": mac in static_macs,
            "whitelisted": mac in known_macs,
            "managed": mac in managed_macs,
            "dry_run": dry_run,
            "will_change": before_sync_name != desired_name,
            "changed": False,
            "verified": before_sync_name == desired_name,
        }

        if before_sync_name == desired_name or dry_run:
            return response

        auth = getattr(active_coordinator.api.devices, "_auth", None)
        post = getattr(auth, "post", None) if auth is not None else None
        if not callable(post):
            raise RuntimeError(
                "aiosysbus authenticated Sysbus transport is unavailable"
            )

        object_path = f"Devices.Device.{mac}"
        await post(object_path, "setName", {"name": desired_name})

        # Refresh through the normal coordinator path so verification uses the
        # exact same data surface as the dashboard and entity creation logic.
        await active_coordinator.async_refresh()
        after_device = _runtime_device(mac, active_coordinator)
        after_name = (
            str(after_device.get("Name") or "").strip()
            if isinstance(after_device, dict)
            else ""
        )
        after_sync_name, after_source = _livebox_sync_name(after_device)
        verified = after_sync_name == desired_name
        response.update(
            {
                "changed": True,
                "livebox_name_after": after_name,
                "livebox_sync_name_after": after_sync_name,
                "verification_source": after_source,
                "verified": verified,
            }
        )
        if not verified:
            _LOGGER.warning(
                "Livebox client name sync could not be verified for %s: "
                "expected %r, got %r from %s (aggregate Name=%r)",
                mac,
                desired_name,
                after_sync_name,
                after_source,
                after_name,
            )
        return response

    # HA-LOGS LIVEBOX L2.13 — controlled DHCP static lease rebuild probe.
    # This is deliberately single-client and fail-closed. It is used to prove
    # whether deleteStaticLease -> addLeaseFromPool preserves the reservation
    # and improves the DHCP FriendlyName. It never changes the HA whitelist.
    async def _async_read_static_lease(active_coordinator, mac: str):
        for lease in await active_coordinator.async_get_dhcp_static_leases():
            if LiveboxDataUpdateCoordinator.normalize_mac(lease.get("mac")) == mac:
                return lease
        return None

    async def _async_read_dynamic_lease(active_coordinator, mac: str):
        for lease in await active_coordinator.async_get_dhcp_leases():
            if (
                LiveboxDataUpdateCoordinator.normalize_mac(lease.get("Mac Address"))
                == mac
            ):
                return lease
        return None

    async def _async_restore_static_lease(
        active_coordinator, mac: str, ip: str
    ) -> bool:
        # Legacy L2.13 helper retained only for compatibility with the probe code.
        # L2.13.1 disables every destructive caller; do not use this helper for
        # normal authorization/repair flows.
        current = await _async_read_static_lease(active_coordinator, mac)
        if current is not None and str(current.get("ip") or "").strip() != ip:
            return False
        if current is None:
            await active_coordinator.api.dhcp.async_set_dhcp_staticlease(
                {"MACAddress": mac, "IPAddress": ip}
            )
        restored = await _async_read_static_lease(active_coordinator, mac)
        return bool(
            restored is not None and str(restored.get("ip") or "").strip() == ip
        )

    # HA-LOGS LIVEBOX L2.13.1 — non-destructive static lease safety primitive.
    # Never deletes or moves a reservation. A missing reservation may only be
    # created for the exact MAC/IP pair currently observed on the Livebox.
    async def _async_ensure_static_lease(
        mac: str,
        ip: str,
        *,
        dry_run: bool = True,
        require_known: bool = True,
        allow_offline_inventory_ip: bool = False,
    ):
        import ipaddress

        mac = LiveboxDataUpdateCoordinator.normalize_mac(mac)
        parts = mac.split(":")
        if (
            len(parts) != 6
            or any(len(part) != 2 for part in parts)
            or any(
                any(char not in "0123456789ABCDEF" for char in part) for part in parts
            )
        ):
            raise vol.Invalid(f"Invalid MAC address: {mac}")

        try:
            parsed_ip = ipaddress.ip_address(str(ip or "").strip())
        except ValueError as err:
            raise vol.Invalid(f"Invalid IP address: {ip}") from err
        if parsed_ip.version != 4 or not parsed_ip.is_private:
            raise vol.Invalid(f"Refusing non-private IPv4 reservation: {parsed_ip}")
        desired_ip = str(parsed_ip)

        active_coordinator = _active_coordinator()
        if require_known and mac not in active_coordinator.known_client_keys():
            raise vol.Invalid(f"Client {mac} is not authorized in the HA whitelist")

        livebox_device = _runtime_device(mac, active_coordinator)
        if not isinstance(livebox_device, dict):
            raise vol.Invalid(
                f"Client {mac} is not present in the Livebox device inventory"
            )
        runtime_ip = str(livebox_device.get("IPAddress") or "").strip()
        client_active = livebox_device.get("Active") is True
        inventory_ipv4 = {
            str(address.get("Address") or "").strip()
            for address in (livebox_device.get("IPv4Address", []) or [])
            if isinstance(address, dict) and str(address.get("Address") or "").strip()
        }
        offline_inventory_match = (
            allow_offline_inventory_ip
            and not client_active
            and not runtime_ip
            and desired_ip in inventory_ipv4
        )
        if runtime_ip != desired_ip and not offline_inventory_match:
            raise vol.Invalid(
                f"Client {mac} runtime/inventory IP does not confirm requested "
                f"reservation {desired_ip!r} "
                f"(runtime={runtime_ip!r}, active={client_active}, "
                f"inventory={sorted(inventory_ipv4)})"
            )

        # HA-LOGS LIVEBOX L2.13.3 — create reservations with DHCP addStaticLease.
        # LiveboxMonitor's DHCP UI uses this Sysbus action for an explicit
        # MAC/IP reservation. It is the dedicated static-reservation creation
        # primitive and does not depend on the dynamic-lease table.
        leases = await active_coordinator.async_get_dhcp_static_leases()
        same_mac = None
        ip_owner = None
        for lease in leases:
            lease_mac = LiveboxDataUpdateCoordinator.normalize_mac(lease.get("mac"))
            lease_ip = str(lease.get("ip") or "").strip()
            if lease_mac == mac:
                same_mac = lease
            if lease_ip == desired_ip and lease_mac != mac:
                ip_owner = lease_mac

        current_ip = str((same_mac or {}).get("ip") or "").strip()
        if ip_owner:
            raise vol.Invalid(
                f"IP {desired_ip} is already statically reserved for {ip_owner}; "
                f"refusing overwrite"
            )
        if same_mac is not None and current_ip != desired_ip:
            raise vol.Invalid(
                f"Client {mac} already has static IP {current_ip}; refusing "
                f"destructive move to {desired_ip}"
            )

        response = {
            "mac": mac,
            "ip": desired_ip,
            "dry_run": dry_run,
            "whitelisted": mac in active_coordinator.known_client_keys(),
            "runtime_ip": runtime_ip,
            "write_method": "addStaticLease",
            "already_present": same_mac is not None and current_ip == desired_ip,
            "will_create": same_mac is None,
            "created": False,
            "verified": same_mac is not None and current_ip == desired_ip,
        }
        if same_mac is not None or dry_run:
            return response

        # Additive write only: never remove or rebuild an existing reservation.
        # aiosysbus 1.2.4 does not expose addStaticLease, so use its already
        # authenticated transport exactly as L2.7 does for device setName.
        auth = getattr(active_coordinator.api.dhcp, "_auth", None)
        post = getattr(auth, "post", None) if auth is not None else None
        if not callable(post):
            raise RuntimeError(
                "aiosysbus authenticated DHCP Sysbus transport is unavailable"
            )
        await post(
            "DHCPv4.Server.Pool.default",
            "addStaticLease",
            {"MACAddress": mac, "IPAddress": desired_ip},
        )

        verified_lease = None
        for attempt in range(5):
            if attempt:
                await asyncio.sleep(0.6)
            refreshed_leases = await active_coordinator.async_get_dhcp_static_leases()
            verified_lease = next(
                (
                    lease
                    for lease in refreshed_leases
                    if LiveboxDataUpdateCoordinator.normalize_mac(lease.get("mac"))
                    == mac
                    and str(lease.get("ip") or "").strip() == desired_ip
                ),
                None,
            )
            if verified_lease is not None:
                break

        response.update(
            {
                "created": True,
                "verified": verified_lease is not None,
            }
        )
        if verified_lease is None:
            raise RuntimeError(
                f"Static reservation {mac} -> {desired_ip} could not be verified after "
                f"additive write"
            )

        try:
            await active_coordinator.async_refresh()
        except Exception as err:
            # The reservation has already been verified directly against DHCP.
            # A later coordinator refresh may recover without invalidating success.
            response["coordinator_refresh_error"] = f"{type(err).__name__}: {err}"
            _LOGGER.warning(
                "Static lease %s -> %s verified, but coordinator refresh failed: %s",
                mac,
                desired_ip,
                err,
            )
        return response

    async def async_sync_client_name(call):
        return await _async_sync_client_name(
            call.data.get("mac"), bool(call.data.get("dry_run", True))
        )

    # HA-LOGS LIVEBOX L2.8 — automatically mirror explicit Home Assistant
    # client renames to Livebox. Registry listeners are scoped to the current
    # config-entry lifetime and rebuilt on reload. The underlying single-client
    # primitive still enforces whitelist + DHCP-static + inventory + stable-name
    # gates, so guests/unknown/non-static clients are never modified.
    # HA-LOGS LIVEBOX L2.9 — share one name-sync lock across config-entry reloads.
    auto_name_sync_lock = hass.data.setdefault(
        f"{DOMAIN}_name_sync_lock_{entry.entry_id}", asyncio.Lock()
    )
    mac_by_device_id: dict[str, str] = {}
    mac_by_entity_id: dict[str, str] = {}
    authority_coordinator = _active_coordinator()
    for known_mac in (
        authority_coordinator.known_client_keys()
        | authority_coordinator.managed_client_keys()
    ):
        normalized_mac = LiveboxDataUpdateCoordinator.normalize_mac(known_mac)
        entity_entry, device_entry = _client_registry_context(normalized_mac)
        if device_entry is not None:
            mac_by_device_id[device_entry.id] = normalized_mac
        if entity_entry is not None:
            mac_by_entity_id[entity_entry.entity_id] = normalized_mac

    async def _async_auto_sync_name(mac: str, desired_name: str | None = None) -> None:
        # Serialize router writes. A device rename can indirectly cause an entity
        # registry update as well; a queued duplicate becomes an idempotent no-op.
        async with auto_name_sync_lock:
            try:
                result = await _async_sync_client_name(mac, False, desired_name)
            except vol.Invalid as err:
                # Eligibility failures (e.g. no static reservation) are safe skips.
                _LOGGER.debug(
                    "Skipping automatic Livebox name sync for %s: %s", mac, err
                )
                return
            except Exception:
                _LOGGER.exception("Automatic Livebox name sync failed for %s", mac)
                return

            if result.get("changed"):
                _LOGGER.info(
                    "Automatically synchronized Livebox client %s to HA name %r "
                    "(verified=%s)",
                    mac,
                    result.get("ha_name"),
                    result.get("verified"),
                )

    # HA-LOGS LIVEBOX L2.11 — Home Assistant exposes a user-facing name on
    # both the device registry and the device_tracker entity registry. Treat the
    # last explicit rename event as authoritative, immediately align the sibling
    # registry object, then mirror that exact value to Livebox. This removes the
    # previous device-vs-entity precedence ambiguity (notably PS5 Gabriel).
    registry_name_sync_in_progress: set[str] = set()

    async def _async_reconcile_registry_and_livebox(mac: str, desired_name) -> None:
        desired = str(desired_name or "").strip()
        if not desired or _is_generic_client_name(desired) or len(desired) > 64:
            _LOGGER.debug(
                "Ignoring generic/invalid explicit HA rename for Livebox client %s: %r",
                mac,
                desired_name,
            )
            return
        if mac in registry_name_sync_in_progress:
            return

        registry_name_sync_in_progress.add(mac)
        try:
            entity_entry, device_entry = _client_registry_context(mac)
            entity_registry = er.async_get(hass)
            device_registry = dr.async_get(hass)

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

            await _async_auto_sync_name(mac, desired)
        finally:
            registry_name_sync_in_progress.discard(mac)

    async def _device_registry_name_updated(event) -> None:
        data = event.data
        if data.get("action") != "update":
            return
        # Only explicit user device renames are authoritative. Integration-driven
        # changes to device.name must not feed back into Livebox.
        if "name_by_user" not in data.get("changes", {}):
            return
        if mac := mac_by_device_id.get(data.get("device_id")):
            _, device_entry = _client_registry_context(mac)
            await _async_reconcile_registry_and_livebox(
                mac, device_entry.name_by_user if device_entry else None
            )

    async def _entity_registry_name_updated(event) -> None:
        data = event.data
        if data.get("action") != "update" or "name" not in data.get("changes", {}):
            return
        tracked_entity_id = data.get("old_entity_id", data.get("entity_id"))
        if mac := mac_by_entity_id.get(tracked_entity_id):
            entity_entry, _ = _client_registry_context(mac)
            await _async_reconcile_registry_and_livebox(
                mac, entity_entry.name if entity_entry else None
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

    async def async_sync_client_names(call):
        """Preview or apply HA-authoritative names to all eligible clients."""
        dry_run = bool(call.data.get("dry_run", True))
        active_coordinator = _active_coordinator()
        whitelist_macs = active_coordinator.known_client_keys()
        managed_macs = active_coordinator.managed_client_keys()
        known_macs = sorted(
            {
                LiveboxDataUpdateCoordinator.normalize_mac(value)
                for value in (whitelist_macs | managed_macs)
                if LiveboxDataUpdateCoordinator.normalize_mac(value)
            }
        )
        report = {
            "dry_run": dry_run,
            "total_authoritative": len(known_macs),
            "total_whitelisted": len(whitelist_macs),
            "total_managed": len(managed_macs),
            "eligible": 0,
            "already_aligned": 0,
            "changes_needed": 0,
            "changed": 0,
            "verification_failed": 0,
            "skipped": 0,
            "failed": 0,
            "changes": [],
            "skips": [],
            "errors": [],
        }

        # Serialize the entire batch against automatic single-client renames so
        # router writes never overlap. The single-client primitive re-checks all
        # safety gates for every MAC and refreshes after each actual write.
        async with auto_name_sync_lock:
            for mac in known_macs:
                try:
                    result = await _async_sync_client_name(mac, dry_run)
                except vol.Invalid as err:
                    report["skipped"] += 1
                    report["skips"].append({"mac": mac, "reason": str(err)})
                    continue
                except Exception as err:
                    report["failed"] += 1
                    report["errors"].append(
                        {
                            "mac": mac,
                            "reason": f"{type(err).__name__}: {err}",
                        }
                    )
                    _LOGGER.exception("Bulk Livebox name sync failed for %s", mac)
                    continue

                report["eligible"] += 1
                if not result.get("will_change"):
                    report["already_aligned"] += 1
                    continue

                report["changes_needed"] += 1
                if result.get("changed"):
                    report["changed"] += 1
                if not dry_run and result.get("changed") and not result.get("verified"):
                    report["verification_failed"] += 1

                change = {
                    "mac": mac,
                    "ha_name": result.get("ha_name"),
                    "livebox_name_before": result.get(
                        "livebox_sync_name_before", result.get("livebox_name_before")
                    ),
                    "verification_source": result.get("verification_source"),
                    "changed": bool(result.get("changed")),
                    "verified": bool(result.get("verified")),
                }
                if "livebox_sync_name_after" in result:
                    change["livebox_name_after"] = result.get("livebox_sync_name_after")
                report["changes"].append(change)

        report["ok"] = report["failed"] == 0 and (
            dry_run or report["verification_failed"] == 0
        )
        return report

    async def async_refresh_client_lease(call):
        # HA-LOGS LIVEBOX L2.15 — safe exact-pair DHCP static lease refresh.
        # Rebuild only an already-authorized reservation and only on the exact
        # MAC/IP pair currently verified in both Livebox inventory and DHCP.
        # Whitelist membership is never modified by this operation.
        mac = LiveboxDataUpdateCoordinator.normalize_mac(call.data.get("mac"))
        parts = mac.split(":")
        if (
            len(parts) != 6
            or any(len(part) != 2 for part in parts)
            or any(
                any(char not in "0123456789ABCDEF" for char in part) for part in parts
            )
        ):
            raise vol.Invalid(f"Invalid MAC address: {call.data.get('mac')}")

        dry_run = bool(call.data.get("dry_run", True))
        active_coordinator = _active_coordinator()
        if mac not in active_coordinator.known_client_keys():
            raise vol.Invalid(f"Client {mac} is not authorized in the HA whitelist")

        desired_name = _resolve_ha_client_name(mac)
        if not desired_name:
            raise vol.Invalid(f"Client {mac} has no stable Home Assistant name")

        static_before = await _async_read_static_lease(active_coordinator, mac)
        if static_before is None:
            raise vol.Invalid(f"Client {mac} has no DHCP static reservation to refresh")
        old_ip = str(static_before.get("ip") or "").strip()
        if not old_ip:
            raise vol.Invalid(f"Client {mac} static reservation has no IP address")

        livebox_before = _runtime_device(mac, active_coordinator)
        if not isinstance(livebox_before, dict):
            raise vol.Invalid(
                f"Client {mac} is not present in the Livebox device inventory"
            )
        # HA-LOGS LIVEBOX L2.15.1 — offline clients have no live IPAddress,
        # but their retained device inventory still carries the last IPv4 object.
        # For active clients require the real runtime IP. For offline clients,
        # require the exact static lease plus an inventory IPv4Address match.
        runtime_ip = str(livebox_before.get("IPAddress") or "").strip()
        client_active = livebox_before.get("Active") is True
        inventory_ipv4 = {
            str(address.get("Address") or "").strip()
            for address in (livebox_before.get("IPv4Address", []) or [])
            if isinstance(address, dict) and str(address.get("Address") or "").strip()
        }
        if client_active:
            if runtime_ip != old_ip:
                raise vol.Invalid(
                    f"Client {mac} active runtime IP {runtime_ip!r} does not match "
                    f"static IP {old_ip!r}; refusing rebuild"
                )
            ip_verification_source = "runtime"
        else:
            if runtime_ip and runtime_ip != old_ip:
                raise vol.Invalid(
                    f"Client {mac} offline retained runtime IP {runtime_ip!r} "
                    f"conflicts with static IP {old_ip!r}; refusing rebuild"
                )
            if old_ip not in inventory_ipv4:
                raise vol.Invalid(
                    f"Client {mac} offline inventory does not retain static IP "
                    f"{old_ip!r}; refusing rebuild"
                )
            ip_verification_source = "device_inventory"

        leases_before = await active_coordinator.async_get_dhcp_static_leases()
        same_mac_ips = sorted(
            {
                str(lease.get("ip") or "").strip()
                for lease in leases_before
                if LiveboxDataUpdateCoordinator.normalize_mac(lease.get("mac")) == mac
                and str(lease.get("ip") or "").strip()
            }
        )
        if same_mac_ips != [old_ip]:
            raise vol.Invalid(
                f"Client {mac} has ambiguous static reservations {same_mac_ips}; "
                f"refusing rebuild"
            )
        for lease in leases_before:
            lease_mac = LiveboxDataUpdateCoordinator.normalize_mac(lease.get("mac"))
            lease_ip = str(lease.get("ip") or "").strip()
            if lease_ip == old_ip and lease_mac != mac:
                raise vol.Invalid(
                    f"IP {old_ip} is also reserved for {lease_mac}; refusing rebuild"
                )

        def _reserved_for_ip(device, ip: str) -> bool:
            if not isinstance(device, dict):
                return False
            for address in device.get("IPv4Address", []) or []:
                if not isinstance(address, dict):
                    continue
                if (
                    str(address.get("Address") or "").strip() == ip
                    and address.get("Reserved") is True
                ):
                    return True
            return False

        response = {
            "mac": mac,
            "ip": old_ip,
            "ha_name": desired_name,
            "dry_run": dry_run,
            "whitelisted": True,
            "runtime_ip": runtime_ip or old_ip,
            "client_active": client_active,
            "ip_verification_source": ip_verification_source,
            "write_method": "deleteStaticLease+addStaticLease",
            "livebox_webui_before": _livebox_webui_name(livebox_before),
            "reserved_before": _reserved_for_ip(livebox_before, old_ip),
            "will_rebuild": True,
            "rebuilt": False,
            "recovery_attempts": 0,
            "verified_same_ip": True,
            "whitelist_unchanged": True,
        }
        if dry_run:
            return response

        async with auto_name_sync_lock:
            # Revalidate every mutable fact immediately before the only delete.
            if mac not in _active_coordinator().known_client_keys():
                raise RuntimeError(
                    "Whitelist changed since preflight; refusing rebuild"
                )
            static_locked = await _async_read_static_lease(active_coordinator, mac)
            if (
                static_locked is None
                or str(static_locked.get("ip") or "").strip() != old_ip
            ):
                raise RuntimeError(
                    "Static reservation changed since preflight; refusing rebuild"
                )
            livebox_locked = _runtime_device(mac, active_coordinator)
            if not isinstance(livebox_locked, dict):
                raise RuntimeError(
                    "Livebox device disappeared since preflight; refusing rebuild"
                )
            locked_active = livebox_locked.get("Active") is True
            locked_ip = str(livebox_locked.get("IPAddress") or "").strip()
            locked_inventory_ipv4 = {
                str(address.get("Address") or "").strip()
                for address in (livebox_locked.get("IPv4Address", []) or [])
                if isinstance(address, dict)
                and str(address.get("Address") or "").strip()
            }
            if locked_active:
                if locked_ip != old_ip:
                    raise RuntimeError(
                        f"Runtime IP changed since preflight ({locked_ip!r}); refusing "
                        f"rebuild"
                    )
            elif locked_ip:
                if locked_ip != old_ip:
                    raise RuntimeError(
                        f"Offline retained runtime IP changed since preflight "
                        f"({locked_ip!r}); refusing rebuild"
                    )
            elif old_ip not in locked_inventory_ipv4:
                raise RuntimeError(
                    f"Offline inventory no longer confirms {old_ip!r}; refusing rebuild"
                )

            # Make HA-authoritative webui naming correct before rebuilding.
            name_before = await _async_sync_client_name(mac, False)
            if not name_before.get("verified"):
                raise RuntimeError(
                    "Livebox name could not be verified before DHCP rebuild"
                )

            await active_coordinator.api.dhcp.async_del_dhcp_staticlease(
                {"MACAddress": mac}
            )

            still_present = None
            for attempt in range(5):
                if attempt:
                    await asyncio.sleep(0.6)
                still_present = await _async_read_static_lease(active_coordinator, mac)
                if still_present is None:
                    break
            if still_present is not None:
                raise RuntimeError(
                    "deleteStaticLease could not be verified; refusing replacement "
                    "write"
                )

            # The only recovery action is the same exact additive MAC/IP write.
            # If a response/read times out after the router accepted it, the next
            # idempotent ensure sees the reservation and returns verified.
            lease_result = None
            add_errors = []
            for attempt in range(5):
                if attempt:
                    response["recovery_attempts"] = attempt
                    await asyncio.sleep(0.8)
                try:
                    lease_result = await _async_ensure_static_lease(
                        mac,
                        old_ip,
                        dry_run=False,
                        require_known=True,
                        allow_offline_inventory_ip=not client_active,
                    )
                    if lease_result.get("verified"):
                        break
                except Exception as err:
                    add_errors.append(f"{type(err).__name__}: {err}")
                    lease_result = None

            if not lease_result or not lease_result.get("verified"):
                response["recovery_attempts"] = 4
                response["add_errors"] = add_errors[-5:]
                raise RuntimeError(
                    f"Static reservation {mac} -> {old_ip} could not be restored after "
                    f"repeated addStaticLease attempts"
                )

            final_static = await _async_read_static_lease(active_coordinator, mac)
            final_ip = (
                str(final_static.get("ip") or "").strip()
                if final_static is not None
                else ""
            )
            if final_ip != old_ip:
                raise RuntimeError(
                    f"Static reservation verification returned {final_ip!r}, expected "
                    f"{old_ip!r}"
                )

            try:
                await active_coordinator.async_refresh()
            except Exception as err:
                response["coordinator_refresh_error"] = f"{type(err).__name__}: {err}"
                _LOGGER.warning(
                    "Static lease refresh %s -> %s verified, but coordinator refresh "
                    "failed: %s",
                    mac,
                    old_ip,
                    err,
                )

            name_after = await _async_sync_client_name(mac, False)
            livebox_after = _runtime_device(mac, _active_coordinator())
            whitelist_after = mac in _active_coordinator().known_client_keys()
            response.update(
                {
                    "rebuilt": True,
                    "verified_same_ip": final_ip == old_ip,
                    "livebox_webui_after": _livebox_webui_name(livebox_after),
                    "name_verified": bool(name_after.get("verified")),
                    "reserved_after": _reserved_for_ip(livebox_after, old_ip),
                    "ip_address_source_after": (
                        str(livebox_after.get("IPAddressSource") or "").strip()
                        if isinstance(livebox_after, dict)
                        else ""
                    ),
                    "whitelist_unchanged": whitelist_after,
                }
            )
            if not whitelist_after:
                raise RuntimeError("Whitelist membership changed during DHCP refresh")
            if not response["name_verified"]:
                raise RuntimeError("Livebox name was not verified after DHCP refresh")
        return response

    async def async_ensure_static_lease(call):
        return await _async_ensure_static_lease(
            call.data.get("mac"),
            call.data.get("ip"),
            dry_run=bool(call.data.get("dry_run", True)),
            require_known=True,
        )

    if not hass.services.has_service(DOMAIN, "ensure_static_lease"):
        hass.services.async_register(
            DOMAIN,
            "ensure_static_lease",
            async_ensure_static_lease,
            schema=ENSURE_STATIC_LEASE_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )

    if not hass.services.has_service(DOMAIN, "refresh_client_lease"):
        hass.services.async_register(
            DOMAIN,
            "refresh_client_lease",
            async_refresh_client_lease,
            schema=REFRESH_LEASE_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )

    if not hass.services.has_service(DOMAIN, "manage_client"):
        hass.services.async_register(
            DOMAIN,
            "manage_client",
            async_manage_client,
            schema=MANAGE_CLIENT_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )

    if not hass.services.has_service(DOMAIN, "sync_client_names"):
        hass.services.async_register(
            DOMAIN,
            "sync_client_names",
            async_sync_client_names,
            schema=SYNC_NAMES_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )

    if not hass.services.has_service(DOMAIN, "sync_client_name"):
        hass.services.async_register(
            DOMAIN,
            "sync_client_name",
            async_sync_client_name,
            schema=SYNC_NAME_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )

    return True


async def async_unload_entry(hass: HomeAssistant, entry: LiveboxConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _async_update_listener(hass: HomeAssistant, entry: LiveboxConfigEntry):
    """Reload device tracker if change option."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_remove_config_entry_device(
    hass: HomeAssistant, config_entry: ConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Allow removal of a client, while the Livebox remains attached."""
    gateway = config_entry.runtime_data.get_parent_device_identifier(None)
    return gateway not in device_entry.identifiers


# HA-LOGS LIVEBOX L2.17B — autonomous DHCP/WAN controls enabled.
