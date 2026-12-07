"""Binary sensors: ringing, in call, event push problem."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import YealinkConfigEntry
from .entity import YealinkEntity
from .push import push_managed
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
    entities: list[BinarySensorEntity] = [YealinkBinarySensor(entry, d) for d in BINARY_SENSORS]
    if push_managed(entry):
        entities.append(YealinkPushProblemSensor(entry))
    async_add_entities(entities)


class YealinkBinarySensor(YealinkEntity, BinarySensorEntity):
    entity_description: YealinkBinaryDescription

    def __init__(self, entry: YealinkConfigEntry, description: YealinkBinaryDescription) -> None:
        super().__init__(entry, description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool:
        return self.entity_description.is_on_fn(self.coordinator.data)


class YealinkPushProblemSensor(YealinkEntity, BinarySensorEntity):
    """On when the phone's Action URLs no longer point at Home Assistant.

    Checked hourly and when the phone comes back online (see push.py); HA
    re-provisions automatically, so this only stays on when that fails.
    """

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, entry: YealinkConfigEntry) -> None:
        super().__init__(entry, "event_push")

    @property
    def available(self) -> bool:
        return True  # verdict comes from the last check, not the last poll

    @property
    def is_on(self) -> bool | None:
        return self.coordinator.push_problem
