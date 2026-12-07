#!/usr/bin/env python3
"""Read-only hardware discovery probe for Yealink phones.

Works out which HTTP APIs a phone supports, which auth scheme each endpoint
uses, and how fast it answers. Every response is saved so it can become a
test fixture for the Home Assistant integration (see docs/hardware-notes.md).

SAFETY: this script only sends read-only requests (page loads, status reads,
`phonecfg=get`, and the legacy CGI paths without a `key=`). It never sends an
action key, so it cannot dial, reboot, or change settings. The phone may
still show its "Allow Remote Control?" prompt the first time this host
touches /servlet; that prompt is useful to discover.

Usage:
    python tools/yealink_probe.py 192.168.1.50 192.168.1.51 -u admin
    python tools/yealink_probe.py 192.168.1.60 -u admin --repeat 20 --interval 30

The password comes from --password, then the YEALINK_PASSWORD environment
variable, then an interactive prompt. Results go to ./probe_results/ by
default. Review them before sharing: they can contain SIP account names,
phone numbers, and the phone's MAC address. The password is redacted if it
appears in a response body.

Python 3.10+, standard library only.
"""

from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import http.client
import json
import os
import re
import secrets
import socket
import ssl
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

MAX_BODY = 512 * 1024
FORBIDDEN_RE = re.compile(r"remote\s*control\s*forbidden|forbidden", re.I)
FW_RE = re.compile(r"\b(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})\b")
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
MODEL_RE = re.compile(r"\b(SIP-)?(T\d{2}[A-Z0-9]*|AX\d{2}[A-Z]?|W\d{2}[A-Z]?|CP\d{3}[A-Z]?|VP\d{2})\b")


# ---------------------------------------------------------------------------
# Probe catalogue. auth=True means "retry with credentials if challenged".
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Probe:
    id: str
    path: str
    auth: bool
    purpose: str


PROBES: list[Probe] = [
    Probe("root", "/", False, "Login page: model fingerprint from <title>, redirects"),
    Probe("webstatus", "/api/common/webstatus?noAutoJump=true", False,
          "JSON web-UI API (newer firmware), unauthenticated model/firmware"),
    Probe("api_account_status", "/api/account/status", False,
          "JSON web-UI API account registration (unauthenticated?)"),
    Probe("servlet_fw", "/servlet?phonecfg=get&fw=1", True,
          "Action URI servlet presence + firmware read"),
    Probe("servlet_fw_brackets", "/servlet?phonecfg=get[&fw=1]", True,
          "Are the [ ] in Yealink docs literal?"),
    Probe("servlet_status", "/servlet?phonecfg=get&accounts=1&dnd=1&fw=1", True,
          "Registration / DND / forward status read"),
    Probe("servlet_params", "/servlet?phonecfg=get&features.dnd.enable"
          "&features.action_uri_limit_ip&features.show_action_uri_option"
          "&action_url.incoming_call&features.fwd.allow&features.dnd.allow", True,
          "Named parameter read (allow list, DND, existing Action URLs)"),
    Probe("configmanapp", "/cgi-bin/ConfigManApp.com", True,
          "Legacy endpoint presence (no key sent)"),
    Probe("cgiserver", "/cgi-bin/cgiServer.exx", True,
          "Oldest legacy endpoint presence (no key sent)"),
]

LATENCY_PROBE = "/servlet?phonecfg=get&fw=1"


# ---------------------------------------------------------------------------
# HTTP plumbing (http.client so we control redirects and auth exactly).
# ---------------------------------------------------------------------------
@dataclass
class Resp:
    status: Optional[int] = None
    reason: str = ""
    headers: list[tuple[str, str]] = field(default_factory=list)
    body: bytes = b""
    truncated: bool = False
    elapsed_ms: float = 0.0
    error: Optional[str] = None

    def header(self, name: str) -> Optional[str]:
        name = name.lower()
        for k, v in self.headers:
            if k.lower() == name:
                return v
        return None

    def all_headers(self, name: str) -> list[str]:
        name = name.lower()
        return [v for k, v in self.headers if k.lower() == name]


