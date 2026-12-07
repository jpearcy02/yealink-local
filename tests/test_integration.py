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
