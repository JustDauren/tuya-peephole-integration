# Tuya Peephole Camera

Custom Home Assistant integration for battery-powered Wi-Fi peephole cameras based on Tuya Smart platform.

## Features

- **Live Video** — watch the camera in any browser; opening the view wakes it
- **Pre-roll clips** — save video from before and after an automation trigger
- **Motion Detection** — Real-time motion alerts via MQTT push (no polling)
- **Snapshot** — On-demand image: a button wakes the camera, grabs one frame from its WebRTC stream and shows it in an `image` entity (no automatic captures, to save battery)
- **Battery level** — as last reported by the camera
- **Re-auth** — Update credentials without removing the integration

Motion recording, the recordings browser, the doorbell event and the signal sensor were removed in 0.5.0. That version lives on in the [`video`](../../tree/video) branch.

## Why This Integration?

- **go2rtc cannot authenticate** with Tuya Smart API for certain regions (Kazakhstan bug)
- **Tuya IoT Platform API quota exhausted** — this uses the consumer Smart App API (no limits)
- **Battery camera support** — proper wake/sleep lifecycle management

## Installation

### HACS (Recommended)

1. Open HACS in Home Assistant
2. Click **Integrations** > **3 dots menu** > **Custom repositories**
3. Add `https://github.com/daurentakibaev/tuya-peephole-integration` as **Integration**
4. Install **Tuya Peephole Camera**
5. Restart Home Assistant

### Manual

Copy `custom_components/tuya_peephole/` to your HA `config/custom_components/` directory.

## Configuration

1. Go to **Settings** > **Devices & Services** > **Add Integration**
2. Search for **Tuya Peephole Camera**
3. Enter:
   - **Email** — your Tuya Smart / Smart Life app email
   - **Password** — your app password
   - **Device ID** — camera device ID (from Tuya app or API)
   - **Local Key** — device local key (from Tuya API)
   - **Region** — your Tuya region (EU, US, CN, IN, etc.)

### Options

**Settings** > **Devices & Services** > **Tuya Peephole Camera** > **Configure**:

- **Open the video stream on motion** (off by default) — when the camera detects motion it is already awake, so the integration connects right away and keeps the stream open for up to a minute. Live view and snapshots taken in that time start sooner. Uses more battery on every motion event.
- **Keep the stream open continuously** (`standby_stream`, off by default) — use continuous power. The integration wakes and reconnects the camera even without viewers. After repeated failures, retries back off from 5 seconds to 30 minutes (5 minutes while a viewer or a clip is waiting); a wake or motion report from the camera ends the wait. Standby keeps only encoded video. Opening a viewer or taking a snapshot starts decoding at the next key frame. Some battery cameras end every session after a fixed time (one peephole: about six minutes of video) by no longer sending. The integration waits out such stops like any other pause until two sessions in a row have stopped at about the same point; from then on it reconnects after 3 seconds when a session stops there; expect a gap of several seconds in the video each time while the camera starts again.
- **Pre-roll buffer** (`preroll_seconds`, default 15, range 0–60) — retain recent encoded video while connected. Zero disables history. The buffer keeps the complete group of pictures spanning the cutoff, up to 48 MiB or 8,192 pictures. It survives a reconnect: a clip requested during the gap still gets the seconds before it, and video older than the buffer length is left out.
- **How to ask the camera for video** (`video_transport`, default `track`) — Tuya cameras send video either on the WebRTC video track or, as many H.265 models do, inside a media data channel. `track` and `data_channel` use only that one. `auto` starts with the video track, tries the data channel after two calls in a row without pictures and stays with the one that delivers. The data channel has not been confirmed on a peephole yet, so it is not used unless chosen here.
- **Accept an unverified MQTT broker certificate** (`allow_unverified_mqtt`, off by default) — the connection to Tuya's MQTT broker carries the account's MQTT login, the wake packet and the WebRTC signaling, so since 0.7.4 the broker's certificate and name are verified and no connection is made if they do not check out. Some Tuya brokers (hosts named `m2.*`) present a self-signed certificate; with one of those the integration does not start after the update and the log says once that the certificate could not be verified. Turn this option on only then: it restores the previous behaviour, in which the connection can be intercepted. There is no automatic fallback, because whoever intercepts the connection would show exactly such a certificate. The option is applied on reload: a running integration reloads itself when it changes, and one that failed to start picks it up at its next retry (or reload it yourself).

### Record a clip from an automation

Enable standby to capture the seconds before an external sensor fires. Use this action in the sensor's automation. Choose an absolute path in a directory Home Assistant allows, for example an allowed media directory. With multiple entries, select the camera in the action editor or include its `config_entry_id` in `data`.

```yaml
action: tuya_peephole.record_clip
data:
  filename: "/media/peephole/{{ now().strftime('%Y%m%d-%H%M%S-%f') }}.mp4"
  duration: 20
  lookback: 10
```

The action returns immediately. `lookback` (0–60 seconds, default 10) starts at the key frame at or before the requested time, or the earliest one available. Actual history can be longer by part of a group of pictures. `duration` (1–300 seconds, default 20) runs from the call. Without recent usable history the camera gets 60 seconds to deliver a complete key frame, then the duration starts. Another trigger during recording extends the same file, up to 300 seconds **including** history. A trigger that comes when the file can take no more (it has reached 300 seconds, is already being saved, or has waited its 60 seconds for a key frame in vain) starts a new recording under the name given with it.

