"""Exceptions raised by the Yealink client."""

from __future__ import annotations


class YealinkError(Exception):
    """Base class for all Yealink client errors."""


class YealinkConnectionError(YealinkError):
    """The phone could not be reached (timeout, refused, TLS failure)."""


class YealinkAuthError(YealinkError):
    """The phone rejected the web admin credentials (HTTP 401)."""


class YealinkBlockedError(YealinkError):
    """The phone refused remote control from this client.

    Verified on AX firmware 180.86/180.87: when the client IP is not in
    ``features.action_uri_limit_ip`` the servlet answers ``404`` with an empty
    body and *no* auth challenge. Older firmware may answer 403 or a
    "Remote control forbidden" body instead.
    """


class YealinkUnsupportedError(YealinkError):
    """The operation is not available on this phone/transport."""


class YealinkNotConfirmedError(YealinkError):
    """The phone answered 200 but the change could not be read back.

    Yealink firmware silently ignores commands it does not accept (for example
    before the on-phone "Allow Remote Control?" prompt has been confirmed), so
    a 200 response alone is not proof of success.
    """

    def __init__(self, message: str, readback: dict[str, str | None] | None = None) -> None:
        super().__init__(message)
        # key -> what the phone reported afterwards (None: not reported at all)
        self.readback = readback or {}
