"""Config flow for Yealink Local.

Steps (docs/hardware-notes.md):

1. ``user``: host + credentials. Probe the phone (read-only) and detect the
   command transport. A blocked IP is reported as "blocked" (AX answers 404
   without an auth challenge), not "unsupported".
2. ``remote_control`` (servlet phones): the first action key triggers the
   on-phone "Allow Remote Control?" prompt, and keys are silently ignored
   until it is accepted. We toggle DND and read it back to prove control.
3. ``push``: opt in to auto-provisioning the phone's Action URLs.

Discovery: DHCP (Yealink MAC prefixes) opens ``user`` with the address filled in;
a known phone (unique_id = MAC, learned from its first push) gets its host updated.

``reconfigure`` changes the address / login / API of an existing phone;
``reauth`` handles a changed password.
"""

from __future__ import annotations

import secrets
from collections.abc import Mapping
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult, OptionsFlow

try:  # HA 2025.8+: reloads the entry after the options are saved
    from homeassistant.config_entries import OptionsFlowWithReload as _OptionsBase
except ImportError:  # pragma: no cover
    _OptionsBase = OptionsFlow  # type: ignore[misc,assignment]
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME, CONF_VERIFY_SSL
from homeassistant.core import callback
try:  # HA 2025.1+
    from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
except ImportError:  # pragma: no cover
    from homeassistant.components.dhcp import DhcpServiceInfo  # type: ignore[no-redef]
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from . import create_client
from .const import (
    API_MODE_AUTO,
    CONF_API_MODE,
    CONF_CHECK_SOURCE,
    CONF_HISTORY_SIZE,
    CONF_MAC,
    CONF_MODEL,
    CONF_POLL_INTERVAL,
    CONF_PROVISION_PUSH,
    CONF_PROVISIONED_URL,
    CONF_TITLE,
    CONF_TRANSPORT,
    CONF_USE_HTTPS,
    CONF_WEBHOOK_BASE_URL,
    CONF_WEBHOOK_ID,
    DEFAULT_HISTORY_SIZE,
    DEFAULT_POLL_INTERVAL,
    DEFAULT_USERNAME,
    DOMAIN,
    LOGGER,
    MAX_HISTORY_SIZE,
    MIN_POLL_INTERVAL,
)
from .pyyealink import (
    Detection,
    TransportType,
    YealinkAuthError,
    YealinkBlockedError,
    YealinkClient,
    YealinkConnectionError,
    YealinkError,
    YealinkUnsupportedError,
    normalize_mac,
)

API_MODES = [API_MODE_AUTO] + [t.value for t in TransportType]


def _user_schema(defaults: Mapping[str, Any]) -> vol.Schema:
    return vol.Schema({
        vol.Required(CONF_HOST, default=defaults.get(CONF_HOST, "")): str,
        vol.Required(CONF_USERNAME, default=defaults.get(CONF_USERNAME, DEFAULT_USERNAME)): str,
        vol.Required(CONF_PASSWORD): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
        vol.Required(CONF_USE_HTTPS, default=defaults.get(CONF_USE_HTTPS, True)): bool,
        vol.Required(CONF_VERIFY_SSL, default=defaults.get(CONF_VERIFY_SSL, False)): bool,
        vol.Required(CONF_API_MODE, default=defaults.get(CONF_API_MODE, API_MODE_AUTO)):
            SelectSelector(SelectSelectorConfig(options=API_MODES, mode=SelectSelectorMode.DROPDOWN,
                                                translation_key=CONF_API_MODE)),
    })


async def _detect(client: YealinkClient, api_mode: str) -> tuple[Detection | None, str | None]:
    """Return (detection, error key)."""
    try:
        mode = None if api_mode == API_MODE_AUTO else TransportType(api_mode)
        return await client.detect(mode), None
    except YealinkAuthError:
        return None, "invalid_auth"
    except YealinkBlockedError:
        return None, "blocked"
    except YealinkConnectionError:
        return None, "cannot_connect"
    except YealinkUnsupportedError:
        return None, "unsupported"
    except YealinkError:
        LOGGER.exception("Unexpected Yealink error during setup")
        return None, "unknown"


class YealinkConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}
        self._detection: Detection | None = None
        self._client: YealinkClient | None = None
        self._discovered: dict[str, str] = {}  # host / mac from DHCP

    @staticmethod
    @callback
    def async_get_options_flow(config_entry) -> YealinkOptionsFlow:
        return YealinkOptionsFlow()

    # ------------------------------------------------------------------
    async def async_step_dhcp(self, discovery_info: DhcpServiceInfo) -> ConfigFlowResult:
        mac = normalize_mac(discovery_info.macaddress)
        ip = discovery_info.ip
        if not mac:
            return self.async_abort(reason="not_supported")
        await self.async_set_unique_id(mac)
        for entry in self._async_current_entries(include_ignore=False):
            if entry.unique_id == mac:
                # Known phone on a new address: keep any ":port" the user entered.
                old_host = entry.data[CONF_HOST]
                port = old_host.partition(":")[2]
                host = f"{ip}:{port}" if port else ip
                if host != old_host and f"({old_host})" in entry.title:
                    self.hass.config_entries.async_update_entry(
                        entry, title=entry.title.replace(f"({old_host})", f"({host})"))
                self._abort_if_unique_id_configured(updates={CONF_HOST: host})
        self._abort_if_unique_id_configured()  # ignored entries
        # Added before its MAC was learned (no push yet): match by address.
        self._async_abort_entries_match({CONF_HOST: ip})
        self._discovered = {CONF_HOST: ip, CONF_MAC: mac}
        name = discovery_info.hostname or ip
        self.context["title_placeholders"] = {"name": name}
        return await self.async_step_user()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            user_input[CONF_HOST] = host
            self._async_abort_entries_match({CONF_HOST: host})
            client = create_client(self.hass, user_input)
            detection, error = await _detect(client, user_input[CONF_API_MODE])
            if error:
                errors["base"] = error
            else:
                assert detection
                self._data = dict(user_input)
                self._detection, self._client = detection, client
                if detection.supports_status:
                    return await self.async_step_remote_control()
                return await self.async_step_push()
        return self.async_show_form(
            step_id="user", data_schema=_user_schema(user_input or self._discovered),
            errors=errors)

    async def async_step_remote_control(self, user_input: dict[str, Any] | None = None
                                        ) -> ConfigFlowResult:
        """Prove action keys are accepted (on-phone prompt confirmed)."""
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get("skip"):
                return await self.async_step_push()
            assert self._client
            try:
                if await self._client.verify_remote_control():
                    return await self.async_step_push()
                errors["base"] = "remote_control_not_confirmed"
            except YealinkError as err:
                LOGGER.debug("Remote-control verification failed: %s", err)
                errors["base"] = "cannot_connect"
        return self.async_show_form(
            step_id="remote_control",
            data_schema=vol.Schema({vol.Optional("skip", default=False): bool}),
            description_placeholders={"host": self._data.get(CONF_HOST, "")},
            errors=errors,
        )

    async def async_step_push(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        assert self._detection
        det = self._detection
        if user_input is not None or not det.supports_status:
            provision = bool(user_input and user_input.get(CONF_PROVISION_PUSH)) \
                and det.supports_status
            data = {
                CONF_HOST: self._data[CONF_HOST],
                CONF_USERNAME: self._data[CONF_USERNAME],
                CONF_PASSWORD: self._data[CONF_PASSWORD],
                CONF_USE_HTTPS: self._data[CONF_USE_HTTPS],
                CONF_VERIFY_SSL: self._data[CONF_VERIFY_SSL],
                CONF_API_MODE: self._data[CONF_API_MODE],
                CONF_TRANSPORT: det.transport.value,
                CONF_MODEL: det.model,
                CONF_TITLE: det.title,
                CONF_WEBHOOK_ID: secrets.token_hex(32),
            }
            if (self._discovered.get(CONF_MAC)
                    and self._data[CONF_HOST] == self._discovered[CONF_HOST]):
                data[CONF_MAC] = self._discovered[CONF_MAC]
            elif self.unique_id:
                # The user typed a different address than the discovered one.
                await self.async_set_unique_id(None)
            title = f"Yealink {det.model or 'phone'} ({self._data[CONF_HOST]})"
            return self.async_create_entry(title=title, data=data,
                                           options={CONF_PROVISION_PUSH: provision})
        return self.async_show_form(
            step_id="push",
            data_schema=vol.Schema({vol.Required(CONF_PROVISION_PUSH, default=True): bool}),
            description_placeholders={"model": det.model or "phone",
                                      "firmware": det.firmware or "?"},
        )

    # ------------------------------------------------------------------
    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None
                                     ) -> ConfigFlowResult:
        """Change address / login / API of an existing phone in place."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            user_input[CONF_HOST] = host
            if not user_input.get(CONF_PASSWORD):
                user_input[CONF_PASSWORD] = entry.data[CONF_PASSWORD]  # keep current
            for other in self._async_current_entries(include_ignore=False):
                if other.entry_id != entry.entry_id and other.data.get(CONF_HOST) == host:
                    return self.async_abort(reason="already_configured")
            client = create_client(self.hass, user_input)
            detection, error = await _detect(client, user_input[CONF_API_MODE])
            if error:
                errors["base"] = error
            else:
                assert detection
                updates = {**user_input, CONF_TRANSPORT: detection.transport.value}
                if detection.model:
                    updates[CONF_MODEL] = detection.model
                title = entry.title
                old_host = entry.data[CONF_HOST]
                if host != old_host and f"({old_host})" in title:
                    title = title.replace(f"({old_host})", f"({host})")
                return self.async_update_reload_and_abort(
                    entry, title=title, data_updates=updates)
        defaults = {**entry.data, **(user_input or {})}
        schema = vol.Schema({
            vol.Required(CONF_HOST, default=defaults.get(CONF_HOST, "")): str,
            vol.Required(CONF_USERNAME, default=defaults.get(CONF_USERNAME, DEFAULT_USERNAME)): str,
            vol.Optional(CONF_PASSWORD): TextSelector(
                TextSelectorConfig(type=TextSelectorType.PASSWORD)),
            vol.Required(CONF_USE_HTTPS, default=defaults.get(CONF_USE_HTTPS, True)): bool,
            vol.Required(CONF_VERIFY_SSL, default=defaults.get(CONF_VERIFY_SSL, False)): bool,
            vol.Required(CONF_API_MODE, default=defaults.get(CONF_API_MODE, API_MODE_AUTO)):
                SelectSelector(SelectSelectorConfig(
                    options=API_MODES, mode=SelectSelectorMode.DROPDOWN,
                    translation_key=CONF_API_MODE)),
        })
        return self.async_show_form(step_id="reconfigure", data_schema=schema, errors=errors)

    # ------------------------------------------------------------------
    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None
                                        ) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            data = {**entry.data, **user_input}
            client = create_client(self.hass, data)
            mode = data.get(CONF_TRANSPORT) or API_MODE_AUTO
            _, error = await _detect(client, mode)
            if error:
                errors["base"] = error
            else:
                return self.async_update_reload_and_abort(entry, data_updates=user_input)
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({
                vol.Required(CONF_USERNAME, default=entry.data[CONF_USERNAME]): str,
                vol.Required(CONF_PASSWORD): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)),
            }),
            errors=errors,
        )


class YealinkOptionsFlow(_OptionsBase):
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self.config_entry
        if user_input is not None:
            if not user_input.get(CONF_WEBHOOK_BASE_URL):
                user_input.pop(CONF_WEBHOOK_BASE_URL, None)
            changed_url = user_input.get(CONF_WEBHOOK_BASE_URL) != entry.options.get(
                CONF_WEBHOOK_BASE_URL)
            if changed_url or (user_input.get(CONF_PROVISION_PUSH)
                               and not entry.options.get(CONF_PROVISION_PUSH)):
                # force re-provisioning on next setup
                self.hass.config_entries.async_update_entry(
                    entry, data={k: v for k, v in entry.data.items()
                                 if k != CONF_PROVISIONED_URL})
            if _OptionsBase is OptionsFlow:  # pragma: no cover - old HA
                self.hass.config_entries.async_schedule_reload(entry.entry_id)
            return self.async_create_entry(data=user_input)

        opts = entry.options
        schema = vol.Schema({
            vol.Required(CONF_PROVISION_PUSH, default=opts.get(CONF_PROVISION_PUSH, True)): bool,
            vol.Optional(CONF_WEBHOOK_BASE_URL,
                         description={"suggested_value": opts.get(CONF_WEBHOOK_BASE_URL)}): str,
            vol.Required(CONF_CHECK_SOURCE, default=opts.get(CONF_CHECK_SOURCE, True)): bool,
            vol.Required(CONF_POLL_INTERVAL,
                         default=opts.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL)):
                vol.All(vol.Coerce(int), vol.Range(min=MIN_POLL_INTERVAL, max=3600)),
            vol.Required(CONF_HISTORY_SIZE,
                         default=opts.get(CONF_HISTORY_SIZE, DEFAULT_HISTORY_SIZE)):
                vol.All(vol.Coerce(int), vol.Range(min=1, max=MAX_HISTORY_SIZE)),
        })
        return self.async_show_form(step_id="init", data_schema=schema)
