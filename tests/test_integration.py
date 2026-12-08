"""Home Assistant integration tests against the fake phone."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import urlencode

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.config_entries import SOURCE_USER  # noqa: E402
from homeassistant.const import (  # noqa: E402
    CONF_HOST,
    CONF_PASSWORD,
    CONF_USERNAME,
    CONF_VERIFY_SSL,
)
from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.core_config import async_process_ha_core_config  # noqa: E402
from homeassistant.data_entry_flow import FlowResultType  # noqa: E402
from homeassistant.helpers import device_registry as dr  # noqa: E402
from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: E402

from aiohttp.test_utils import TestServer  # noqa: E402
from custom_components.yealink_local import pyyealink  # noqa: E402
from custom_components.yealink_local.const import (  # noqa: E402
    CONF_API_MODE,
    CONF_MAC,
    CONF_MODEL,
    CONF_PROVISION_PUSH,
    CONF_PROVISIONED_URL,
    CONF_TRANSPORT,
    CONF_USE_HTTPS,
    CONF_WEBHOOK_ID,
    DOMAIN,
)
from tests.fake_phone import PhoneSim  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"
RECORDED = json.loads((FIXTURES / "ax86r_180.87.0.15_events.json").read_text(encoding="utf-8"))
WEBHOOK_ID = "a" * 64


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Allow loading custom_components/ in every HA test."""
    yield


@pytest.fixture(autouse=True)
def fast_verify(monkeypatch):
    """Make the DND round-trip in the config flow instant."""
    original = pyyealink.YealinkClient.verify_remote_control

    async def quick(self, settle=0.0, attempts=2):
        return await original(self, settle=0.01, attempts=attempts)

    monkeypatch.setattr(pyyealink.YealinkClient, "verify_remote_control", quick)


@pytest.fixture
async def phone(socket_enabled):
    sim = PhoneSim()
    server = TestServer(sim.app(), host="127.0.0.1")
    await server.start_server()
    yield sim, f"127.0.0.1:{server.port}"
    await server.close()


def user_input(host: str, password: str = "secret") -> dict:
    return {CONF_HOST: host, CONF_USERNAME: "admin", CONF_PASSWORD: password,
            CONF_USE_HTTPS: False, CONF_VERIFY_SSL: False, CONF_API_MODE: "auto"}


async def setup_entry(hass: HomeAssistant, host: str, provision: bool = False,
                      model: str | None = "AX86R"):
    await async_process_ha_core_config(hass, {"internal_url": "http://192.0.2.1:8123"})
    entry = MockConfigEntry(
        domain=DOMAIN, title="Yealink AX86R", unique_id=None,
        data={**user_input(host), CONF_TRANSPORT: "servlet", CONF_MODEL: model,
              CONF_WEBHOOK_ID: WEBHOOK_ID},
        options={CONF_PROVISION_PUSH: provision},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def push_query(rec: dict) -> str:
    q = dict(rec["query"])
    q["e"] = rec["event"]
    q["name"] = q.pop("dr", "")
    return urlencode(q)


# ---------------------------------------------------------------------------
# config flow
# ---------------------------------------------------------------------------
async def test_flow_happy_path(hass: HomeAssistant, phone):
    sim, host = phone
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "user"

    result = await hass.config_entries.flow.async_configure(result["flow_id"], user_input(host))
    assert result["step_id"] == "remote_control"
    assert not sim.keys, "no key may be sent before the user reads the prompt notice"

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"skip": False})
    assert result["step_id"] == "push"
    assert sim.keys == ["DNDOn", "DNDOff"]

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("custom_components.yealink_local.async_setup_entry",
                   lambda *a: _true())
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_PROVISION_PUSH: True})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_TRANSPORT] == "servlet"
    assert result["data"][CONF_MODEL] == "AX86R"
    assert len(result["data"][CONF_WEBHOOK_ID]) == 64
    assert result["options"][CONF_PROVISION_PUSH] is True


async def _true():
    return True


async def test_flow_prompt_not_accepted(hass: HomeAssistant, phone):
    sim, host = phone
    sim.prompt_accepted = False
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], user_input(host))
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"skip": False})
    assert result["step_id"] == "remote_control"
    assert result["errors"] == {"base": "remote_control_not_confirmed"}

    sim.prompt_accepted = True  # user pressed OK on the handset
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"skip": False})
    assert result["step_id"] == "push"


@pytest.mark.parametrize(("mutate", "error"), [
    (lambda s: setattr(s, "blocked", True), "blocked"),
    (lambda s: setattr(s, "password", "other"), "invalid_auth"),
])
async def test_flow_errors(hass: HomeAssistant, phone, mutate, error):
    sim, host = phone
    mutate(sim)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], user_input(host))
    assert result["errors"] == {"base": error}


