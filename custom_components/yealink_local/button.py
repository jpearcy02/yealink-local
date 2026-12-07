"""Buttons: answer, hang up, mute, hold, volume, reboot."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components.button import ButtonDeviceClass, ButtonEntity, ButtonEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import YealinkConfigEntry
from .entity import YealinkEntity
from .pyyealink import Command, YealinkError

PARALLEL_UPDATES = 1


@dataclass(frozen=True, kw_only=True)
class YealinkButtonDescription(ButtonEntityDescription):
    command: Command


BUTTONS = (
    YealinkButtonDescription(key="answer", command=Command.ANSWER),
    YealinkButtonDescription(key="hang_up", command=Command.HANGUP),
    # MUTE and HOLD are toggles on the phone (press again to undo).
    YealinkButtonDescription(key="mute", command=Command.MUTE),
    YealinkButtonDescription(key="hold", command=Command.HOLD),
    YealinkButtonDescription(key="volume_up", command=Command.VOLUME_UP,
                             entity_registry_enabled_default=False),
    YealinkButtonDescription(key="volume_down", command=Command.VOLUME_DOWN,
                             entity_registry_enabled_default=False),
    YealinkButtonDescription(key="reboot", command=Command.REBOOT,
                             device_class=ButtonDeviceClass.RESTART,
                             entity_category=EntityCategory.CONFIG),
)


async def async_setup_entry(hass: HomeAssistant, entry: YealinkConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    transport = entry.runtime_data.client.transport
    async_add_entities(YealinkButton(entry, d) for d in BUTTONS
                       if transport is None or d.command in transport.keys)


class YealinkButton(YealinkEntity, ButtonEntity):
    entity_description: YealinkButtonDescription

    def __init__(self, entry: YealinkConfigEntry, description: YealinkButtonDescription) -> None:
        super().__init__(entry, description.key)
        self.entity_description = description

    @property
    def available(self) -> bool:
        # Commands don't depend on the last poll succeeding (handset may be asleep).
        return True

    async def async_press(self) -> None:
        try:
            await self.client.send_command(self.entity_description.command)
        except YealinkError as err:
            raise HomeAssistantError(
                f"{self.entity_description.key} failed: {err}") from err
