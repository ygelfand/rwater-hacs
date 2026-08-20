"""Constants for the Regional Water Authority integration."""

from __future__ import annotations

from datetime import timedelta

DOMAIN = "rwater"

PORTAL_HOST = "https://myaccount.rwater.com"
API_HOST = "https://myaccount-api.rwater.com"

# Bearer tokens are valid for 900s; refresh this far ahead of expiry.
TOKEN_LIFETIME_MARGIN = timedelta(seconds=90)

CONF_BACKFILL_DAYS = "backfill_days"
CONF_LOOKBACK_DAYS = "lookback_days"

# Days re-fetched each poll. Usage lags ~6h, so today and yesterday are still filling
# in; the extra day covers late corrections and gaps.
DEFAULT_LOOKBACK_DAYS = 3

# 0 means everything available, clamped to each service's reported minDate.
DEFAULT_BACKFILL_DAYS = 30
BACKFILL_REQUEST_DELAY = 0.25

DEFAULT_SCAN_INTERVAL = timedelta(hours=1)
DISCOVERY_INTERVAL = timedelta(hours=24)
