#!/usr/bin/env python3
"""Find which screenshot URL a Yealink phone supports (read-only).

    python tools/yealink_screenshot.py <host> [<host> ...] [--scheme http|https]

Tries the screenshot URLs known from Yealink firmware generations and saves any
image the phone returns to probe_results/screenshot_<host>_<n>.<ext>. Nothing on
the phone is changed, but the phone MAY show "Allow Remote Control?" the first
time; answer it like before. Password from -p, $YEALINK_PASSWORD, or a prompt.
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import yealink_probe  # noqa: E402
from yealink_write_test import Session  # noqa: E402

yealink_probe.MAX_BODY = 8 * 1024 * 1024  # screenshots can be large BMPs

CANDIDATES = [
    "/servlet?m=mod_action&command=screenshot",      # T4x/T5x V8x+
    "/screencapture",                                # older T4x/T2x
    "/servlet?m=mod_data&p=screencapture",
    "/servlet?key=screenshot",
    "/api/screencapture",
]

MAGIC = {b"BM": "bmp", b"\x89PNG": "png", b"\xff\xd8": "jpg", b"GIF8": "gif"}


def kind(body: bytes) -> str | None:
    return next((ext for magic, ext in MAGIC.items() if body.startswith(magic)), None)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("hosts", nargs="+")
    ap.add_argument("-u", "--user", default="admin")
    ap.add_argument("-p", "--password")
    ap.add_argument("--scheme", choices=["http", "https"], default="https")
    ap.add_argument("--timeout", type=float, default=15.0)
    a = ap.parse_args()
    pw = a.password or os.environ.get("YEALINK_PASSWORD") or getpass.getpass(
        f"Password for {a.user}: ")
    out = Path("probe_results")
    out.mkdir(exist_ok=True)
    for host in a.hosts:
        print(f"\n== {host}")
        s = Session(host, None, a.scheme, a.user, pw, a.timeout)
        for n, path in enumerate(CANDIDATES, 1):
            r = s.get(path, f"shot{n}")
            ext = kind(r.body) if r.status == 200 else None
            ctype = r.header("Content-Type") or "-"
            note = f"{len(r.body)} bytes, {ctype}"
            if ext:
                f = out / f"screenshot_{host.replace(':', '_')}_{n}.{ext}"
                f.write_bytes(r.body)
                note += f"  -> IMAGE saved to {f}"
            elif r.body:
                note += "  (not an image: " + r.body[:60].decode("latin-1").replace("\n", " ") + ")"
            print(f"     {path}\n       {note}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
