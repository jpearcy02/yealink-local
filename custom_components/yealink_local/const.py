"""Constants for the Yealink Local integration."""

from __future__ import annotations

import logging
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

# options
CONF_PROVISION_PUSH: Final = "provision_push"
CONF_WEBHOOK_BASE_URL: Final = "webhook_base_url"
CONF_POLL_INTERVAL: Final = "poll_interval"
CONF_CHECK_SOURCE: Final = "check_source"

API_MODE_AUTO: Final = "auto"

DEFAULT_USERNAME: Final = "admin"
DEFAULT_POLL_INTERVAL: Final = 60  # seconds; status read is ~200 ms
MIN_POLL_INTERVAL: Final = 15
MAX_RECENT_EVENTS: Final = 20

MANUFACTURER: Final = "Yealink"
