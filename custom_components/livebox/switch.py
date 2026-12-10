"""Switches for the Livebox integration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final, cast

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import LiveboxConfigEntry
from .catalog import (
    async_refresh_catalog,
    get_catalog,
    get_catalog_device,
    preferred_livebox_name,
)
from .const import DEVICE_WANACCESS_ICON, DOMAIN, GUESTWIFI_ICON
from .coordinator import LiveboxDataUpdateCoordinator
from .entity import LiveboxEntity
from .helpers import get_stable_client_name
from .l217c_services import async_register_l217c_services


@dataclass(frozen=True, kw_only=True)
class LiveboxSwitchEntityDescription(SwitchEntityDescription):
    """Class describing Livebox switch entities."""

    value_fn: Callable[..., Any]
    turn_on: Callable[..., Any]
    turn_off: Callable[..., Any]


SWITCH_TYPES: Final[tuple[LiveboxSwitchEntityDescription, ...]] = (
    LiveboxSwitchEntityDescription(
        key="wifi",
        name="Wifi",
        translation_key="wifi_switch",
        value_fn=lambda x: x.get("wifi"),
        turn_on=lambda x: x.nmc.async_set_wifi({"Enable": True, "Status": True}),
        turn_off=lambda x: x.nmc.async_set_wifi({"Enable": False, "Status": False}),
    ),
    LiveboxSwitchEntityDescription(
        key="guest_wifi",
        name="Guest Wifi",
        icon=GUESTWIFI_ICON,
        translation_key="guest_wifi",
        value_fn=lambda x: x.get("guest_wifi"),
        turn_on=lambda x: x.nmc.async_set_guest_wifi(enable=True),
        turn_off=lambda x: x.nmc.async_set_guest_wifi(enable=False),
    ),
)

SWITCH_TYPES_5: Final[tuple[LiveboxSwitchEntityDescription, ...]] = (
    LiveboxSwitchEntityDescription(
        key="wifi",
        name="Wifi",
        translation_key="wifi_switch",
        value_fn=lambda x: x.get("wifi"),
        turn_on=lambda x: x.nemo.async_wifi(True),
        turn_off=lambda x: x.nemo.async_wifi(False),
    ),
    LiveboxSwitchEntityDescription(
        key="guest_wifi",
        name="Guest Wifi",
        icon=GUESTWIFI_ICON,
        translation_key="guest_wifi",
        value_fn=lambda x: x.get("guest_wifi"),
        turn_on=lambda x: x.nmc.async_guest_wifi(True),
        turn_off=lambda x: x.nmc.async_guest_wifi(False),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: LiveboxConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Livebox switches and the canonical L2.17C service facade."""
    coordinator = entry.runtime_data
    switchs_description = SWITCH_TYPES_5 if coordinator.model == 5 else SWITCH_TYPES
    async_add_entities(
        [LiveboxSwitch(coordinator, description) for description in switchs_description]
    )

    if not get_catalog(coordinator):
        await async_refresh_catalog(coordinator, force=True)

    # The platform setup is awaited by __init__.py before its legacy services are
    # registered. Registering here lets the L2.17C facade own the public service
    # names while preserving the legacy code on disk as a rollback path.
    await async_register_l217c_services(hass, entry, coordinator)

    wan_access: set[str] = set()

    @callback
    def async_update_wan_access() -> None:
        entities = []
        for mac, record in get_catalog(coordinator).items():
            normalized = coordinator.normalize_mac(mac)
            if not normalized or normalized in wan_access:
                continue
            if not isinstance(record, dict) or not record.get("inventory_present"):
                # L2.17C: DHCP-only identities are valid trackers, but Scheduler
                # control is not proven for them and must not be faked.
                continue

            device = get_catalog_device(coordinator, normalized)
            initializer = (
                str(record.get("name") or "").strip()
                or preferred_livebox_name(device)
                or normalized
            )
            stable_name = get_stable_client_name(
                hass, entry.entry_id, normalized, initializer
            )
            entities.append(
                DeviceWANAccessSwitch(
                    coordinator,
                    SwitchEntityDescription(
                        key=f"{normalized}_wan_access",
                        name="WAN access",
                    ),
                    device,
                    stable_name,
                    normalized,
                )
            )
            wan_access.add(normalized)

        if entities:
            async_add_entities(entities)

    entry.async_on_unload(
        async_dispatcher_connect(
            hass, coordinator.signal_wan_access_new, async_update_wan_access
        )
    )
    async_update_wan_access()


