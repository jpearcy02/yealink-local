"""Keep the phone's Action URLs pointed at Home Assistant.

An idle phone sends no events, so "no events for a while" says nothing about
whether push works. Instead we read one Action URL back from the phone (cheap,
one request) at startup, every ``PUSH_CHECK_INTERVAL`` and whenever the phone
comes back after being unreachable, and re-provision if it changed (factory
reset, firmware update, PBX auto-provisioning). If that is impossible a
repair issue explains why.
"""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.network import NoURLAvailableError

from .const import (
    CONF_COMPACT_URLS,
    CONF_MODEL,
    CONF_PROVISION_PUSH,
    CONF_REPORTS_METRICS,
    CONF_PROVISIONED_URL,
    DOMAIN,
    ISSUE_PUSH_FAILED,
    ISSUE_PUSH_MANUAL,
    ISSUES,
    LOGGER,
)
from .coordinator import YealinkConfigEntry
from .pyyealink import (
    DEFAULT_EVENTS,
    YealinkAuthError,
    YealinkBlockedError,
    YealinkError,
    build_action_url,
)
from .webhook import webhook_url

PROBE_EVENT = "incoming_call"
# Events worth entering by hand when the phone cannot be configured remotely.
MANUAL_EVENTS = (
    "incoming_call", "outgoing_call", "call_established", "call_terminated", "missed_call",
    "busy_to_idle", "dnd_on", "dnd_off", "always_fwd_on", "always_fwd_off",
)


@dataclass(frozen=True, slots=True)
class ManualSetup:
    """Verdict: the phone ignores config writes; the user must enter the URLs."""

    url: str  # URL for PROBE_EVENT, in a form every firmware can store


def push_managed(entry: YealinkConfigEntry) -> bool:
    """True when HA is responsible for the phone's Action URLs."""
    transport = entry.runtime_data.client.transport
    return bool(entry.options.get(CONF_PROVISION_PUSH, True) and transport
                and transport.supports_config)


def expects_handset_metrics(entry: YealinkConfigEntry) -> bool:
    """Battery / Wi-Fi handset that has not been seen to leave them unfilled."""
    model = (entry.data.get(CONF_MODEL) or "").upper()
    return (model.startswith(("AX", "W"))
            and entry.data.get(CONF_REPORTS_METRICS) is not False)


def issue_id(kind: str, entry: YealinkConfigEntry) -> str:
    return f"{kind}_{entry.entry_id}"


def async_set_issue(hass: HomeAssistant, entry: YealinkConfigEntry, kind: str,
                    active: bool, **placeholders: str) -> None:
    if not active:
        ir.async_delete_issue(hass, DOMAIN, issue_id(kind, entry))
        return
    ir.async_create_issue(
        hass, DOMAIN, issue_id(kind, entry),
        is_fixable=False,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=kind,
        translation_placeholders={"name": entry.title, **placeholders},
    )


def async_clear_issues(hass: HomeAssistant, entry: YealinkConfigEntry) -> None:
    for kind in ISSUES:
        ir.async_delete_issue(hass, DOMAIN, issue_id(kind, entry))


async def async_check_push(hass: HomeAssistant, entry: YealinkConfigEntry) -> None:
    """Verify (and if needed restore) the phone's Action URLs."""
    coordinator = entry.runtime_data.coordinator
    if not push_managed(entry):
        coordinator.async_set_push_problem(None)
        async_set_issue(hass, entry, ISSUE_PUSH_FAILED, False)
        return
    async with coordinator.push_lock:
        coordinator.mark_push_checked()
        problem = await _check_and_repair(hass, entry)
        if problem is None:
            return  # could not tell (phone unreachable): keep the previous verdict
        manual = isinstance(problem, ManualSetup)
        coordinator.async_set_push_problem(problem is not False)
        async_set_issue(hass, entry, ISSUE_PUSH_FAILED, isinstance(problem, str),
                        reason=problem if isinstance(problem, str) else "")
        async_set_issue(hass, entry, ISSUE_PUSH_MANUAL, manual,
                        url=problem.url if manual else "",
                        events=", ".join(MANUAL_EVENTS), probe=PROBE_EVENT)


