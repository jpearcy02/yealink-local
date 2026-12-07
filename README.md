# Yealink Local (Home Assistant custom integration)

Local control of Yealink IP phones from Home Assistant: DND, call forward, click-to-dial,
answer/hang up, reboot, plus **live call state and caller ID** pushed by the phone.

Verified on AX83H / AX86R Wi-Fi handsets (firmware 180.86 / 180.87). Wired T4x/T5x/T2x phones
with V70+ firmware use the same Action URI (`/servlet`) API; very old firmware falls back to the
legacy `ConfigManApp.com` / `cgiServer.exx` endpoints (commands only, no status read).

## What you get per phone

| Entity | Notes |
|---|---|
| Switch: Do not disturb | Phone-local DND (`DNDOn`/`DNDOff`) |
| Sensor: Call state | idle / off_hook / ringing / dialing / in_call / held (push) |
| Sensor: Last caller, Last missed call | Name, with number/call ID as attributes |
| Sensor: Call forward | Diagnostic; which forwards are on + targets |
| Sensor: Battery, Wi-Fi signal | AX/W handsets, updated by every push |
| Sensor: Registration, Firmware | Diagnostic |
| Binary sensor: Ringing, In call | |
| Button: Answer, Hang up, Reboot | |
| Event: Call | `incoming`, `outgoing`, `answered`, `ended`, `missed`, `rejected`, `forwarded` |

Actions: `yealink_local.dial`, `yealink_local.call_forward`, `yealink_local.send_key`.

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
* Not yet verified: mute/hold events, reboot button. See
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
cd "/mnt/d/Code Projects/Yealink HASS" && ~/yealink-venv/bin/python -m pytest -p no:cacheprovider
```

The library tests (`tests/lib`) also run on Windows without Home Assistant:

```
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/Scripts/python -m pytest tests/lib -p asyncio
```

`tools/` contains the hardware test bench (probe, write test, Action URL listener) used to verify
behaviour on real phones.

## License

MIT. See [LICENSE](LICENSE). Not affiliated with or endorsed by Yealink.
