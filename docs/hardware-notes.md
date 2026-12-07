# Yealink hardware notes

Verified behaviour of real Yealink phones, gathered while building this integration with the
probe scripts in `tools/`. Much of it is undocumented or differs from Yealink's documentation.
If you test another model or firmware, please open an issue with your findings.

## Tested phones

| Model | Firmware | API | Status read | Notes |
|---|---|---|---|---|
| AX83H | 180.86.0.5, 180.87.0.5 | `/servlet` (HTTPS only) | `phonecfg` | Does not fill in battery/Wi-Fi variables (see below) |
| AX86R | 180.87.0.5, 180.87.0.15 | `/servlet` (HTTPS only) | `phonecfg` | Battery, charge state and RSSI in every push |
| T21P E2 | 52.84.0.125 | `/servlet` (HTTP and HTTPS) | `phonecfg` | `/` has no `<title>`; model learned from push |
| T46S | 66.84.0.125 | `/servlet` | `phonecfg` | Working in production |

Every command the integration sends (`DNDOn`/`DNDOff`, `AlwaysFwdOn`/`AlwaysFwdOff`, `ANSWER`,
`CALLEND`, dial, `phonecfg` get/set) has been confirmed on the AX handsets, and all four models are in daily use with the
integration. Not yet verified: `Reboot`, and the mute/hold events.

## Transport and authentication

- **`/servlet` (Action URI)** works on every phone above. The legacy endpoints are not usable on
  this firmware:
  - On AX, `/cgi-bin/ConfigManApp.com` and `/cgi-bin/cgiServer.exx` return 401 and then 404.
  - On the T21P E2, they just redirect (302) to the web login page.
  - The integration keeps them as a fallback for older firmware, but that path has only been
    tested against the simulator.
- **Scheme:** the AX handsets are HTTPS only, and port 80 is refused. The T21P E2 answers on
  both. The certificates are self-signed.
- **Auth:** HTTP Basic, the same web admin account as the phone's web UI.

## The allow list and the "Allow Remote Control?" prompt

- The phone only accepts Action URI requests from addresses in **Features → Remote Control →
  Action URI Allow IP List** (`features.action_uri_limit_ip`). Wildcards work, and `any`
  allows everyone.
- **A blocked client gets `404` with an empty body and no auth challenge on AX.** It does not
  get 403. Once the address is allowed, it gets `401` → Basic → `200`. The integration treats
  "404 without a challenge" as blocked.
- **The first *key* request (not a read) shows "Allow Remote Control?" on the phone.** Until
  someone presses OK, every key is silently ignored and still returns `200`. So a 200 does not
  mean success: the integration confirms that remote control works by toggling DND and reading
  it back.
- `features.dnd.allow = 0` and `features.fwd.allow = 0` do **not** block the `DNDOn` and
  `AlwaysFwdOn` keys, despite what the docs say.

## Reading and writing settings (`phonecfg`)

- `GET /servlet?phonecfg=get&fw=1&accounts=1&dnd=1` returns INI-style text:

  ```
  [Status]
  FirmwareVersion=180.87.0.15
  [Accounts]
  Account0=Enabled|Alice|127|Alice|Off|127@pbx.example|
  [DND]
  State=Off
  [Forward_always]
  State=Off
  Target=
  [Forward_busy] / [Forward_noanswer] (adds Ringtimes=)
  [Config]
  some.param = value          <- for each named param requested
  ```

  - Named parameters are allowed, up to 10 per request (`phonecfg=get&action_url.dnd_on&...`).
  - Brackets around the parameters are optional for `get`.
  - The 5th field of `AccountN=` is always `Off`. Its meaning is unknown: it is neither DND,
    forwarding nor registration.
- **`set` requires literal brackets:** `phonecfg=set[&param=value]`. The plain
  `phonecfg=set&param=value` form returns 200 and does nothing.
- **Send one parameter per request.** The phone URL-decodes the bracket contents and does
  not split them into pairs, so with several pairs the first parameter stores the rest of the
  request as its value.
- **Empty values are ignored,** so a setting cannot be cleared to blank this way.
- Stored values can be about 1 KB long, so Action URLs fit easily.
- `AlwaysFwdOff` turns forwarding off but leaves the target number stored.

## Commands

| Action | Request |
|---|---|
| DND on/off | `/servlet?key=DNDOn`, `key=DNDOff` |
| Always forward | `key=AlwaysFwdOn=<number>`, `key=AlwaysFwdOff` |
| Answer / hang up | `key=ANSWER`, `key=CALLEND` |
| Dial | `key=number=<number>` (`+` encoded as `%2B`) |

The integration sends commands one at a time per phone, at least 250 ms apart. With the
handsets idle on their chargers, requests take about 150–270 ms.

## Action URL push (phone → Home Assistant)

- The phone sends a plain-HTTP **GET** to the configured URL. Its User-Agent includes the model,
  firmware and MAC address, for example `Yealink AX86R 180.87.0.15 c4:fc:22:00:00:01` or
  `Yealink SIP-T21P_E2 52.84.0.125 ...`.
- **Home Assistant webhooks:**
  - By default a webhook only accepts POST and PUT, so the integration registers
    `allowed_methods=("GET", "POST")`.
  - It does **not** use `local_only=True`. HA's "local" check excludes the carrier-grade NAT
    range `100.64.0.0/10`, and pushes from phones in that range would be dropped silently.
  - Instead it checks the source IP and the MAC address, and uses a 64-hex-character webhook ID.
- **Variables:**
  - `$mac`, `$ip`, `$model`, `$firmware`, `$local`, `$remote` (`sip:125@host`),
    `$display_remote` and `$call_id` are filled in on call events.
  - `$mac`, `$ip` and `$firmware` are empty on `unregistered`, and `$model` is sometimes empty.
    Treat every variable as optional.
  - `$call_id` is stable for a whole call. `busy_to_idle` carries `-1`.
  - `$calledNumber` actually holds the *caller's* number. Parse `$remote` instead.
  - **`$battery_percentage`, `$charge_status` and `$wifi_rssi`:**
    - The AX86R fills them in on every event.
    - The AX83H, even on 180.87.0.5, sends `$battery_percentage` and `$charge_status`
      unsubstituted, and `rssi=1_rssi`.
    - The integration detects this and removes the battery and Wi-Fi sensors for that phone.
- **Event sequences** arrive in bursts milliseconds apart, so the handler must tolerate reordering:

  | Scenario | Events |
  |---|---|
  | Missed call | `idle_to_busy`, `incoming_call` … `call_remote_canceled`, `missed_call`, `busy_to_idle` |
  | Answered | `idle_to_busy`, `incoming_call`, `off_hook`, `answer_new_incoming_call`, `call_established`, (`hold`, `unhold`), `call_terminated`, `busy_to_idle` |
  | Outgoing | `off_hook`, `idle_to_busy`, `off_hook`, `outgoing_call`, `call_established`, `call_terminated`, `busy_to_idle` |
  | DND on the handset | `dnd_on` / `dnd_off` |

  `on_hook` never fires. `busy_to_idle` is the reliable "call is over" signal.