Clips are video-only MP4s. The camera's PCMU audio would require transcoding for browser playback. A reconnect can freeze the picture until a key frame with matching video parameters arrives. The integration creates missing folders and publishes the finished file without overwriting anything. The destination filesystem must support hard links.

Listen for `tuya_peephole_recording_saved` with `path`, `duration` (the length of the video in the file, history included; shorter than asked for when the video stopped early), actual `lookback`, `size` in bytes, `cold`, `delay` (seconds to the first recorded picture on a cold start, zero otherwise) and `pictures_after_call` (zero when the clip holds only the seconds before the call: with standby, the camera stopped sending right then). Background failures fire `tuya_peephole_recording_failed` with `path` and `reason`; a clip that holds less than a second of moving video (lone pictures seconds apart do not add up) and went a second or more without a picture counts as one and leaves no file. The camera attributes `standby_stream`, `video_arriving`, `last_video_packet` (UTC), `reconnects` and `last_session_seconds` show stream health. `last_result` says how the last connection ended (`video`, `camera_busy`, `camera_hung_up`, `no_answer`, `answered_not_connected`, `connected_without_packets`, `packets_without_keyframe`, `not_started`), `video_transport` which way last delivered video, `camera_declares` the codec and size of each stream as the camera describes itself to the cloud, and `keyframe_interval` the seconds between key frames.

### Diagnostics

Every connection to the camera writes one line at the normal log level, for example `Live view session: wake confirmed in 1.2 s; camera declares main hevc 1920x1080; offer 2.6 kB; answer in 0.8 s (video H264 sendonly; candidates: 1 host, 1 srflx); connected in 1.3 s (host/host); 412 video packets, sender reports yes; 350 kB in 420 datagrams received in all, 412 of them RTP; first packet after 1.9 s, ...; lasted 64.0 s`. It holds timings, counts and fixed words only: no addresses, identifiers or keys. Debug logging is not needed to tell apart a camera that did not answer, one that refused the call (`camera hung up (reason 93, busy)`: it was called too soon after the previous call, and the integration waits 40 seconds or more), one that connected and stayed silent, and one that sent something the receiver did not accept (`packets not accepted (payload type ...)`). A snapshot's line also says when its first picture was decoded. Ending a connection never makes Home Assistant wait for the video decoder; if it still takes a second or more, a second line says where the time went, for example `Snapshot session: closing took 1.4 s (before the connection 0.0 s; decoder 1.3 s, 40 pictures were waiting for it; connection 1.4 s in all)`.

## Entities

| Entity | Type | Description |
|--------|------|-------------|
| `camera.tuya_peephole_camera` | Camera | Live video; wakes the camera when opened |
| `binary_sensor.tuya_peephole_motion` | Binary Sensor | Motion detection |
| `button.tuya_peephole_snapshot` | Button | Wake the camera and grab one frame from the stream into the snapshot image |
| `image.tuya_peephole_snapshot` | Image | Last snapshot; its state is the capture time |
| `sensor.tuya_peephole_battery` | Sensor | Battery level; only updates while the camera is awake |

Upgrading from an earlier version removes the entities this version no longer provides (doorbell, signal strength, camera awake, wake button) from the entity registry.

### Live video

The camera sleeps most of the time to save battery. Opening the live view wakes it, so the first picture takes a few seconds or more; until then the view says "Waking camera...". Still pictures, such as the ones a dashboard card refreshes every 10 seconds, never wake it: they show the last snapshot. All viewers share one connection, which normally closes 5 seconds after the last one leaves. Standby and active recordings keep it open. To start sooner after motion, see [Options](#options).

- **Every 2 minutes** the camera goes to sleep by itself, even while you watch. It is woken again for as long as the view is open; the picture stands still for about 10 to 20 seconds meanwhile.
- **Battery:** the camera stays in use for as long as the view is open. A card with `camera_view: live` wakes it whenever its dashboard is open, so avoid that on a wall tablet. The default card only wakes it when you click it.
- **Wi-Fi:** the picture is only as smooth as the camera's connection. On a good link expect about 7 pictures per second. On a weak link expect a wait of up to a minute, a few pictures per second or fewer, and pauses.
- **Freezes:** after a lost packet the picture can stand still for up to about 13 seconds, until the camera sends its next full picture.
- The video is MJPEG, so `camera.record` and casting are not supported.

## Technical Details

- Uses **Tuya Smart App API** (`protect-eu.ismartlife.me`) — no IoT Platform quota limits
- **MQTT** for real-time events, camera wake and WebRTC signaling (push-only, no polling, over TLS with the broker's certificate verified by default)
- **aiortc** for the server-side WebRTC session behind snapshots and live video. Browsers cannot play the camera's video directly (H.265 labelled as H.264), so Home Assistant decodes it and serves MJPEG
- **paho-mqtt 2.1** with AsyncioHelper pattern for HA event loop integration

## Requirements

- Home Assistant 2024.1+
- Tuya Smart / Smart Life account with a peephole camera
- Camera device ID and local key

## License

MIT
