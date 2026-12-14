#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "aiohttp",
#     "aioice==0.13.0",
#     "aiortc==1.16.0",
#     "av==19.0.0",
#     "cryptography==50.0.2",
#     "paho-mqtt==2.1.0",
#     "pillow",
#     "pyopenssl==26.4.0",
# ]
# ///
"""Wake a battery-powered Tuya peephole camera and save or play its video.

    uv run camera_frames.py --play           # watch live in mpv or ffplay
    uv run camera_frames.py                  # save 10 frames
    uv run camera_frames.py -n 0 -s 30       # every frame for 30 seconds
    uv run camera_frames.py -n 5 -i 2        # 5 frames, 2 seconds apart

It asks for the Tuya Smart account, or reads TUYA_EMAIL and TUYA_PASSWORD.

From your own code (frames are av.VideoFrame: to_image(), to_ndarray(), ...):

    async with PeepholeCamera(email, password, region="eu") as camera:
        async for frame in camera.frames():
            image = frame.to_ndarray(format="bgr24")  # e.g. for OpenCV

How it works: log in to Tuya's web portal API, wake the camera over Tuya's
MQTT broker, then swap WebRTC offer and answer over the same broker. Video
comes through Tuya's cloud, so this needs internet access.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import getpass
import hashlib
import json
import os
import re
import secrets
import shutil
import string
import struct
import sys
import time
import zlib
from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path
from typing import Any

import aiohttp
import av
import paho.mqtt.client as mqtt
from aiortc import (
    RTCConfiguration,
    RTCIceServer,
    RTCPeerConnection,
    RTCRtpReceiver,
    RTCSessionDescription,
)
from aiortc.codecs import h264
from aiortc.jitterbuffer import JitterBuffer
from aiortc.mediastreams import MediaStreamError
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.serialization import load_der_public_key

REGIONS = {
    "eu": "protect-eu.ismartlife.me",
    "eu_east": "protect-we.ismartlife.me",
    "us": "protect-us.ismartlife.me",
    "us_east": "protect-ue.ismartlife.me",
    "cn": "protect.ismartlife.me",
    "in": "protect-in.ismartlife.me",
}
PEEPHOLE_CATEGORY = "ksdjml"
WAKE_TIMEOUT = 20  # seconds
ANSWER_TIMEOUT = 15
# Open a new stream when no packets come in for this long. Some streams opened
# just as the camera wakes never send any, and its Wi-Fi link can drop out.
SILENCE_TIMEOUT = 8
RELAY_SILENCE_TIMEOUT = 20  # streams start slower with relays
# Wait longer while packets do come in: after a lost one nothing can be decoded
# until the next keyframe, every ~13 s (the camera ignores requests for one).
NO_FRAME_TIMEOUT = 24
MAX_FAILED_STREAMS = 4  # in a row


class CameraError(Exception):
    """Something went wrong talking to Tuya or the camera."""


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


# --- HEVC support for aiortc ------------------------------------------------
# The camera announces H.264 but sends H.265/HEVC inside H.264's RTP format.
# aiortc rejects some of those packets and has no HEVC decoder; these two
# patches add both. Real H.264 streams are still decoded the usual way.

START_CODE = b"\x00\x00\x00\x01"
HEVC_VPS = START_CODE + b"\x40\x01"

_original_parse = h264.H264PayloadDescriptor.parse.__func__
_original_decode = h264.H264Decoder.decode


def _parse(cls: Any, data: bytes) -> Any:
    # NAL types 0, 30 and 31 are undefined in H.264 but used by HEVC
    if len(data) >= 2 and (data[0] & 0x1F) in (0, 30, 31):
        return cls(first_fragment=True), START_CODE + data
    return _original_parse(cls, data)


def _split_pictures(data: bytes) -> list[bytes]:
    """Split HEVC data into pictures: the camera's first burst has several
    under one timestamp."""
    pictures, current, has_slice = [], b"", False
    for nal in re.split(b"\x00?\x00\x00\x01", data):
        if len(nal) < 3:
            continue
        nal_type = (nal[0] >> 1) & 0x3F
        is_slice = nal_type < 32
        # parameter sets, AUD, prefix SEI, or the first slice of a picture
        starts_picture = nal_type in (32, 33, 34, 35, 39) or (
            is_slice and nal[2] & 0x80
        )
        if has_slice and starts_picture:
            pictures.append(current)
            current, has_slice = b"", False
        current += START_CODE + nal
        has_slice = has_slice or is_slice
    return [*pictures, current] if current else pictures


def _decode(self: Any, encoded: Any) -> list[Any]:
    if not getattr(self, "is_hevc", False):
        if HEVC_VPS not in encoded.data:
            return _original_decode(self, encoded)
        self.codec = av.CodecContext.create("hevc", "r")
        self.is_hevc = True
    frames = []
    for picture in _split_pictures(encoded.data):
        packet = av.Packet(picture)
        packet.pts = encoded.timestamp
        packet.time_base = h264.VIDEO_TIME_BASE
        # fails after a lost packet, until the next keyframe
        with contextlib.suppress(av.FFmpegError):
            frames += self.codec.decode(packet)
    return frames


h264.H264PayloadDescriptor.parse = classmethod(_parse)
h264.H264Decoder.decode = _decode


# --- Tuya web portal API ----------------------------------------------------


class TuyaApi:
    def __init__(self, session: aiohttp.ClientSession, region: str) -> None:
        self._session = session
        self._host = REGIONS[region]
        self._country = region.upper()

    async def post(self, path: str, data: dict[str, Any]) -> Any:
        try:
            async with self._session.post(
                f"https://{self._host}{path}",
                json=data,
                headers={"Origin": f"https://{self._host}"},
                timeout=aiohttp.ClientTimeout(total=15),
            ) as response:
                if response.status != 200:
                    raise CameraError(f"Tuya request {path}: HTTP {response.status}")
                body = await response.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise CameraError(f"Tuya request {path} failed: {type(err).__name__}") from None
        if not body.get("success"):
            raise CameraError(
                f"Tuya refused {path}: {body.get('errorCode')} {body.get('errorMsg')}"
            )
        return body["result"]

    async def login(self, email: str, password: str) -> str:
        """Log in and return the MQTT broker's host name."""
        for attempt in range(1, 4):
            try:
                token = await self.post(
                    "/api/login/token",
                    {"countryCode": self._country, "username": email, "isUid": False},
                )
                key = load_der_public_key(
                    base64.b64decode(token.get("pbKey") or token["publicKey"])
                )
                digest = hashlib.md5(password.encode()).hexdigest().encode()
                result = await self.post(
                    "/api/private/email/login",
                    {
                        "countryCode": self._country,
                        "email": email,
                        "passwd": key.encrypt(digest, padding.PKCS1v15()).hex(),
                        "token": token["token"],
                        "ifencrypt": 1,
                        "options": '{"group":1}',
                    },
                )
                return result["domain"]["mobileMqttsUrl"]
            except CameraError as err:
                # Tuya fails like this now and then; wrong passwords differ
                if "SYSTEM_ERROR" not in str(err) or attempt == 3:
                    raise
                await asyncio.sleep(attempt * 2)
        raise AssertionError("unreachable")

    async def devices(self) -> list[dict[str, Any]]:
        devices = {}
        for home in await self.post("/api/new/common/homeList", {}):
            rooms = await self.post(
                "/api/new/common/roomList", {"homeId": home["gid"]}
            )
            for room in rooms:
                for device in room.get("deviceList") or []:
                    devices[device["deviceId"]] = device
        return list(devices.values())


