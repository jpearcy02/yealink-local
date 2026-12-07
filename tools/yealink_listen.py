#!/usr/bin/env python3
"""Action URL (phone -> server push) test bench for Yealink phones.

Three subcommands:

  listen     Run a tiny HTTP server and log every request the phones send.
             Read-only for the phones; just receives.
                 python tools/yealink_listen.py listen --port 8099

  provision  Point one phone's action_url.* settings at the listener (CHANGES
             PHONE CONFIG), then read every value back and compare, which shows
             whether multi-pair `phonecfg=set[...]` and URL-decoding of values
             (&, $, ?) work.
                 python tools/yealink_listen.py provision 192.0.2.10 --port 8099
             The listener URL uses this PC's IP as seen from the phone; override
             with --listener-host.

  clear      Try to clear those action_url.* settings again. The phone ignores
             empty values on phonecfg=set, so if that fails the script says so
             and they must be cleared in the web UI (Features > Action URL), or
             simply left until Home Assistant overwrites them.
                 python tools/yealink_listen.py clear 192.0.2.10

Typical session: start `listen` in one terminal, run `provision` in another,
then on the provisioned handset: call it, answer, hang up, call it and let it
ring out (missed), place an outgoing call, toggle DND, mute/hold during a call.
Every event is printed and appended to probe_results/events.jsonl.

Python 3.10+, standard library only.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import socket
import sys
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qsl, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from yealink_write_test import Session, parse_ini  # noqa: E402
from yealink_probe import body_text  # noqa: E402

EVENTS = [
    # call lifecycle
    "incoming_call", "outgoing_call", "call_established", "call_terminated", "missed_call",
    "reject_incoming_call", "answer_new_incoming_call", "forward_incoming_call",
    "cancel_callout", "remote_busy", "call_remote_canceled", "idle_to_busy", "busy_to_idle",
    "off_hook", "on_hook",
    # in-call
    "hold", "unhold", "mute", "unmute", "transfer_call",
    # features
    "dnd_on", "dnd_off", "always_fwd_on", "always_fwd_off", "busy_fwd_on", "busy_fwd_off",
    "no_answer_fwd_on", "no_answer_fwd_off",
    # device lifecycle
    "setup_completed", "registered", "unregistered", "register_failed", "ip_change",
]

# Variables appended to every URL. Unsupported ones come through literally
# (e.g. "$battery_percentage"), which is itself useful to know.
VARIABLES = {
    "mac": "$mac", "ip": "$ip", "model": "$model", "fw": "$firmware",
    "local": "$local", "remote": "$remote", "dl": "$display_local", "dr": "$display_remote",
    "cid": "$call_id", "au": "$active_user", "ah": "$active_host",
    "callerid": "$callerID", "called": "$calledNumber",
    "bat": "$battery_percentage", "chg": "$charge_status", "rssi": "$wifi_rssi",
}

MAX_PER_REQUEST = 10
EVENTS_LOG = Path("probe_results") / "events.jsonl"


# ---------------------------------------------------------------------------
# listen
# ---------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    def _handle(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        parts = urlsplit(self.path)
        query = dict(parse_qsl(parts.query, keep_blank_values=True))
        event = parts.path.rsplit("/", 1)[-1] or "?"
        rec = {
            "at": datetime.now(timezone.utc).isoformat(),
            "from": self.client_address[0], "method": self.command,
            "event": event, "raw_path": self.path, "query": query,
            "user_agent": self.headers.get("User-Agent"), "body": body,
        }
        EVENTS_LOG.parent.mkdir(exist_ok=True)
        with EVENTS_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
        shown = {k: v for k, v in query.items() if v and not v.startswith("$")}
        literal = [k for k, v in query.items() if v.startswith("$")]
        print(f"{rec['at'][11:23]} {self.client_address[0]:15} {self.command} "
              f"{event:24} {shown}" + (f"  (unsubstituted: {literal})" if literal else ""),
              flush=True)
        payload = b"OK"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = _handle
    do_POST = _handle

    def log_message(self, *a):  # silence default stderr logging
        pass


def cmd_listen(args) -> int:
    srv = ThreadingHTTPServer((args.bind, args.port), Handler)
    print(f"Listening on {args.bind}:{args.port}; logging to {EVENTS_LOG}. Ctrl+C to stop.")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    return 0


# ---------------------------------------------------------------------------
# provision / clear
# ---------------------------------------------------------------------------
def local_ip_towards(host: str) -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((host, 9))  # no packets sent for UDP connect
        return s.getsockname()[0]
    finally:
        s.close()


def build_url(base: str, event: str) -> str:
    q = "&".join(f"{k}={v}" for k, v in VARIABLES.items())
    return f"{base}/ev/{event}?{q}"


def chunks(items: list, n: int):
    for i in range(0, len(items), n):
        yield items[i:i + n]


def read_params(sess: Session, keys: list[str], label: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for batch in chunks(keys, MAX_PER_REQUEST):
        r = sess.get("/servlet?phonecfg=get&" + "&".join(batch), label)
        if r.status == 200:
            out.update(parse_ini(body_text(r)).get("Config", {}))
    return out


def make_session(args) -> Session:
    host, port = args.host, None
    if host.count(":") == 1:
        host, p = host.split(":")
        port = int(p)
    pw = args.password or os.environ.get("YEALINK_PASSWORD") or getpass.getpass(
        f"Password for {args.user}: ")
    return Session(host, port, args.scheme, args.user, pw, args.timeout)


def save(sess: Session, name: str, extra: dict) -> None:
    out = Path("probe_results")
    out.mkdir(exist_ok=True)
    f = out / f"{name}_{sess.host}_{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
    f.write_text(json.dumps({**extra, "requests": sess.log}, indent=2), encoding="utf-8")
    print(f"Saved: {f}")


def cmd_provision(args) -> int:
    lhost = args.listener_host or local_ip_towards(args.host.split(":")[0])
    base = f"http://{lhost}:{args.port}"
    events = args.events.split(",") if args.events else EVENTS
    keys = [f"action_url.{e}" for e in events]
    wanted = {f"action_url.{e}": build_url(base, e) for e in events}
    longest = max(len(v) for v in wanted.values())
    print(f"Pointing {len(events)} action URLs on {args.host} at {base}/ev/<event>"
          f" (longest URL {longest} chars, limit 511)")
    if not args.yes and input("This CHANGES phone config. Proceed? [y/N] ").strip().lower() != "y":
        print("Aborted.")
        return 1
    sess = make_session(args)

    before = read_params(sess, keys, "read before")
    # Verified on AX 180.87.0.15: inside phonecfg=set[...] the phone URL-decodes
    # first and does NOT split on '&' afterwards. The first key swallowed the
    # whole rest of the request (incl. the other pairs) as its value. So any
    # value containing '&' must be sent ONE parameter per request.
    for k in keys:
        sess.set_config({k: wanted[k]}, f"set {k}")
    after = read_params(sess, keys, "read back")
    if not after:
        print("\nRead-back FAILED (no data returned). Check connectivity/credentials.")
        save(sess, "provision", {"listener": base, "before": before, "wanted": wanted})
        return 2

    ok, wrong = [], {}
    for k in keys:
        (ok.append(k) if after.get(k) == wanted[k] else wrong.__setitem__(k, after.get(k)))
    print(f"\nRead-back: {len(ok)}/{len(keys)} exact match")
    if wrong:
        sample_k = next(iter(wrong))
        print(f"  mismatch example {sample_k}:\n    wanted: {wanted[sample_k]}\n"
              f"    got:    {wrong[sample_k]}")
        if all(not v for v in wrong.values()):
            print("  All mismatches are empty: multi-pair set or URL-encoded values were rejected.")
    print("\nNow use the handset (call, answer, hang up, missed call, DND, hold/mute)"
          " and watch the listener.")
    save(sess, "provision", {"listener": base, "before": before, "wanted": wanted,
                             "after": after, "mismatches": wrong})
    return 0 if not wrong else 2


def cmd_clear(args) -> int:
    events = args.events.split(",") if args.events else EVENTS
    keys = [f"action_url.{e}" for e in events]
    if not args.yes and input(f"Clear {len(keys)} action URLs on {args.host}? [y/N] "
                              ).strip().lower() != "y":
        print("Aborted.")
        return 1
    sess = make_session(args)
    for k in keys:
        sess.set_config({k: ""}, f"clear {k}")
    after = read_params(sess, keys, "read back")
    left = {k: v for k, v in after.items() if v}
    if left:
        print(f"\n{len(left)} action URLs are still set (the phone ignores empty values).\n"
              "Clear them in the web UI (Features > Action URL), or leave them: they only\n"
              "cause harmless failed GETs while the listener isn't running, and Home\n"
              "Assistant will overwrite them later.")
    else:
        print("\nAll cleared.")
    save(sess, "clear", {"after": after})
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    pl = sub.add_parser("listen", help="receive and log Action URL requests")
    pl.add_argument("--bind", default="0.0.0.0")
    pl.add_argument("--port", type=int, default=8099)

    for name in ("provision", "clear"):
        p = sub.add_parser(name)
        p.add_argument("host")
        p.add_argument("-u", "--user", default="admin")
        p.add_argument("-p", "--password")
        p.add_argument("--scheme", choices=["http", "https"], default="https")
        p.add_argument("--timeout", type=float, default=8.0)
        p.add_argument("--events", help="comma-separated subset (default: all)")
        p.add_argument("--yes", action="store_true")
        if name == "provision":
            p.add_argument("--port", type=int, default=8099, help="listener port")
            p.add_argument("--listener-host", help="IP the phone should call (default: auto)")

    args = ap.parse_args(argv)
    return {"listen": cmd_listen, "provision": cmd_provision, "clear": cmd_clear}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