async def test_flow_cannot_connect(hass: HomeAssistant, socket_enabled):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input("127.0.0.1:1"))
    assert result["errors"] == {"base": "cannot_connect"}


# ---------------------------------------------------------------------------
# setup, entities, push
# ---------------------------------------------------------------------------
async def test_setup_entities(hass: HomeAssistant, phone):
    sim, host = phone
    await setup_entry(hass, host)
    assert hass.states.get("switch.yealink_ax86r_do_not_disturb").state == "off"
    assert hass.states.get("sensor.yealink_ax86r_call_state").state == "idle"
    assert hass.states.get("binary_sensor.yealink_ax86r_ringing").state == "off"
    assert hass.states.get("sensor.yealink_ax86r_battery") is not None  # AX = Wi-Fi handset
    assert hass.states.get("button.yealink_ax86r_hang_up") is not None


async def test_dnd_switch(hass: HomeAssistant, phone):
    sim, host = phone
    await setup_entry(hass, host)
    await hass.services.async_call("switch", "turn_on",
                                   {"entity_id": "switch.yealink_ax86r_do_not_disturb"},
                                   blocking=True)
    assert sim.keys[-1] == "DNDOn"
    assert sim.config["features.dnd.enable"] == "1"
    assert hass.states.get("switch.yealink_ax86r_do_not_disturb").state == "on"


async def test_push_replay(hass: HomeAssistant, phone, hass_client_no_auth):
    sim, host = phone
    entry = await setup_entry(hass, host)
    client = await hass_client_no_auth()
    events = []
    hass.bus.async_listen("state_changed", lambda e: events.append(e)
                          if e.data["entity_id"] == "event.yealink_ax86r_call" else None)

    # replay the answered call up to call_established
    for rec in RECORDED[5:10]:
        resp = await client.get(f"/api/webhook/{WEBHOOK_ID}?{push_query(rec)}",
                                headers={"User-Agent": rec["user_agent"]})
        assert resp.status == 200
    await hass.async_block_till_done()
    assert hass.states.get("sensor.yealink_ax86r_call_state").state == "in_call"
    assert hass.states.get("binary_sensor.yealink_ax86r_in_call").state == "on"
    assert hass.states.get("sensor.yealink_ax86r_last_caller").state == "Alice"
    assert hass.states.get("sensor.yealink_ax86r_battery").state == "100"

    # the phone's MAC was learned from the push and attached to the device
    assert entry.data[CONF_MAC] == "c4:fc:22:00:00:01"
    assert entry.unique_id == "c4:fc:22:00:00:01"
    device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, entry.entry_id)})
    assert (dr.CONNECTION_NETWORK_MAC, "c4:fc:22:00:00:01") in device.connections

    for rec in RECORDED[10:14]:  # hold, unhold, terminated, busy_to_idle
        await client.get(f"/api/webhook/{WEBHOOK_ID}?{push_query(rec)}",
                         headers={"User-Agent": rec["user_agent"]})
    await hass.async_block_till_done()
    assert hass.states.get("sensor.yealink_ax86r_call_state").state == "idle"
    types = [e.data["new_state"].attributes.get("event_type") for e in events]
    assert types == ["incoming", "answered", "ended"]


async def test_push_from_wrong_mac_rejected(hass: HomeAssistant, phone, hass_client_no_auth):
    sim, host = phone
    entry = await setup_entry(hass, host)
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_MAC: "00:11:22:33:44:55"})
    client = await hass_client_no_auth()
    rec = RECORDED[1]  # incoming_call, UA MAC c4:fc:22:00:00:01
    resp = await client.get(f"/api/webhook/{WEBHOOK_ID}?{push_query(rec)}",
                            headers={"User-Agent": rec["user_agent"]})
    assert resp.status == 200  # always 200, but ignored
    await hass.async_block_till_done()
    assert hass.states.get("sensor.yealink_ax86r_call_state").state == "idle"


async def test_provisioning_one_param_per_request(hass: HomeAssistant, phone):
    sim, host = phone
    entry = await setup_entry(hass, host, provision=True)
    await hass.async_block_till_done(wait_background_tasks=True)  # provisioning is a bg task
    sets = [r for r in sim.requests if "phonecfg=set" in r]
    assert len(sets) == len(pyyealink.DEFAULT_EVENTS)
    url = sim.config["action_url.incoming_call"]
    assert url.startswith(f"http://192.0.2.1:8123/api/webhook/{WEBHOOK_ID}?e=incoming_call&")
    assert "$call_id" in url and "&remote=$remote" in url
    assert entry.data[CONF_PROVISIONED_URL] == f"http://192.0.2.1:8123/api/webhook/{WEBHOOK_ID}"


