"""Webhook receiving Yealink Action URL pushes.

Security model (docs/hardware-notes.md, verified against HA source 2026-12-06):

* ``local_only`` is NOT used: HA's ``is_local`` only accepts RFC1918 /
  loopback / link-local, so phones on e.g. 100.64.0.0/10 (CGNAT space) would
  be dropped silently.
* Instead: unguessable 64-hex webhook id + source IP must equal the phone's
  configured host (unless disabled in options) + MAC cross-check against the
  User-Agent when we know the phone's MAC.
* Phones send GET, which is not in HA's default allowed methods.
* Always answer 200 so a misbehaving phone never retries/loops.
"""

from __future__ import annotations

from aiohttp import web

from homeassistant.components import webhook
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.network import NoURLAvailableError, get_url

from .const import (
    CONF_CHECK_SOURCE,
    CONF_MAC,
    CONF_MODEL,
    CONF_REPORTS_METRICS,
    CONF_WEBHOOK_BASE_URL,
    CONF_WEBHOOK_ID,
    DOMAIN,
    LOGGER,
)
from .coordinator import YealinkConfigEntry
from .pyyealink import expand_compact, normalize_mac, parse_push


def webhook_url(hass: HomeAssistant, entry: YealinkConfigEntry) -> str:
    """URL the phone should call (no query string).

    Plain-HTTP internal URL by default; overridable in options because the
    phone must reach HA directly (no cloud, HTTPS may fail on old firmware).
    """
    base = entry.options.get(CONF_WEBHOOK_BASE_URL)
    if not base:
        # Raises NoURLAvailableError if HA has no usable URL; caller handles it.
        try:
            base = get_url(hass, allow_external=False, allow_cloud=False,
                           prefer_external=False)
        except NoURLAvailableError:
            base = get_url(hass, allow_cloud=False, prefer_external=False)
    return f"{base.rstrip('/')}/api/webhook/{entry.data[CONF_WEBHOOK_ID]}"


def async_register_webhook(hass: HomeAssistant, entry: YealinkConfigEntry) -> None:
    webhook.async_register(
        hass,
        DOMAIN,
        f"Yealink {entry.title}",
        entry.data[CONF_WEBHOOK_ID],
        _make_handler(entry),
        local_only=False,
        allowed_methods=("GET", "POST"),
    )


def async_unregister_webhook(hass: HomeAssistant, entry: YealinkConfigEntry) -> None:
    webhook.async_unregister(hass, entry.data[CONF_WEBHOOK_ID])


def _make_handler(entry: YealinkConfigEntry):
    async def handle(hass: HomeAssistant, webhook_id: str,
                     request: web.Request) -> web.Response:
        try:
            await _handle(hass, entry, request)
        except Exception:  # never let a phone see an error
            LOGGER.exception("Error handling Yealink push for %s", entry.title)
        return web.Response(status=200, text="OK")

    return handle


async def _handle(hass: HomeAssistant, entry: YealinkConfigEntry, request: web.Request) -> None:
    query = dict(request.query)
    if request.method == "POST" and request.can_read_body:
        query.update(dict(await request.post()))
    query = expand_compact(query)
    event = parse_push(query, request.headers.get("User-Agent"))
    if not event.event:
        LOGGER.debug("Push without event name ignored: %s", request.path_qs)
        return

    known_mac = entry.data.get(CONF_MAC)
    event_mac = event.ua_mac or event.mac
    if known_mac and event_mac and normalize_mac(known_mac) != event_mac:
        LOGGER.warning("Push for %s rejected: MAC %s does not match", entry.title, event_mac)
        return

    source = request.remote
    host = entry.data[CONF_HOST].split(":")[0]
    if entry.options.get(CONF_CHECK_SOURCE, True) and source != host:
        # Allow a moved phone only when its MAC proves identity (ip_change / DHCP).
        if not (known_mac and event_mac == normalize_mac(known_mac)):
            LOGGER.warning("Push for %s rejected: source %s is not %s", entry.title, source, host)
            return
        LOGGER.info("Yealink %s moved from %s to %s", entry.title, host, source)
        _update_entry(hass, entry, host=source)

    if not known_mac and event_mac:
        _update_entry(hass, entry, mac=event_mac)

    _learn_metrics_support(hass, entry, query)
    if not entry.data.get(CONF_MODEL) and (model := event.ua_model or event.model):
        _learn_model(hass, entry, model)

    entry.runtime_data.coordinator.async_handle_push(event)


def _learn_metrics_support(hass: HomeAssistant, entry: YealinkConfigEntry,
                           query: dict[str, str]) -> None:
    """Remember whether the phone substitutes $battery_percentage.

    Unsupported -> reload so the battery / Wi-Fi sensors are removed.
    """
    raw = query.get("bat")
    if not raw:
        return  # absent or empty for this event: nothing learned
    supported = not raw.startswith("$")
    if entry.data.get(CONF_REPORTS_METRICS) == supported:
        return
    LOGGER.info("Yealink %s %s battery/Wi-Fi values", entry.title,
                "reports" if supported else "does not report")
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_REPORTS_METRICS: supported})
    if not supported:
        hass.config_entries.async_schedule_reload(entry.entry_id)


def _learn_model(hass: HomeAssistant, entry: YealinkConfigEntry, model: str) -> None:
    """Phones whose login page has no model (T21P E2) report it in every push."""
    LOGGER.info("Yealink %s identified itself as %s", entry.title, model)
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_MODEL: model})
    device_registry = dr.async_get(hass)
    if device := device_registry.async_get_device(identifiers={(DOMAIN, entry.entry_id)}):
        device_registry.async_update_device(device.id, model=model)


def _update_entry(hass: HomeAssistant, entry: YealinkConfigEntry, *, host: str | None = None,
                  mac: str | None = None) -> None:
    data = dict(entry.data)
    unique_id = entry.unique_id
    if host:
        port = data[CONF_HOST].partition(":")[2]
        data[CONF_HOST] = f"{host}:{port}" if port else host
        entry.runtime_data.client.host = data[CONF_HOST]
    if mac:
        data[CONF_MAC] = mac
        unique_id = unique_id or mac
        device_registry = dr.async_get(hass)
        if device := device_registry.async_get_device(identifiers={(DOMAIN, entry.entry_id)}):
            device_registry.async_update_device(
                device.id, merge_connections={(dr.CONNECTION_NETWORK_MAC, mac)})
    hass.config_entries.async_update_entry(entry, data=data, unique_id=unique_id)
