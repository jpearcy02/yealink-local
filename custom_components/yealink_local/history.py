"""Per-phone call history, kept on disk, plus the shared view for the combined sensor."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey

from .const import DEFAULT_HISTORY_SIZE, DOMAIN
from .pyyealink import CallEventType, CallHistory, CallInfo, CallState

STORAGE_VERSION = 1
SAVE_DELAY = 5  # seconds; a call's events arrive in a burst


class CallHistoryHub:
    """All loaded phones' histories (feeds the combined sensor)."""

    def __init__(self) -> None:
        self.managers: dict[str, CallHistoryManager] = {}
        self._listeners: list[CALLBACK_TYPE] = []
        # Combined sensor ownership: whichever phone's sensor platform adds it.
        self.adders: dict[str, Callable[[list[Any]], None]] = {}
        self.combined_owner: str | None = None

    @callback
    def async_add_listener(self, listener: CALLBACK_TYPE) -> CALLBACK_TYPE:
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    @callback
    def async_notify(self) -> None:
        for listener in list(self._listeners):
            listener()

    def combined(self) -> list[dict[str, Any]]:
        calls = [{**call, "phone": m.title}
                 for m in self.managers.values() for call in m.history.as_list()]
        calls.sort(key=lambda c: c["started"], reverse=True)
        size = max((m.history.size for m in self.managers.values()), default=DEFAULT_HISTORY_SIZE)
        return calls[:size]


HUB_KEY: HassKey[CallHistoryHub] = HassKey(f"{DOMAIN}_history")


def get_hub(hass: HomeAssistant) -> CallHistoryHub:
    if (hub := hass.data.get(HUB_KEY)) is None:
        hub = hass.data[HUB_KEY] = CallHistoryHub()
    return hub


def _store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.history.{entry_id}")


async def async_remove_history(hass: HomeAssistant, entry_id: str) -> None:
    await _store(hass, entry_id).async_remove()


class CallHistoryManager:
    """One phone's history: fed by call events, saved shortly after each change."""

    def __init__(self, hass: HomeAssistant, entry_id: str, size: int) -> None:
        self.hass = hass
        self.entry_id = entry_id
        self.history = CallHistory(size)
        self._store = _store(hass, entry_id)
        self._listeners: list[CALLBACK_TYPE] = []
        self._dirty = False

    @property
    def title(self) -> str:
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        return entry.title if entry else self.entry_id

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        self.history = CallHistory.from_list(self.history.size, data.get("calls") or [])

    @callback
    def async_start(self, coordinator) -> CALLBACK_TYPE:
        """Follow the phone's call events; returns the undo callback."""
        hub = get_hub(self.hass)
        hub.managers[self.entry_id] = self
        was_busy = False

        @callback
        def on_call(event: CallEventType, call: CallInfo | None) -> None:
            if self.history.apply(event, call, dt_util.utcnow()):
                self._changed()

        @callback
        def on_update() -> None:
            nonlocal was_busy
            busy = bool(coordinator.data and coordinator.data.call_state is not CallState.IDLE)
            if was_busy and not busy and self.history.idle(dt_util.utcnow()):
                self._changed()
            was_busy = busy

        undo_call = coordinator.async_add_call_listener(on_call)
        undo_update = coordinator.async_add_listener(on_update)

        @callback
        def stop() -> None:
            undo_call()
            undo_update()
            hub.managers.pop(self.entry_id, None)
            hub.async_notify()

        hub.async_notify()
        return stop

    @callback
    def async_add_listener(self, listener: CALLBACK_TYPE) -> CALLBACK_TYPE:
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    def _data(self) -> dict[str, Any]:
        self._dirty = False
        return {"calls": self.history.as_list()}

    async def async_flush(self) -> None:
        """Write now (unload / reload); the delayed save may not have run yet."""
        if self._dirty:
            await self._store.async_save(self._data())

    @callback
    def _changed(self) -> None:
        self._dirty = True
        self._store.async_delay_save(self._data, SAVE_DELAY)
        for listener in list(self._listeners):
            listener()
        get_hub(self.hass).async_notify()