async def test_services(hass: HomeAssistant, phone):
    sim, host = phone
    entry = await setup_entry(hass, host)
    device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, entry.entry_id)})
    await hass.services.async_call(DOMAIN, "dial", {"device_id": device.id, "number": "125"},
                                   blocking=True)
    assert any("key=number=125" in r for r in sim.requests)
    await hass.services.async_call(DOMAIN, "call_forward",
                                   {"device_id": device.id, "mode": "always", "enabled": True,
                                    "target": "125"}, blocking=True)
    assert sim.config["forward.always.enable"] == "1"
    await hass.async_block_till_done()
    state = hass.states.get("sensor.yealink_ax86r_call_forward")
    assert state.state == "always" and state.attributes["always_target"] == "125"


async def test_diagnostics_redacts(hass: HomeAssistant, phone):
    from custom_components.yealink_local.diagnostics import async_get_config_entry_diagnostics

    sim, host = phone
    entry = await setup_entry(hass, host)
    diag = await async_get_config_entry_diagnostics(hass, entry)
    flat = json.dumps(diag, default=str)
    assert "secret" not in flat and WEBHOOK_ID not in flat and "127.0.0.1" not in flat


async def test_reprovisions_when_phone_lost_action_urls(hass: HomeAssistant, phone):
    """Firmware update / factory reset wipes action_url.*; next setup must notice."""
    sim, host = phone
    entry = await setup_entry(hass, host, provision=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.data[CONF_PROVISIONED_URL]

    for key in [k for k in sim.config if k.startswith("action_url.")]:
        sim.config[key] = "0"  # what a reset/upgrade might leave behind
    sim.requests.clear()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert sim.config["action_url.incoming_call"].startswith("http://192.0.2.1:8123/api/webhook/")
    assert len([r for r in sim.requests if "phonecfg=set" in r]) == len(pyyealink.DEFAULT_EVENTS)

    sim.requests.clear()  # unchanged phone: one read, no writes
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert not [r for r in sim.requests if "phonecfg=set" in r]


async def test_push_only_sensors_restore_after_restart(hass: HomeAssistant, phone):
    from homeassistant.core import State
    from pytest_homeassistant_custom_component.common import mock_restore_cache_with_extra_data

    sim, host = phone
    mock_restore_cache_with_extra_data(hass, [
        (State("sensor.yealink_ax86r_battery", "87"),
         {"native_value": 87, "native_unit_of_measurement": "%"}),
        (State("sensor.yealink_ax86r_last_caller", "Bob", {"number": "128", "name": "Bob"}),
         {"native_value": "Bob", "native_unit_of_measurement": None}),
    ])
    await setup_entry(hass, host)
    assert hass.states.get("sensor.yealink_ax86r_battery").state == "87"
    caller = hass.states.get("sensor.yealink_ax86r_last_caller")
    assert caller.state == "Bob" and caller.attributes["number"] == "128"


async def test_handset_without_battery_variables_drops_sensors(hass: HomeAssistant, phone,
                                                               hass_client_no_auth):
    """AX83H 180.87.0.5 sends bat=$battery_percentage and rssi=1_rssi (from its syslog)."""
    from custom_components.yealink_local.const import CONF_REPORTS_METRICS

    sim, host = phone
    entry = await setup_entry(hass, host)
    assert hass.states.get("sensor.yealink_ax86r_battery") is not None
    client = await hass_client_no_auth()
    query = urlencode({"e": "call_established", "mac": "44dbd2000002", "model": "AX83H",
                       "fw": "180.87.0.5", "remote": "sip:127@pbx.example", "cid": "32770",
                       "bat": "$battery_percentage", "chg": "$charge_status", "rssi": "1_rssi"})
    resp = await client.get(f"/api/webhook/{WEBHOOK_ID}?{query}",
                            headers={"User-Agent": "Yealink AX83H 180.87.0.5 44:db:d2:00:00:02"})
    assert resp.status == 200
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.data[CONF_REPORTS_METRICS] is False
    assert hass.states.get("sensor.yealink_ax86r_battery") is None
    assert hass.states.get("sensor.yealink_ax86r_wi_fi_signal") is None
    assert hass.states.get("sensor.yealink_ax86r_call_state") is not None


async def test_handset_with_battery_variables_is_remembered(hass: HomeAssistant, phone,
                                                            hass_client_no_auth):
    from custom_components.yealink_local.const import CONF_REPORTS_METRICS

    sim, host = phone
    entry = await setup_entry(hass, host)
    client = await hass_client_no_auth()
    rec = RECORDED[1]
    await client.get(f"/api/webhook/{WEBHOOK_ID}?{push_query(rec)}",
                     headers={"User-Agent": rec["user_agent"]})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.data[CONF_REPORTS_METRICS] is True
    assert hass.states.get("sensor.yealink_ax86r_battery").state == "100"


async def test_model_learned_from_push_user_agent(hass: HomeAssistant, phone,
                                                  hass_client_no_auth):
    """No model at setup (login page without title) -> taken from the push User-Agent."""
    from homeassistant.helpers import device_registry as dr

    from custom_components.yealink_local.const import CONF_MODEL

    sim, host = phone
    entry = await setup_entry(hass, host, model=None)  # login page had no model
    assert not entry.data.get(CONF_MODEL)
    client = await hass_client_no_auth()
    await client.get(f"/api/webhook/{WEBHOOK_ID}?e=dnd_on&mac=001565000003",
                     headers={"User-Agent": "Yealink SIP-T21P_E2 52.84.0.125 00:15:65:00:00:03"})
    await hass.async_block_till_done()
    assert entry.data[CONF_MODEL] == "T21P_E2"
    device = dr.async_get(hass).async_get_device(identifiers={("yealink_local", entry.entry_id)})
    assert device.model == "T21P_E2"


# ---------------------------------------------------------------------------
# v0.2.0: buttons, push health, repairs, reconfigure
# ---------------------------------------------------------------------------
async def test_call_control_buttons(hass: HomeAssistant, phone):
    from homeassistant.helpers import entity_registry as er

    sim, host = phone
    await setup_entry(hass, host)
    assert hass.states.get("button.yealink_ax86r_mute") is not None
    assert hass.states.get("button.yealink_ax86r_hold") is not None
    registry = er.async_get(hass)
    volume = registry.async_get("button.yealink_ax86r_volume_up")
    assert volume is not None and volume.disabled_by is er.RegistryEntryDisabler.INTEGRATION

    for entity_id, key in (("button.yealink_ax86r_hold", "HOLD"),
                           ("button.yealink_ax86r_mute", "MUTE")):
        await hass.services.async_call("button", "press", {"entity_id": entity_id},
                                       blocking=True)
        assert sim.keys[-1] == key


async def test_phone_ignoring_writes_asks_for_manual_setup(hass: HomeAssistant, phone):
    """T21P E2 V84: phonecfg=set answers 200 but stores nothing, in any syntax."""
    from homeassistant.helpers import issue_registry as ir

    from custom_components.yealink_local.push import async_check_push

    sim, host = phone
    sim.readonly = True
    entry = await setup_entry(hass, host, provision=True, model="T21P_E2")
    await hass.async_block_till_done(wait_background_tasks=True)

    assert hass.states.get("binary_sensor.yealink_ax86r_event_push").state == "on"
    registry = ir.async_get(hass)
    issue = registry.async_get_issue(DOMAIN, f"push_manual_{entry.entry_id}")
    assert issue is not None
    assert registry.async_get_issue(DOMAIN, f"push_failed_{entry.entry_id}") is None
    url = issue.translation_placeholders["url"]
    assert "&" not in url and "?e=incoming_call;" in url

    # Later checks only read; they do not hammer the phone with writes again.
    writes = sum("phonecfg=set" in r for r in sim.requests)
    await async_check_push(hass, entry)
    assert sum("phonecfg=set" in r for r in sim.requests) == writes

    # The user pastes the URL on the phone's web page.
    sim.config["action_url.incoming_call"] = url
    await async_check_push(hass, entry)
    assert hass.states.get("binary_sensor.yealink_ax86r_event_push").state == "off"
    assert registry.async_get_issue(DOMAIN, f"push_manual_{entry.entry_id}") is None


async def test_desk_phone_switches_to_compact_action_urls(hass: HomeAssistant, phone,
                                                        hass_client_no_auth):
    """V84 desk firmware cuts the written value at '&' (seen on a T46S)."""
    from custom_components.yealink_local.const import CONF_COMPACT_URLS

    sim, host = phone
    sim.split_amp = True
    entry = await setup_entry(hass, host, provision=True, model="T46S")
    await hass.async_block_till_done(wait_background_tasks=True)

    stored = sim.config["action_url.incoming_call"]
    assert "&" not in stored and ";mac=$mac;" in stored and stored.endswith(";name=$display_remote")
    assert "bat=" not in stored
    assert entry.data[CONF_COMPACT_URLS] is True
    assert entry.runtime_data.coordinator.push_problem is False

    # The phone substitutes the variables and calls HA with the compact URL.
    url = (stored.replace("$mac", "001565000001").replace("$ip", "127.0.0.1")
           .replace("$model", "T46S").replace("$firmware", "66.84.0.125")
           .replace("$call_id", "42").replace("$local", "sip:125@pbx.example")
           .replace("$remote", "sip:128@pbx.example").replace("$display_remote", "Bob; Desk"))
    client = await hass_client_no_auth()
    resp = await client.get(url.split("8123", 1)[1])
    assert resp.status == 200
    await hass.async_block_till_done()
    assert hass.states.get("sensor.yealink_ax86r_call_state").state == "ringing"
    assert hass.states.get("sensor.yealink_ax86r_last_caller").state == "Bob; Desk"

    # Next hourly check finds it in place and does not rewrite anything.
    writes = sum("phonecfg=set" in r for r in sim.requests)
    from custom_components.yealink_local.push import async_check_push
    await async_check_push(hass, entry)
    assert sum("phonecfg=set" in r for r in sim.requests) == writes


async def test_handset_keeps_battery_variables(hass: HomeAssistant, phone):
    sim, host = phone
    await setup_entry(hass, host, provision=True, model="AX86R")
    await hass.async_block_till_done(wait_background_tasks=True)
    stored = sim.config["action_url.incoming_call"]
    assert "bat=$battery_percentage" in stored and "&mac=$mac&" in stored


async def test_shortened_action_url_is_explained(hass: HomeAssistant, phone):
    from homeassistant.helpers import issue_registry as ir

    sim, host = phone
    sim.max_value_len = 120
    entry = await setup_entry(hass, host, provision=True, model="T46S")
    await hass.async_block_till_done(wait_background_tasks=True)

    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"push_failed_{entry.entry_id}")
    assert issue is not None
    assert "stored only the first 120 of" in issue.translation_placeholders["reason"]