async def _check_and_repair(hass: HomeAssistant, entry: YealinkConfigEntry
                            ) -> str | ManualSetup | bool | None:
    """False: push is fine; str / ManualSetup: broken (why); None: unknown."""
    try:
        url = webhook_url(hass, entry)
    except NoURLAvailableError:
        LOGGER.warning("Cannot provision Action URLs on %s: Home Assistant has no URL the "
                       "phone can reach; set one in the integration options", entry.title)
        return "Home Assistant has no URL the phone can reach"
    client = entry.runtime_data.client
    metrics = expects_handset_metrics(entry)
    compact = bool(entry.data.get(CONF_COMPACT_URLS))
    key = f"action_url.{PROBE_EVENT}"
    expected = build_action_url(url, PROBE_EVENT, metrics, compact)
    try:
        current = (await client.get_config([key])).get(key)
    except YealinkError as err:
        LOGGER.debug("Action URL check on %s skipped: %s", entry.title, err)
        return None
    # Accept every form we generate: the user may have entered either by hand.
    if current == expected or current in {
            build_action_url(url, PROBE_EVENT, m, c) for m in (True, False) for c in (True, False)}:
        if entry.data.get(CONF_PROVISIONED_URL) != url:
            hass.config_entries.async_update_entry(
                entry, data={**entry.data, CONF_PROVISIONED_URL: url})
        return False

    manual = ManualSetup(build_action_url(url, PROBE_EVENT, metrics, compact=True))
    if entry.runtime_data.coordinator.config_writes_ignored:
        return manual
    if entry.data.get(CONF_PROVISIONED_URL) == url:
        LOGGER.info("Action URLs on %s were changed or reset; re-provisioning", entry.title)
    try:
        failed, stored = await _provision(client, url, metrics, compact)
        if failed and not compact and stored and expected.startswith(stored + "&"):
            # V84 desk firmware splits the written value at "&" (verified on a T46S).
            LOGGER.info("%s cannot store '&' in Action URLs; switching to ';' separators",
                        entry.title)
            compact = True
            hass.config_entries.async_update_entry(
                entry, data={**entry.data, CONF_COMPACT_URLS: True})
            expected = build_action_url(url, PROBE_EVENT, metrics, compact)
            failed, stored = await _provision(client, url, metrics, compact)
    except (YealinkBlockedError, YealinkAuthError) as err:
        LOGGER.warning("Could not provision Action URLs on %s: %s", entry.title, err)
        return str(err)
    except YealinkError as err:
        LOGGER.info("Action URL provisioning on %s deferred: %s", entry.title, err)
        return None
    if failed and len(failed) == len(DEFAULT_EVENTS) and not (
            stored and expected.startswith(stored)):
        # e.g. T21P E2 V84: phonecfg=set answers 200 in every syntax but stores nothing.
        LOGGER.warning("%s ignores remote setting changes; enter its Action URLs on the "
                       "phone's web page (see Settings > Repairs)", entry.title)
        entry.runtime_data.coordinator.async_mark_config_writes_ignored()
        return manual
    if failed:
        LOGGER.warning("Action URLs not applied on %s for: %s", entry.title, ", ".join(failed))
        if stored and expected.startswith(stored):
            return (f"the phone stored only the first {len(stored)} of {len(expected)} "
                    "characters of the Action URL")
        return (f"the phone did not accept {len(failed)} of {len(DEFAULT_EVENTS)} Action URLs "
                "(settings locked, e.g. by PBX auto-provisioning?)")
    LOGGER.info("Provisioned %d Action URLs on %s", len(DEFAULT_EVENTS), entry.title)
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_PROVISIONED_URL: url})
    return False


async def _provision(client, url: str, metrics: bool, compact: bool) -> tuple[list[str], str]:
    """Write all Action URLs; return (failed events, stored probe value)."""
    failed = await client.provision_action_urls(
        {event: build_action_url(url, event, metrics, compact) for event in DEFAULT_EVENTS})
    stored = ""
    if failed:
        key = f"action_url.{PROBE_EVENT}"
        stored = (await client.get_config([key])).get(key) or ""
    return failed, stored
