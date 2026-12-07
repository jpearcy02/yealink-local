"""Action URL (push) parsing and the call-state machine.

Event sequences recorded on an AX86R (180.87.0.15), see docs/hardware-notes.md:

* missed:   idle_to_busy, incoming_call ... call_remote_canceled, missed_call, busy_to_idle
* answered: idle_to_busy, incoming_call, off_hook, answer_new_incoming_call,
            call_established, hold, unhold, call_terminated, busy_to_idle
* outgoing: off_hook, idle_to_busy, off_hook, outgoing_call, call_established,
            call_terminated, busy_to_idle

Events arrive in bursts milliseconds apart; the machine must tolerate small
reorderings. ``busy_to_idle`` is the authoritative reset.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum

from .models import ForwardMode, ForwardState, PhoneStatus

# Events provisioned by default (docs/hardware-notes.md).
DEFAULT_EVENTS: tuple[str, ...] = (
    "incoming_call", "outgoing_call", "call_established", "call_terminated",
    "missed_call", "call_remote_canceled", "reject_incoming_call", "forward_incoming_call",
    "idle_to_busy", "busy_to_idle", "hold", "unhold", "mute", "unmute",
    "dnd_on", "dnd_off", "always_fwd_on", "always_fwd_off", "busy_fwd_on", "busy_fwd_off",
    "no_answer_fwd_on", "no_answer_fwd_off",
    "setup_completed", "registered", "unregistered", "register_failed", "ip_change",
)

# Query parameters in the provisioned URL -> Yealink variables.
URL_VARIABLES: dict[str, str] = {
    "mac": "$mac", "ip": "$ip", "model": "$model", "fw": "$firmware",
    "local": "$local", "remote": "$remote", "name": "$display_remote", "cid": "$call_id",
    "bat": "$battery_percentage", "chg": "$charge_status", "rssi": "$wifi_rssi",
}

UA_RE = re.compile(r"Yealink\s+(?:SIP-)?(\S+)\s+(\d+\.\d+\.\d+\.\d+)\s+([0-9a-fA-F:]{17})")
SIP_USER_RE = re.compile(r"^(?:sips?:)?([^@;]*)@?")


# Only meaningful on battery handsets; left out elsewhere to keep URLs short.
HANDSET_VARIABLES: frozenset[str] = frozenset({"bat", "chg", "rssi"})

# Compact form for phones that cannot store "&" in a setting (T21P E2 / T46S,
# V84: ``phonecfg=set`` splits the value at "&"). Everything rides in ``e``,
# separated by ";"; free text ($display_remote) goes last so it may contain ";".
COMPACT_SEP = ";"
COMPACT_LAST = "name"


def build_action_url(base_url: str, event: str, handset_metrics: bool = True,
                     compact: bool = False) -> str:
    """URL the phone should GET for ``event``. ``base_url`` ends before '?'."""
    pairs = [(k, v) for k, v in URL_VARIABLES.items()
             if handset_metrics or k not in HANDSET_VARIABLES]
    if not compact:
        return f"{base_url}?e={event}&" + "&".join(f"{k}={v}" for k, v in pairs)
    pairs.sort(key=lambda kv: kv[0] == COMPACT_LAST)
    return f"{base_url}?e={event}{COMPACT_SEP}" + COMPACT_SEP.join(f"{k}={v}" for k, v in pairs)


def expand_compact(query: Mapping[str, str]) -> dict[str, str]:
    """Undo :func:`build_action_url`'s compact form; other queries pass through."""
    out = dict(query)
    raw = out.get("e") or ""
    if COMPACT_SEP not in raw:
        return out
    head, _, name = raw.partition(f"{COMPACT_SEP}{COMPACT_LAST}=")
    event, *pieces = head.split(COMPACT_SEP)
    out["e"] = event
    for piece in pieces:
        k, sep, v = piece.partition("=")
        if sep and k in URL_VARIABLES:  # ignore e.g. ";user=phone" from a SIP URI
            out.setdefault(k, v)
    if f"{COMPACT_SEP}{COMPACT_LAST}=" in raw:
        out.setdefault(COMPACT_LAST, name)
    return out


