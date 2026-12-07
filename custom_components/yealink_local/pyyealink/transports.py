"""Per-endpoint URL builders and key tables.

Each transport knows how to turn a :class:`Command` into a request path. The
key tables come from Yealink docs and the probes in docs/hardware-notes.md; entries
marked "verified" were confirmed on real AX handsets.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import quote

from .models import Command, ForwardMode, TransportType

# Characters that may appear in a dialable number / key value without encoding.
NUMBER_RE = re.compile(r"^[0-9*#+]{1,32}$")
KEY_RE = re.compile(r"^[A-Za-z0-9_=:.*#+@-]{1,64}$")


def encode_value(value: str) -> str:
    """Percent-encode a value for use in a key/number (keeps it phone-safe)."""
    return quote(value, safe="*#")


@dataclass(frozen=True, slots=True)
class Transport:
    """Request-path builder for one endpoint family."""

    type: TransportType
    base: str
    keys: dict[Command, str] = field(default_factory=dict)
    supports_status: bool = False
    supports_config: bool = False
    supports_forward: bool = False

    # --- paths ---------------------------------------------------------
    def key_path(self, key: str) -> str:
        if not KEY_RE.match(key):
            raise ValueError(f"invalid key {key!r}")
        return f"{self.base}?key={quote(key, safe='=:*#@.')}"

    def command_path(self, command: Command) -> str:
        return self.key_path(self.keys[command])

    def dial_path(self, number: str, outgoing_uri: str | None = None) -> str:
        if not NUMBER_RE.match(number):
            raise ValueError(f"invalid number {number!r}")
        num = encode_value(number)  # '+' must become %2B (ha-yealink lesson)
        if self.type is TransportType.SERVLET:
            path = f"{self.base}?key=number={num}"   # [T] exact servlet dial form
        else:
            path = f"{self.base}?number={num}"
        if outgoing_uri and self.type is not TransportType.CGISERVER:
            path += f"&outgoing_uri={quote(outgoing_uri, safe='@.:')}"
        return path

    def forward_key(self, mode: ForwardMode, enabled: bool, target: str | None,
                    ring_times: int | None) -> str:
        """Action URI key for call forward (servlet only; verified for ALWAYS)."""
        if not self.supports_forward:
            raise ValueError("forward not supported on this transport")
        name = {ForwardMode.ALWAYS: "AlwaysFwd", ForwardMode.BUSY: "BusyFwd",
                ForwardMode.NO_ANSWER: "NoAnswFwd"}[mode]
        if not enabled:
            return f"{name}Off"
        if not target or not NUMBER_RE.match(target):
            raise ValueError(f"invalid forward target {target!r}")
        key = f"{name}On={target}"
        if mode is ForwardMode.NO_ANSWER and ring_times:
            key += f"={int(ring_times)}"
        return key

    # --- probing --------------------------------------------------------
    @property
    def probe_path(self) -> str:
        """Harmless request used to detect the endpoint (never an action key)."""
        if self.type is TransportType.SERVLET:
            return f"{self.base}?phonecfg=get&fw=1"
        return self.base


_COMMON_LEGACY = {
    Command.ANSWER: "OK",
    Command.HANGUP: "X",
    Command.REBOOT: "Reboot",
    Command.DND_ON: "DNDOn",
    Command.DND_OFF: "DNDOff",
    Command.MUTE: "MUTE",
    Command.VOLUME_UP: "VOLUME_UP",
    Command.VOLUME_DOWN: "VOLUME_DOWN",
}

SERVLET = Transport(
    type=TransportType.SERVLET,
    base="/servlet",
    keys={
        Command.ANSWER: "ANSWER",
        Command.HANGUP: "CALLEND",
        Command.REBOOT: "Reboot",
        Command.DND_ON: "DNDOn",      # verified AX 180.87
        Command.DND_OFF: "DNDOff",    # verified AX 180.87
        Command.MUTE: "MUTE",
        Command.HOLD: "HOLD",          # toggles hold/resume; unverified on hardware
        Command.VOLUME_UP: "VOLUME_UP",
        Command.VOLUME_DOWN: "VOLUME_DOWN",
    },
    supports_status=True,
    supports_config=True,
    supports_forward=True,            # AlwaysFwdOn/Off verified AX 180.87
)

CONFIGMANAPP = Transport(
    type=TransportType.CONFIGMANAPP,
    base="/cgi-bin/ConfigManApp.com",
    keys=dict(_COMMON_LEGACY),
)

CGISERVER = Transport(
    type=TransportType.CGISERVER,
    base="/cgi-bin/cgiServer.exx",
    keys=dict(_COMMON_LEGACY),
)

TRANSPORTS: dict[TransportType, Transport] = {
    t.type: t for t in (SERVLET, CONFIGMANAPP, CGISERVER)
}
