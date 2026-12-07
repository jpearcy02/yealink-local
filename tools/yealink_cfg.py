#!/usr/bin/env python3
"""Tiny manual Yealink servlet client for experiments.

    python tools/yealink_cfg.py <host> get  <param> [<param> ...]   # phonecfg=get (read-only)
    python tools/yealink_cfg.py <host> status                        # accounts/DND/forward (read-only)
    python tools/yealink_cfg.py <host> set  <param>=<value> [...]    # phonecfg=set  (CHANGES PHONE)
    python tools/yealink_cfg.py <host> key  <KEY>                    # Action URI key (CHANGES PHONE)
    python tools/yealink_cfg.py <host> raw  "/servlet?..."           # any GET path

Options: -u/--user (default admin), -p/--password (or $YEALINK_PASSWORD),
--scheme (default https). Prints status, headers of interest and the body.
Every call is appended to probe_results/cfg_log.jsonl.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from yealink_write_test import Session  # noqa: E402
from yealink_probe import body_text  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("host")
    ap.add_argument("cmd", choices=["get", "status", "set", "key", "raw"])
    ap.add_argument("args", nargs="*")
    ap.add_argument("-u", "--user", default="admin")
    ap.add_argument("-p", "--password")
    ap.add_argument("--scheme", choices=["http", "https"], default="https")
    ap.add_argument("--timeout", type=float, default=8.0)
    a = ap.parse_args()

    host, port = a.host, None
    if host.count(":") == 1:
        host, p = host.split(":")
        port = int(p)
    pw = a.password or os.environ.get("YEALINK_PASSWORD") or getpass.getpass(
        f"Password for {a.user}: ")
    s = Session(host, port, a.scheme, a.user, pw, a.timeout)

    if a.cmd == "get":
        r = s.get("/servlet?phonecfg=get&" + "&".join(a.args), "get")
    elif a.cmd == "status":
        r = s.get("/servlet?phonecfg=get&accounts=1&dnd=1&fw=1", "status")
    elif a.cmd == "set":
        bad = [x for x in a.args if "=" not in x]
        if bad or not a.args:
            ap.error("set needs param=value arguments")
        r = s.set_config(dict(x.split("=", 1) for x in a.args), "set")
    elif a.cmd == "key":
        if len(a.args) != 1:
            ap.error("key needs exactly one KEY")
        r = s.key(a.args[0], "key")
    else:
        r = s.get(a.args[0], "raw")

    for h in ("Content-Type", "Content-disposition", "Location", "WWW-Authenticate"):
        if r.header(h):
            print(f"  {h}: {r.header(h)}")
    print(body_text(r) or "(empty body)")

    out = Path("probe_results")
    out.mkdir(exist_ok=True)
    with (out / "cfg_log.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(s.log[-1]) + "\n")
    return 0 if r.status == 200 else 1


if __name__ == "__main__":
    sys.exit(main())
