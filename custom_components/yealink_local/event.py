"""Call event entity (incoming, outgoing, answered, ended, missed, ...)."""

from __future__ import annotations

from homeassistant.components.event import EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import YealinkConfigEntry
from .entity import YealinkEntity
from .pyyealink import CallEventType, CallInfo

PARALLEL_UPDATES = 0


async def async_setup_entry(hass: HomeAssistant, entry: YealinkConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    async_add_entities([YealinkCallEvent(entry)])


class YealinkCallEvent(YealinkEntity, EventEntity):
    _attr_event_types = [t.value for t in CallEventType]

    def __init__(self, entry: YealinkConfigEntry) -> None:
        super().__init__(entry, "call")

    @property
    def available(self) -> bool:
        return True

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self.coordinator.async_add_call_listener(self._on_call))

    @callback
    def _on_call(self, event_type: CallEventType, call: CallInfo | None) -> None:
        attrs = {}
        if call:
            attrs = {"number": call.number, "name": call.name, "call_id": call.call_id,
                     "direction": call.direction}
        self._trigger_event(event_type.value, attrs)
        self.async_write_ha_state()
