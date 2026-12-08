"""Sensors: call state, callers, call history, battery, Wi-Fi, firmware, forward."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorEntity,
    SensorDeviceClass,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, SIGNAL_STRENGTH_DECIBELS_MILLIWATT, EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CONF_REPORTS_METRICS, DOMAIN
from .coordinator import YealinkConfigEntry
from .entity import YealinkEntity
from .history import CallHistoryHub, get_hub
from .push import expects_handset_metrics
from .pyyealink import CallInfo, CallState, ForwardMode, PhoneState

PARALLEL_UPDATES = 0


def _call_value(call: CallInfo | None) -> str | None:
    if call is None:
        return None
    return call.name or call.number


def _call_attrs(call: CallInfo | None) -> dict[str, Any]:
    if call is None:
        return {}
    return {"number": call.number, "name": call.name, "call_id": call.call_id,
            "direction": call.direction, "at": call.at.isoformat()}


def _forward_value(state: PhoneState) -> str:
    active = [m.value for m, f in state.forwards.items() if f.enabled]
    return ",".join(active) if active else "off"


def _forward_attrs(state: PhoneState) -> dict[str, Any]:
    return {f"{m.value}_target": f.target for m, f in state.forwards.items()
            if f.enabled and f.target} | {
        f"{m.value}_ring_times": f.ring_times for m, f in state.forwards.items()
        if m is ForwardMode.NO_ANSWER and f.ring_times}


@dataclass(frozen=True, kw_only=True)
class YealinkSensorDescription(SensorEntityDescription):
    value_fn: Callable[[PhoneState], Any]
    attrs_fn: Callable[[PhoneState], dict[str, Any]] | None = None
    wifi_only: bool = False
    status_only: bool = False
    # Push-only values: keep the last known value across HA restarts until the
    # phone sends its next event (nothing can poll them).
    restore: bool = False


SENSORS: tuple[YealinkSensorDescription, ...] = (
    YealinkSensorDescription(
        key="call_state",
        device_class=SensorDeviceClass.ENUM,
        options=[s.value for s in CallState],
        value_fn=lambda s: s.call_state.value,
        attrs_fn=lambda s: _call_attrs(s.active_call),
    ),
    YealinkSensorDescription(
        key="last_caller",
        restore=True,
        value_fn=lambda s: _call_value(s.last_caller),
        attrs_fn=lambda s: _call_attrs(s.last_caller),
    ),
    YealinkSensorDescription(
        key="last_missed_call",
        restore=True,
        value_fn=lambda s: _call_value(s.last_missed),
        attrs_fn=lambda s: _call_attrs(s.last_missed),
    ),
    YealinkSensorDescription(
        key="call_forward",
        status_only=True,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_forward_value,
        attrs_fn=_forward_attrs,
    ),
    YealinkSensorDescription(
        key="battery",
        restore=True,
        wifi_only=True,
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda s: s.battery,
        attrs_fn=lambda s: {"charge_status": s.charging} if s.charging else {},
    ),
    YealinkSensorDescription(
        key="wifi_signal",
        restore=True,
        wifi_only=True,
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda s: s.rssi,
    ),
    YealinkSensorDescription(
        key="registration",
        device_class=SensorDeviceClass.ENUM,
        options=["registered", "unregistered", "unknown"],
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda s: "unknown" if s.registered is None
        else ("registered" if s.registered else "unregistered"),
    ),
    YealinkSensorDescription(
        key="last_event",
        restore=True,
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda s: s.last_push,
        attrs_fn=lambda s: {"event": s.last_event} if s.last_event else {},
    ),
    YealinkSensorDescription(
        key="firmware",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda s: s.firmware,
    ),
)


async def async_setup_entry(hass: HomeAssistant, entry: YealinkConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    is_wifi_handset = expects_handset_metrics(entry)
    if entry.data.get(CONF_REPORTS_METRICS) is False:  # learned from a push: drop sensors that can never get a value
        registry = er.async_get(hass)
        for desc in SENSORS:
            if desc.wifi_only and (eid := registry.async_get_entity_id(
                    "sensor", DOMAIN, f"{entry.entry_id}_{desc.key}")):
                registry.async_remove(eid)
    supports_status = entry.runtime_data.client.supports_status
    async_add_entities(
        YealinkSensor(entry, desc) for desc in SENSORS
        if (not desc.wifi_only or is_wifi_handset) and (not desc.status_only or supports_status)
    )
    async_add_entities([YealinkCallHistorySensor(entry)])
    _setup_combined(hass, entry, async_add_entities)


@callback
def _setup_combined(hass: HomeAssistant, entry: YealinkConfigEntry,
                    async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    """One combined sensor, hosted by any loaded phone; handed over on unload."""
    hub = get_hub(hass)
    hub.adders[entry.entry_id] = async_add_entities

    @callback
    def forget() -> None:
        # Runs after this phone's platforms (and the sensor, if it hosted it) unloaded.
        hub.adders.pop(entry.entry_id, None)
        if hub.combined_owner != entry.entry_id:
            return
        hub.combined_owner = None
        if hass.is_stopping:
            return
        for other, add in hub.adders.items():
            hub.combined_owner = other
            add([YealinkCombinedHistorySensor(hub)])
            return

    entry.async_on_unload(forget)
    if hub.combined_owner is None:
        hub.combined_owner = entry.entry_id
        async_add_entities([YealinkCombinedHistorySensor(hub)])


class YealinkSensor(YealinkEntity, RestoreSensor):
    entity_description: YealinkSensorDescription

    def __init__(self, entry: YealinkConfigEntry, description: YealinkSensorDescription) -> None:
        super().__init__(entry, description.key)
        self.entity_description = description
        self._restored_value: Any = None
        self._restored_attrs: dict[str, Any] = {}

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if not self.entity_description.restore:
            return
        if (data := await self.async_get_last_sensor_data()) is not None:
            self._restored_value = data.native_value
        if (state := await self.async_get_last_state()) is not None and self.entity_description.attrs_fn:
            keys = ("number", "name", "call_id", "direction", "at", "charge_status", "event")
            self._restored_attrs = {k: v for k, v in state.attributes.items() if k in keys}

    def _live(self) -> Any:
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    def native_value(self) -> Any:
        value = self._live()
        return self._restored_value if value is None else value

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        fn = self.entity_description.attrs_fn
        if fn is None:
            return None
        if self._live() is None and self._restored_attrs:
            return self._restored_attrs
        return fn(self.coordinator.data)


def _newest(calls: list[dict[str, Any]]) -> str | None:
    """Who and how, e.g. "Alice · missed" or "To 125 · not answered"."""
    if not calls:
        return None
    call = calls[0]
    who = call.get("name") or call.get("number") or "Unknown"
    if call.get("direction") == "outgoing":
        who = f"To {who}"
    return f"{who} · {call['result'].replace('_', ' ')}"[:255]


class YealinkCallHistorySensor(YealinkEntity, SensorEntity):
    """State: who the newest call was with. Attribute ``calls``: newest first."""
    # The list is saved by the integration; keep it out of the recorder database.
    _unrecorded_attributes = frozenset({"calls"})

    def __init__(self, entry: YealinkConfigEntry) -> None:
        super().__init__(entry, "call_history")
        self._history = entry.runtime_data.history

    @property
    def available(self) -> bool:
        return True  # history is local; it does not depend on reaching the phone

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._history.async_add_listener(self.async_write_ha_state))

    @property
    def native_value(self) -> str | None:
        return _newest(self._history.history.as_list())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"calls": self._history.history.as_list()}


class YealinkCombinedHistorySensor(SensorEntity):
    """Calls of every phone, newest first, each with a ``phone`` name."""
    _attr_has_entity_name = False
    _attr_name = "Yealink call history"
    _attr_unique_id = f"{DOMAIN}_combined_call_history"
    _attr_translation_key = "combined_call_history"
    _attr_entity_registry_enabled_default = False
    _attr_should_poll = False
    _unrecorded_attributes = frozenset({"calls"})

    def __init__(self, hub: CallHistoryHub) -> None:
        self._hub = hub

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._hub.async_add_listener(self.async_write_ha_state))

    @property
    def native_value(self) -> str | None:
        return _newest(self._hub.combined())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"calls": self._hub.combined()}