async def test_no_push_sensor_when_provisioning_off(hass: HomeAssistant, phone):
    sim, host = phone
    await setup_entry(hass, host, provision=False)
    assert hass.states.get("binary_sensor.yealink_ax86r_event_push") is None


async def test_unreachable_and_blocked_repairs(hass: HomeAssistant, phone, monkeypatch):
    from datetime import timedelta

    from homeassistant.helpers import issue_registry as ir

    sim, host = phone
    entry = await setup_entry(hass, host)
    coordinator = entry.runtime_data.coordinator
    issues = ir.async_get(hass)

    async def down(self):
        raise pyyealink.YealinkConnectionError("timeout")

    with monkeypatch.context() as m:
        m.setattr(pyyealink.YealinkClient, "get_status", down)
        await coordinator.async_refresh()
        assert coordinator.unreachable_since is not None
        assert issues.async_get_issue(DOMAIN, f"unreachable_{entry.entry_id}") is None
        coordinator.unreachable_since -= timedelta(hours=2)  # an hour+ later
        await coordinator.async_refresh()
        assert issues.async_get_issue(DOMAIN, f"unreachable_{entry.entry_id}") is not None

    await coordinator.async_refresh()  # phone answers again
    assert issues.async_get_issue(DOMAIN, f"unreachable_{entry.entry_id}") is None

    sim.blocked = True  # allow list lost: AX answers 404 without a challenge
    await coordinator.async_refresh()
    assert issues.async_get_issue(DOMAIN, f"blocked_{entry.entry_id}") is not None
    sim.blocked = False
    await coordinator.async_refresh()
    assert issues.async_get_issue(DOMAIN, f"blocked_{entry.entry_id}") is None


