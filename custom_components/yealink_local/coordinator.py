"""Coordinator: one PhoneState per phone, fed by polling AND push events."""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    CONF_POLL_INTERVAL,
    CONF_WRITES_IGNORED_FW,
    DEFAULT_POLL_INTERVAL,
    DOMAIN,
    ISSUE_BLOCKED,
    ISSUE_UNREACHABLE,
    LOGGER,
    MAX_RECENT_EVENTS,
    PUSH_CHECK_INTERVAL,
    UNREACHABLE_REPAIR_AFTER,
)
from .pyyealink import (
    CallEventType,
    CallInfo,
    PhoneState,
    PushEvent,
    YealinkAuthError,
    YealinkBlockedError,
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
    history: Any = None  # history.CallHistoryManager (import cycle)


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
        # push health (see push.py); None = unknown / not managed by HA
        self.push_problem: bool | None = None
        self.push_lock = asyncio.Lock()
        self._last_push_check: float | None = None
        self.unreachable_since: datetime | None = None

    @property
    def config_writes_ignored(self) -> bool:
        """The phone silently ignored every Action URL write (on this firmware).

        From then on we only check, and ask the user to enter the URLs by hand.
        """
        seen_on = self.config_entry.data.get(CONF_WRITES_IGNORED_FW)
        if seen_on is None:
            return False
        firmware = self.data.firmware if self.data else None
        return not firmware or not seen_on or firmware == seen_on

    @callback
    def async_mark_config_writes_ignored(self) -> None:
        firmware = (self.data.firmware if self.data else None) or ""
        self.hass.config_entries.async_update_entry(
            self.config_entry,
            data={**self.config_entry.data, CONF_WRITES_IGNORED_FW: firmware})

    async def _async_update_data(self) -> PhoneState:
        state = self.data or PhoneState()
        if not self.client.supports_status:
            return state  # legacy transports: push-only
        try:
            status = await self.client.get_status()
        except YealinkAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except YealinkBlockedError as err:
            self._set_issue(ISSUE_BLOCKED, True)
            self._note_unreachable()
            raise UpdateFailed(str(err)) from err
        except YealinkError as err:
            self._note_unreachable()
            raise UpdateFailed(str(err)) from err
        self._note_reachable()
        return merge_status(state, status)

    # ------------------------------------------------------------------
    # health
    # ------------------------------------------------------------------
    def _set_issue(self, kind: str, active: bool) -> None:
        from .push import async_set_issue  # circular: push imports this module

        async_set_issue(self.hass, self.config_entry, kind, active)

    def _note_unreachable(self) -> None:
        now = dt_util.utcnow()
        if self.unreachable_since is None:
            self.unreachable_since = now
        elif now - self.unreachable_since >= UNREACHABLE_REPAIR_AFTER:
            self._set_issue(ISSUE_UNREACHABLE, True)

    def _note_reachable(self) -> None:
        came_back = self.unreachable_since is not None
        self.unreachable_since = None
        self._set_issue(ISSUE_UNREACHABLE, False)
        self._set_issue(ISSUE_BLOCKED, False)
        due = self._last_push_check is not None and             time.monotonic() - self._last_push_check >= PUSH_CHECK_INTERVAL.total_seconds()
        if came_back or due:
            self.async_schedule_push_check()

    @callback
    def async_schedule_push_check(self) -> None:
        from .push import async_check_push

        self.mark_push_checked()  # don't schedule twice while one is running
        self.config_entry.async_create_background_task(
            self.hass, async_check_push(self.hass, self.config_entry),
            f"{DOMAIN}_push_check_{self.config_entry.entry_id}")

    def mark_push_checked(self) -> None:
        self._last_push_check = time.monotonic()

    @callback
    def async_set_push_problem(self, problem: bool | None) -> None:
        if problem != self.push_problem:
            self.push_problem = problem
            self.async_update_listeners()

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
