"""Binary sensors: ringing, in call."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.binary_sensor import BinarySensorEntity, BinarySensorEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import YealinkConfigEntry
from .entity import YealinkEntity
from .pyyealink import CallState, PhoneState

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class YealinkBinaryDescription(BinarySensorEntityDescription):
    is_on_fn: Callable[[PhoneState], bool]


BINARY_SENSORS = (
    YealinkBinaryDescription(key="ringing",
                             is_on_fn=lambda s: s.call_state is CallState.RINGING),
    YealinkBinaryDescription(key="in_call",
                             is_on_fn=lambda s: s.call_state in (CallState.IN_CALL,
                                                                 CallState.HELD)),
)


async def async_setup_entry(hass: HomeAssistant, entry: YealinkConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    async_add_entities(YealinkBinarySensor(entry, d) for d in BINARY_SENSORS)


class YealinkBinarySensor(YealinkEntity, BinarySensorEntity):
    entity_description: YealinkBinaryDescription

    def __init__(self, entry: YealinkConfigEntry, description: YealinkBinaryDescription) -> None:
        super().__init__(entry, description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool:
        return self.entity_description.is_on_fn(self.coordinator.data)