async def test_reconfigure_moves_phone_and_keeps_password(hass: HomeAssistant, phone):
    sim, host = phone
    entry = await setup_entry(hass, host)
    hass.config_entries.async_update_entry(entry, title=f"Yealink AX86R ({host})")

    moved = PhoneSim()
    server = TestServer(moved.app(), host="127.0.0.1")
    await server.start_server()
    try:
        new_host = f"127.0.0.1:{server.port}"
        result = await entry.start_reconfigure_flow(hass)
        assert result["type"] is FlowResultType.FORM
        form = {**user_input(new_host)}
        form.pop(CONF_PASSWORD)  # empty password = keep the stored one
        result = await hass.config_entries.flow.async_configure(result["flow_id"], form)
        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "reconfigure_successful"
        assert entry.data[CONF_HOST] == new_host
        assert entry.data[CONF_PASSWORD] == "secret"
        assert entry.title == f"Yealink AX86R ({new_host})"
        assert not moved.keys, "reconfigure must not send action keys"
    finally:
        await server.close()


async def test_reconfigure_bad_password(hass: HomeAssistant, phone):
    sim, host = phone
    entry = await setup_entry(hass, host)
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input(host, password="wrong"))
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}
    assert entry.data[CONF_PASSWORD] == "secret"


async def test_last_event_sensor(hass: HomeAssistant, phone, hass_client_no_auth):
    sim, host = phone
    await setup_entry(hass, host)
    assert hass.states.get("sensor.yealink_ax86r_last_event").state == "unknown"
    client = await hass_client_no_auth()
    rec = RECORDED[1]
    await client.get(f"/api/webhook/{WEBHOOK_ID}?{push_query(rec)}",
                     headers={"User-Agent": rec["user_agent"]})
    await hass.async_block_till_done()
    state = hass.states.get("sensor.yealink_ax86r_last_event")
    assert state.state not in ("unknown", "unavailable")
    assert state.attributes["event"] == rec["event"]


