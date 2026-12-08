"""Constants for the Aqara U200 integration."""

DOMAIN = "aqara_u200"

# The library only needs account + password (it bakes appid/appkey and
# generates phone_id/client_id), so those are no longer collected or stored.
CONF_ACCOUNT = "account"
CONF_DEVICE_ID = "device_id"
CONF_REGION = "region"
# Aqara's private login distinguishes the cloud area (EU/US/...) from the
# account's actual country/district. Keep ES as the legacy fallback for entries
# created before this field existed; new config flows persist the real country.
CONF_DISTRICT = "district"
DEFAULT_DISTRICT = "ES"

# Opt-in: keep a persistent BLE session listening for real-time state (ff62),
# including external changes (Matter/key/keypad). Costs extra lock battery.
CONF_REALTIME_STATE = "realtime_state"
DEFAULT_REALTIME_STATE = False

# Opt-in: offline (cloud-cut) BLE session. When on, the LTMK is fetched from the
# cloud ONCE at startup (aqara_ble.CloudAuthManager.fetch_ltmk) and kept only in
# memory; BLE operations then derive their session locally and no longer make a
# per-operation cloud call. The master key is never persisted to disk — after a
# restart it is fetched again once. Falls back to the cloud path if the fetch
# fails, so enabling it can never break control.
CONF_OFFLINE_MODE = "offline_mode"
DEFAULT_OFFLINE_MODE = False

# The 32-byte account LTMK as hex. When present in entry data the integration
# derives BLE control sessions locally (cloud-cut). Supplied directly in the
# "local" setup path (no cloud account at all) or fetched once by the
# "cloud-cutter" path. Stored in HA's config store like any other credential;
# never logged. See docs (aqara_ble.offline_login / cloud_get_ltmk).
CONF_LTMK = "ltmk"
#: Setup mode chosen in the config-flow menu (informational; the entry's actual
#: mode is inferred from which of CONF_ACCOUNT / CONF_LTMK are present).
CONF_SETUP_MODE = "setup_mode"
SETUP_MODE_CLOUD = "cloud"
SETUP_MODE_LOCAL = "local"
SETUP_MODE_CLOUD_CUTTER = "cloud_cutter"
#: Background BLE poll interval, in hours. 0 = OFF (on-demand only, via the
#: Refresh button / real-time listener / operations). Configurable so a
#: battery-conscious user leaves it off and others can refresh periodically.
CONF_POLL_HOURS = "poll_hours"
DEFAULT_POLL_HOURS = 0
MAX_POLL_HOURS = 168
#: Real-time mode: hold ONE low-power session open this long, then reconnect
#: (an actuation preempts it instantly, so it is not a latency bound). Short gap
#: between reconnects to yield the connection.
REALTIME_SESSION_SECONDS = 3600.0
REALTIME_GAP_SECONDS = 2.0

#: Battery is read over BLE (GET_BATTERY_INFO 0xde). A BLE read is costly and the
#: charge moves slowly, so poll it infrequently: once shortly after startup, then
#: every few hours.
BATTERY_POLL_SECONDS = 6 * 3600.0
BATTERY_INITIAL_DELAY_SECONDS = 30.0
#: Until every value (battery + settings) has been read at least once, retry on
#: this short interval instead of waiting the full poll period.
BATTERY_RETRY_SECONDS = 300.0
#: One value is read per poll cycle (rotating), because HA's Bluetooth proxy only
#: reliably serves one connect+read per burst to this lock. While any value is
#: still unread, rotate fast; once all have landed, rotate slowly (each of the ~5
#: values then refreshes about every 5x this).
ROTATION_FILL_SECONDS = 45.0
ROTATION_POLL_SECONDS = 3600.0
#: Gap between the reads of a single on-demand Refresh. Native BT is fine at ~8s,
#: but a shared ESP32/ESPHome proxy needs longer to recover between connections,
#: so space them generously (the button runs in the background).
REFRESH_GAP_SECONDS = 30.0
#: The U200 rejects an immediate reconnect (~5 s). Space every BLE read in a poll
#: cycle (state, battery, and each setting) by this much so back-to-back reads
#: don't fail on the reconnect rejection.
BLE_READ_GAP_SECONDS = 8.0
#: HA's Bluetooth proxy occasionally drops the lock's notify response (the read
#: times out and returns None). Retry each read up to this many times.
BLE_READ_ATTEMPTS = 3

