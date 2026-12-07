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
from homeassistant.helpers.network import NoURLAvailableError
from homeassistant.helpers.typing import ConfigType

from .const import (
    CONF_PROVISION_PUSH,
    CONF_PROVISIONED_URL,
    CONF_TRANSPORT,
    CONF_USE_HTTPS,
    CONF_WEBHOOK_ID,
    DOMAIN,
    LOGGER,
)
from .coordinator import YealinkConfigEntry, YealinkCoordinator, YealinkRuntimeData
from .pyyealink import (
    DEFAULT_EVENTS,
    TransportType,
    YealinkAuthError,
    YealinkBlockedError,
    YealinkClient,
    YealinkError,
    build_action_url,
)
from .services import async_setup_services
from .webhook import async_register_webhook, async_unregister_webhook, webhook_url

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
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
    entry.runtime_data = YealinkRuntimeData(client, coordinator, entry.data[CONF_WEBHOOK_ID])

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

    if entry.options.get(CONF_PROVISION_PUSH, True) and client.transport and \
            client.transport.supports_config:
        entry.async_create_background_task(
            hass, _async_provision(hass, entry), f"{DOMAIN}_provision_{entry.entry_id}")
    return True


async def _async_provision(hass: HomeAssistant, entry: YealinkConfigEntry) -> None:
    """Point the phone's Action URLs at our webhook (only when the URL changed)."""
    try:
        url = webhook_url(hass, entry)
    except NoURLAvailableError:
        LOGGER.warning("Cannot provision Action URLs on %s: Home Assistant has no URL the "
                       "phone can reach; set one in the integration options", entry.title)
        return
    client = entry.runtime_data.client
    expected = build_action_url(url, "incoming_call")
    if entry.data.get(CONF_PROVISIONED_URL) == url:
        # Cheap check that the phone still has our URLs (a firmware update or
        # factory reset can wipe them): read one back, re-provision if it differs.
        try:
            current = await client.get_config(["action_url.incoming_call"])
        except YealinkError as err:
            LOGGER.debug("Action URL check on %s skipped: %s", entry.title, err)
            return
        if current.get("action_url.incoming_call") == expected:
            return
        LOGGER.info("Action URLs on %s were changed or reset; re-provisioning", entry.title)
    try:
        failed = await client.provision_action_urls(
            {event: build_action_url(url, event) for event in DEFAULT_EVENTS})
    except (YealinkBlockedError, YealinkAuthError) as err:
        LOGGER.warning("Could not provision Action URLs on %s: %s", entry.title, err)
        return
    except YealinkError as err:
        LOGGER.info("Action URL provisioning on %s deferred: %s", entry.title, err)
        return
    if failed:
        LOGGER.warning("Action URLs not applied on %s for: %s", entry.title, ", ".join(failed))
        return
    LOGGER.info("Provisioned %d Action URLs on %s", len(DEFAULT_EVENTS), entry.title)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_PROVISIONED_URL: url})


async def async_unload_entry(hass: HomeAssistant, entry: YealinkConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
