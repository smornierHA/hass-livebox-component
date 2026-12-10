"""Config flow to configure Livebox."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from contextlib import suppress
from typing import Any

import voluptuous as vol
from aiosysbus import AIOSysbus
from aiosysbus.exceptions import (
    AiosysbusException,
    AuthenticationFailed,
    HttpRequestFailed,
    InsufficientPermissionsError,
    RetrieveFailed,
)
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry, ConfigFlowResult
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.service_info.ssdp import SsdpServiceInfo

from .const import (
    CONF_DEVICE_TRACKER_CREATION,
    CONF_DISPLAY_DEVICES,
    CONF_KNOWN_CLIENTS,
    CONF_LAN_TRACKING,
    CONF_TRACKING_TIMEOUT,
    CONF_USE_TLS,
    CONF_VERIFY_TLS,
    CONF_WAN_ACCESS_SWITCH_CREATION,
    CONF_WIFI_TRACKING,
    DEFAULT_DEVICE_TRACKER_CREATION,
    DEFAULT_DISPLAY_DEVICES,
    DEFAULT_HOST,
    DEFAULT_LAN_TRACKING,
    DEFAULT_PORT,
    DEFAULT_TRACKING_TIMEOUT,
    DEFAULT_USERNAME,
    DEFAULT_WAN_ACCESS_SWITCH_CREATION,
    DEFAULT_WIFI_TRACKING,
    DOMAIN,
    ENTITY_CREATION_MODES,
)
from .coordinator import LOGOUT_TIMEOUT

DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST, default=DEFAULT_HOST): str,
        vol.Required(CONF_USERNAME, default=DEFAULT_USERNAME): str,
        vol.Required(CONF_PASSWORD): str,
        vol.Required(CONF_PORT, default=DEFAULT_PORT): cv.port,
        vol.Required(CONF_USE_TLS, default=False): bool,
        vol.Required(CONF_VERIFY_TLS, default=True): bool,
    }
)

REAUTH_SCHEMA = vol.Schema(
    {vol.Required(CONF_USERNAME): str, vol.Required(CONF_PASSWORD): str}
)

_LOGGER = logging.getLogger(__name__)


class LiveboxFlowHandler(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a Livebox config flow."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry):
        """Get option flow."""
        return LiveboxOptionsFlowHandler()

    async def _async_validate_input(
        self, user_input: Mapping[str, Any]
    ) -> tuple[dict[str, Any] | None, dict[str, str]]:
        """Validate user credentials against the Livebox."""
        errors: dict[str, str] = {}
        session = async_create_clientsession(self.hass, auto_cleanup=False)
        api: Any = AIOSysbus(
            username=user_input[CONF_USERNAME],
            password=user_input[CONF_PASSWORD],
            session=session,
            host=user_input[CONF_HOST],
            port=user_input[CONF_PORT],
            use_tls=user_input.get(CONF_USE_TLS, False),
            verify_tls=user_input.get(CONF_VERIFY_TLS, True),
        )

        try:
            await api.async_connect()
            await api.async_get_permissions()
            infos = await api.deviceinfo.async_get_deviceinfo()
        except AuthenticationFailed as err:
            _LOGGER.warning("Fail to authenticate to the Livebox: %s", err)
            errors["base"] = "login_incorrect"
        except InsufficientPermissionsError as err:
            _LOGGER.warning(
                "Insufficient permissions error occurred connecting to the Livebox: %s",
                err,
            )
            errors["base"] = "insufficient_permission"
        except (RetrieveFailed, HttpRequestFailed) as err:
            _LOGGER.warning("Fail to connect to the Livebox: %s", err)
            errors["base"] = "cannot_connect"
        except AiosysbusException:
            _LOGGER.exception("Unknown error connecting to the Livebox")
            errors["base"] = "unknown"
        else:
            if infos.get("status", {}).get("SerialNumber") is not None:
                return infos, errors

            errors["base"] = "cannot_connect"
        finally:
            try:
                with suppress(AiosysbusException, TimeoutError):
                    async with asyncio.timeout(LOGOUT_TIMEOUT):
                        await api.async_logout()
            finally:
                session.detach()

        return None, errors

    def _get_data_schema(
        self, suggested_values: Mapping[str, Any] | None = None
    ) -> vol.Schema:
        """Build the config form schema."""
        schema = DATA_SCHEMA
        if suggested_values:
            schema = self.add_suggested_values_to_schema(schema, suggested_values)
        return schema

    @callback
    def _update_connection(
        self, entry: ConfigEntry, data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Reload once even if setup failed before registering its listener."""
        if entry.update_listeners:
            return self.async_update_and_abort(entry, data_updates=data)
        return self.async_update_reload_and_abort(entry, data_updates=data)

    async def async_step_import(self, import_config) -> ConfigFlowResult:
        """Import a config entry from configuration.yaml."""
        return await self.async_step_user(import_config)

    async def async_step_user(
        self, user_input: Mapping[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle a flow initialized by the user."""
        errors: dict[str, str] = {}
        if user_input:
            infos, errors = await self._async_validate_input(user_input)
            if infos and (sn := infos["status"].get("SerialNumber")) is not None:
                await self.async_set_unique_id(sn)
                self._abort_if_unique_id_configured()
                product_class = (
                    infos["status"].get("ProductClass") or DOMAIN.capitalize()
                )
                return self.async_create_entry(
                    title=f"{product_class} ({sn})",
                    data=user_input,
                )

        return self.async_show_form(
            step_id="user", data_schema=self._get_data_schema(), errors=errors
        )

    async def async_step_ssdp(
        self, discovery_info: SsdpServiceInfo
    ) -> ConfigFlowResult:
        """Handle a discovered device."""
        # HA-LOGS LIVEBOX L1: use UPnP payload key directly.
        unique_id = discovery_info.upnp.get("serialNumber")
        if not unique_id:
            return self.async_abort(reason="cannot_connect")
        await self.async_set_unique_id(unique_id)
        self._abort_if_unique_id_configured()
        return await self.async_step_user()

    async def async_step_reconfigure(
        self, user_input: Mapping[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle a reconfiguration flow."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}

        if user_input:
            infos, errors = await self._async_validate_input(user_input)
            if (
                infos
                and (sn := infos.get("status", {}).get("SerialNumber")) is not None
            ):
                await self.async_set_unique_id(sn)
                self._abort_if_unique_id_mismatch()
                return self._update_connection(entry, user_input)

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self._get_data_schema(entry.data),
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Reopen the credentials form after an authentication failure."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: Mapping[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Validate the replacement credentials against the configured router."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input:
            infos, errors = await self._async_validate_input(
                {**entry.data, **user_input}
            )
            if infos and (serial := infos["status"].get("SerialNumber")) is not None:
                await self.async_set_unique_id(serial)
                self._abort_if_unique_id_mismatch()
                return self._update_connection(entry, user_input)

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=self.add_suggested_values_to_schema(
                REAUTH_SCHEMA, {CONF_USERNAME: entry.data[CONF_USERNAME]}
            ),
            description_placeholders={"name": entry.title},
            errors=errors,
        )


class LiveboxOptionsFlowHandler(config_entries.OptionsFlow):
    """Handle option."""

    async def async_step_init(
        self, user_input: Mapping[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle a flow initialized by the user."""
        if user_input:
            # HA-LOGS LIVEBOX L2.17A — preserve internal options such as managed_clients
            # when
            # the visible Options Flow is saved. The form updates only its own keys.
            merged_options = dict(self.config_entry.options)
            merged_options.update(user_input)
            return self.async_create_entry(title="", data=merged_options)

        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(
                    {
                        vol.Required(
                            CONF_WIFI_TRACKING, default=DEFAULT_WIFI_TRACKING
                        ): bool,
                        vol.Required(
                            CONF_LAN_TRACKING, default=DEFAULT_LAN_TRACKING
                        ): bool,
                        vol.Required(
                            CONF_TRACKING_TIMEOUT, default=DEFAULT_TRACKING_TIMEOUT
                        ): int,
                        vol.Required(
                            CONF_DISPLAY_DEVICES, default=DEFAULT_DISPLAY_DEVICES
                        ): vol.In(["All", "Active only"]),
                        # HA-LOGS LIVEBOX L1: defaults preserve historical behavior.
                        vol.Required(
                            CONF_DEVICE_TRACKER_CREATION,
                            default=DEFAULT_DEVICE_TRACKER_CREATION,
                        ): vol.In(ENTITY_CREATION_MODES),
                        vol.Required(
                            CONF_WAN_ACCESS_SWITCH_CREATION,
                            default=DEFAULT_WAN_ACCESS_SWITCH_CREATION,
                        ): vol.In(ENTITY_CREATION_MODES),
                        vol.Optional(CONF_KNOWN_CLIENTS, default=""): str,
                    },
                ),
                self.config_entry.options,
            ),
        )
