"""Diagnostics (credentials, webhook id and phone numbers redacted)."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant

from .const import CONF_MAC, CONF_PROVISIONED_URL, CONF_WEBHOOK_BASE_URL, CONF_WEBHOOK_ID
from .coordinator import YealinkConfigEntry

TO_REDACT = {
    CONF_PASSWORD, CONF_USERNAME, CONF_HOST, CONF_MAC, CONF_WEBHOOK_ID, CONF_PROVISIONED_URL,
    CONF_WEBHOOK_BASE_URL, "number", "name", "active_call", "last_caller", "last_missed",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: YealinkConfigEntry
) -> dict[str, Any]:
    runtime = entry.runtime_data
    state = runtime.coordinator.data
    client = runtime.client
    return {
        "entry": async_redact_data({"data": dict(entry.data), "options": dict(entry.options)},
                                   TO_REDACT),
        "transport": client.transport.type.value if client.transport else None,
        "supports_status": client.supports_status,
        "last_update_success": runtime.coordinator.last_update_success,
        "state": async_redact_data(asdict(state), TO_REDACT) if state else None,
        "recent_event_types": list(runtime.coordinator.recent_events),
    }
