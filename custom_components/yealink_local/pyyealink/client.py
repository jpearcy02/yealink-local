"""Async HTTP client for Yealink phones (aiohttp, injected session)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import re
import secrets
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from urllib.parse import quote

import aiohttp
from yarl import URL

from .errors import (
    YealinkAuthError,
    YealinkBlockedError,
    YealinkConnectionError,
    YealinkError,
    YealinkNotConfirmedError,
    YealinkUnsupportedError,
)
from .models import Command, Detection, ForwardMode, PhoneStatus, TransportType
from .phonecfg import parse_ini, parse_status
from .transports import SERVLET, TRANSPORTS, Transport

_LOGGER = logging.getLogger(__name__)

TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
MODEL_RE = re.compile(r"\b(T\d{2}[A-Z0-9]*(?:_E\d)?|AX\d{2}[A-Z]?|W\d{2}[A-Z]?|CP\d{3}[A-Z]?|VP\d{2}[A-Z]?)\b")
# T2x/T4x firmware serves "/" as a script redirect to the login page (no <title>).
JS_REDIRECT_RE = re.compile(r"""window\.location\s*=\s*["'](/[^"'<>\s]*)["']""")
FORBIDDEN_RE = re.compile(r"remote\s*control\s*forbidden", re.I)

STATUS_PATH = "/servlet?phonecfg=get&accounts=1&dnd=1&fw=1"
# Screen capture (docs/hardware-notes.md): AX handsets answer the first, T21P E2 /
# T46S (V84) the second. Both are reads; the working one is remembered per phone.
SCREENSHOT_PATHS = ("/screencapture", "/servlet?m=mod_action&command=screenshot")
IMAGE_TYPES = {bytes((0xFF, 0xD8)): "image/jpeg", bytes((0x89,)) + b"PNG": "image/png",
               b"BM": "image/bmp", b"GIF8": "image/gif"}


def image_type(body: bytes) -> str | None:
    """MIME type from the file signature (phones send no reliable Content-Type)."""
    return next((t for magic, t in IMAGE_TYPES.items() if body.startswith(magic)), None)
MAX_PARAMS_PER_GET = 10
MIN_COMMAND_INTERVAL = 0.25  # seconds between requests to one phone


@dataclass(slots=True)
class _Response:
    status: int
    text: str
    headers: Mapping[str, str]
    challenges: list[str]
    body: bytes = b""


class YealinkClient:
    """Talks to one phone. All requests are serialised per phone."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        username: str,
        password: str,
        *,
        use_https: bool = True,
        verify_ssl: bool = False,
        transport: TransportType | None = None,
        timeout: float = 8.0,
    ) -> None:
        self._session = session
        self.host = host
        self._username = username
        self._password = password
        self._scheme = "https" if use_https else "http"
        self._verify_ssl = verify_ssl
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self.transport: Transport | None = TRANSPORTS[transport] if transport else None
        self._lock = asyncio.Lock()
        self._last_request = 0.0
        self._digest_challenge: str | None = None
        self._digest_nc = 0
        self._screenshot_path: str | None = None

    # ------------------------------------------------------------------
    # low-level HTTP
    # ------------------------------------------------------------------
    @property
    def base_url(self) -> str:
        return f"{self._scheme}://{self.host}"

    def _basic(self) -> str:
        token = base64.b64encode(f"{self._username}:{self._password}".encode()).decode()
        return f"Basic {token}"

    def _digest(self, path: str) -> str:
        assert self._digest_challenge
        params = dict(
            (m.group(1).lower(), m.group(2) if m.group(2) is not None else m.group(3))
            for m in re.finditer(r'(\w+)\s*=\s*(?:"([^"]*)"|([^,\s]+))', self._digest_challenge)
        )
        realm, nonce = params.get("realm", ""), params.get("nonce", "")
        algorithm = params.get("algorithm", "MD5")
        qop = "auth" if "auth" in params.get("qop", "").split(",") else None
        self._digest_nc += 1
        nc, cnonce = f"{self._digest_nc:08x}", secrets.token_hex(8)

        def md5(s: str) -> str:
            return hashlib.md5(s.encode()).hexdigest()  # noqa: S324 - protocol-mandated

        ha1 = md5(f"{self._username}:{realm}:{self._password}")
        if algorithm.upper() == "MD5-SESS":
            ha1 = md5(f"{ha1}:{nonce}:{cnonce}")
        ha2 = md5(f"GET:{path}")
        response = (md5(f"{ha1}:{nonce}:{nc}:{cnonce}:{qop}:{ha2}") if qop
                    else md5(f"{ha1}:{nonce}:{ha2}"))
        parts = [f'username="{self._username}"', f'realm="{realm}"', f'nonce="{nonce}"',
                 f'uri="{path}"', f'response="{response}"', f"algorithm={algorithm}"]
        if qop:
            parts += [f"qop={qop}", f"nc={nc}", f'cnonce="{cnonce}"']
        if "opaque" in params:
            parts.append(f'opaque="{params["opaque"]}"')
        return "Digest " + ", ".join(parts)

    async def _send(self, path: str, auth: str | None) -> _Response:
        headers = {"Authorization": auth} if auth else {}
        # encoded=True: the phone needs literal [ ] and our own %-encoding kept as-is.
        url = URL(f"{self.base_url}{path}", encoded=True)
        try:
            async with self._session.get(
                url,
                headers=headers,
                allow_redirects=False,
                ssl=self._verify_ssl,  # False: phones use self-signed certificates
                timeout=self._timeout,
            ) as resp:
                body = await resp.read()
                text = body.decode(resp.charset or "utf-8", errors="replace")
                return _Response(
                    status=resp.status,
                    text=text,
                    headers=dict(resp.headers),
                    challenges=resp.headers.getall("WWW-Authenticate", []),
                    body=body,
                )
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as err:
            raise YealinkConnectionError(f"{self.host}: {err!r}") from err

    async def _get(self, path: str, *, auth: bool = True) -> _Response:
        """GET with Basic (preemptive) and Digest fallback. Serialised per phone."""
        async with self._lock:
            wait = MIN_COMMAND_INTERVAL - (time.monotonic() - self._last_request)
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                if not auth:
                    return await self._send(path, None)
                header = self._digest(path) if self._digest_challenge else self._basic()
                resp = await self._send(path, header)
                if resp.status == 401:
                    digest = next((c for c in resp.challenges if c.lower().startswith("digest")), None)
                    if digest:
                        self._digest_challenge, self._digest_nc = digest, 0
                        resp = await self._send(path, self._digest(path))
                return resp
            finally:
                self._last_request = time.monotonic()

    async def _get_ok(self, path: str) -> str:
        """GET that must succeed; maps failures to exceptions."""
        resp = await self._get(path)
        if resp.status == 200:
            if len(resp.text) < 512 and FORBIDDEN_RE.search(resp.text):
                raise YealinkBlockedError(f"{self.host}: remote control forbidden")
            return resp.text
        if resp.status == 401:
            raise YealinkAuthError(f"{self.host}: authentication failed")
        if resp.status == 403:
            raise YealinkBlockedError(f"{self.host}: forbidden (allow list?)")
        if resp.status == 404 and not resp.challenges:
            # AX behaviour when the client IP is not allowed (docs/hardware-notes.md).
            raise YealinkBlockedError(f"{self.host}: 404 without auth challenge (allow list?)")
        raise YealinkError(f"{self.host}: HTTP {resp.status} for {path.split('?')[0]}")

    def _require_transport(self) -> Transport:
        if self.transport is None:
            raise YealinkError("transport not detected; call detect() first")
        return self.transport

    # ------------------------------------------------------------------
    # detection
    # ------------------------------------------------------------------
    async def fetch_title(self) -> tuple[str | None, str | None]:
        """Return (page title, model) from the unauthenticated login page."""
        try:
            resp = await self._get("/", auth=False)
        except YealinkConnectionError:
            raise
        match = TITLE_RE.search(resp.text or "")
        if not match and (redirect := JS_REDIRECT_RE.search(resp.text or "")):
            try:
                resp = await self._get(redirect.group(1), auth=False)
                match = TITLE_RE.search(resp.text or "")
            except YealinkConnectionError:
                match = None
        title = " ".join(match.group(1).split()) if match else None
        model_match = MODEL_RE.search(title or "")
        return title, model_match.group(1) if model_match else None

    async def detect(self, mode: TransportType | None = None) -> Detection:
        """Find a working command transport. Never sends an action key."""
        title, model = await self.fetch_title()
        candidates = [mode] if mode else list(TransportType)
        blocked = False
        for ttype in candidates:
            transport = TRANSPORTS[ttype]
            resp = await self._get(transport.probe_path)
            if resp.status == 401:
                raise YealinkAuthError(f"{self.host}: authentication failed")
            if resp.status == 403 or (resp.status == 200 and FORBIDDEN_RE.search(resp.text[:512])):
                blocked = True
                continue
            if resp.status == 200:
                self.transport = transport
                firmware = None
                if transport.supports_status:
                    firmware = parse_status(resp.text).firmware
                return Detection(transport=ttype, model=model, title=title,
                                 firmware=firmware, supports_status=transport.supports_status)
            if resp.status == 404 and not resp.challenges and ttype is TransportType.SERVLET:
                blocked = True  # AX: blocked IP looks like 404 without a challenge
        if blocked or (title and "yealink" in title.lower()):
            raise YealinkBlockedError(
                f"{self.host}: phone answered but refused remote control (allow list?)")
        raise YealinkUnsupportedError(f"{self.host}: no supported Yealink endpoint found")

    # ------------------------------------------------------------------
    # status / config (servlet only)
    # ------------------------------------------------------------------
    @property
    def supports_status(self) -> bool:
        return bool(self.transport and self.transport.supports_status)

    async def get_status(self) -> PhoneStatus:
        if not self.supports_status:
            raise YealinkUnsupportedError("status read needs the servlet transport")
        return parse_status(await self._get_ok(STATUS_PATH))

    async def get_config(self, keys: Iterable[str]) -> dict[str, str]:
        if not self.supports_status:
            raise YealinkUnsupportedError("config read needs the servlet transport")
        keys = list(keys)
        out: dict[str, str] = {}
        for i in range(0, len(keys), MAX_PARAMS_PER_GET):
            batch = keys[i:i + MAX_PARAMS_PER_GET]
            text = await self._get_ok("/servlet?phonecfg=get&" + "&".join(batch))
            out.update(parse_ini(text).get("Config", {}))
        return out

    async def set_config(self, key: str, value: str) -> None:
        """Write ONE config parameter.

        Verified on AX 180.87 (docs/hardware-notes.md): literal brackets are required,
        the phone does not split multiple pairs, and empty values are ignored.
        """
        transport = self._require_transport()
        if not transport.supports_config:
            raise YealinkUnsupportedError("config write needs the servlet transport")
        if value == "":
            raise ValueError("the phone ignores empty values")
        if not re.fullmatch(r"[A-Za-z0-9_.]+", key):
            raise ValueError(f"invalid config key {key!r}")
        await self._get_ok(f"/servlet?phonecfg=set[&{key}={quote(value, safe='')}]")

    async def set_config_verified(self, values: Mapping[str, str]) -> None:
        """Write each value (one request each), then read all back."""
        for key, value in values.items():
            await self.set_config(key, value)
        readback = await self.get_config(values.keys())
        wrong = {k: readback.get(k) for k, v in values.items() if readback.get(k) != v}
        if wrong:
            details = [f"{k} (phone reports no such setting)" if not got
                       else f"{k} (phone kept {got!r})" for k, got in wrong.items()]
            raise YealinkNotConfirmedError(
                f"{self.host}: not applied: {'; '.join(details)}", readback=wrong)

    async def get_screenshot(self, prefer_handset: bool = False) -> tuple[bytes, str]:
        """Return (image bytes, MIME type) of what the phone's screen shows now."""
        self._require_transport()
        if self._screenshot_path:
            paths: tuple[str, ...] = (self._screenshot_path,)
        else:
            paths = SCREENSHOT_PATHS if prefer_handset else SCREENSHOT_PATHS[::-1]
        for path in paths:
            resp = await self._get(path)
            if resp.status == 401:
                raise YealinkAuthError(f"{self.host}: authentication failed")
            if resp.status == 200 and (mime := image_type(resp.body)):
                self._screenshot_path = path
                return resp.body, mime
            _LOGGER.debug("%s: no image from %s (HTTP %s, %d bytes)",
                          self.host, path, resp.status, len(resp.body))
        if self._screenshot_path:
            raise YealinkError(f"{self.host}: screenshot failed")
        raise YealinkUnsupportedError(f"{self.host}: no screenshot URL answered with an image")

    # ------------------------------------------------------------------
    # commands
    # ------------------------------------------------------------------
    async def send_command(self, command: Command) -> None:
        transport = self._require_transport()
        if command not in transport.keys:
            raise YealinkUnsupportedError(f"{command} not supported by {transport.type}")
        await self._get_ok(transport.command_path(command))

    async def send_key(self, key: str) -> None:
        await self._get_ok(self._require_transport().key_path(key))

    async def dial(self, number: str, outgoing_uri: str | None = None) -> None:
        await self._get_ok(self._require_transport().dial_path(number, outgoing_uri))

    async def set_forward(self, mode: ForwardMode, enabled: bool, target: str | None = None,
                          ring_times: int | None = None) -> None:
        transport = self._require_transport()
        if not transport.supports_forward:
            raise YealinkUnsupportedError("call forward needs the servlet transport")
        await self.send_key(transport.forward_key(mode, enabled, target, ring_times))

    async def verify_remote_control(self, settle: float = 0.5, attempts: int = 8) -> bool:
        """Prove that action keys are accepted by toggling DND and reading it back.

        Returns False if the change never shows up (typically the on-phone
        "Allow Remote Control?" prompt is still waiting). DND is restored.
        """
        original = (await self.get_status()).dnd
        first, back = ((Command.DND_OFF, Command.DND_ON) if original
                       else (Command.DND_ON, Command.DND_OFF))
        await self.send_command(first)
        changed = False
        for _ in range(attempts):
            await asyncio.sleep(settle)
            if (await self.get_status()).dnd != original:
                changed = True
                break
        if changed:
            await self.send_command(back)
        return changed

    async def provision_action_urls(self, urls: Mapping[str, str]) -> list[str]:
        """Write ``action_url.<event>`` values one by one; return events that failed."""
        keys = {f"action_url.{event}": url for event, url in urls.items()}
        for key, url in keys.items():
            await self.set_config(key, url)
        readback = await self.get_config(keys.keys())
        return [k.removeprefix("action_url.") for k, v in keys.items() if readback.get(k) != v]


__all__ = ["YealinkClient", "SERVLET"]
