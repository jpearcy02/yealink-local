"""DND switch."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import YealinkConfigEntry
from .entity import YealinkEntity
from .pyyealink import Command, YealinkError

PARALLEL_UPDATES = 1


async def async_setup_entry(hass: HomeAssistant, entry: YealinkConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    async_add_entities([YealinkDndSwitch(entry)])


class YealinkDndSwitch(YealinkEntity, SwitchEntity):
    """Phone-local DND (verified DNDOn/DNDOff on AX; docs/hardware-notes.md)."""

    def __init__(self, entry: YealinkConfigEntry) -> None:
        super().__init__(entry, "dnd")

    @property
    def is_on(self) -> bool | None:
        return self.coordinator.data.dnd

    async def _set(self, on: bool) -> None:
        try:
            await self.client.send_command(Command.DND_ON if on else Command.DND_OFF)
        except YealinkError as err:
            raise HomeAssistantError(f"Could not change DND: {err}") from err
        # Optimistic; the dnd_on/dnd_off push (or the next poll) confirms it.
        self.coordinator.async_set_optimistic(dnd=on)
        if self.client.supports_status:
            await self.coordinator.async_request_refresh()

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set(False)
