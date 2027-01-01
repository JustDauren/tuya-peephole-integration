"""Constants for the Tuya Peephole Camera integration."""

from pathlib import Path
from typing import Any

DOMAIN = "tuya_peephole"

# Config entry keys
CONF_EMAIL = "email"
CONF_PASSWORD = "password"
CONF_DEVICE_ID = "device_id"
CONF_REGION = "region"

# Region-to-host mapping for Tuya Smart App API
REGIONS: dict[str, str] = {
    "eu": "protect-eu.ismartlife.me",
    "eu_east": "protect-we.ismartlife.me",
    "us": "protect-us.ismartlife.me",
    "us_east": "protect-ue.ismartlife.me",
    "cn": "protect.ismartlife.me",
    "in": "protect-in.ismartlife.me",
}

# Friendly names for region selector in config flow
REGION_NAMES: dict[str, str] = {
    "eu": "Europe / CIS / Kazakhstan",
    "eu_east": "Europe (East)",
    "us": "Americas (West)",
    "us_east": "Americas (East)",
    "cn": "China",
    "in": "India",
}

# API settings
API_TIMEOUT = 15  # seconds per HTTP request
TOKEN_REFRESH_HOURS = 6  # proactive refresh before expiry
MQTT_WEBRTC_CACHE_TTL = 300  # 5-minute cache for MQTT/WebRTC config

# MQTT settings
CONF_LOCAL_KEY = "local_key"
MQTT_PORT = 8883
MQTT_KEEPALIVE = 60
MQTT_CONNECT_TIMEOUT = 15  # seconds
MQTT_RECONNECT_MIN_DELAY = 5  # seconds before the first reconnect attempt
MQTT_RECONNECT_MAX_DELAY = 300  # cap for the exponential reconnect backoff
WAKE_TIMEOUT = 20  # seconds to wait for wireless_awake
WAKE_COOLDOWN = 5  # seconds between wake requests
# The official app resends the wake packet every second until the camera
# wakes, unless the cloud supplies its own schedule (p2pConfig.wakeScheduleMs)
WAKE_RESEND_INTERVAL = 1  # seconds
DOORBELL_RING_TIMEOUT = 25  # seconds a ring lasts (app default); older rings are ignored
EVENT_DOORBELL = "tuya_peephole_doorbell"  # HA event fired on each ring
MOTION_CLEAR_TIMEOUT = 30  # seconds before motion auto-clears

# WebRTC signaling settings
WEBRTC_SESSION_TIMEOUT = 30  # seconds to wait for SDP answer from camera
WEBRTC_PUBLISH_TOPIC_TEMPLATE = "/av/moto/{moto_id}/u/{device_id}"
WEBRTC_SUBSCRIBE_TOPIC_TEMPLATE = "/av/u/{msid}"
WEBRTC_STREAM_TYPE_HD = 0
WEBRTC_STREAM_TYPE_SD = 1

# Event history settings
EVENT_HISTORY_CACHE_TTL = 300  # 5-minute cache for event history
EVENT_HISTORY_LIMIT = 20  # Number of recent events to fetch

# Snapshot settings
# Seconds to wait for a picture, per stream. Every new stream opens with a
# keyframe, while a running one sends the next only ~12 s later, so when the
# opening keyframe is damaged a new stream is the quicker way to a picture.
# The last attempt waits long enough for that next keyframe.
SNAPSHOT_ATTEMPT_TIMEOUTS = (5, 5, 15)
SNAPSHOT_STALL_TIMEOUT = 1.0  # seconds without a new frame: take the last one
SNAPSHOT_SKIP_FRAMES = 5  # decoded frames to skip while the stream settles

# Recording settings
RECORDING_DURATION = 60  # seconds per motion-triggered clip
RETENTION_DAYS = 7  # default days to keep recordings
MIN_FREE_SPACE_MB = 100  # skip recording if free disk < 100MB
RECORDING_WATCHDOG_MULTIPLIER = 2  # kill stale sessions after 2x duration
CONTINUOUS_RECONNECT_MIN = 5  # seconds, initial backoff for continuous mode reconnect
CONTINUOUS_RECONNECT_MAX = 120  # seconds, max backoff
CHARGING_STABLE_MINUTES = 5  # battery=100 sustained this long implies charging
RECORDING_STORAGE_SUBDIR = "tuya_peephole"  # under the local media directory

# Options
CONF_CONTINUOUS_RECORDING = "continuous_recording"  # off by default

# Fired on the HA bus when a clip has been finalized, or when a
# requested clip will not appear
EVENT_RECORDING_SAVED = "tuya_peephole_recording_saved"
EVENT_RECORDING_FAILED = "tuya_peephole_recording_failed"

# Service that records one clip on request
SERVICE_RECORD = "record"

# Starting a recording. Each attempt opens a fresh stream and gives the
# camera (seconds to answer the offer, seconds to deliver a picture).
# A camera that was asleep answers once it is up, which can take longer
# than its wake confirmation; a stream whose opening keyframe lost
# packets shows nothing until the next keyframe ~12 s later, so a new
# stream is the quicker way to a clean picture. The last attempt waits
# long enough for that next keyframe.
RECORDING_START_ATTEMPTS = ((12, 6), (12, 6), (30, 15))
# Seconds to watch a new stream for lost packets after its first picture.
# aiortc gives a lost packet one second to be resent before it gives up,
# so this catches packets lost in about the first second.
RECORDING_SETTLE_TIME = 2.0


def recordings_location(hass: Any) -> tuple[str | None, Path]:
    """Return the media directory id and the directory of all recordings.

    Recordings go under one of Home Assistant's media directories
    ("local", which is /media on Home Assistant OS, or else the first
    one configured), not under the configuration directory: they are
    large, and everything in /config ends up in its backups. The id is
    None if Home Assistant has no media directory at all; recordings
    then cannot be played from the media browser.
    """
    media_dirs = getattr(hass.config, "media_dirs", None)
    if isinstance(media_dirs, dict) and media_dirs:
        dir_id = "local" if "local" in media_dirs else next(iter(media_dirs))
        return dir_id, Path(media_dirs[dir_id]) / RECORDING_STORAGE_SUBDIR
    return None, Path(hass.config.path("media")) / RECORDING_STORAGE_SUBDIR


def recordings_root(hass: Any) -> Path:
    """Return the directory that holds all recordings."""
    return recordings_location(hass)[1]
