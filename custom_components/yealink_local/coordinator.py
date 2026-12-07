"""Coordinator: one PhoneState per phone, fed by polling AND push events."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    CONF_POLL_INTERVAL,
    DEFAULT_POLL_INTERVAL,
    DOMAIN,
    LOGGER,
    MAX_RECENT_EVENTS,
)
from .pyyealink import (
    CallEventType,
    CallInfo,
    PhoneState,
    PushEvent,
    YealinkAuthError,
    YealinkClient,
    YealinkError,
    apply_event,
    merge_status,
)

type CallListener = Callable[[CallEventType, CallInfo | None], None]


@dataclass
class YealinkRuntimeData:
    client: YealinkClient
    coordinator: YealinkCoordinator
    webhook_id: str


type YealinkConfigEntry = ConfigEntry[YealinkRuntimeData]


class YealinkCoordinator(DataUpdateCoordinator[PhoneState]):
    """Poll owns slow fields (DND, forward, firmware); push owns call fields.

    See docs/hardware-notes.md ``async_handle_push`` is called from the webhook.
    """

    config_entry: YealinkConfigEntry

    def __init__(self, hass: HomeAssistant, entry: YealinkConfigEntry,
                 client: YealinkClient) -> None:
        interval = entry.options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL)
        super().__init__(
            hass,
            LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {client.host}",
            update_interval=timedelta(seconds=interval) if client.supports_status else None,
            always_update=False,
        )
        self.client = client
        self.data = PhoneState()
        self.recent_events: deque[str] = deque(maxlen=MAX_RECENT_EVENTS)
        self._call_listeners: list[CallListener] = []

    async def _async_update_data(self) -> PhoneState:
        state = self.data or PhoneState()
        if not self.client.supports_status:
            return state  # legacy transports: push-only
        try:
            status = await self.client.get_status()
        except YealinkAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except YealinkError as err:
            raise UpdateFailed(str(err)) from err
        return merge_status(state, status)

    # ------------------------------------------------------------------
    @callback
    def async_add_call_listener(self, listener: CallListener) -> CALLBACK_TYPE:
        self._call_listeners.append(listener)

        @callback
        def remove() -> None:
            self._call_listeners.remove(listener)

        return remove

    @callback
    def async_handle_push(self, event: PushEvent) -> None:
        self.recent_events.append(event.event)
        new_state, call_event, call = apply_event(self.data or PhoneState(), event)
        self.async_set_updated_data(new_state)
        if call_event:
            for listener in list(self._call_listeners):
                listener(call_event, call)

    @callback
    def async_set_optimistic(self, **changes) -> None:
        """Apply an expected change immediately (confirmed later by push/poll)."""
        self.async_set_updated_data(replace(self.data or PhoneState(), **changes))
