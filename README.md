# Tuya Peephole Camera

Custom Home Assistant integration for battery-powered Wi-Fi peephole cameras based on Tuya Smart platform.

## Features

- **Live Video** — watch the camera in any browser; opening the view wakes it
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

The camera sleeps most of the time to save battery. Opening the live view wakes it, so the first picture takes a few seconds or more; until then the view says "Waking camera...". Still pictures, such as the ones a dashboard card refreshes every 10 seconds, never wake it: they show the last snapshot. All viewers share one connection, which closes 5 seconds after the last one leaves. To start sooner after motion, see [Options](#options).

- **Every 2 minutes** the camera goes to sleep by itself, even while you watch. It is woken again for as long as the view is open; the picture stands still for about 10 to 20 seconds meanwhile.
- **Battery:** the camera stays in use for as long as the view is open. A card with `camera_view: live` wakes it whenever its dashboard is open, so avoid that on a wall tablet. The default card only wakes it when you click it.
- **Wi-Fi:** the picture is only as smooth as the camera's connection. On a good link expect about 7 pictures per second. On a weak link expect a wait of up to a minute, a few pictures per second or fewer, and pauses.
- **Freezes:** after a lost packet the picture can stand still for up to about 13 seconds, until the camera sends its next full picture.
- The video is MJPEG, so `camera.record` and casting are not supported.

## Technical Details

- Uses **Tuya Smart App API** (`protect-eu.ismartlife.me`) — no IoT Platform quota limits
- **MQTT** for real-time events, camera wake and WebRTC signaling (push-only, no polling)
- **aiortc** for the server-side WebRTC session behind snapshots and live video. Browsers cannot play the camera's video directly (H.265 labelled as H.264), so Home Assistant decodes it and serves MJPEG
- **paho-mqtt 2.1** with AsyncioHelper pattern for HA event loop integration

## Requirements

- Home Assistant 2024.1+
- Tuya Smart / Smart Life account with a peephole camera
- Camera device ID and local key

## License

MIT
