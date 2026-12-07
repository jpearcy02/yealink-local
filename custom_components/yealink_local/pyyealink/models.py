"""Plain data types shared by the Yealink client and state machine."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class TransportType(StrEnum):
    """HTTP command endpoint families."""

    SERVLET = "servlet"            # /servlet?key=   (V70+ : T4x, T5x, AX, T21P E2)
    CONFIGMANAPP = "configmanapp"  # /cgi-bin/ConfigManApp.com?key=  (V6x/V70 T2xP)
    CGISERVER = "cgiserver"        # /cgi-bin/cgiServer.exx?key=     (oldest V60/V61)


class Command(StrEnum):
    """Transport-neutral phone commands."""

    ANSWER = "answer"
    HANGUP = "hangup"
    REBOOT = "reboot"
    DND_ON = "dnd_on"
    DND_OFF = "dnd_off"
    MUTE = "mute"
    HOLD = "hold"
    VOLUME_UP = "volume_up"
    VOLUME_DOWN = "volume_down"


class ForwardMode(StrEnum):
    """Call-forward modes."""

    ALWAYS = "always"
    BUSY = "busy"
    NO_ANSWER = "no_answer"


@dataclass(frozen=True, slots=True)
class ForwardState:
    """State of one forward mode as reported by ``phonecfg=get``."""

    enabled: bool
    target: str | None = None
    ring_times: int | None = None


@dataclass(frozen=True, slots=True)
class Account:
    """One SIP account line from ``[Accounts]``.

    Raw format (AX 180.87): ``Enabled|label|user|display|<?>|user@server|``.
    The 5th field is not yet identified (it is not DND or forward state).
    """

    index: int
    enabled: bool
    label: str
    user: str
    display_name: str
    uri: str
    raw: str


@dataclass(frozen=True, slots=True)
class PhoneStatus:
    """Parsed result of ``/servlet?phonecfg=get&accounts=1&dnd=1&fw=1``."""

    firmware: str | None
    dnd: bool | None
    forwards: dict[ForwardMode, ForwardState] = field(default_factory=dict)
    accounts: tuple[Account, ...] = ()
    config: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Detection:
    """Result of probing a phone during setup."""

    transport: TransportType
    model: str | None
    title: str | None
    firmware: str | None
    supports_status: bool