# ---------------------------------------------------------------------------
# get_config / set_config actions
# ---------------------------------------------------------------------------
async def test_get_and_set_config(hass: HomeAssistant, phone):
    sim, host = phone
    entry = await setup_entry(hass, host)
    device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, entry.entry_id)})

    result = await hass.services.async_call(
        DOMAIN, "get_config", {"device_id": device.id, "keys": ["features.dnd.allow"]},
        blocking=True, return_response=True)
    assert result == {"values": {"features.dnd.allow": "0"}}

    await hass.services.async_call(
        DOMAIN, "set_config",
        {"device_id": device.id, "values": {"features.dnd.allow": True,
                                             "local_time.ntp_server1": "ntp.example"}},
        blocking=True)
    assert sim.config["features.dnd.allow"] == "1"
    assert sim.config["local_time.ntp_server1"] == "ntp.example"
    sets = [r for r in sim.requests if "phonecfg=set" in r]
    assert len(sets) == 2, "one parameter per request"


@pytest.mark.parametrize("values", [
    {"features.dnd.allow": ""},          # the phone ignores empty values
    {"bad key&x": "1"},                  # would inject into the request
    {},
])
async def test_set_config_rejects_bad_input(hass: HomeAssistant, phone, values):
    import voluptuous as vol

    sim, host = phone
    entry = await setup_entry(hass, host)
    device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, entry.entry_id)})
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(
            DOMAIN, "set_config", {"device_id": device.id, "values": values}, blocking=True)
    assert not any("phonecfg=set" in r for r in sim.requests)


async def test_set_config_on_phone_that_ignores_writes(hass: HomeAssistant, phone):
    """T21P E2: writes answer 200 but store nothing -> a clear error, not success."""
    from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

    sim, host = phone
    sim.readonly = True
    entry = await setup_entry(hass, host, model="T21P_E2")
    device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, entry.entry_id)})
    call = {"device_id": device.id, "values": {"features.dnd.allow": "1"}}

    with pytest.raises(HomeAssistantError, match="this model ignores remote setting changes"):
        await hass.services.async_call(DOMAIN, "set_config", call, blocking=True)

    # Once push provisioning has found out, fail fast without touching the phone.
    entry.runtime_data.coordinator.async_mark_config_writes_ignored()
    before = len(sim.requests)
    with pytest.raises(ServiceValidationError, match="ignores remote setting changes"):
        await hass.services.async_call(DOMAIN, "set_config", call, blocking=True)
    assert len(sim.requests) == before


# ---------------------------------------------------------------------------
# DHCP discovery
# ---------------------------------------------------------------------------
def _dhcp(ip: str, mac: str = "c4fc22000001"):
    from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo

    return DhcpServiceInfo(ip=ip, hostname="yealink-ax86r", macaddress=mac)


async def test_dhcp_discovers_new_phone(hass: HomeAssistant, phone):
    from homeassistant.config_entries import SOURCE_DHCP

    sim, host = phone
    ip = host.partition(":")[0]
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=_dhcp(ip))
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "user"
    schema_defaults = {str(k): k.default() for k in result["data_schema"].schema
                       if callable(getattr(k, "default", None))}
    assert schema_defaults[CONF_HOST] == ip

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input(host))  # fake phone listens on a port
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"skip": True})
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("custom_components.yealink_local.async_setup_entry", lambda *a: _true())
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_PROVISION_PUSH: False})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # The user entered host:port, not the discovered address: don't claim the MAC.
    assert result["result"].unique_id is None and CONF_MAC not in result["data"]


async def test_dhcp_discovery_records_mac_when_host_matches(hass: HomeAssistant):
    from homeassistant.config_entries import SOURCE_DHCP

    from custom_components.yealink_local.config_flow import YealinkConfigFlow

    flow = YealinkConfigFlow()
    flow.hass = hass
    flow.context = {"source": SOURCE_DHCP}
    flow.handler = DOMAIN
    flow._discovered = {CONF_HOST: "192.0.2.7", CONF_MAC: "c4:fc:22:00:00:01"}
    flow._data = {**user_input("192.0.2.7")}
    flow._detection = pyyealink.Detection(
        transport=pyyealink.TransportType.SERVLET, model="AX86R", title="t",
        firmware="1", supports_status=False)
    await flow.async_set_unique_id("c4:fc:22:00:00:01")
    result = await flow.async_step_push({CONF_PROVISION_PUSH: False})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_MAC] == "c4:fc:22:00:00:01"
    assert flow.unique_id == "c4:fc:22:00:00:01"