# --- The camera -------------------------------------------------------------


def _ice_servers(ices: list[dict[str, Any]]) -> list[RTCIceServer]:
    """Keep the servers aiortc can use (no IPv6), with a TURN transport set."""
    servers = []
    for ice in ices:
        urls = ice.get("urls") or []
        for url in [urls] if isinstance(urls, str) else urls:
            if "[" in url:
                continue
            if url.startswith("turn") and "transport=" not in url:
                url += "?transport=" + ("tcp" if url.startswith("turns") else "udp")
            servers.append(
                RTCIceServer(url, ice.get("username"), ice.get("credential"))
            )
    return servers


async def _video_packets(receiver: RTCRtpReceiver) -> int:
    stats = (await receiver.getStats()).values()
    return sum(s.packetsReceived for s in stats if s.type == "inbound-rtp")


class PeepholeCamera:
    """Async context manager; iterate over frames() to get the video."""

    def __init__(
        self, email: str, password: str, region: str = "eu", device_id: str | None = None
    ) -> None:
        self._email, self._password, self._region = email, password, region
        self.device_id = device_id
        self._awake = asyncio.Event()
        self._session_id = ""
        self._use_relays = False
        self._answer: asyncio.Future[dict[str, Any]] | None = None
        self._mqtt: mqtt.Client | None = None
        self._http: aiohttp.ClientSession | None = None

    async def __aenter__(self) -> PeepholeCamera:
        self._http = aiohttp.ClientSession()
        try:
            await self._connect()
        except BaseException:
            await self.__aexit__()
            raise
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._mqtt is not None:
            self._mqtt.disconnect()
            self._mqtt.loop_stop()
        if self._http is not None:
            await self._http.close()

    async def _connect(self) -> None:
        self._api = TuyaApi(self._http, self._region)
        log("Logging in to Tuya...")
        broker = await self._api.login(self._email, self._password)
        if self.device_id is None:
            self.device_id = await self._find_camera()

        credentials = await self._api.post("/api/jarvis/mqtt", {"devId": self.device_id})
        self._msid = credentials["msid"]
        name = f"web_{self._msid}"
        loop = asyncio.get_running_loop()
        connected: asyncio.Future[Any] = loop.create_future()

        def on_connect(client: Any, userdata: Any, flags: Any, reason: Any, props: Any) -> None:
            # also runs after a reconnect, which needs the subscriptions again
            client.subscribe(
                [(f"smart/decrypt/in/{self.device_id}", 1), (f"/av/u/{self._msid}", 1)]
            )
            loop.call_soon_threadsafe(
                lambda: connected.done() or connected.set_result(reason)
            )

        client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2, client_id=name, protocol=mqtt.MQTTv311
        )
        client.username_pw_set(name, credentials["password"])
        client.tls_set()
        client.on_connect = on_connect
        client.on_message = lambda c, u, m: loop.call_soon_threadsafe(
            self._on_message, m.payload
        )
        try:
            await asyncio.to_thread(client.connect, broker, 8883)
            self._mqtt = client
            client.loop_start()
            reason = await asyncio.wait_for(connected, 15)
        except (OSError, TimeoutError) as err:
            raise CameraError(f"Could not connect to Tuya's MQTT broker: {err!r}") from err
        if reason.is_failure:
            raise CameraError(f"Tuya's MQTT broker refused the login: {reason}")

    async def _find_camera(self) -> str:
        """Return the account's only peephole, or list what to pick from."""
        devices = await self._api.devices()
        peepholes = [d for d in devices if d.get("category") == PEEPHOLE_CATEGORY]
        if len(peepholes) == 1:
            log(f"Using {peepholes[0]['deviceName']}")
            return peepholes[0]["deviceId"]
        if not devices:
            raise CameraError("The account has no devices in this region (--region)")
        listing = "".join(f"\n  {d['deviceId']}  {d['deviceName']}" for d in devices)
        raise CameraError(f"Pick a camera with --device:{listing}")

    def _on_message(self, payload: bytes) -> None:
        try:
            message = json.loads(payload)
        except ValueError:
            return
        data = message.get("data") if isinstance(message, dict) else None
        if not isinstance(data, dict):
            return
        protocol = message.get("protocol")
        if protocol == 302:  # WebRTC signaling
            header = data.get("header", {})
            if (
                header.get("type") == "answer"
                and header.get("sessionid") == self._session_id
                and self._answer is not None
                and not self._answer.done()
            ):
                answer = data.get("msg")
                self._answer.set_result(
                    json.loads(answer) if isinstance(answer, str) else answer
                )
            return
        dps = data.get("dps") if isinstance(data.get("dps"), dict) else {}
        if (
            dps.get("149") is False  # "awake" data point
            or data.get("online") is False
            or data.get("lowPowerConnect") is True
        ):
            self._awake.clear()
        elif protocol in (4, 56) or data.get("lowPowerConnect") is False:
            self._awake.set()  # only an awake camera reports data points

    def _send(self, config: dict[str, Any], kind: str, body: dict[str, Any]) -> None:
        message = {
            "protocol": 302,
            "pv": "2.2",
            "t": int(time.time()),
            "data": {
                "header": {
                    "type": kind,
                    "from": self._msid,
                    "to": self.device_id,
                    "sub_dev_id": "",
                    "sessionid": self._session_id,
                    "moto_id": config["motoId"],
                    "tid": "",
                },
                "msg": {"mode": "webrtc", **body},
            },
        }
        self._mqtt.publish(
            f"/av/moto/{config['motoId']}/u/{self.device_id}",
            json.dumps(message, separators=(",", ":")),
            qos=1,
        )

    def _send_wake(self, local_key: str) -> None:
        packet = struct.pack(">I", zlib.crc32(local_key.encode()))
        self._mqtt.publish(f"m/w/{self.device_id}", packet, qos=1)

    async def wake(self, local_key: str) -> bool:
        """Send the wake packet every second until the camera reports in."""
        deadline = time.monotonic() + WAKE_TIMEOUT
        while True:
            self._send_wake(local_key)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._awake.wait(), 1)
            if self._awake.is_set():
                return True
            if time.monotonic() > deadline:
                return False

    async def _stream(self) -> AsyncIterator[av.VideoFrame]:
        """Wake the camera and yield frames until the video stalls or ends.

        Tuya's media server is normally reachable directly. Looking for STUN
        and TURN relays as well takes 5 s, so that is only for networks that
        turn out to need them.
        """
        config = await self._api.post("/api/jarvis/config", {"devId": self.device_id})
        ices = config.get("p2pConfig", {}).get("ices", [])
        log("Waking the camera...")
        if not await self.wake(config["localKey"]):
            log("The camera did not confirm it is awake; trying anyway")

        pc = RTCPeerConnection(
            RTCConfiguration(_ice_servers(ices) if self._use_relays else [])
        )
        alphabet = string.ascii_letters + string.digits
        self._session_id = "".join(secrets.choice(alphabet) for _ in range(6))
        self._answer = asyncio.get_running_loop().create_future()
        offered = False
        try:
            transceiver = pc.addTransceiver("video", direction="recvonly")
            # aiortc skips a lost packet only once its buffer is full, which
            # takes ~13 s with the default of 512 packets
            transceiver.receiver._RTCRtpReceiver__jitter_buffer = JitterBuffer(
                capacity=256, is_video=True
            )
            await pc.setLocalDescription(await pc.createOffer())
            self._send(
                config,
                "offer",
                {
                    # the camera accepts 8 KB at most, so drop what it ignores
                    "sdp": re.sub(r"\r\na=extmap[^\r\n]*", "", pc.localDescription.sdp),
                    "stream_type": 0,  # HD
                    "auth": config["auth"],
                    "datachannel_enable": False,
                    "token": ices,
                },
            )
            offered = True
            try:
                answer = await asyncio.wait_for(self._answer, ANSWER_TIMEOUT)
            except TimeoutError:
                log("The camera did not answer")
                return
            await pc.setRemoteDescription(RTCSessionDescription(answer["sdp"], "answer"))
            receiver = transceiver.receiver
            log("Waiting for video...")
            silence = RELAY_SILENCE_TIMEOUT if self._use_relays else SILENCE_TIMEOUT
            packets, last_packet = 0, time.monotonic()
            last_frame = last_packet
            while True:
                try:
                    frame = await asyncio.wait_for(receiver.track.recv(), 1)
                except TimeoutError:
                    now, count = time.monotonic(), await _video_packets(receiver)
                    if count != packets:
                        packets, last_packet = count, now
                    if (
                        now - last_packet > silence
                        or now - last_frame > NO_FRAME_TIMEOUT
                    ):
                        log("The video stopped")
                        break
                    continue
                except MediaStreamError:
                    log("The stream ended")
                    break
                yield frame
                last_frame = last_packet = time.monotonic()
            if pc.connectionState != "connected":
                self._use_relays = True  # for the next attempt
        finally:
            if offered:
                self._send(config, "disconnect", {})
            await pc.close()

    async def frames(self) -> AsyncIterator[av.VideoFrame]:
        """Yield decoded frames, opening a new stream whenever one stalls.

        Runs until you stop iterating. The camera stays awake meanwhile,
        which uses its battery.
        """
        failed = 0
        while failed < MAX_FAILED_STREAMS:
            failed += 1
            async with contextlib.aclosing(self._stream()) as stream:
                async for frame in stream:
                    failed = 0
                    yield frame
        raise CameraError(f"No video from the camera in {failed} attempts")