class CallState(StrEnum):
    IDLE = "idle"
    OFF_HOOK = "off_hook"
    RINGING = "ringing"
    DIALING = "dialing"
    IN_CALL = "in_call"
    HELD = "held"


class CallEventType(StrEnum):
    """Event types exposed on the HA event entity."""

    INCOMING = "incoming"
    OUTGOING = "outgoing"
    ANSWERED = "answered"
    ENDED = "ended"
    MISSED = "missed"
    REJECTED = "rejected"
    FORWARDED = "forwarded"


@dataclass(frozen=True, slots=True)
class PushEvent:
    """One parsed Action URL request."""

    event: str
    received_at: datetime
    mac: str | None = None
    ip: str | None = None
    model: str | None = None
    firmware: str | None = None
    local: str | None = None
    remote: str | None = None
    remote_number: str | None = None
    remote_name: str | None = None
    call_id: str | None = None
    battery: int | None = None
    charging: str | None = None
    rssi: int | None = None
    ua_model: str | None = None
    ua_mac: str | None = None


def _clean(value: str | None) -> str | None:
    """Empty values and unsubstituted '$variables' become None."""
    if value is None:
        return None
    value = value.strip()
    if not value or value.startswith("$"):
        return None
    return value


def _int(value: str | None) -> int | None:
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


def normalize_mac(value: str | None) -> str | None:
    if not value:
        return None
    hexdigits = re.sub(r"[^0-9a-fA-F]", "", value).lower()
    if len(hexdigits) != 12:
        return None
    return ":".join(hexdigits[i:i + 2] for i in range(0, 12, 2))


def sip_user(uri: str | None) -> str | None:
    """'sip:125@192.168.1.5' -> '125'; 'sip:@' -> None."""
    if not uri:
        return None
    match = SIP_USER_RE.match(uri)
    user = match.group(1) if match else None
    return user or None


def parse_push(query: Mapping[str, str], user_agent: str | None,
               now: datetime | None = None) -> PushEvent:
    q = {k: _clean(v) for k, v in expand_compact(query).items()}
    ua_model = ua_mac = None
    if user_agent and (m := UA_RE.search(user_agent)):
        ua_model, ua_mac = m.group(1), normalize_mac(m.group(3))
    remote = q.get("remote")
    call_id = q.get("cid")
    return PushEvent(
        event=(q.get("e") or "").lower(),
        received_at=now or datetime.now(UTC),
        mac=normalize_mac(q.get("mac")),
        ip=q.get("ip"),
        model=q.get("model"),
        firmware=q.get("fw"),
        local=q.get("local"),
        remote=remote,
        remote_number=sip_user(remote),
        remote_name=q.get("name"),
        call_id=None if call_id in (None, "-1") else call_id,
        battery=_int(q.get("bat")),
        charging=q.get("chg"),
        rssi=_int(q.get("rssi")),
        ua_model=ua_model,
        ua_mac=ua_mac,
    )


@dataclass(frozen=True, slots=True)
class CallInfo:
    number: str | None
    name: str | None
    call_id: str | None
    direction: str  # "incoming" | "outgoing"
    at: datetime


@dataclass(frozen=True, slots=True)
class PhoneState:
    """Everything the entities render. Poll and push both update it."""

    call_state: CallState = CallState.IDLE
    active_call: CallInfo | None = None
    last_caller: CallInfo | None = None
    last_missed: CallInfo | None = None
    muted: bool | None = None
    dnd: bool | None = None
    forwards: Mapping[ForwardMode, ForwardState] = field(default_factory=dict)
    registered: bool | None = None
    firmware: str | None = None
    battery: int | None = None
    charging: str | None = None
    rssi: int | None = None
    last_push: datetime | None = None
    last_event: str | None = None


_FWD_EVENTS = {
    "always_fwd": ForwardMode.ALWAYS,
    "busy_fwd": ForwardMode.BUSY,
    "no_answer_fwd": ForwardMode.NO_ANSWER,
}