async def test_dhcp_updates_moved_phone(hass: HomeAssistant):
    from homeassistant.config_entries import SOURCE_DHCP

    entry = MockConfigEntry(
        domain=DOMAIN, title="Yealink AX86R (192.0.2.7)", unique_id="c4:fc:22:00:00:01",
        data={**user_input("192.0.2.7"), CONF_TRANSPORT: "servlet", CONF_WEBHOOK_ID: WEBHOOK_ID})
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=_dhcp("192.0.2.9"))
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == "192.0.2.9"
    assert entry.title == "Yealink AX86R (192.0.2.9)"


async def test_dhcp_ignores_phone_added_before_mac_known(hass: HomeAssistant):
    from homeassistant.config_entries import SOURCE_DHCP

    entry = MockConfigEntry(
        domain=DOMAIN, title="Yealink T46S", unique_id=None,
        data={**user_input("192.0.2.7"), CONF_TRANSPORT: "servlet", CONF_WEBHOOK_ID: WEBHOOK_ID})
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=_dhcp("192.0.2.7", "805ec0000002"))
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"


# ---------------------------------------------------------------------------
# screen camera
# ---------------------------------------------------------------------------
async def _enable_camera(hass: HomeAssistant, entry) -> str:
    from homeassistant.helpers import entity_registry as er

    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("camera", DOMAIN, f"{entry.entry_id}_screen")
    assert entity_id and registry.async_get(entity_id).disabled_by is not None
    registry.async_update_entity(entity_id, disabled_by=None)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    return entity_id


@pytest.mark.parametrize(("kind", "model", "mime", "path"), [
    ("ax", "AX86R", "image/jpeg", "/screencapture"),
    ("desk", "T21P_E2", "image/bmp", "/servlet?m=mod_action&command=screenshot"),
])
async def test_screen_camera(hass: HomeAssistant, phone, kind, model, mime, path):
    from homeassistant.components.camera import async_get_image

    from custom_components.yealink_local import camera

    sim, host = phone
    sim.screenshot = kind
    entry = await setup_entry(hass, host, model=model)
    entity_id = await _enable_camera(hass, entry)

    image = await async_get_image(hass, entity_id)
    assert image.content_type == mime and image.content
    # The working URL is tried first for this phone type and remembered.
    shots = [r for r in sim.requests if "screen" in r]
    assert shots == [path]

    # Rapid refreshes reuse the last picture; later ones ask the phone again.
    await async_get_image(hass, entity_id)
    assert len([r for r in sim.requests if "screen" in r]) == 1
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(camera, "MIN_FETCH_INTERVAL", 0)
        await async_get_image(hass, entity_id)
    assert [r for r in sim.requests if "screen" in r] == [path, path]


async def test_screen_camera_without_screenshot_support(hass: HomeAssistant, phone):
    from homeassistant.components.camera import async_get_image
    from homeassistant.exceptions import HomeAssistantError

    sim, host = phone
    sim.screenshot = None
    entry = await setup_entry(hass, host)
    entity_id = await _enable_camera(hass, entry)
    with pytest.raises(HomeAssistantError):
        await async_get_image(hass, entity_id)


async def test_set_config_explains_each_refused_setting(hass: HomeAssistant, phone):
    """T46S 66.84 stores Action URLs but keeps features.dnd.allow unchanged."""
    from homeassistant.exceptions import HomeAssistantError

    sim, host = phone
    sim.readonly_keys = {"features.dnd.allow", "no.such.setting"}  # unknown: never stored
    entry = await setup_entry(hass, host, model="T46S")
    device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, entry.entry_id)})
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            DOMAIN, "set_config",
            {"device_id": device.id, "values": {"features.dnd.allow": "1",
                                                 "no.such.setting": "1",
                                                 "local_time.ntp_server2": "ntp.example"}},
            blocking=True)
    msg = str(err.value)
    assert "features.dnd.allow (phone kept '0')" in msg
    assert "no.such.setting (phone reports no such setting)" in msg
    assert "ntp_server2" not in msg and sim.config["local_time.ntp_server2"] == "ntp.example"
    assert "read-only remotely" in msg


async def test_writes_ignored_is_remembered_per_firmware(hass: HomeAssistant, phone):
    """Survives a restart (manual URLs never trigger a re-check); reset by new firmware."""
    from custom_components.yealink_local.const import CONF_WRITES_IGNORED_FW

    sim, host = phone
    sim.readonly = True
    entry = await setup_entry(hass, host, provision=True, model="T21P_E2")
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.data[CONF_WRITES_IGNORED_FW] == sim.firmware

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.runtime_data.coordinator.config_writes_ignored

    sim.firmware = "52.84.0.200"
    await entry.runtime_data.coordinator.async_refresh()
    assert not entry.runtime_data.coordinator.config_writes_ignored


