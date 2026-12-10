"""Constants for the Livebox component."""

DOMAIN = "livebox"
COORDINATOR = "coordinator"
UNSUB_LISTENER = "unsubscribe_listener"
LIVEBOX_API = "api"
PLATFORMS = [
    "sensor",
    "binary_sensor",
    "switch",
    "button",
    "device_tracker",
    "calendar",
]

TEMPLATE_SENSOR = "Orange Livebox"

DEFAULT_USERNAME = "admin"
DEFAULT_HOST = "192.168.1.1"
DEFAULT_PORT = 80

CALLID = "callId"
ATTR_CALL_ID = "call_id"
CONF_USE_TLS = "use_tls"
CONF_VERIFY_TLS = "verify_tls"
CONF_LAN_TRACKING = "lan_tracking"
CONF_WIFI_TRACKING = "wifi_tracking"
DEFAULT_LAN_TRACKING = False
DEFAULT_WIFI_TRACKING = True

CONF_TRACKING_TIMEOUT = "timeout_tracking"
DEFAULT_TRACKING_TIMEOUT = 300

CONF_DISPLAY_DEVICES = "device_tracker_mode"
DEFAULT_DISPLAY_DEVICES = "Active"

# HA-LOGS LIVEBOX L1 — entity creation policy / whitelist.
CONF_DEVICE_TRACKER_CREATION = "device_tracker_creation"
CONF_WAN_ACCESS_SWITCH_CREATION = "wan_access_switch_creation"
CONF_KNOWN_CLIENTS = "known_clients"
CONF_MANAGED_CLIENTS = "managed_clients"
ENTITY_CREATION_ALL = "all"
ENTITY_CREATION_KNOWN_ONLY = "known_only"
ENTITY_CREATION_DISABLED = "disabled"
ENTITY_CREATION_MODES = [
    ENTITY_CREATION_ALL,
    ENTITY_CREATION_KNOWN_ONLY,
    ENTITY_CREATION_DISABLED,
]
DEFAULT_DEVICE_TRACKER_CREATION = ENTITY_CREATION_ALL
DEFAULT_WAN_ACCESS_SWITCH_CREATION = ENTITY_CREATION_ALL

UPLOAD_ICON = "mdi:upload-network"
DOWNLOAD_ICON = "mdi:download-network"
MISSED_ICON = "mdi:phone-alert"
RESTART_ICON = "mdi:restart-alert"
RING_ICON = "mdi:phone-classic"
GUESTWIFI_ICON = "mdi:wifi-lock-open"
DEVICE_WANACCESS_ICON = "mdi:wan"
RA_ICON = "mdi:remote-desktop"
DDNS_ICON = "mdi:dns"
PHONE_ICON = "mdi:card-account-phone-outline"
CLEARCALLS_ICON = "mdi:close-circle-multiple-outline"
