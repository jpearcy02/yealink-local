"""Actions: dial, call_forward, send_key."""

from __future__ import annotations

import voluptuous as vol

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr

from .const import DOMAIN
from .coordinator import YealinkConfigEntry
from .pyyealink import ForwardMode, YealinkError, YealinkUnsupportedError
from .pyyealink.transports import KEY_RE, NUMBER_RE

ATTR_DEVICE_ID = "device_id"

DIAL_SCHEMA = vol.Schema({
    vol.Required(ATTR_DEVICE_ID): cv.string,
    vol.Required("number"): vol.All(cv.string, vol.Match(NUMBER_RE)),
    vol.Optional("outgoing_uri"): vol.All(cv.string, vol.Match(r"^[\w.@:+-]{1,128}$")),
})

FORWARD_SCHEMA = vol.Schema({
    vol.Required(ATTR_DEVICE_ID): cv.string,
    vol.Required("mode"): vol.In([m.value for m in ForwardMode]),
    vol.Required("enabled"): cv.boolean,
    vol.Optional("target"): vol.All(cv.string, vol.Match(NUMBER_RE)),
    vol.Optional("ring_times"): vol.All(vol.Coerce(int), vol.Range(min=1, max=20)),
})

SEND_KEY_SCHEMA = vol.Schema({
    vol.Required(ATTR_DEVICE_ID): cv.string,
    vol.Required("key"): vol.All(cv.string, vol.Match(KEY_RE)),
})


def _entry_for_device(hass: HomeAssistant, device_id: str) -> YealinkConfigEntry:
    device = dr.async_get(hass).async_get(device_id)
    if device:
        for entry_id in device.config_entries:
            entry = hass.config_entries.async_get_entry(entry_id)
            if entry and entry.domain == DOMAIN:
                if entry.state is not ConfigEntryState.LOADED:
                    raise ServiceValidationError(f"{entry.title} is not loaded")
                return entry
    raise ServiceValidationError(f"{device_id} is not a Yealink Local device")


async def _run(coro) -> None:
    try:
        await coro
    except YealinkUnsupportedError as err:
        raise ServiceValidationError(str(err)) from err
    except ValueError as err:
        raise ServiceValidationError(str(err)) from err
    except YealinkError as err:
        raise HomeAssistantError(str(err)) from err


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    async def dial(call: ServiceCall) -> None:
        entry = _entry_for_device(hass, call.data[ATTR_DEVICE_ID])
        await _run(entry.runtime_data.client.dial(call.data["number"],
                                                  call.data.get("outgoing_uri")))

    async def call_forward(call: ServiceCall) -> None:
        entry = _entry_for_device(hass, call.data[ATTR_DEVICE_ID])
        enabled = call.data["enabled"]
        if enabled and not call.data.get("target"):
            raise ServiceValidationError("target is required when enabling forward")
        await _run(entry.runtime_data.client.set_forward(
            ForwardMode(call.data["mode"]), enabled, call.data.get("target"),
            call.data.get("ring_times")))
        await entry.runtime_data.coordinator.async_request_refresh()

    async def send_key(call: ServiceCall) -> None:
        entry = _entry_for_device(hass, call.data[ATTR_DEVICE_ID])
        await _run(entry.runtime_data.client.send_key(call.data["key"]))

    hass.services.async_register(DOMAIN, "dial", dial, schema=DIAL_SCHEMA)
    hass.services.async_register(DOMAIN, "call_forward", call_forward, schema=FORWARD_SCHEMA)
    hass.services.async_register(DOMAIN, "send_key", send_key, schema=SEND_KEY_SCHEMA)