class LiveboxSwitch(LiveboxEntity, SwitchEntity):  # pyrefly: ignore[inconsistent-inheritance]
    """Representation of a Livebox switch."""

    def __init__(
        self,
        coordinator: LiveboxDataUpdateCoordinator,
        description: LiveboxSwitchEntityDescription,
    ) -> None:
        super().__init__(coordinator, description)

    @property
    def is_on(self) -> bool:
        description = cast(LiveboxSwitchEntityDescription, self.entity_description)
        return description.value_fn(self.coordinator.data) is True

    async def async_turn_on(self, **kwargs) -> None:
        description = cast(LiveboxSwitchEntityDescription, self.entity_description)
        await description.turn_on(self.coordinator.api)
        await self.coordinator.async_request_refresh()

    async def async_turn_off(self, **kwargs) -> None:
        description = cast(LiveboxSwitchEntityDescription, self.entity_description)
        await description.turn_off(self.coordinator.api)
        await self.coordinator.async_request_refresh()


class DeviceWANAccessSwitch(LiveboxEntity, SwitchEntity):  # pyrefly: ignore[inconsistent-inheritance]
    """WAN access control for an inventory-backed Livebox client."""

    _attr_icon = DEVICE_WANACCESS_ICON

    def __init__(
        self,
        coordinator: LiveboxDataUpdateCoordinator,
        description: SwitchEntityDescription,
        device: dict[str, Any],
        stable_name: str,
        normalized_mac: str,
    ) -> None:
        super().__init__(coordinator, description)
        self._device_key = normalized_mac
        self._device = device
        self._attr_unique_id = (
            f"{coordinator.unique_id or DOMAIN}_{normalized_mac}_wan_access"
        )
        unique_id = coordinator.unique_id or DOMAIN
        self._attr_device_info = DeviceInfo(
            name=stable_name,
            identifiers={(DOMAIN, normalized_mac)},
            via_device=(DOMAIN, unique_id),
        )

    def _current_device(self) -> dict[str, Any]:
        return (
            get_catalog_device(self.coordinator, self._device_key) or self._device or {}
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "inventory_present": True,
            "wan_control_supported": True,
        }

    @property
    def is_on(self) -> bool:
        blocked, _reason = self.coordinator.wan_block_state(self._current_device())
        return not blocked

    async def async_turn_on(self, **kwargs) -> None:
        """Allow Internet access, including for remembered/offline inventory clients."""
        schedule = await self.coordinator.async_get_device_schedule(self._device_key)
        blocked, reason = self.coordinator.wan_block_state(self._current_device())
        if blocked and reason and "timeofday" not in reason.casefold():
            raise HomeAssistantError(
                f"Device {self._device_key} is blocked for unsupported reason "
                f"{reason!r}"
            )
        if schedule:
            parameters = {
                "type": "ToD",
                "ID": self._device_key,
                "override": "Enable",
            }
            result = await self.coordinator.api.schedule.async_set_schedule(parameters)
            if not isinstance(result, dict) or not result.get("status"):
                raise HomeAssistantError(
                    f"Fail to unlock device {self._device_key} WAN access"
                )
        await self.coordinator.async_request_refresh()

    async def async_turn_off(self, **kwargs) -> None:
        """Block Internet access for an inventory-backed client."""
        schedule = await self.coordinator.async_get_device_schedule(self._device_key)
        if schedule:
            parameters = {
                "type": "ToD",
                "ID": self._device_key,
                "override": "Disable",
            }
            result = await self.coordinator.api.schedule.async_set_schedule(parameters)
        else:
            parameters = {
                "type": "ToD",
                "ID": self._device_key,
                "info": {
                    "base": "Weekly",
                    "def": "Enable",
                    "ID": self._device_key,
                    "schedule": [],
                    "enable": True,
                    "override": "Disable",
                },
            }
            result = await self.coordinator.api.schedule.async_add_schedule(parameters)
        if not isinstance(result, dict) or not result.get("status"):
            raise HomeAssistantError(
                f"Fail to lock device {self._device_key} WAN access"
            )
        await self.coordinator.async_request_refresh()
