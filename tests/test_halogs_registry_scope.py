"""Verify that different Livebox entries do not borrow client identities."""

import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.livebox.const import DOMAIN
from custom_components.livebox.helpers import (
    get_client_tracker_entry,
    get_stable_client_name,
)
from custom_components.livebox.l217c_services import _ha_authoritative_name

CLIENT = "02:00:00:00:00:12"


@pytest.mark.parametrize("has_local_device", [False, True])
async def test_names_use_only_registry_entries_owned_by_current_router(
    hass: HomeAssistant, config_entry: ConfigEntry, has_local_device: bool
) -> None:
    """Same MAC on two routers must not mirror the other's explicit name."""
    other_entry = MockConfigEntry(domain=DOMAIN, unique_id="other-router")
    other_entry.add_to_hass(hass)
    devices = dr.async_get(hass)
    other_device = devices.async_get_or_create(
        config_entry_id=other_entry.entry_id,
        identifiers={(DOMAIN, CLIENT)},
        name="Other router default",
    )
    devices.async_update_device(other_device.id, name_by_user="Other router device")
    entities = er.async_get(hass)
    other_tracker = entities.async_get_or_create(
        "device_tracker", DOMAIN, CLIENT, config_entry=other_entry
    )
    entities.async_update_entity(other_tracker.entity_id, name="Other router tracker")

    if has_local_device:
        device = devices.async_get_or_create(
            config_entry_id=config_entry.entry_id,
            identifiers={(DOMAIN, CLIENT)},
            name="Own router default",
        )
        assert device.id != other_device.id
        devices.async_update_device(device.id, name_by_user="Own router device")

    registry_match = get_client_tracker_entry(entities, other_entry.entry_id, CLIENT)
    assert registry_match is not None
    assert registry_match.entity_id == other_tracker.entity_id
    assert get_client_tracker_entry(entities, config_entry.entry_id, CLIENT) is None

    candidate_name = "Livebox name"
    expected = "Own router device" if has_local_device else candidate_name
    assert (
        get_stable_client_name(hass, config_entry.entry_id, CLIENT, candidate_name)
        == expected
    )
    assert (
        _ha_authoritative_name(
            hass, config_entry.entry_id, CLIENT, {"name": candidate_name}
        )
        == expected
    )
