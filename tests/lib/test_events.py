"""State machine replayed against events recorded on a real AX86R."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from custom_components.yealink_local.pyyealink import (
    CallEventType,
    CallState,
    PhoneState,
    apply_event,
    build_action_url,
    parse_push,
)
from custom_components.yealink_local.pyyealink.events import URL_VARIABLES, sip_user
from custom_components.yealink_local.pyyealink.phonecfg import parse_status

FIXTURES = Path(__file__).parent.parent / "fixtures"
RECORDED = json.loads((FIXTURES / "ax86r_180.87.0.15_events.json").read_text(encoding="utf-8"))


def to_query(rec: dict) -> dict[str, str]:
    """Recorded events used the bench's URL format; map to the integration's."""
    q = dict(rec["query"])
    q["e"] = rec["event"]
    q["name"] = q.pop("dr", "")
    return q


def replay(records):
    state = PhoneState()
    emitted = []
    t0 = datetime(2026, 12, 6, tzinfo=UTC)
    states = []
    for i, rec in enumerate(records):
        ev = parse_push(to_query(rec), rec["user_agent"], now=t0 + timedelta(seconds=i))
        state, call_event, call = apply_event(state, ev)
        states.append(state.call_state)
        if call_event:
            emitted.append((call_event, call.number if call else None))
    return state, emitted, states


def test_recorded_session():
    state, emitted, _ = replay(RECORDED)
    assert emitted == [
        (CallEventType.INCOMING, "125"), (CallEventType.MISSED, "125"),          # missed
        (CallEventType.INCOMING, "125"), (CallEventType.ANSWERED, "125"),        # answered
        (CallEventType.ENDED, "125"),
        (CallEventType.OUTGOING, "125"), (CallEventType.ANSWERED, "125"),        # outgoing
        (CallEventType.ENDED, "125"),
    ]
    assert state.call_state is CallState.IDLE
    assert state.dnd is False                       # dnd_on then dnd_off at the end
    assert state.last_missed and state.last_missed.name == "Alice"
    assert state.battery == 100 and state.rssi is not None


def test_answered_call_states():
    answered = RECORDED[5:14]  # idle_to_busy .. busy_to_idle of the answered call
    _, _, states = replay(answered)
    assert CallState.RINGING in states and CallState.IN_CALL in states
    assert CallState.HELD in states and states[-1] is CallState.IDLE


def test_burst_reordering_does_not_downgrade_ringing():
    incoming, idle_to_busy = RECORDED[1], RECORDED[0]
    _, _, states = replay([incoming, idle_to_busy])
    assert states == [CallState.RINGING, CallState.RINGING]


def test_parse_push_identity_from_user_agent():
    rec = RECORDED[0]
    ev = parse_push(to_query(rec), rec["user_agent"])
    assert ev.ua_mac == "c4:fc:22:00:00:01" and ev.ua_model == "AX86R"
    assert ev.mac == "c4:fc:22:00:00:01"


def test_unsubstituted_and_empty_values_become_none():
    ev = parse_push({"e": "unregistered", "mac": "", "bat": "$battery_percentage",
                     "cid": "-1"}, None)
    assert ev.mac is None and ev.battery is None and ev.call_id is None


@pytest.mark.parametrize(("uri", "user"), [
    ("sip:125@pbx.example", "125"), ("sip:@", None), ("125@host", "125"), (None, None),
])
def test_sip_user(uri, user):
    assert sip_user(uri) == user


def test_action_url_shape():
    url = build_action_url("http://ha:8123/api/webhook/abc", "incoming_call")
    assert url.startswith("http://ha:8123/api/webhook/abc?e=incoming_call&")
    assert all(f"{k}={v}" in url for k, v in URL_VARIABLES.items())
    assert len(url) < 511


def test_compact_action_url_round_trip():
    from custom_components.yealink_local.pyyealink import expand_compact
    url = build_action_url("http://ha:8123/api/webhook/abc", "incoming_call",
                           handset_metrics=False, compact=True)
    assert "&" not in url and url.endswith(";name=$display_remote")
    query = url.split("?", 1)[1].removeprefix("e=")
    filled = (query.replace("$mac", "00:15:65:00:00:01").replace("$remote", "sip:128@pbx;user=phone")
              .replace("$display_remote", "Bob; Desk").replace("$call_id", "7"))
    event = parse_push({"e": filled}, None)
    assert event.event == "incoming_call" and event.remote_number == "128"
    assert event.remote_name == "Bob; Desk" and event.call_id == "7"
    assert event.mac == "00:15:65:00:00:01" and event.ip is None  # "$ip" left unsubstituted
    assert expand_compact({"e": "dnd_on"}) == {"e": "dnd_on"}


def test_action_url_without_handset_metrics_fits_255():
    base = "http://192.0.2.1:8123/api/webhook/" + "a" * 64  # realistic HA webhook URL
    for event in ("incoming_call", "call_remote_canceled", "no_answer_fwd_off"):
        url = build_action_url(base, event, handset_metrics=False)
        assert "bat=" not in url and "rssi=" not in url and "mac=$mac" in url
        assert len(url) <= 255


def test_parse_status_fixture():
    status = parse_status((FIXTURES / "ax86r_180.87.0.15_status.ini").read_text(encoding="utf-8"))
    assert status.firmware == "180.87.0.15"
    assert status.dnd is False
    assert status.accounts[0].enabled and status.accounts[0].user == "127"
    assert not status.accounts[1].enabled
