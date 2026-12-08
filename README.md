# Yealink Local (Home Assistant custom integration)

[![Tests](https://github.com/jpearcy02/yealink-local/actions/workflows/tests.yml/badge.svg)](https://github.com/jpearcy02/yealink-local/actions/workflows/tests.yml)
[![Validate](https://github.com/jpearcy02/yealink-local/actions/workflows/validate.yml/badge.svg)](https://github.com/jpearcy02/yealink-local/actions/workflows/validate.yml)
[![Release](https://img.shields.io/github/v/release/jpearcy02/yealink-local)](https://github.com/jpearcy02/yealink-local/releases)

Local control of Yealink IP phones from Home Assistant: DND, call forward, click-to-dial,
answer/hang up, mute, hold, reboot, plus **live call state and caller ID** pushed by the phone.

Verified on AX83H / AX86R Wi-Fi handsets (firmware 180.86 / 180.87), T46S (66.84) and T21P E2
(52.84). Other wired T4x/T5x/T2x phones with V70+ firmware use the same Action URI (`/servlet`)
API; very old firmware falls back to the legacy `ConfigManApp.com` / `cgiServer.exx` endpoints
(commands only, no status read).

## What you get per phone

| Entity | Notes |
|---|---|
| Switch: Do not disturb | Phone-local DND (`DNDOn`/`DNDOff`) |
| Sensor: Call state | idle / off_hook / ringing / dialing / in_call / held (push) |
| Sensor: Last caller, Last missed call | Name, with number/call ID as attributes |
| Sensor: Call forward | Diagnostic; which forwards are on + targets |
| Sensor: Battery, Wi-Fi signal | AX/W handsets, updated by every push |
| Sensor: Registration, Last event, Firmware | Diagnostic |
| Binary sensor: Ringing, In call | |
| Binary sensor: Event push | Diagnostic; *Problem* when the phone's Action URLs no longer point at HA and can't be restored |
| Button: Answer, Hang up, Mute, Hold, Reboot | Mute and Hold toggle; Volume up/down available but disabled by default |
| Sensor: Call history | Who the latest call was with, e.g. `Alice · missed` or `To 125 · answered`; the last 20 calls (adjustable in options) in the `calls` attribute, kept across restarts |
| Sensor: Yealink call history | All phones combined, with a `phone` field. One for the whole integration, disabled by default |
| Camera: Screen | What the phone's screen shows now. Disabled by default: it shows caller names and wakes battery handsets each time it is viewed |
| Event: Call | `incoming`, `outgoing`, `answered`, `ended`, `missed`, `rejected`, `forwarded` |

Actions: `yealink_local.dial`, `yealink_local.call_forward`, `yealink_local.send_key`,
`yealink_local.get_config`, `yealink_local.set_config`.

**Reading and changing phone settings (advanced).** `get_config` returns any parameters from the
phone's config file. `set_config` writes them one at a time, then reads them back, and fails if
the phone did not store them. Some phones ignore remote setting changes entirely (T21P E2 on
52.84 firmware), and the T46S cuts values at `&`. Empty values can't be written.

```yaml
action: yealink_local.get_config
data:
  device_id: <your phone>
  keys: [features.dnd.allow, local_time.ntp_server1]
response_variable: cfg   # cfg.values["features.dnd.allow"]
---
action: yealink_local.set_config
data:
  device_id: <your phone>
  values:
    local_time.ntp_server1: pool.ntp.org
```

**Call history.** Each call in the `calls` attribute (newest first) has `started`,
`direction` (`incoming`/`outgoing`), `result`, `name`, `number` and `duration` (talk time in
seconds). `result` is one of:
- **Finished calls:** `answered`, `missed`, `rejected`, `forwarded`, `not_answered` (an
  outgoing call nobody picked up) or `cancelled` (stopped ringing without a missed-call event).
- **Calls still in progress:** `ringing`, `dialing` or `in_call`.

A Markdown card that lists them:

```yaml
type: markdown
title: Recent calls
content: |
  {% for c in state_attr('sensor.yealink_ax86r_call_history', 'calls') or [] %}
  - {{ as_timestamp(c.started) | timestamp_custom('%a %H:%M') }} · {{ '📞' if c.direction == 'outgoing' else ('❌' if c.result == 'missed' else '📲') }} **{{ c.name or c.number or 'Unknown' }}** {{ c.result | replace('_', ' ') }}{% if c.duration %} ({{ c.duration // 60 }}:{{ '%02d' % (c.duration % 60) }}){% endif %}
  {% endfor %}
```

For all phones, use `sensor.yealink_call_history` and add `{{ c.phone }}`.

**Discovery.** Home Assistant offers phones with a Yealink MAC address when they request an
address over DHCP. HA only sees DHCP traffic on its own network, so phones on another VLAN still
have to be added by hand. Once a phone has sent its first call event, HA knows its MAC and
updates the address by itself if the phone moves to a new IP.

## Install

**HACS:** HACS → ⋮ → Custom repositories → add `https://github.com/jpearcy02/yealink-local`
(type *Integration*), install **Yealink Local**, restart Home Assistant.

**Manual:** copy `custom_components/yealink_local` into your HA `config/custom_components/` and
restart Home Assistant.

Then add it: **Settings → Devices & services → Add integration → Yealink Local**.

## Before adding a phone

1. On the phone's web page: **Features → Remote Control → Action URI Allow IP List**, add Home
   Assistant's IP (wildcards like `192.168.1.*` work).
2. During setup HA toggles DND once to prove it can control the phone. The phone shows
   **"Allow Remote Control?"**: press **OK** on the phone. Until that is accepted the phone
   silently ignores every command.
3. Leave "Configure Action URLs automatically" on: HA writes the phone's Action URLs so call
   events reach HA instantly. The phone must be able to reach HA over plain HTTP; if HA's internal
   URL isn't right, set **Home Assistant URL for the phone** in the integration options.

> **T21P E2 (firmware 52.84): one manual step.** This phone lets HA read its settings but not
> change them, so HA cannot set its Action URLs. After adding it, open **Settings → Repairs**:
> the notice *"Set up call events on … by hand"* shows the exact URL to paste. On the phone's web
> page go to **Features → Action URL**, paste it into **Incoming Call**, then into the other
> events listed in the notice (changing `e=incoming_call` to each event's name), and click
> **Confirm**. Each phone has its own webhook ID, so copy the URL from *that phone's* notice,
> never from another phone. Everything else (DND, forwarding, dial, answer/hang up) works without this; only
> live call state and caller ID need it. The notice clears itself once the URL is in place.

## Health checks and repairs

* Every hour, and whenever a phone comes back online, HA reads one Action URL back from the
  phone and silently re-provisions all of them if they were reset (factory reset, firmware
  update, PBX auto-provisioning). Only if that fails does a **Repairs** notice appear.
* Some phones (e.g. T21P E2 on 52.84 firmware) do not allow remote setting changes. For those,
  a Repairs notice shows the exact Action URL to paste on the phone's web page once.
* A Repairs notice also appears when a phone has been unreachable for over an hour, or starts
  refusing remote control (HA's IP dropped from its allow list). They clear themselves.
* Moved a phone to a new IP or changed its password? Use **Reconfigure** on the integration
  entry instead of removing and re-adding it.

## Notes and known limits

* Events are accepted only from the phone's IP (option) and are cross-checked against the
  phone's MAC (from its User-Agent). HA's built-in "local only" webhook mode is deliberately not
  used: it rejects carrier-grade NAT addresses (100.64.0.0/10) silently.
* Phone settings are written one parameter per request with the bracket syntax
  `phonecfg=set[&key=value]`; the phone cannot clear a value to empty.
* Verified on AX83H/AX86R (180.87): DND, call forward, answer, hang up, dial, status read,
  Action URL provisioning and every call event. The AX83H does not report battery/Wi-Fi in its
  Action URLs (the AX86R does); those sensors are removed automatically for phones that don't.
* Running in production (2026-12-07) on AX83H, AX86R, T21P E2 (52.84.0.125) and T46S.
* Not yet verified on hardware: the mute/hold push events and the reboot button. See
  `docs/hardware-notes.md`.

## Development

Home Assistant only runs on Linux/macOS, so the full suite runs in WSL on Windows:

```
# one-time (WSL):  curl -LsSf https://astral.sh/uv/install.sh | sh
uv python install 3.13
uv venv --python 3.13 ~/yealink-venv
echo "lru-dict>=1.3.0" > /tmp/yl-overrides.txt   # HA pins 1.3.0, which has no py3.13 wheel
uv pip install --python ~/yealink-venv/bin/python --override /tmp/yl-overrides.txt \
    pytest-homeassistant-custom-component
cd yealink-local && ~/yealink-venv/bin/python -m pytest -p no:cacheprovider
```

The library tests (`tests/lib`) also run on Windows without Home Assistant:

```
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/Scripts/python -m pytest tests/lib -p asyncio
```

`tools/` contains the hardware test bench (probe, write test, Action URL listener) used to verify
behaviour on real phones.

GitHub Actions run the tests, ruff, `hassfest` and the HACS validator on every push.

**Releasing:** bump `version` in `manifest.json` (and `pyproject.toml`), optionally add
`docs/releases/vX.Y.Z.md`, commit, then push a matching tag (`git tag vX.Y.Z && git push origin
vX.Y.Z`). The release workflow checks the tag matches the manifest and publishes the GitHub
release that HACS installs from.

## License

MIT. See [LICENSE](LICENSE). Not affiliated with or endorsed by Yealink.