# ---------------------------------------------------------------------------
# call history
# ---------------------------------------------------------------------------
async def _replay(hass: HomeAssistant, client, records, webhook_id: str = WEBHOOK_ID) -> None:
    for rec in records:
        resp = await client.get(f"/api/webhook/{webhook_id}?{push_query(rec)}",
                                headers={"User-Agent": rec["user_agent"]})
        assert resp.status == 200
    await hass.async_block_till_done()


async def test_call_history(hass: HomeAssistant, phone, hass_client_no_auth):
    from datetime import timedelta

    from homeassistant.util import dt as dt_util
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    from custom_components.yealink_local.history import SAVE_DELAY

    sim, host = phone
    entry = await setup_entry(hass, host)
    client = await hass_client_no_auth()
    state = hass.states.get("sensor.yealink_ax86r_call_history")
    assert state.state == "unknown" and state.attributes["calls"] == []

    await _replay(hass, client, RECORDED[:7])  # missed call, then the next one ringing
    calls = hass.states.get("sensor.yealink_ax86r_call_history").attributes["calls"]
    assert [(c["direction"], c["result"]) for c in calls] == [
        ("incoming", "ringing"), ("incoming", "missed")]

    await _replay(hass, client, RECORDED[7:21])
    state = hass.states.get("sensor.yealink_ax86r_call_history")
    calls = state.attributes["calls"]
    assert [(c["direction"], c["result"]) for c in calls] == [
        ("outgoing", "answered"), ("incoming", "answered"), ("incoming", "missed")]
    assert state.state == f"To {calls[0]['name']} · answered"  # name wins over number
    assert hass.states.get("sensor.yealink_ax86r_call_history").attributes["calls"][2][
        "result"] == "missed"

    # Saved to disk and back after a restart of the integration.
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=SAVE_DELAY + 1))
    await hass.async_block_till_done()
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    restored = hass.states.get("sensor.yealink_ax86r_call_history").attributes["calls"]
    assert restored == calls


async def test_call_history_size_option(hass: HomeAssistant, phone, hass_client_no_auth):
    from custom_components.yealink_local.const import CONF_HISTORY_SIZE

    sim, host = phone
    entry = await setup_entry(hass, host)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_PROVISION_PUSH: False, "check_source": True,
                            "poll_interval": 60, CONF_HISTORY_SIZE: 2})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    client = await hass_client_no_auth()
    await _replay(hass, client, RECORDED)
    calls = hass.states.get("sensor.yealink_ax86r_call_history").attributes["calls"]
    assert [c["direction"] for c in calls] == ["outgoing", "incoming"]


async def test_combined_call_history(hass: HomeAssistant, phone, hass_client_no_auth):
    from homeassistant.helpers import entity_registry as er

    sim, host = phone
    first = await setup_entry(hass, host)
    second_hook = "b" * 64
    second = MockConfigEntry(
        domain=DOMAIN, title="Yealink T46S", unique_id=None,
        data={**user_input(host), CONF_TRANSPORT: "servlet", CONF_MODEL: "T46S",
              CONF_WEBHOOK_ID: second_hook},
        options={CONF_PROVISION_PUSH: False})
    second.add_to_hass(hass)
    assert await hass.config_entries.async_setup(second.entry_id)
    await hass.async_block_till_done()

    registry = er.async_get(hass)
    combined = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{DOMAIN}_combined_call_history")
    assert combined and registry.async_get(combined).disabled_by is not None
    registry.async_update_entity(combined, disabled_by=None)
    await hass.config_entries.async_reload(first.entry_id)
    await hass.async_block_till_done()

    client = await hass_client_no_auth()
    await _replay(hass, client, RECORDED[:5])  # missed call on the first phone
    other_mac = [json.loads(json.dumps(r).replace("c4:fc:22:00:00:01", "00:15:65:00:00:02"))
                 for r in RECORDED[15:21]]
    await _replay(hass, client, other_mac, second_hook)  # outgoing on the second
    assert hass.states.get(combined).state.startswith("To ")
    calls = hass.states.get(combined).attributes["calls"]
    assert [(c["phone"], c["direction"]) for c in calls] == [
        ("Yealink T46S", "outgoing"), ("Yealink AX86R", "incoming")]

    # Unloading the phone that hosts it hands it over; it keeps working.
    owner = registry.async_get(combined).config_entry_id
    other = second if owner == first.entry_id else first
    await hass.config_entries.async_unload(owner)
    await hass.async_block_till_done()
    assert registry.async_get(combined).config_entry_id == other.entry_id
    calls = hass.states.get(combined).attributes["calls"]
    assert [c["phone"] for c in calls] == [other.title]
