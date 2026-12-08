"""aiohttp fake Yealink phone reproducing behaviour verified on real AX handsets.

Verified quirks reproduced (docs/hardware-notes.md):
* Blocked client IP -> /servlet answers 404, empty body, no auth challenge.
* Basic auth (401 + ``WWW-Authenticate: Basic``) once allowed.
* ``phonecfg=set`` only works with literal brackets; the bracket content is
  URL-decoded and NOT split, so the first key swallows everything; empty
  values are ignored. Plain ``phonecfg=set&k=v`` is silently ignored.
* Action keys are silently ignored (still 200) until the on-phone
  "Allow Remote Control?" prompt is accepted.
* Legacy cgi-bin paths: 404 after auth on AX.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote

from aiohttp import web

FIXTURES = Path(__file__).parent / "fixtures"


T21P_ROOT = (
    '<html>\n<script type="text/javascript">\n'
    '    window.location ="/servlet?m=mod_listener&p=login&q=loginForm&jumpto=status";\n'
    '</script>\n</html>'
)

# Just the file signatures the integration checks, plus filler.
SCREEN_JPEG = bytes((0xFF, 0xD8, 0xFF, 0xE0)) + b"fake-jpeg"
SCREEN_BMP = b"BM" + b"fake-bmp"


@dataclass
class PhoneSim:
    username: str = "admin"
    password: str = "secret"
    blocked: bool = False
    prompt_accepted: bool = True
    legacy: str | None = None  # None = AX/servlet; "configmanapp" / "cgiserver" = legacy only
    title: str = "Yealink AX86R Phone"
    readonly: bool = False  # ignore phonecfg=set (e.g. settings locked by provisioning)
    # Keys silently refused (T46S 66.84 keeps features.dnd.allow while taking action_url.*)
    readonly_keys: set[str] = field(default_factory=set)
    js_root: bool = False  # T21P E2 52.84: "/" is a script redirect to the login page
    max_value_len: int | None = None  # stored values cut to this length
    split_amp: bool = False  # T21P E2 / T46S V84: set value is split at "&" after decoding
    firmware: str = "180.87.0.15"
    # Screen capture URL family (verified 2026-12): "ax" = /screencapture (JPEG),
    # "desk" = /servlet?m=mod_action&command=screenshot (JPEG on T46S, BMP on T21P E2).
    screenshot: str | None = "ax"
    config: dict[str, str] = field(default_factory=lambda: {
        "features.dnd.enable": "0", "forward.always.enable": "0", "forward.always.target": "",
        "features.dnd.allow": "0", "features.fwd.allow": "0",
    })
    requests: list[str] = field(default_factory=list)
    keys: list[str] = field(default_factory=list)

    # --- helpers --------------------------------------------------------
    def _authed(self, request: web.Request) -> bool:
        good = "Basic " + base64.b64encode(f"{self.username}:{self.password}".encode()).decode()
        return request.headers.get("Authorization") == good

    def _status_ini(self, params: list[str], full: bool) -> str:
        on = lambda k: "On" if self.config.get(k) == "1" else "Off"  # noqa: E731
        out = f"[Status]\nFirmwareVersion={self.firmware}\n"
        if full:
            out += ("[Accounts]\nAccount0=Enabled|Alice|127|Alice|Off|127@pbx.example|\n"
                    "Account1=Disabled||||Off|\n"
                    f"[DND]\nState={on('features.dnd.enable')}\n")
        out += (f"[Forward_always]\nState={on('forward.always.enable')}\n"
                f"Target={self.config.get('forward.always.target', '')}\n"
                "[Forward_busy]\nState=Off\nTarget=\n"
                "[Forward_noanswer]\nRingtimes=12\nState=Off\nTarget=\n[Config]\n")
        out += "".join(f"{p} = {self.config.get(p, '')}\n" for p in params)
        return out

    # --- handlers -------------------------------------------------------
    async def root(self, request: web.Request) -> web.Response:
        self.requests.append(request.raw_path)
        if self.js_root:  # verbatim from the T21P E2 probe
            return web.Response(text=T21P_ROOT, content_type="text/html")
        return web.Response(text=f"<html><head><title>{self.title}</title></head></html>",
                            content_type="text/html")

    async def servlet(self, request: web.Request) -> web.Response:
        raw = request.raw_path
        self.requests.append(raw)
        if request.query.get("p") == "login":  # web UI login page, no auth
            return web.Response(text=f"<html><head><title>{self.title}</title></head></html>",
                                content_type="text/html")
        if self.legacy or self.blocked:
            return web.Response(status=404)
        if not self._authed(request):
            return web.Response(status=401, headers={"WWW-Authenticate": 'Basic realm="Yealink"'})
        q = raw.split("?", 1)[1] if "?" in raw else ""

        if q.startswith("phonecfg=get"):
            parts = q.removeprefix("phonecfg=get").strip("[]").split("&")
            params = [p for p in parts if p and "=" not in p]
            return web.Response(text=self._status_ini(params, "accounts=1" in parts),
                                content_type="text/plain")
        if q.startswith("phonecfg=set"):
            if q.startswith("phonecfg=set[&") and q.endswith("]"):
                body = unquote(q[len("phonecfg=set[&"):-1])   # decoded, NOT split (AX)
                if self.split_amp:
                    body = body.split("&", 1)[0]
                key, _, value = body.partition("=")
                if value and not self.readonly and key not in self.readonly_keys:
                    self.config[key] = value[:self.max_value_len]
            return web.Response(text="", content_type="text/plain")   # silent 200 either way
        if q == "m=mod_action&command=screenshot" and self.screenshot == "desk":
            return web.Response(body=SCREEN_BMP, content_type="image/bmp")
        if q.startswith("key="):
            key = unquote(q[4:].split("&", 1)[0])
            self.keys.append(key)
            if self.prompt_accepted:
                self._apply_key(key)
            return web.Response(text="")
        return web.Response(status=404)

    def _apply_key(self, key: str) -> None:
        if key == "DNDOn":
            self.config["features.dnd.enable"] = "1"
        elif key == "DNDOff":
            self.config["features.dnd.enable"] = "0"
        elif key.startswith("AlwaysFwdOn="):
            self.config["forward.always.enable"] = "1"
            self.config["forward.always.target"] = key.split("=", 1)[1]
        elif key == "AlwaysFwdOff":
            self.config["forward.always.enable"] = "0"

    async def screencapture(self, request: web.Request) -> web.Response:
        self.requests.append(request.raw_path)
        if not self._authed(request):
            return web.Response(status=401, headers={"WWW-Authenticate": 'Basic realm="Yealink"'})
        if self.screenshot != "ax":
            return web.Response(status=404)
        return web.Response(body=SCREEN_JPEG, content_type="image/jpeg")

    async def legacy_handler(self, request: web.Request) -> web.Response:
        self.requests.append(request.raw_path)
        name = "configmanapp" if "ConfigManApp" in request.path else "cgiserver"
        if not self._authed(request):
            return web.Response(status=401, headers={"WWW-Authenticate": 'Basic realm="Yealink"'})
        if self.legacy != name:
            return web.Response(status=404)
        if "key=" in request.raw_path:
            self.keys.append(unquote(request.raw_path.split("key=", 1)[1]))
        return web.Response(text="")

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/", self.root)
        app.router.add_get("/servlet", self.servlet)
        app.router.add_get("/screencapture", self.screencapture)
        app.router.add_get("/cgi-bin/ConfigManApp.com", self.legacy_handler)
        app.router.add_get("/cgi-bin/cgiServer.exx", self.legacy_handler)
        return app
