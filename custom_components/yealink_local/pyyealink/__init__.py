"""Async client for Yealink IP phones (Action URI / Action URL).

Kept free of Home Assistant imports so it can be extracted to PyPI later.
"""

from .client import YealinkClient
from .errors import (
    YealinkAuthError,
    YealinkBlockedError,
    YealinkConnectionError,
    YealinkError,
    YealinkNotConfirmedError,
    YealinkUnsupportedError,
)
from .events import (
    DEFAULT_EVENTS,
    CallEventType,
    CallInfo,
    CallState,
    PhoneState,
    PushEvent,
    apply_event,
    build_action_url,
    expand_compact,
    merge_status,
    normalize_mac,
    parse_push,
)
from .history import CallHistory, CallRecord
from .models import (
    Command,
    Detection,
    ForwardMode,
    ForwardState,
    PhoneStatus,
    TransportType,
)

__all__ = [
    "DEFAULT_EVENTS", "CallEventType", "CallHistory", "CallInfo", "CallRecord", "CallState", "Command", "Detection",
    "ForwardMode", "ForwardState", "PhoneState", "PhoneStatus", "PushEvent", "TransportType",
    "YealinkAuthError", "YealinkBlockedError", "YealinkClient", "YealinkConnectionError",
    "YealinkError", "YealinkNotConfirmedError", "YealinkUnsupportedError", "apply_event",
    "build_action_url", "expand_compact", "merge_status", "normalize_mac", "parse_push",
]