def _ssl_ctx() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # phones use self-signed certificates
    try:  # older phones may only speak legacy TLS / ciphers
        ctx.set_ciphers("DEFAULT:@SECLEVEL=0")
        ctx.minimum_version = ssl.TLSVersion.TLSv1
    except (ssl.SSLError, ValueError, AttributeError):
        pass
    return ctx


def http_get(scheme: str, host: str, port: Optional[int], path: str,
             timeout: float, auth_header: Optional[str] = None) -> Resp:
    headers = {"User-Agent": "yealink-probe/0.1", "Accept": "*/*", "Connection": "close"}
    if auth_header:
        headers["Authorization"] = auth_header
    if scheme == "https":
        conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=_ssl_ctx())
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
    start = time.perf_counter()
    try:
        conn.request("GET", path, headers=headers)
        r = conn.getresponse()
        body = r.read(MAX_BODY + 1)
        resp = Resp(status=r.status, reason=r.reason, headers=list(r.getheaders()),
                    body=body[:MAX_BODY], truncated=len(body) > MAX_BODY)
    except (OSError, http.client.HTTPException, ssl.SSLError) as exc:
        resp = Resp(error=f"{type(exc).__name__}: {exc}")
    finally:
        conn.close()
    resp.elapsed_ms = round((time.perf_counter() - start) * 1000, 1)
    return resp


