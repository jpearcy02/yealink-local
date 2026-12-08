"""Constants for the Yealink Local integration."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Final

DOMAIN: Final = "yealink_local"
LOGGER = logging.getLogger(__package__)

CONF_USE_HTTPS: Final = "use_https"
CONF_API_MODE: Final = "api_mode"
CONF_TRANSPORT: Final = "transport"
CONF_MODEL: Final = "model"
CONF_TITLE: Final = "title"
CONF_MAC: Final = "mac"
CONF_WEBHOOK_ID: Final = "webhook_id"
CONF_PROVISIONED_URL: Final = "provisioned_url"
# True/False once learned from a push: does the phone fill in $battery_percentage
# and $wifi_rssi? (AX86R 180.87 does; AX83H 180.87 sends them unsubstituted.)
CONF_REPORTS_METRICS: Final = "reports_handset_metrics"
# Phone cuts stored values at the first "&" (T21P E2 / T46S V84): use ";" URLs.
CONF_COMPACT_URLS: Final = "compact_action_urls"
# Firmware version on which the phone was seen to ignore every config write
# (T21P E2 52.84). Re-checked after a firmware change.
CONF_WRITES_IGNORED_FW: Final = "config_writes_ignored_fw"

# options
CONF_PROVISION_PUSH: Final = "provision_push"
CONF_WEBHOOK_BASE_URL: Final = "webhook_base_url"
CONF_POLL_INTERVAL: Final = "poll_interval"
CONF_CHECK_SOURCE: Final = "check_source"
CONF_HISTORY_SIZE: Final = "history_size"

API_MODE_AUTO: Final = "auto"

DEFAULT_USERNAME: Final = "admin"
DEFAULT_POLL_INTERVAL: Final = 60  # seconds; status read is ~200 ms
MIN_POLL_INTERVAL: Final = 15
DEFAULT_HISTORY_SIZE: Final = 20  # calls kept per phone
MAX_HISTORY_SIZE: Final = 50
MAX_RECENT_EVENTS: Final = 20
# How often to confirm the phone still sends events to us (one config read).
PUSH_CHECK_INTERVAL: Final = timedelta(hours=1)
# Raise a repair only after the phone has been unreachable this long
# (Wi-Fi handsets roam and sleep; short gaps are normal).
UNREACHABLE_REPAIR_AFTER: Final = timedelta(hours=1)

ISSUE_UNREACHABLE: Final = "unreachable"
ISSUE_BLOCKED: Final = "blocked"
ISSUE_PUSH_FAILED: Final = "push_failed"
ISSUE_PUSH_MANUAL: Final = "push_manual"  # phone ignores remote config writes (T21P E2 V84)
ISSUES: Final = (ISSUE_UNREACHABLE, ISSUE_BLOCKED, ISSUE_PUSH_FAILED, ISSUE_PUSH_MANUAL)

MANUFACTURER: Final = "Yealink"