#: Language voice-pack change (feature 002-language-ota). Changing the spoken
#: language is a cloud voice-pack OTA the lock gates behind a physical keypad
#: press within a short window after it starts. That press is EXTERNAL (a
#: fingerbot, a person) — the library cannot make it — so the coordinator fires
#: this event on the HA bus when the OTA begins; a fingerbot automation (see the
#: bundled blueprint) presses the keypad during the window.
EVENT_KEYPAD_PRESS_REQUIRED = f"{DOMAIN}_keypad_press_required"
#: How long the lock holds the OTA manifest open waiting for the keypad press
#: (matches aqara_ble's default ``manifest_wait_s``). Shown in the notification.
LANGUAGE_PRESENCE_WINDOW_SECONDS = 90
#: Credential/front-panel ops (add/delete/table read + front-panel settings) need
#: the keypad AWAKE at send time (confirmed live 2026-09-07: a delete sent asleep
#: no-op'd; awake it landed). Unlike the language OTA — where the press must land
#: mid-transfer — these just need the panel awake when the frame goes out, so a
#: shorter wake window is enough. The coordinator polls ``read_front_connection``
#: this often, up to the window, after asking (event + fingerbot + notification).
DATA_PRESENCE_WINDOW_SECONDS = 30
PRESENCE_POLL_SECONDS = 3.0
#: Optional: the ``switch`` entity that presses the keypad (a fingerbot). When set,
#: the coordinator turns it on directly to wake the panel for a presence-gated op,
#: in addition to firing ``EVENT_KEYPAD_PRESS_REQUIRED`` (for the bundled
#: blueprint). Unset → rely on the blueprint / a manual touch.
CONF_KEYPAD_WAKE_SWITCH = "keypad_wake_switch"
DEFAULT_KEYPAD_WAKE_SWITCH = ""

#: Fingerprint/NFC enrolment (experimental). The enrol is interactive/physical:
#: the front-panel sensor must be awake and the person presents the finger (several
#: times) or taps the card. The coordinator fires this event on the HA bus for each
#: decoded report (progress presses, then success/failed/timeout) so a card/
#: automation can show "present finger N" and the completion.
EVENT_ENROL_PROGRESS = f"{DOMAIN}_enrol_progress"
#: Credential kinds the enrol service accepts (map to aqara_ble SOURCE_TYPES).
ENROL_KINDS = ("finger", "nfc", "finger_admin", "nfc_admin")
#: Overall enrol timeout (seconds) — a fingerprint takes several presses.
ENROL_TIMEOUT_SECONDS = 90
#: Languages exposed as select options. Lowercase, matching the read side
#: (``aqara_ble.decode_language`` returns e.g. 'es'); passed to the library's
#: ``change_language`` as-is (its ``select_voice_pack`` matches the pack file's
#: ``_ES_`` code case-insensitively). Only 'es' is confirmed on the read side
#: today; the others still change correctly, they just read back as unknown.
LANGUAGE_OPTIONS = ("es", "en", "fr", "de", "it", "pt")

DEFAULT_REGION = "EU"
SUPPORTED_REGIONS = ("EU", "US", "CN")
US_APP_SERVER = "https://aiot-rpc-usa.aqara.com/app/v1.0/lumi"

CONF_MODEL = "model"
MODEL_U200 = "U200"
MODEL_U50 = "U50"


def entry_model(entry: object) -> str:
    """Return the configured lock model for ``entry``, defaulting to U200."""
    data = getattr(entry, "data", None)
    if isinstance(data, dict) or hasattr(data, "get"):
        model = data.get(CONF_MODEL)
        if isinstance(model, str) and model:
            return model
    return MODEL_U200

AUTH_SERVICE_UUID = "0000fcb9-0000-1000-8000-00805f9b34fb"
U50_AUTH_SERVICE_UUID = "0000ffa0-0000-1000-8000-00805f9b34fb"
U50_AUTH_WRITE_UUID = "0000ffb1-0000-1000-8000-00805f9b34fb"
U50_AUTH_NOTIFY_UUID = "0000ffb2-0000-1000-8000-00805f9b34fb"
LUMI_MANUFACTURER_ID = 0x4D4C
U50_BLE_NAME = "DA1L"

FRONTEND_URL_PATH = "/aqara_u200_frontend"
FRONTEND_MODULE_URL = f"{FRONTEND_URL_PATH}/aqara-u200-card.js"
