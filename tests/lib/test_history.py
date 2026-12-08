"""Call history built from events recorded on a real AX86R, plus reordering cases."""

from __future__ import annotations

import json
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path

from custom_components.yealink_local.pyyealink import (
    CallEventType,
    CallHistory,
    CallInfo,
    CallState,
    PhoneState,
    apply_event,
    parse_push,
)

FIXTURES = Path(__file__).parent.parent / "fixtures"
RECORDED = json.loads((FIXTURES / "ax86r_180.87.0.15_events.json").read_text(encoding="utf-8"))
T0 = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)


def to_query(rec: dict) -> dict:
    q = dict(rec["query"])
    q["e"] = rec["event"]
    q["name"] = q.pop("dr", "")
    return q


def replay(records, history: CallHistory | None = None, step: float = 1.0) -> CallHistory:
    """Feed events like the integration does: state first, then the call event."""
    history = history or CallHistory(20)
    state = PhoneState()
    for i, rec in enumerate(records):
        now = T0 + timedelta(seconds=i * step)
        ev = parse_push(to_query(rec), rec["user_agent"], now=now)
        was_busy = state.call_state is not CallState.IDLE
        state, call_event, call = apply_event(state, ev)
        if was_busy and state.call_state is CallState.IDLE:
            history.idle(now)
        if call_event:
            history.apply(call_event, call, now)
    return history


def test_recorded_calls():
    history = replay(RECORDED)
    calls = history.as_list()
    assert [(c["direction"], c["result"]) for c in calls] == [
        ("outgoing", "answered"), ("incoming", "answered"), ("incoming", "missed")]
    outgoing, answered, missed = calls
    assert answered["duration"] == 3  # call_established at +9 s, call_terminated at +12 s
    assert missed["duration"] is None and missed["ended"]
    assert all(c["number"] for c in calls)
    assert outgoing["call_id"] == "32771"


def test_unanswered_outgoing_and_rejected():
    history = CallHistory(20)
    out = CallInfo(number="125", name=None, call_id="9", direction="outgoing", at=T0)
    history.apply(CallEventType.OUTGOING, out, T0)
    history.apply(CallEventType.ENDED, out, T0 + timedelta(seconds=20))
    inc = CallInfo(number="128", name="Bob", call_id="10", direction="incoming", at=T0)
    history.apply(CallEventType.INCOMING, inc, T0)
    history.apply(CallEventType.REJECTED, inc, T0 + timedelta(seconds=2))
    assert [c["result"] for c in history.as_list()] == ["rejected", "not_answered"]


def test_missed_call_after_idle_updates_the_same_record():
    """busy_to_idle can beat missed_call: the call is closed, then corrected."""
    history = CallHistory(20)
    inc = CallInfo(number="128", name="Bob", call_id="11", direction="incoming", at=T0)
    history.apply(CallEventType.INCOMING, inc, T0)
    history.idle(T0 + timedelta(seconds=5))
    assert history.as_list()[0]["result"] == "cancelled"
    history.apply(CallEventType.MISSED, inc, T0 + timedelta(seconds=5))
    assert [c["result"] for c in history.as_list()] == ["missed"]


def test_missed_without_call_id_joins_the_cancelled_call():
    history = CallHistory(20)
    inc = CallInfo(number="128", name="Bob", call_id=None, direction="incoming", at=T0)
    history.apply(CallEventType.INCOMING, inc, T0)
    history.idle(T0 + timedelta(seconds=5))
    history.apply(CallEventType.MISSED, inc, T0 + timedelta(seconds=5))
    assert [c["result"] for c in history.as_list()] == ["missed"]


def test_late_answer_still_counts():
    history = CallHistory(20)
    inc = CallInfo(number="128", name="Bob", call_id="12", direction="incoming", at=T0)
    history.apply(CallEventType.INCOMING, inc, T0)
    history.idle(T0 + timedelta(seconds=30))
    history.apply(CallEventType.ANSWERED, inc, T0 + timedelta(seconds=30))
    assert history.as_list()[0]["result"] == "answered"


def test_size_limit_and_round_trip():
    history = CallHistory(3)
    for i in range(5):
        call = CallInfo(number=str(100 + i), name=None, call_id=str(i), direction="incoming",
                        at=T0 + timedelta(minutes=i))
        history.apply(CallEventType.INCOMING, call, call.at)
        history.apply(CallEventType.MISSED, call, call.at)
    assert [c["number"] for c in history.as_list()] == ["104", "103", "102"]
    restored = CallHistory.from_list(2, history.as_list() + [{"bogus": 1}])
    assert [c["number"] for c in restored.as_list()] == ["104", "103"]


def test_shuffled_bursts_never_lose_a_call():
    """Each call's events shuffled within the call: every call still ends up closed."""
    calls, current = [], []
    for rec in RECORDED:
        current.append(rec)
        if rec["event"] == "busy_to_idle":
            calls.append(current)
            current = []
    rng = random.Random(4)
    for _ in range(50):
        history = CallHistory(20)
        for call in calls:
            body = call[:-1]
            rng.shuffle(body)
            replay(body + call[-1:], history)
        results = [c["result"] for c in history.as_list()]
        assert len(results) == 3 and "ringing" not in results and "in_call" not in results
