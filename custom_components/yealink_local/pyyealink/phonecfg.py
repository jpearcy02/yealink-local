"""Parser for the INI-style ``phonecfg=get`` response.

Example (AX86R 180.87.0.15)::

    [Status]
    FirmwareVersion=180.87.0.15
    [Accounts]
    Account0=Enabled|Alice|127|Alice|Off|127@pbx.example|
    [DND]
    State=Off
    [Forward_always]
    State=Off
    Target=
    [Forward_noanswer]
    Ringtimes=12
    State=Off
    Target=
    [Config]
    features.dnd.enable = 0
"""

from __future__ import annotations

from .models import Account, ForwardMode, ForwardState, PhoneStatus

_FORWARD_SECTIONS = {
    "Forward_always": ForwardMode.ALWAYS,
    "Forward_busy": ForwardMode.BUSY,
    "Forward_noanswer": ForwardMode.NO_ANSWER,
}


def parse_ini(text: str) -> dict[str, dict[str, str]]:
    """Parse ``[Section]`` / ``key=value`` text. Values may contain '='."""
    out: dict[str, dict[str, str]] = {}
    section = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            out.setdefault(section, {})
            continue
        if "=" in line:
            key, value = line.split("=", 1)
            out.setdefault(section, {})[key.strip()] = value.strip()
    return out


def _on(value: str | None) -> bool | None:
    if value is None:
        return None
    return value.strip().lower() in ("on", "1", "true", "enabled")


def _parse_account(index: int, raw: str) -> Account:
    parts = raw.split("|")
    parts += [""] * (6 - len(parts))
    return Account(
        index=index,
        enabled=parts[0].strip().lower() == "enabled",
        label=parts[1],
        user=parts[2],
        display_name=parts[3],
        uri=parts[5],
        raw=raw,
    )


def parse_status(text: str) -> PhoneStatus:
    """Build a :class:`PhoneStatus` from a ``phonecfg=get`` response body."""
    ini = parse_ini(text)

    forwards: dict[ForwardMode, ForwardState] = {}
    for section, mode in _FORWARD_SECTIONS.items():
        if section in ini:
            sec = ini[section]
            rings = sec.get("Ringtimes")
            forwards[mode] = ForwardState(
                enabled=bool(_on(sec.get("State"))),
                target=sec.get("Target") or None,
                ring_times=int(rings) if rings and rings.isdigit() else None,
            )

    accounts = []
    for key, value in ini.get("Accounts", {}).items():
        if key.startswith("Account") and key[7:].isdigit():
            accounts.append(_parse_account(int(key[7:]), value))
    accounts.sort(key=lambda a: a.index)

    return PhoneStatus(
        firmware=ini.get("Status", {}).get("FirmwareVersion"),
        dnd=_on(ini.get("DND", {}).get("State")),
        forwards=forwards,
        accounts=tuple(accounts),
        config=dict(ini.get("Config", {})),
    )
