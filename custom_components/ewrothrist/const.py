"""Constants for the EW Rothrist Smart Meter integration."""

DOMAIN = "ewrothrist"

PORTAL_URL = "https://kundenportal.ewrothrist.ch"
API_URL = f"{PORTAL_URL}/api"

CONF_METER = "meter"
CONF_SESSION = "session"
CONF_BACKFILL_DAYS = "backfill_days"
CONF_SCAN_INTERVAL_MINUTES = "scan_interval_minutes"

DEFAULT_BACKFILL_DAYS = 365
DEFAULT_SCAN_INTERVAL_MINUTES = 60
MIN_SCAN_INTERVAL_MINUTES = 15
# A session lasts ten hours, and it takes two polls to compare the whole
# history. This leaves room for a poll that fails.
MAX_SCAN_INTERVAL_MINUTES = 240

# Every poll fetches these days before the newest imported value again, because
# the portal replaces provisional values by final ones later on.
OVERLAP_DAYS = 14

# A session takes a code from the customer's mailbox and lasts ten hours. The
# portal keeps its values, so a new code once in a while is enough to get them.
ASK_FOR_CODE_AFTER_DAYS = 30
