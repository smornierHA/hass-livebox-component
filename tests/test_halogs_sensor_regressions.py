"""Regression tests for HA-LOGS Livebox sensor values."""

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from custom_components.livebox.coordinator import LiveboxDataUpdateCoordinator
from custom_components.livebox.sensor import (
    SENSOR_TYPES,
    LiveboxSensor,
    async_setup_entry,
)


async def test_counter_rollover_is_isolated_to_the_entity(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> None:
    """A missing sample preserves the running total and a new entity starts cleanly."""
    coordinator = LiveboxDataUpdateCoordinator(hass, config_entry)
    config_entry.runtime_data = coordinator
    entities: list[LiveboxSensor] = []
    max_counter = 1 << 32
    coordinator.data = {
        "infos": {"UpTime": 100},
        "wifi_stats": {"RxBytes": max_counter - 3},
    }

    await async_setup_entry(hass, config_entry, entities.extend)
    first = next(
        entity for entity in entities if entity.entity_description.key == "wifi_rx"
    )
    assert first.native_value == max_counter - 3

    coordinator.data["wifi_stats"] = {}
    assert first.native_value is None
    coordinator.data["wifi_stats"] = {"RxBytes": 0}
    assert first.native_value == max_counter

    entities.clear()
    await async_setup_entry(hass, config_entry, entities.extend)
    reloaded = next(
        entity for entity in entities if entity.entity_description.key == "wifi_rx"
    )
    assert reloaded.unique_id == first.unique_id
    assert reloaded.native_value == 0

    coordinator.data["infos"] = {"UpTime": 2}
    coordinator.data["wifi_stats"] = {"RxBytes": 7}
    assert first.native_value == 7


def test_fiber_optical_sensor_ignores_unsupported_readings() -> None:
    """An absent power or the gateway's zero sentinel does not become 0 dBm."""
    descriptions = {description.key: description for description in SENSOR_TYPES}
    rx = descriptions["fiber_power_rx"]
    tx = descriptions["fiber_power_tx"]
    data = {
        "fiber_status": {
            "SignalRxPower": -19650,
            "SignalTxPower": 0,
            "OnuState": "O5_Operation",
        }
    }

    assert rx.value_fn({}) is None
    assert rx.value_fn(data) == -19.65
    assert tx.value_fn(data) is None
    assert rx.attrs is not None
    assert rx.attrs["ONU State"](data) == "O5_Operation"
    assert (
        rx.attrs["ONU State"]({"fiber_status": {"ONUState": "O1_Initial"}})
        == "O1_Initial"
    )
