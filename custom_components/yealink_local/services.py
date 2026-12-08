"""Actions: dial, call_forward, send_key, get_config, set_config."""

from __future__ import annotations

import voluptuous as vol

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr

from .const import CONF_MODEL, DOMAIN
from .coordinator import YealinkConfigEntry
from .pyyealink import (
    ForwardMode,
    YealinkError,
    YealinkNotConfirmedError,
    YealinkUnsupportedError,
)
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

# Phone config parameter names, e.g. "features.dnd.enable", "action_url.incoming_call".
CONFIG_KEY_RE = r"^[A-Za-z0-9_.]{1,128}$"
MAX_CONFIG_KEYS = 50


def _config_value(value) -> str:
    """YAML gives bools/ints; the phone stores strings ("1"/"0" for switches)."""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float, str)):
        text = str(value)
        if text == "":
            raise vol.Invalid("empty values are ignored by the phone")
        if len(text) > 1024:
            raise vol.Invalid("value too long")
        return text
    raise vol.Invalid("value must be text, a number or a boolean")


GET_CONFIG_SCHEMA = vol.Schema({
    vol.Required(ATTR_DEVICE_ID): cv.string,
    vol.Required("keys"): vol.All(cv.ensure_list, vol.Length(min=1, max=MAX_CONFIG_KEYS),
                                  [vol.All(cv.string, vol.Match(CONFIG_KEY_RE))]),
})

SET_CONFIG_SCHEMA = vol.Schema({
    vol.Required(ATTR_DEVICE_ID): cv.string,
    vol.Required("values"): vol.All(
        dict, vol.Length(min=1, max=MAX_CONFIG_KEYS),
        {vol.Match(CONFIG_KEY_RE): _config_value}),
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

    async def get_config(call: ServiceCall) -> ServiceResponse:
        entry = _entry_for_device(hass, call.data[ATTR_DEVICE_ID])
        keys = list(dict.fromkeys(call.data["keys"]))
        try:
            values = await entry.runtime_data.client.get_config(keys)
        except YealinkUnsupportedError as err:
            raise ServiceValidationError(str(err)) from err
        except YealinkError as err:
            raise HomeAssistantError(str(err)) from err
        return {"values": {k: values[k] for k in keys if k in values}}

    async def set_config(call: ServiceCall) -> None:
        entry = _entry_for_device(hass, call.data[ATTR_DEVICE_ID])
        runtime = entry.runtime_data
        if runtime.coordinator.config_writes_ignored:
            raise ServiceValidationError(
                f"{entry.title} ignores remote setting changes (seen on T21P E2 firmware "
                "52.84); change the setting on the phone's web page instead")
        values: dict[str, str] = call.data["values"]
        try:
            await runtime.client.set_config_verified(values)
        except YealinkNotConfirmedError as err:
            model = (entry.data.get(CONF_MODEL) or "").upper()
            if model.startswith("T21P") and all(
                    got is not None for got in err.readback.values()):
                hint = ("this model ignores remote setting changes (seen on T21P E2 "
                        "firmware 52.84); change it on the phone's web page")
            elif any("&" in values[k] for k in err.readback):
                hint = "some phones (T46S) cut values at '&'"
            else:
                hint = ("the phone answered but did not store it: some settings are "
                        "read-only remotely, or locked by auto-provisioning")
            raise HomeAssistantError(f"{err}. {hint}") from err
        except (YealinkUnsupportedError, ValueError) as err:
            raise ServiceValidationError(str(err)) from err
        except YealinkError as err:
            raise HomeAssistantError(str(err)) from err
        await runtime.coordinator.async_request_refresh()

    hass.services.async_register(DOMAIN, "dial", dial, schema=DIAL_SCHEMA)
    hass.services.async_register(DOMAIN, "call_forward", call_forward, schema=FORWARD_SCHEMA)
    hass.services.async_register(DOMAIN, "send_key", send_key, schema=SEND_KEY_SCHEMA)
    hass.services.async_register(DOMAIN, "get_config", get_config, schema=GET_CONFIG_SCHEMA,
                                 supports_response=SupportsResponse.ONLY)
    hass.services.async_register(DOMAIN, "set_config", set_config, schema=SET_CONFIG_SCHEMA)
