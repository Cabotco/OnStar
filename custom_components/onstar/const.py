"""Constants for the OnStar integration."""

DOMAIN = "onstar"

CONF_DEVICE_ID = "device_id"
CONF_MS_TOKENS = "ms_tokens"
CONF_GM_TOKEN = "gm_token"
CONF_VIN = "vin"

CONF_SCAN_INTERVAL = "scan_interval"
CONF_RUN_MINUTES_PER_START = "run_minutes_per_start"
CONF_ALLOW_EXTENSION = "allow_extension"

DEFAULT_SCAN_INTERVAL = 30  # minutes; GM rate-limits aggressively
MIN_SCAN_INTERVAL = 10
DEFAULT_RUN_MINUTES_PER_START = 10  # most GM vehicles; some newer ones are 15 or 20
DEFAULT_ALLOW_EXTENSION = True

# Send the second ("extend") start this many seconds before the first one ends.
EXTEND_LEAD_SECONDS = 90

SERVICE_REMOTE_START = "remote_start"
SERVICE_CANCEL_REMOTE_START = "cancel_remote_start"
ATTR_MINUTES = "minutes"
ATTR_CONFIG_ENTRY_ID = "config_entry_id"