def merge_status(state: PhoneState, status: PhoneStatus) -> PhoneState:
    """Fold a polled status read into the state (never touches call fields)."""
    return replace(
        state,
        dnd=status.dnd if status.dnd is not None else state.dnd,
        forwards=dict(status.forwards) or state.forwards,
        firmware=status.firmware or state.firmware,
    )


def _call_from(ev: PushEvent, direction: str) -> CallInfo:
    return CallInfo(number=ev.remote_number, name=ev.remote_name, call_id=ev.call_id,
                    direction=direction, at=ev.received_at)


def apply_event(state: PhoneState, ev: PushEvent) -> tuple[PhoneState, CallEventType | None,
                                                         CallInfo | None]:
    """Return (new state, call event to emit or None, call it refers to)."""
    s = replace(
        state,
        last_push=ev.received_at,
        last_event=ev.event,
        battery=ev.battery if ev.battery is not None else state.battery,
        charging=ev.charging or state.charging,
        rssi=ev.rssi if ev.rssi is not None else state.rssi,
        firmware=ev.firmware or state.firmware,
    )
    e = ev.event
    active = s.active_call

    if e == "incoming_call":
        call = _call_from(ev, "incoming")
        return replace(s, call_state=CallState.RINGING, active_call=call,
                       last_caller=call), CallEventType.INCOMING, call
    if e == "outgoing_call":
        call = _call_from(ev, "outgoing")
        return replace(s, call_state=CallState.DIALING, active_call=call), \
            CallEventType.OUTGOING, call
    if e == "call_established":
        call = active if active and (not ev.call_id or active.call_id == ev.call_id) \
            else _call_from(ev, "incoming")
        return replace(s, call_state=CallState.IN_CALL, active_call=call), \
            CallEventType.ANSWERED, call
    if e == "hold":
        return replace(s, call_state=CallState.HELD), None, None
    if e == "unhold":
        return replace(s, call_state=CallState.IN_CALL), None, None
    if e in ("mute", "unmute"):
        return replace(s, muted=e == "mute"), None, None
    if e == "call_terminated":
        call = active or _call_from(ev, "incoming")
        return replace(s, call_state=CallState.IDLE, active_call=None, muted=None), \
            CallEventType.ENDED, call
    if e == "missed_call":
        call = _call_from(ev, "incoming")
        return replace(s, call_state=CallState.IDLE, active_call=None, last_missed=call), \
            CallEventType.MISSED, call
    if e == "reject_incoming_call":
        call = active or _call_from(ev, "incoming")
        return replace(s, call_state=CallState.IDLE, active_call=None), \
            CallEventType.REJECTED, call
    if e == "forward_incoming_call":
        call = active or _call_from(ev, "incoming")
        return replace(s, call_state=CallState.IDLE, active_call=None), \
            CallEventType.FORWARDED, call
    if e == "call_remote_canceled":
        # Caller gave up; missed_call follows for unanswered incoming calls.
        return replace(s, call_state=CallState.IDLE, active_call=None), None, None
    if e == "idle_to_busy":
        # Only IDLE -> OFF_HOOK; never downgrade ringing/dialing (burst reordering).
        if s.call_state is CallState.IDLE:
            return replace(s, call_state=CallState.OFF_HOOK), None, None
        return s, None, None
    if e == "busy_to_idle":
        return replace(s, call_state=CallState.IDLE, active_call=None, muted=None), None, None
    if e in ("dnd_on", "dnd_off"):
        return replace(s, dnd=e == "dnd_on"), None, None
    for prefix, mode in _FWD_EVENTS.items():
        if e in (f"{prefix}_on", f"{prefix}_off"):
            prev = s.forwards.get(mode) or ForwardState(enabled=False)
            fwd = dict(s.forwards)
            fwd[mode] = replace(prev, enabled=e.endswith("_on"))
            return replace(s, forwards=fwd), None, None
    if e in ("registered", "setup_completed"):
        return replace(s, registered=True), None, None
    if e in ("unregistered", "register_failed"):
        return replace(s, registered=False), None, None
    return s, None, None
