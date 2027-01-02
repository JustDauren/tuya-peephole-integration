"""Constants for the Tuya Peephole Camera integration."""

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

# Options
CONF_STREAM_ON_MOTION = "stream_on_motion"
CONF_STANDBY_STREAM = "standby_stream"
CONF_PREROLL_SECONDS = "preroll_seconds"
# How the video is asked for: over the video track, through the camera's
# media data channel, or whichever of the two delivers ("auto"). The
# track is the default: the data channel has not been seen working on a
# peephole yet.
CONF_VIDEO_TRANSPORT = "video_transport"
VIDEO_TRANSPORTS = ("track", "auto", "data_channel")
DEFAULT_VIDEO_TRANSPORT = VIDEO_TRANSPORTS[0]
DEFAULT_PREROLL_SECONDS = 15
# The MQTT broker's certificate is verified. Some Tuya brokers (m2.* hosts)
# present a self-signed one; for those the owner can turn verification off.
CONF_UNVERIFIED_MQTT = "allow_unverified_mqtt"

# Clip recording
SERVICE_RECORD_CLIP = "record_clip"
EVENT_RECORDING_SAVED = f"{DOMAIN}_recording_saved"
EVENT_RECORDING_FAILED = f"{DOMAIN}_recording_failed"

# API settings
API_TIMEOUT = 15  # seconds per HTTP request
TOKEN_REFRESH_HOURS = 6  # proactive refresh before expiry
MQTT_WEBRTC_CACHE_TTL = 300  # 5-minute cache for MQTT/WebRTC config
# WebRTC config fetched when the camera wakes is used for the next stream only
# within this many seconds, because its auth token expires
WEBRTC_PREFETCH_MAX_AGE = 60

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
# An offer goes out this long after the first wake packet, whether or not
# the camera has confirmed it: the wake schedule continues alongside. A
# peephole whose Wi-Fi module stays online answers at once and starts its
# camera on the offer (first picture ~5 s later), and often confirms nothing.
WAKE_HEAD_START = 1
MOTION_CLEAR_TIMEOUT = 30  # seconds before motion auto-clears

# WebRTC signaling settings
WEBRTC_SESSION_TIMEOUT = 30  # seconds to wait for SDP answer from camera
WEBRTC_PUBLISH_TOPIC_TEMPLATE = "/av/moto/{moto_id}/u/{device_id}"
WEBRTC_SUBSCRIBE_TOPIC_TEMPLATE = "/av/u/{msid}"
WEBRTC_STREAM_TYPE_HD = 0

# Snapshot settings
SNAPSHOT_ATTEMPTS = 3  # streams to try before giving up
# Open a new stream when no video packets come in for this long. A stream
# opened just as the camera wakes sometimes never sends any. Video takes
# longer to start when relays are in use.
SNAPSHOT_SILENCE_TIMEOUT = 8
SNAPSHOT_RELAY_SILENCE_TIMEOUT = 20
# Wait longer while packets do come in: after a lost one nothing can be
# decoded until the next keyframe, every ~13 s (the camera ignores PLIs).
SNAPSHOT_NO_FRAME_TIMEOUT = 24
SNAPSHOT_STALL_TIMEOUT = 1.0  # seconds without a new frame: take the last one
SNAPSHOT_SKIP_FRAMES = 5  # decoded frames to skip while the stream settles

# Live view settings
LIVE_ATTEMPTS = 3  # streams in a row without video before giving up
LIVE_IDLE_TIMEOUT = 5  # seconds to stay connected after the last viewer left
# Reconnect when video that has begun sends no packets for this long. Over
# a day of sessions (on the battery, ordinary Wi-Fi) the longest time
# between two pictures of a session that went on was under 3 s; every
# longer silence was the end of the session.
LIVE_SILENCE_TIMEOUT = 8
# A stream that has sent nothing yet gets longer: on weak Wi-Fi video
# takes ~7 s to start.
LIVE_START_SILENCE_TIMEOUT = 15
# Give up sooner on the first stream if it never sends any packets, which
# happens when it is opened just as the camera wakes. Only on the first:
# later ones wait longer in case the link is just slow.
LIVE_FIRST_SILENCE_TIMEOUT = 8
# Reconnect sooner if the camera also seems to have fallen asleep, which it
# does ~2 minutes after each wake, even while streaming. Not at once: a link
# change reported by Tuya only suggests that it sleeps.
LIVE_ASLEEP_SILENCE_TIMEOUT = 3
# A battery peephole ends every session after the same time (about six
# minutes of video) by no longer sending, without a word. Two sessions in
# a row that went silent at the same age, after at least LIVE_LIMIT_MIN
# seconds of video, set the limit; silence within LIVE_LIMIT_WINDOW of that
# age is then taken for the end after LIVE_LIMIT_SILENCE_TIMEOUT. Pauses at
# any other age are waited out as before. One session that ends at another
# age changes nothing; two in a row set a new limit.
LIVE_LIMIT_MIN = 60
LIVE_LIMIT_WINDOW = 10
LIVE_LIMIT_SILENCE_TIMEOUT = 3
# How long a stream opened on motion waits for a viewer (optional feature)
MOTION_STREAM_DURATION = 60  # seconds