# --- Command line -----------------------------------------------------------


async def save_frames(camera: PeepholeCamera, args: argparse.Namespace) -> int:
    folder = args.out / datetime.now().strftime("%Y%m%d-%H%M%S")
    saved, start, last = 0, None, 0.0
    async with contextlib.aclosing(camera.frames()) as frames:
        try:
            # The time limit counts from the first frame
            async with asyncio.timeout(None) as limit:
                async for frame in frames:
                    now = time.monotonic()
                    if start is None:
                        start = now
                        folder.mkdir(parents=True, exist_ok=True)
                        log(f"Receiving {frame.width}x{frame.height} video")
                        if args.seconds:
                            limit.reschedule(
                                asyncio.get_running_loop().time() + args.seconds
                            )
                    if saved and now - last < args.interval:
                        continue
                    saved, last = saved + 1, now
                    path = folder / f"{saved:05d}.jpg"
                    await asyncio.to_thread(
                        lambda f=frame, p=path: f.to_image().save(p, quality=90)
                    )
                    print(path, flush=True)
                    if args.count and saved >= args.count:
                        break
        except TimeoutError:
            pass  # --seconds is over
    return saved


def player_command() -> list[str]:
    """Return the command of an installed player that shows frames from its
    standard input as soon as they arrive."""
    title = "Peephole camera"
    if mpv := shutil.which("mpv"):
        return [
            mpv, "--profile=low-latency", "--untimed", "--cache=no",
            "--msg-level=all=error", f"--title={title}", "-",
        ]  # fmt: skip
    if ffplay := shutil.which("ffplay"):
        return [
            ffplay, "-loglevel", "error", "-fflags", "nobuffer", "-framedrop",
            "-window_title", title, "-f", "yuv4mpegpipe", "-i", "-",
        ]  # fmt: skip
    raise CameraError("--play needs mpv or ffplay (part of FFmpeg)")


