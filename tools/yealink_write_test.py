#!/usr/bin/env python3
"""Write-path test for ONE Yealink phone: phonecfg=set, DND keys, forward keys.

THIS SCRIPT CHANGES PHONE SETTINGS. It is meant for a single test handset and
restores everything it touched when it finishes (also on error / Ctrl+C).

Steps (each one is logged with the raw request and response):
  1. Snapshot: status read (accounts/DND/forward) + the relevant config params.
  2. phonecfg=set features.dnd.allow=1 & features.fwd.allow=1, then read back.
  3. DND via Action URI key: DNDOn -> read -> DNDOff -> read.
     If the key didn't change state, try the config route instead
     (phonecfg=set features.dnd.enable=1/0) and record which one worked.
  4. Always-forward (only with --forward-target): AlwaysFwdOn=<target> -> read
     -> AlwaysFwdOff -> read, with the same config-route fallback
     (forward.always.enable / forward.always.target).
  5. Restore: DND/forward back to their original state and the .allow params
     back to their original values (skip the .allow restore with --keep).
  6. Print a diff of every snapshot, which also shows what the unknown 5th
     field in "AccountN=" means.

Note: while the forward test runs (a few seconds), calls to the handset are
forwarded to --forward-target. Pick a number you control or an internal
extension.

Usage:
    python tools/yealink_write_test.py 192.0.2.10 -u admin --forward-target 125
    python tools/yealink_write_test.py 192.0.2.10 -u admin --keep --yes

Python 3.10+, standard library only. Reuses helpers from yealink_probe.py.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
from yealink_probe import (  # noqa: E402
    Resp, basic_header, body_text, digest_header, http_get, redact,
)

CONFIG_KEYS = [
    "features.dnd.allow", "features.fwd.allow", "features.dnd.enable",
    "features.dnd_mode", "features.fwd_mode", "features.feature_key_sync.enable",
    "forward.always.enable", "forward.always.target",
]
STATUS_PATH = "/servlet?phonecfg=get&accounts=1&dnd=1&fw=1"
CONFIG_PATH = "/servlet?phonecfg=get&" + "&".join(CONFIG_KEYS)


# ---------------------------------------------------------------------------
# Parsing the phonecfg.ini response
# ---------------------------------------------------------------------------
def parse_ini(text: str) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    section = "_"
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
            out.setdefault(section, {})
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            out.setdefault(section, {})[k.strip()] = v.strip()
    return out


def flatten(ini: dict[str, dict[str, str]]) -> dict[str, str]:
    flat = {}
    for sec, kv in ini.items():
        for k, v in kv.items():
            if sec == "Accounts":
                for i, part in enumerate(v.split("|")):
                    flat[f"Accounts.{k}.f{i}"] = part
            else:
                flat[f"{sec}.{k}"] = v
    return flat


# ---------------------------------------------------------------------------
# Session: authenticated GETs with a full log
# ---------------------------------------------------------------------------
class Session:
    def __init__(self, host: str, port: Optional[int], scheme: str, user: str, pw: str,
                 timeout: float):
        self.host, self.port, self.scheme = host, port, scheme
        self.user, self.pw, self.timeout = user, pw, timeout
        self.log: list[dict] = []

    def get(self, path: str, label: str) -> Resp:
        r = http_get(self.scheme, self.host, self.port, path, self.timeout,
                     basic_header(self.user, self.pw))
        if r.status == 401:
            ch = next((c for c in r.all_headers("WWW-Authenticate")
                       if c.lower().startswith("digest")), None)
            if ch:
                r = http_get(self.scheme, self.host, self.port, path, self.timeout,
                             digest_header(self.user, self.pw, path, ch))
        self.log.append({
            "at": datetime.now(timezone.utc).isoformat(), "label": label, "path": path,
            "status": r.status, "error": r.error, "elapsed_ms": r.elapsed_ms,
            "content_type": r.header("Content-Type"),
            "body": redact(body_text(r), [self.pw])[:4000],
        })
        flag = "" if r.status == 200 else "  <-- !"
        print(f"  {label:34} {r.status or r.error} ({r.elapsed_ms} ms){flag}")
        return r

    def snapshot(self, label: str) -> dict[str, str]:
        s = self.get(STATUS_PATH, f"read status [{label}]")
        c = self.get(CONFIG_PATH, f"read config [{label}]")
        snap = {}
        for r in (s, c):
            if r.status == 200:
                snap.update(flatten(parse_ini(body_text(r))))
        return snap

    def set_config(self, values: dict[str, str], label: str) -> Resp:
        # Verified on AX 180.87.0.15: the plain form `phonecfg=set&k=v` is
        # silently ignored (200, no change); the bracketed form from the
        # Yealink docs, `phonecfg=set[&k=v]`, works. Empty values are ignored.
        empty = [k for k, v in values.items() if v == ""]
        if empty:
            print(f"  note: empty values are ignored by the phone: {empty}")
        q = "&".join(f"{k}={quote(v, safe='')}" for k, v in values.items())
        return self.get(f"/servlet?phonecfg=set[&{q}]", label)

    def key(self, key: str, label: str) -> Resp:
        return self.get(f"/servlet?key={quote(key, safe='=')}", label)


def dnd_state(s: dict[str, str]) -> str:
    return s.get("DND.State", "?")


def fwd_state(s: dict[str, str]) -> tuple[str, str]:
    return s.get("Forward_always.State", "?"), s.get("Forward_always.Target", "?")


# ---------------------------------------------------------------------------
# Test steps
# ---------------------------------------------------------------------------
def run(sess: Session, args) -> dict:
    snaps: dict[str, dict[str, str]] = {}
    findings: dict[str, str] = {}
    wait = args.settle

    snaps["0_baseline"] = base = sess.snapshot("baseline")
    if not base:
        raise SystemExit("Baseline read failed: is this IP allowed and are the credentials right?")
    orig_allow = {k: base.get(f"Config.{k}", "") for k in ("features.dnd.allow",
                                                           "features.fwd.allow")}
    orig_dnd, (orig_fwd, orig_fwd_target) = dnd_state(base), fwd_state(base)
    print(f"  baseline: DND={orig_dnd} fwd_always={orig_fwd} allow={orig_allow}")

    try:
        # Step 2: write config
        print("\n[2] phonecfg=set allow flags")
        r = sess.set_config({"features.dnd.allow": "1", "features.fwd.allow": "1"}, "set .allow=1")
        findings["phonecfg_set_response"] = f"{r.status} {body_text(r)[:200]!r}"
        time.sleep(wait)
        snaps["1_allow_set"] = s = sess.snapshot("after allow=1")
        ok = s.get("Config.features.dnd.allow") == "1" and s.get("Config.features.fwd.allow") == "1"
        findings["phonecfg_set_works"] = str(ok)

        # Step 3: DND
        print("\n[3] DND via Action URI key")
        sess.key("DNDOn", "key DNDOn")
        time.sleep(wait)
        snaps["2_dnd_on_key"] = s = sess.snapshot("after DNDOn")
        if dnd_state(s).lower() == "on":
            findings["dnd_method"] = "key DNDOn/DNDOff"
        else:
            print("  DNDOn key did not change state; trying config route")
            sess.set_config({"features.dnd.enable": "1"}, "set features.dnd.enable=1")
            time.sleep(wait)
            snaps["2b_dnd_on_cfg"] = s = sess.snapshot("after dnd.enable=1")
            findings["dnd_method"] = ("config features.dnd.enable" if dnd_state(s).lower() == "on"
                                      else "NEITHER worked (on-phone prompt? check handset)")
        sess.key("DNDOff", "key DNDOff")
        time.sleep(wait)
        snaps["3_dnd_off_key"] = s = sess.snapshot("after DNDOff")
        if dnd_state(s).lower() != "off":
            sess.set_config({"features.dnd.enable": "0"}, "set features.dnd.enable=0")
            time.sleep(wait)
            snaps["3b_dnd_off_cfg"] = sess.snapshot("after dnd.enable=0")

        # Step 4: Forward
        if args.forward_target:
            t = args.forward_target
            print(f"\n[4] Always-forward to {t}")
            sess.key(f"AlwaysFwdOn={t}", "key AlwaysFwdOn=<target>")
            time.sleep(wait)
            snaps["4_fwd_on_key"] = s = sess.snapshot("after AlwaysFwdOn")
            if fwd_state(s)[0].lower() == "on":
                findings["fwd_method"] = "key AlwaysFwdOn=<n>/AlwaysFwdOff"
            else:
                print("  AlwaysFwdOn key did not change state; trying config route")
                sess.set_config({"forward.always.enable": "1", "forward.always.target": t},
                                "set forward.always.*")
                time.sleep(wait)
                snaps["4b_fwd_on_cfg"] = s = sess.snapshot("after forward.always.enable=1")
                findings["fwd_method"] = ("config forward.always.*" if fwd_state(s)[0].lower() == "on"
                                          else "NEITHER worked")
            findings["fwd_target_readback"] = fwd_state(s)[1]
            sess.key("AlwaysFwdOff", "key AlwaysFwdOff")
            time.sleep(wait)
            snaps["5_fwd_off_key"] = s = sess.snapshot("after AlwaysFwdOff")
            if fwd_state(s)[0].lower() != "off":
                sess.set_config({"forward.always.enable": "0"}, "set forward.always.enable=0")
                time.sleep(wait)
                snaps["5b_fwd_off_cfg"] = sess.snapshot("after forward.always.enable=0")
        else:
            print("\n[4] Forward test skipped (pass --forward-target <number> to run it)")
    finally:
        print("\n[5] Restore")
        try:
            cur = sess.snapshot("pre-restore")
            if dnd_state(cur) != orig_dnd:
                sess.key("DNDOn" if orig_dnd.lower() == "on" else "DNDOff", "restore DND")
                sess.set_config({"features.dnd.enable": "1" if orig_dnd.lower() == "on" else "0"},
                                "restore features.dnd.enable")
            if fwd_state(cur)[0] != orig_fwd:
                if orig_fwd.lower() == "on":
                    sess.set_config({"forward.always.enable": "1",
                                     "forward.always.target": orig_fwd_target},
                                    "restore forward on")
                else:
                    sess.key("AlwaysFwdOff", "restore forward off")
            if cur.get("Config.forward.always.target", "") != base.get(
                    "Config.forward.always.target", ""):
                sess.set_config({"forward.always.target":
                                 base.get("Config.forward.always.target", "")},
                                "restore forward target")
            if not args.keep and all(orig_allow.values()):
                sess.set_config(orig_allow, "restore .allow flags")
            elif args.keep:
                print("  --keep: leaving features.dnd.allow=1 / features.fwd.allow=1")
            time.sleep(wait)
            snaps["9_final"] = final = sess.snapshot("final")
            restored = dnd_state(final) == orig_dnd and fwd_state(final)[0] == orig_fwd
            if not args.keep:
                restored = restored and all(
                    final.get(f"Config.{k}") == v for k, v in orig_allow.items())
            if final.get("Config.forward.always.target", "") != orig_fwd_target:
                print(f"  note: forward target is {final.get('Config.forward.always.target')!r} "
                      f"(was {orig_fwd_target!r}); harmless while forwarding is Off")
            findings["restored_ok"] = str(restored)
        except Exception as exc:  # report, never mask the original error
            print(f"  !! restore problem: {exc}. CHECK THE PHONE MANUALLY.")
            findings["restored_ok"] = f"error: {exc}"

    return {"snapshots": snaps, "findings": findings}


def print_diff(snaps: dict[str, dict[str, str]]) -> None:
    names = list(snaps)
    keys = sorted({k for s in snaps.values() for k in s})
    changing = [k for k in keys if len({snaps[n].get(k, "") for n in names}) > 1]
    print("\n[6] Values that changed across snapshots:")
    if not changing:
        print("  (none)")
        return
    for k in changing:
        print(f"  {k}")
        for n in names:
            print(f"      {n:28} {snaps[n].get(k, '')!r}")


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("host", help="ONE phone IP (host or host:port)")
    ap.add_argument("-u", "--user", default="admin")
    ap.add_argument("-p", "--password")
    ap.add_argument("--scheme", choices=["http", "https"], default="https")
    ap.add_argument("--timeout", type=float, default=8.0)
    ap.add_argument("--settle", type=float, default=2.0, help="seconds to wait after each write")
    ap.add_argument("--forward-target", help="number for the always-forward test (skipped if omitted)")
    ap.add_argument("--keep", action="store_true", help="leave dnd/fwd .allow=1 afterwards")
    ap.add_argument("--yes", action="store_true", help="don't ask for confirmation")
    ap.add_argument("-o", "--out", default="probe_results")
    args = ap.parse_args(argv)

    host, port = args.host, None
    if host.count(":") == 1:
        host, p = host.split(":")
        port = int(p)

    print(f"This will CHANGE settings on {args.host}: enable DND/forward permission, toggle DND"
          + (f", forward calls to {args.forward_target} for a few seconds" if args.forward_target
             else "") + ", then restore.")
    if not args.yes and input("Proceed? [y/N] ").strip().lower() != "y":
        print("Aborted.")
        return 1
    pw = args.password or os.environ.get("YEALINK_PASSWORD") or getpass.getpass(
        f"Password for {args.user}: ")

    sess = Session(host, port, args.scheme, args.user, pw, args.timeout)
    print("\n[1] Baseline")
    result = run(sess, args)
    print_diff(result["snapshots"])

    print("\nFindings:")
    for k, v in result["findings"].items():
        print(f"  {k:24} {v}")

    outdir = Path(args.out)
    outdir.mkdir(parents=True, exist_ok=True)
    out = outdir / f"write_test_{host}_{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
    out.write_text(json.dumps({"host": host, **result, "requests": sess.log}, indent=2),
                   encoding="utf-8")
    print(f"\nSaved: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