def basic_header(user: str, pw: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()


def parse_challenge(value: str) -> dict[str, str]:
    params = {}
    for m in re.finditer(r'(\w+)\s*=\s*(?:"([^"]*)"|([^,\s]+))', value):
        params[m.group(1).lower()] = m.group(2) if m.group(2) is not None else m.group(3)
    return params


def digest_header(user: str, pw: str, uri: str, challenge: str) -> str:
    c = parse_challenge(challenge)
    realm, nonce = c.get("realm", ""), c.get("nonce", "")
    algorithm = c.get("algorithm", "MD5")
    qop_opts = [q.strip() for q in c.get("qop", "").split(",") if q.strip()]
    cnonce, nc = secrets.token_hex(8), "00000001"

    def h(s: str) -> str:
        return hashlib.md5(s.encode()).hexdigest()

    ha1 = h(f"{user}:{realm}:{pw}")
    if algorithm.upper() == "MD5-SESS":
        ha1 = h(f"{ha1}:{nonce}:{cnonce}")
    ha2 = h(f"GET:{uri}")
    if "auth" in qop_opts:
        response = h(f"{ha1}:{nonce}:{nc}:{cnonce}:auth:{ha2}")
    else:
        response = h(f"{ha1}:{nonce}:{ha2}")
    parts = [f'username="{user}"', f'realm="{realm}"', f'nonce="{nonce}"',
             f'uri="{uri}"', f'response="{response}"', f"algorithm={algorithm}"]
    if "auth" in qop_opts:
        parts += ["qop=auth", f"nc={nc}", f'cnonce="{cnonce}"']
    if "opaque" in c:
        parts.append(f'opaque="{c["opaque"]}"')
    return "Digest " + ", ".join(parts)


def classify(resp: Resp) -> str:
    if resp.error:
        return "unreachable"
    s = resp.status or 0
    text = resp.body[:4096].decode("utf-8", "replace")
    is_json = "json" in (resp.header("Content-Type") or "").lower()
    if s == 200:
        # AX web-UI API answers 200 + {"ret":"failed",...,"webStatus":"noauth"}
        # (sometimes with firmware="_NOAUTH_FORBIDDEN_"); that's "needs login",
        # not an Action URI allow-list rejection.
        if is_json and '"noauth"' in text:
            return "noauth"
        if not is_json and FORBIDDEN_RE.search(text) and len(text) < 2048:
            return "forbidden"
        return "ok"
    if s == 401:
        return "auth_failed"
    if s == 403:
        return "forbidden"
    if s == 404:
        return "not_found"
    if 300 <= s < 400:
        return "redirect"
    return f"http_{s}"


@dataclass
class ProbeResult:
    probe: str
    path: str
    purpose: str
    scheme: str
    outcome: str
    auth_used: str
    auth_offered: list[str]
    attempts: list[dict]


def run_probe(scheme: str, host: str, port: Optional[int], probe: Probe,
              user: str, pw: str, timeout: float) -> tuple[ProbeResult, Resp]:
    attempts: list[dict] = []

    def attempt(label: str, auth: Optional[str]) -> Resp:
        r = http_get(scheme, host, port, probe.path, timeout, auth)
        attempts.append({"auth": label, "status": r.status, "error": r.error,
                         "elapsed_ms": r.elapsed_ms, "location": r.header("Location")})
        return r

    resp = attempt("none", None)
    auth_used = "none"
    offered = [v.split()[0] for v in resp.all_headers("WWW-Authenticate") if v.strip()]

    if probe.auth and not resp.error:
        if resp.status == 401:
            challenges = resp.all_headers("WWW-Authenticate")
            digest = next((c for c in challenges if c.lower().startswith("digest")), None)
            basic = any(c.lower().startswith("basic") for c in challenges)
            if digest:
                resp, auth_used = attempt("digest", digest_header(user, pw, probe.path, digest)), "digest"
            elif basic or not challenges:
                resp, auth_used = attempt("basic", basic_header(user, pw)), "basic"
            # Some firmware advertises Digest but also accepts Basic (or vice versa).
            if resp.status == 401 and auth_used == "digest" and basic:
                resp, auth_used = attempt("basic", basic_header(user, pw)), "basic"
        elif resp.status in (301, 302, 303, 307, 403) or (
                resp.status == 200 and classify(resp) == "forbidden"):
            # Login redirect / forbidden without a challenge: try preemptive Basic
            # (what ha-yealink does) to see whether credentials change anything.
            retry = attempt("basic-preemptive", basic_header(user, pw))
            if not retry.error and (retry.status != resp.status
                                    or classify(retry) != classify(resp)):
                resp, auth_used = retry, "basic-preemptive"

    return ProbeResult(probe.id, probe.path, probe.purpose, scheme, classify(resp),
                       auth_used, offered, attempts), resp


# ---------------------------------------------------------------------------
# Fingerprinting helpers
# ---------------------------------------------------------------------------
def body_text(resp: Resp) -> str:
    return resp.body.decode("utf-8", "replace")


def fingerprint(responses: dict[str, Resp]) -> dict[str, Optional[str]]:
    info: dict[str, Optional[str]] = {"model": None, "firmware": None, "server_header": None,
                                      "title": None, "source": None}
    root = responses.get("root")
    if root and not root.error:
        info["server_header"] = root.header("Server")
        m = TITLE_RE.search(body_text(root))
        if m:
            info["title"] = " ".join(m.group(1).split())
    ws = responses.get("webstatus")
    if ws and ws.status == 200:
        try:
            data = json.loads(body_text(ws))
            flat = json.dumps(data)
            mm, fm = MODEL_RE.search(flat), FW_RE.search(flat)
            if mm:
                info["model"], info["source"] = mm.group(2), "webstatus"
            if fm:
                info["firmware"] = fm.group(1)
        except ValueError:
            pass
    for pid in ("servlet_fw", "servlet_status"):
        r = responses.get(pid)
        if r and r.status == 200 and not info["firmware"]:
            fm = FW_RE.search(body_text(r))
            if fm:
                info["firmware"], info["source"] = fm.group(1), info["source"] or pid
    if not info["model"]:
        for candidate in (info["title"], info["server_header"]):
            mm = MODEL_RE.search(candidate or "")
            if mm:
                info["model"], info["source"] = mm.group(2), info["source"] or "title/server"
                break
    return info


def recommend(results: dict[str, ProbeResult]) -> dict[str, str]:
    def ok(pid: str) -> bool:
        return pid in results and results[pid].outcome == "ok"

    def outcome(pid: str) -> str:
        return results[pid].outcome if pid in results else "skipped"

    rec: dict[str, str] = {}
    if ok("servlet_fw") or ok("servlet_status"):
        rec["command_transport"] = "servlet"
    elif outcome("servlet_fw") == "forbidden" or (
            outcome("servlet_fw") == "not_found" and not results["servlet_fw"].auth_offered):
        # Observed on AX 180.86/180.87: when the client IP is not in
        # features.action_uri_limit_ip, /servlet answers 404 with an empty body
        # and NO auth challenge. Once allowed it answers 401 -> Basic -> 200.
        rec["command_transport"] = "servlet? (blocked: 404 without auth challenge)"
    elif ok("configmanapp"):
        rec["command_transport"] = "configmanapp"
    elif ok("cgiserver"):
        rec["command_transport"] = "cgiserver"
    else:
        rec["command_transport"] = "unknown"

    if ok("servlet_status") or ok("servlet_fw"):
        rec["status_source"] = "phonecfg"
    elif ok("webstatus"):
        rec["status_source"] = "webapi"
    else:
        rec["status_source"] = "none (push only)"

    notes = []
    if any(r.outcome == "forbidden" for r in results.values()) or rec[
            "command_transport"].startswith("servlet? (blocked"):
        notes.append("Got 'forbidden': add this computer's IP to Features > Remote Control > "
                     "Action URI Allow IP List and press OK on the phone's 'Allow Remote "
                     "Control?' prompt, then re-run.")
    if any(r.outcome == "auth_failed" for r in results.values()):
        notes.append("Got 401 after sending credentials: check the username/password.")
    if outcome("servlet_fw_brackets") == "ok" and outcome("servlet_fw") != "ok":
        notes.append("Bracketed phonecfg syntax works but plain does not: brackets are literal.")
    rec["notes"] = " ".join(notes)
    return rec


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------
def redact(text: str, secrets_: list[str]) -> str:
    for s in secrets_:
        if s and len(s) >= 3:
            text = text.replace(s, "***REDACTED***")
    return text


def save_response(outdir: Path, idx: int, pr: ProbeResult, resp: Resp, pw: str) -> None:
    record = {
        **asdict(pr),
        "final": {
            "status": resp.status, "reason": resp.reason, "error": resp.error,
            "elapsed_ms": resp.elapsed_ms, "truncated": resp.truncated,
            "headers": [[k, redact(v, [pw])] for k, v in resp.headers],
            "body": redact(body_text(resp), [pw]),
        },
    }
    (outdir / f"{idx:02d}_{pr.probe}.json").write_text(
        json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")


def pick_scheme(host: str, port: Optional[int], timeout: float, forced: Optional[str],
                log) -> tuple[str, dict[str, Resp]]:
    roots: dict[str, Resp] = {}
    if forced:
        return forced, roots
    for scheme in ("http", "https"):
        roots[scheme] = http_get(scheme, host, port, "/", timeout)
        r = roots[scheme]
        log(f"    root over {scheme:5}: {r.status or r.error} ({r.elapsed_ms} ms)")
    http_r = roots["http"]
    loc = (http_r.header("Location") or "").lower()
    if http_r.error or loc.startswith("https://"):
        if not roots["https"].error:
            return "https", roots
    return "http", roots


def probe_host(host: str, args, pw: str, outroot: Path) -> dict:
    port = None
    if host.count(":") == 1:  # host:port (not IPv6)
        host, p = host.split(":")
        port = int(p)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    outdir = outroot / f"{host.replace(':', '_')}_{stamp}"
    outdir.mkdir(parents=True, exist_ok=True)
    print(f"\n=== {host}{':' + str(port) if port else ''} ===")

    try:
        socket.getaddrinfo(host, port or 80)
    except socket.gaierror as exc:
        print(f"    cannot resolve host: {exc}")
        return {"host": host, "error": str(exc)}

    scheme, roots = pick_scheme(host, port, args.timeout, args.scheme, print)
    print(f"    using scheme: {scheme}")

    results: dict[str, ProbeResult] = {}
    responses: dict[str, Resp] = {}
    for idx, probe in enumerate(PROBES, start=1):
        pr, resp = run_probe(scheme, host, port, probe, args.user, pw, args.timeout)
        results[probe.id], responses[probe.id] = pr, resp
        save_response(outdir, idx, pr, resp, pw)
        print(f"    {probe.id:22} {pr.outcome:12} auth={pr.auth_used:16} "
              f"status={resp.status or '-':<4} {resp.elapsed_ms:>7} ms")
        time.sleep(args.gap)

    latency = []
    if args.repeat:
        print(f"    latency: {args.repeat} x {LATENCY_PROBE} every {args.interval}s")
        auth_mode = results["servlet_fw"].auth_used
        for i in range(args.repeat):
            if auth_mode == "digest":
                first = http_get(scheme, host, port, LATENCY_PROBE, args.timeout)
                ch = first.header("WWW-Authenticate") or ""
                r = http_get(scheme, host, port, LATENCY_PROBE, args.timeout,
                             digest_header(args.user, pw, LATENCY_PROBE, ch)) if ch else first
                total = first.elapsed_ms + (r.elapsed_ms if r is not first else 0)
            else:
                auth = basic_header(args.user, pw) if auth_mode.startswith("basic") else None
                r = http_get(scheme, host, port, LATENCY_PROBE, args.timeout, auth)
                total = r.elapsed_ms
            latency.append({"at": datetime.now(timezone.utc).isoformat(), "status": r.status,
                            "error": r.error, "elapsed_ms": total})
            print(f"      [{i + 1}/{args.repeat}] {r.status or r.error} {total} ms")
            if i + 1 < args.repeat:
                time.sleep(args.interval)

    summary = {
        "host": host, "port": port, "scheme": scheme,
        "probed_at": datetime.now(timezone.utc).isoformat(),
        "root_by_scheme": {k: {"status": v.status, "error": v.error,
                               "location": v.header("Location"), "elapsed_ms": v.elapsed_ms}
                           for k, v in roots.items()},
        "fingerprint": fingerprint(responses),
        "recommendation": recommend(results),
        "probes": {k: {"outcome": v.outcome, "auth_used": v.auth_used,
                       "auth_offered": v.auth_offered} for k, v in results.items()},
        "latency": latency,
    }
    (outdir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")

    fp, rec = summary["fingerprint"], summary["recommendation"]
    print(f"    model={fp['model']} firmware={fp['firmware']} title={fp['title']!r}")
    print(f"    -> command transport: {rec['command_transport']}")
    print(f"    -> status source:     {rec['status_source']}")
    if rec["notes"]:
        print(f"    !! {rec['notes']}")
    print(f"    saved: {outdir}")
    return summary


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("hosts", nargs="+", help="phone IPs/hostnames (host or host:port)")
    ap.add_argument("-u", "--user", default="admin", help="web admin username (default: admin)")
    ap.add_argument("-p", "--password", help="web admin password (else $YEALINK_PASSWORD or prompt)")
    ap.add_argument("--scheme", choices=["http", "https"], help="force scheme (default: auto)")
    ap.add_argument("--timeout", type=float, default=8.0, help="per-request timeout seconds")
    ap.add_argument("--gap", type=float, default=0.3, help="pause between probes (seconds)")
    ap.add_argument("--repeat", type=int, default=0,
                    help="after probing, repeat a status read N times (sleep-latency test)")
    ap.add_argument("--interval", type=float, default=30.0, help="seconds between repeats")
    ap.add_argument("-o", "--out", default="probe_results", help="output directory")
    args = ap.parse_args(argv)

    pw = args.password or os.environ.get("YEALINK_PASSWORD") or getpass.getpass(
        f"Password for {args.user}: ")
    outroot = Path(args.out)
    outroot.mkdir(parents=True, exist_ok=True)

    summaries = [probe_host(h, args, pw, outroot) for h in args.hosts]
    (outroot / f"run_{datetime.now().strftime('%Y%m%d-%H%M%S')}.json").write_text(
        json.dumps(summaries, indent=2), encoding="utf-8")
    print("\nDone. Review probe_results/ before sharing (may contain SIP accounts, MACs).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