async def play(camera: PeepholeCamera, seconds: float | None) -> None:
    """Show the video in a player until its window is closed."""
    command = player_command()
    async with contextlib.aclosing(camera.frames()) as frames:
        first = await anext(frames)
        width, height = first.width, first.height
        log(f"Playing {width}x{height} video, close the window to stop")
        player = await asyncio.create_subprocess_exec(
            *command, stdin=asyncio.subprocess.PIPE
        )

        async def feed() -> None:
            # Uncompressed YUV4MPEG2. The camera sends ~8 frames a second; the
            # higher rate here keeps the player from falling behind.
            player.stdin.write(f"YUV4MPEG2 W{width} H{height} F30:1 Ip C420\n".encode())
            frame = first
            while True:
                picture = frame.to_ndarray(width=width, height=height, format="yuv420p")
                player.stdin.write(b"FRAME\n" + picture.tobytes())
                await player.stdin.drain()
                frame = await anext(frames)

        feeding = asyncio.create_task(feed())
        closed = asyncio.create_task(player.wait())
        try:
            await asyncio.wait(
                [feeding, closed], timeout=seconds, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            if feeding.done():
                error = feeding.exception()
            else:
                error = None
                feeding.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await feeding
            if player.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    player.terminate()
            await closed
        # Writing fails when the window was closed, which is how to stop
        if error is not None and not isinstance(error, ConnectionError):
            raise error


async def run(args: argparse.Namespace, email: str, password: str) -> None:
    async with PeepholeCamera(email, password, args.region, args.device) as camera:
        if args.play:
            await play(camera, args.seconds)
        else:
            log(f"Saved {await save_frames(camera, args)} frames")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Wake a Tuya peephole camera and save or play its video.",
        epilog="The account comes from TUYA_EMAIL and TUYA_PASSWORD, or is asked for.",
    )
    parser.add_argument("-p", "--play", action="store_true", help="watch live in mpv or ffplay instead of saving frames")
    parser.add_argument("-n", "--count", type=int, default=10, help="frames to save, 0 for no limit (default: 10)")
    parser.add_argument("-s", "--seconds", type=float, help="stop this long after the first frame")
    parser.add_argument("-i", "--interval", type=float, default=0, help="least seconds between saved frames (default: 0, every frame)")
    parser.add_argument("-o", "--out", type=Path, default=Path("camera_frames"), help="output folder (default: ./camera_frames)")
    parser.add_argument("-r", "--region", choices=REGIONS, default="eu", help="Tuya region (default: eu)")
    parser.add_argument("-d", "--device", help="device ID (default: the account's only peephole)")
    args = parser.parse_args()

    try:
        if args.play:
            player_command()  # fail before logging in if there is no player
        email = os.environ.get("TUYA_EMAIL") or input("Tuya email: ")
        password = os.environ.get("TUYA_PASSWORD") or getpass.getpass("Tuya password: ")
        asyncio.run(run(args, email, password))
    except CameraError as err:
        log(f"Error: {err}")
        return 1
    except (KeyboardInterrupt, EOFError):
        log("Stopped")
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
