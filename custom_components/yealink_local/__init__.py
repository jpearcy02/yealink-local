"""Yealink Local: control Yealink IP phones over their local HTTP APIs."""

from __future__ import annotations

from homeassistant.const import (
    CONF_HOST,
    CONF_PASSWORD,
    CONF_USERNAME,
    CONF_VERIFY_SSL,
    Platform,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.typing import ConfigType

from .const import (
    CONF_HISTORY_SIZE,
    CONF_TRANSPORT,
    CONF_USE_HTTPS,
    CONF_WEBHOOK_ID,
    DEFAULT_HISTORY_SIZE,
    DOMAIN,
    LOGGER,
)
from .coordinator import YealinkConfigEntry, YealinkCoordinator, YealinkRuntimeData
from .history import CallHistoryManager, async_remove_history
from .push import async_clear_issues
from .pyyealink import TransportType, YealinkClient
from .services import async_setup_services
from .webhook import async_register_webhook, async_unregister_webhook

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CAMERA,
    Platform.EVENT,
    Platform.SENSOR,
    Platform.SWITCH,
]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    async_setup_services(hass)
    return True


def create_client(hass: HomeAssistant, data: dict) -> YealinkClient:
    # Own session: Yealink can send headers larger than aiohttp's 8 KiB default
    # (ha-yealink lesson) and phones use self-signed certificates.
    session = async_create_clientsession(
        hass,
        verify_ssl=data.get(CONF_VERIFY_SSL, False),
        max_line_size=65536,
        max_field_size=65536,
    )
    transport = data.get(CONF_TRANSPORT)
    return YealinkClient(
        session,
        data[CONF_HOST],
        data[CONF_USERNAME],
        data[CONF_PASSWORD],
        use_https=data.get(CONF_USE_HTTPS, True),
        verify_ssl=data.get(CONF_VERIFY_SSL, False),
        transport=TransportType(transport) if transport else None,
    )


async def async_setup_entry(hass: HomeAssistant, entry: YealinkConfigEntry) -> bool:
    client = create_client(hass, dict(entry.data))
    coordinator = YealinkCoordinator(hass, entry, client)
    history = CallHistoryManager(
        hass, entry.entry_id, entry.options.get(CONF_HISTORY_SIZE, DEFAULT_HISTORY_SIZE))
    await history.async_load()
    entry.runtime_data = YealinkRuntimeData(client, coordinator, entry.data[CONF_WEBHOOK_ID],
                                            history)
    entry.async_on_unload(history.async_start(coordinator))

    # A sleeping/offline handset must not block setup once it is configured:
    # push events will bring it to life. Only auth failures are fatal.
    try:
        await coordinator.async_config_entry_first_refresh()
    except ConfigEntryAuthFailed:
        raise
    except ConfigEntryNotReady:
        LOGGER.info("Yealink %s not reachable at startup; waiting for push/poll", entry.title)

    async_register_webhook(hass, entry)
    entry.async_on_unload(lambda: async_unregister_webhook(hass, entry))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Verify / provision the phone's Action URLs (background: ~6 s when writing).
    coordinator.async_schedule_push_check()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: YealinkConfigEntry) -> bool:
    await entry.runtime_data.history.async_flush()
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: YealinkConfigEntry) -> None:
    async_clear_issues(hass, entry)
    await async_remove_history(hass, entry.entry_id)
