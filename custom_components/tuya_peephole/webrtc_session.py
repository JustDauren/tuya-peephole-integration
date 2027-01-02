"""Server-side aiortc WebRTC session to the camera.

Creates an RTCPeerConnection inside Home Assistant, negotiates SDP
offer/answer via MQTT protocol 302, and hands the received video track to a
subclass. Used by snapshots (one decoded frame) and the live view.
"""

from __future__ import annotations

import asyncio
import json
import logging
import queue
import re
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .const import (
    WEBRTC_PUBLISH_TOPIC_TEMPLATE,
    WEBRTC_SESSION_TIMEOUT,
    WEBRTC_STREAM_TYPE_HD,
    WEBRTC_SUBSCRIBE_TOPIC_TEMPLATE,
)
from .webrtc_signaling import (
    build_disconnect_payload,
    build_offer_payload,
    build_protocol_302_message,
    generate_session_id,
    parse_protocol_302_message,
    strip_sdp_extmap,
)

if TYPE_CHECKING:
    from .coordinator import TuyaPeepholeCoordinator

# aiortc is an optional dependency -- may not be installed in all environments
try:
    from aiortc import (
        RTCConfiguration,
        RTCIceServer,
        RTCPeerConnection,
        RTCSessionDescription,
    )

    AIORTC_AVAILABLE = True
except ImportError:
    AIORTC_AVAILABLE = False

_LOGGER = logging.getLogger(__name__)

# The camera streams H.265/HEVC but announces it as H.264 (payload type 99)
# and packs it with H.264's RTP packetization: HEVC NAL units go out whole
# when small and as H.264 FU-A fragments when large. aiortc's H.264
# depayloader rebuilds a valid HEVC Annex-B stream from that, except that it
# rejects NAL units whose low five header bits are 0, 30 or 31 (unspecified
# in H.264) -- which includes the HEVC VPS (header 40 01). Its H.264 decoder
# then cannot decode HEVC. aiortc 1.18+ also drops every frame until it sees an
# H.264 keyframe, which HEVC never looks like. The three patches below cover
# these gaps.
_UNSPECIFIED_NAL_TYPES = frozenset({0, 30, 31})
_ANNEXB_START_CODES = (b"\x00\x00\x00\x01", b"\x00\x00\x01")
_START_CODE = b"\x00\x00\x00\x01"

# HEVC VPS NAL header (type 32, layer 0, temporal id 1). Never valid H.264:
# 0x40 is NAL type 0 there.
_HEVC_VPS_MARKER = _START_CODE + b"\x40\x01"
# HEVC keyframe NAL header (IDR_W_RADL, layer 0, temporal id 1). As H.264 it
# would be an SEI with nal_ref_idc 1, which the standard forbids.
_HEVC_IDR_MARKER = _START_CODE + b"\x26\x01"
_HEVC_TYPE_VPS, _HEVC_TYPE_SPS, _HEVC_TYPE_PPS = 32, 33, 34
_HEVC_TYPE_AUD, _HEVC_TYPE_PREFIX_SEI = 35, 39
_HEVC_AU_START_TYPES = frozenset(
    {
        _HEVC_TYPE_VPS,
        _HEVC_TYPE_SPS,
        _HEVC_TYPE_PPS,
        _HEVC_TYPE_AUD,
        _HEVC_TYPE_PREFIX_SEI,
    }
)


def patch_aiortc_h264_depayloader(h264_module: Any = None) -> bool:
    """Make aiortc's H.264 depayloader keep the camera's HEVC NAL units.

    aiortc raises "NAL unit type 0 is not supported" for the HEVC VPS and
    drops the packet. That loses the VPS (so nothing can be decoded) and
    leaves a hole in the jitter buffer, which only emits frames from a
    contiguous run of packets, so no frame comes out at all.

    The patched parser strips an Annex-B start code if a payload carries one
    and passes unspecified NAL types through as single NAL units. Everything
    else goes to aiortc unchanged. Returns True once the patch is in place.
    """
    if h264_module is None:
        try:
            from aiortc.codecs import h264 as h264_module
        except ImportError:
            return False

    descriptor_cls = h264_module.H264PayloadDescriptor
    if getattr(descriptor_cls.parse, "_tuya_patched", False):
        return True
    original_parse = descriptor_cls.parse.__func__

    def parse(cls, data: bytes):  # type: ignore[no-untyped-def]
        for start_code in _ANNEXB_START_CODES:
            if data.startswith(start_code) and len(data) > len(start_code):
                data = data[len(start_code):]
                break
        if len(data) >= 2 and (data[0] & 0x1F) in _UNSPECIFIED_NAL_TYPES:
            return cls(first_fragment=True), _START_CODE + data
        return original_parse(cls, data)

    parse._tuya_patched = True  # type: ignore[attr-defined]
    descriptor_cls.parse = classmethod(parse)
    return True


def split_annexb(data: bytes) -> list[bytes]:
    """Split an Annex-B byte stream into NAL units (without start codes)."""
    nals: list[bytes] = []
    pos = data.find(b"\x00\x00\x01")  # C-speed scan; runs for every frame
    while pos >= 0:
        start = pos + 3
        pos = data.find(b"\x00\x00\x01", start)
        if pos < 0:
            if start < len(data):
                nals.append(data[start:])
            break
        # A zero before the start code belongs to it (4-byte form)
        end = pos - 1 if data[pos - 1] == 0 else pos
        if end > start:
            nals.append(data[start:end])
    return nals


def split_hevc_access_units(data: bytes) -> list[bytes]:
    """Split HEVC Annex-B data into access units (one picture each).

    The camera's first burst carries a keyframe plus several P-frames under
    one RTP timestamp, so aiortc hands them over as a single "frame". A new
    access unit starts at a parameter set, AUD or prefix SEI, or at a slice
    with first_slice_segment_in_pic_flag set, once the current one already
    holds a picture.
    """
    units: list[bytes] = []
    current: list[bytes] = []
    has_picture = False
    for nal in split_annexb(data):
        if len(nal) < 2:
            continue
        nal_type = (nal[0] >> 1) & 0x3F
        is_slice = nal_type < 32
        first_slice = is_slice and len(nal) > 2 and bool(nal[2] & 0x80)
        if has_picture and (
            nal_type in _HEVC_AU_START_TYPES or first_slice
        ):
            units.append(b"".join(_START_CODE + x for x in current))
            current, has_picture = [], False
        current.append(nal)
        has_picture = has_picture or is_slice
    if current:
        units.append(b"".join(_START_CODE + x for x in current))
    return units


def patch_aiortc_h264_decoder(h264_module: Any = None) -> bool:
    """Let aiortc's H.264 decoder decode the camera's HEVC stream.

    The first time a frame contains an HEVC VPS, the decoder's codec context
    is replaced with an HEVC one, and from then on each frame is split into
    access units that are decoded one by one. Real H.264 never contains the
    VPS marker, so H.264 streams are decoded exactly as before. Returns True
    once the patch is in place.
    """
    if h264_module is None:
        try:
            from aiortc.codecs import h264 as h264_module
        except ImportError:
            return False

    decoder_cls = h264_module.H264Decoder
    if getattr(decoder_cls.decode, "_tuya_patched", False):
        return True
    original_decode = decoder_cls.decode
    av_module = h264_module.av

    def decode(self, encoded_frame):  # type: ignore[no-untyped-def]
        if not getattr(self, "_tuya_hevc", False):
            if _HEVC_VPS_MARKER not in encoded_frame.data:
                return original_decode(self, encoded_frame)
            _LOGGER.debug("Camera stream is HEVC; switching decoder to hevc")
            self.codec = av_module.CodecContext.create("hevc", "r")
            self._tuya_hevc = True

        frames: list[Any] = []
        error: Exception | None = None
        for unit in split_hevc_access_units(encoded_frame.data):
            packet = av_module.Packet(unit)
            packet.pts = encoded_frame.timestamp
            packet.time_base = h264_module.VIDEO_TIME_BASE
            try:
                frames.extend(self.codec.decode(packet))
            except av_module.FFmpegError as exc:
                error = exc
        if not frames and error is not None:
            raise error
        return frames

    decode._tuya_patched = True  # type: ignore[attr-defined]
    decoder_cls.decode = decode
    return True


def patch_aiortc_h264_keyframe_check(codecs_module: Any = None) -> bool:
    """Let aiortc 1.18+ recognize the camera's HEVC keyframes.

    Its receiver drops all frames until h264_is_keyframe() accepts one, at the
    start and again after each lost picture. That looks for NAL type 5, but
    the first byte of the camera's HEVC NAL units is always even, so no video
    ever reached the decoder. Returns True if the patch is in place, False if
    this aiortc has no such check and needs none.
    """
    if codecs_module is None:
        try:
            from aiortc import codecs as codecs_module
        except ImportError:
            return False

    original = getattr(codecs_module, "h264_is_keyframe", None)
    if original is None:
        return False
    if getattr(original, "_tuya_patched", False):
        return True

    def h264_is_keyframe(data: bytes) -> bool:
        return (
            _HEVC_VPS_MARKER in data
            or _HEVC_IDR_MARKER in data
            or original(data)
        )

    h264_is_keyframe._tuya_patched = True  # type: ignore[attr-defined]
    codecs_module.h264_is_keyframe = h264_is_keyframe
    return True


# A packet the camera never resends stalls aiortc's video jitter buffer: it
# only releases frames from a gap-free run of packets and gives up on a gap
# only once 512 packets have piled up behind it. The camera sends ~50
# packets/s, so that takes ~10 s, which eats most of the snapshot timeout
# before the keyframe request (PLI) even goes out.
JITTER_HOLE_TIMEOUT = 1.0  # seconds a gap may stall the buffer


def make_hole_skipping_jitter_buffer(
    jitterbuffer_module: Any = None,
    clock: Callable[[], float] = time.monotonic,
    on_packet: Callable[[], None] | None = None,
) -> Any:
    """Return a JitterBuffer subclass that suits the camera's stream.

    It releases a picture on its marker bit (end of picture), as aiortc 1.17+
    does. Older versions wait for the RTP timestamp to change, but the camera
    often sends many seconds of pictures under one timestamp, so the video
    would stand still and then lose them all.

    It also skips a gap after a short wait. aiortc 1.17+ does so too, but
    measures the wait in RTP timestamps, which may stand still (see above).

    When packets keep arriving behind a missing one for longer than
    JITTER_HOLE_TIMEOUT, the frame with the gap is dropped (it cannot be
    decoded anyway), a PLI is requested so the camera sends a fresh
    keyframe, and frames flow again. add() returns what the installed aiortc's
    does: a list of frames since 1.17, before that one frame or None. Returns
    None without aiortc.
    """
    if jitterbuffer_module is None:
        try:
            from aiortc import jitterbuffer as jitterbuffer_module
        except ImportError:
            return None
    base = jitterbuffer_module.JitterBuffer
    uint16_add = jitterbuffer_module.uint16_add

    class HoleSkippingJitterBuffer(base):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._tuya_hole_since: float | None = None
            self._tuya_newest: int | None = None

        def _tuya_run_length(self) -> int:
            """Number of consecutive packets present from the origin."""
            for count in range(self._capacity):
                if self._packets[(self._origin + count) % self._capacity] is None:
                    return count
            return self._capacity

        def _remove_frame(self, sequence_number: int) -> Any:
            """Return the first complete picture (not used by aiortc 1.17+)."""
            packets: list[Any] = []
            for count in range(self._capacity):
                packet = self._packets[(self._origin + count) % self._capacity]
                if packet is None:
                    return None
                if packets and packet.timestamp != packets[0].timestamp:
                    break
                packets.append(packet)
                if packet.marker:
                    break
            else:
                return None
            self.remove(len(packets))
            return jitterbuffer_module.JitterFrame(
                data=b"".join(x._data for x in packets),
                timestamp=packets[0].timestamp,
            )

        def _tuya_skip_gap(self, gap: int, newest: int) -> None:
            """Drop the picture with the missing packet at position gap."""
            for count in range(gap + 1, newest + 1):
                packet = self._packets[(self._origin + count) % self._capacity]
                if packet is not None and packet.marker:
                    self.remove(count + 1)
                    return
            if self.smart_remove(gap + 1):
                self._origin = None  # everything dropped; reseed on next add

        def give_up(self, *args: Any, **kwargs: Any) -> tuple[bool, Any]:
            """aiortc 1.17+ calls this from a timer, also between packets.

            After _tuya_skip_gap emptied the buffer there is no origin until
            the next packet, and the stock method would raise on it, ending
            the receiver's feedback task for the rest of the connection.
            """
            if self._origin is None:
                return False, []
            return super().give_up(*args, **kwargs)

        def add(self, packet: Any, *args: Any, **kwargs: Any) -> tuple[bool, Any]:
            if on_packet is not None:
                on_packet()
            # Newer aiortc passes extra arguments (e.g. retransmitted=);
            # hand them to the stock buffer unchanged.
            seq = packet.sequence_number
            if self._tuya_newest is None or 0 < uint16_add(
                seq, -self._tuya_newest
            ) < 0x8000:
                self._tuya_newest = seq

            pli_flag, frame = super().add(packet, *args, **kwargs)
            returns_list = isinstance(frame, list)  # aiortc 1.17+
            released = bool(frame) if returns_list else frame is not None
            if released or self._origin is None:
                self._tuya_hole_since = None
                return pli_flag, frame

            run = self._tuya_run_length()
            newest = uint16_add(self._tuya_newest, -self._origin)
            if newest >= self._capacity:
                self._tuya_newest = seq  # buffer was reset under us
                newest = uint16_add(seq, -self._origin)
            if newest < run:
                # No gap behind the newest packet: the current frame is
                # just still incomplete.
                self._tuya_hole_since = None
                return pli_flag, frame

            now = clock()
            if self._tuya_hole_since is None:
                self._tuya_hole_since = now
                return pli_flag, frame
            if now - self._tuya_hole_since < JITTER_HOLE_TIMEOUT:
                return pli_flag, frame

            _LOGGER.debug(
                "RTP packet %d never arrived; skipping the broken frame",
                uint16_add(self._origin, run),
            )
            self._tuya_hole_since = None
            self._tuya_skip_gap(run, newest)
            if returns_list:
                if self._origin is None:
                    return True, []
                return True, self._remove_frames(keep=self._keep)
            if self._origin is None:
                return True, None
            return True, self._remove_frame(seq)

    return HoleSkippingJitterBuffer


def _detach_decoder(receiver: Any) -> tuple[threading.Thread | None, int]:
    """Tell aiortc's decoder thread to end, and leave aiortc nothing to join.

    aiortc ends that thread with Thread.join() on the event loop, so all of
    Home Assistant stands still until the decoder has worked through what is
    queued for it. Nobody will look at those pictures: they are dropped, the
    thread gets the word that ends it, and aiortc's field is cleared.

    Returns the thread, for a caller that can wait for it off the event
    loop, and how many pictures were waiting.
    """
    thread = getattr(receiver, _DECODER_THREAD, None)
    pending = getattr(receiver, _DECODER_QUEUE, None)
    if not isinstance(thread, threading.Thread) or pending is None:
        return None, 0
    waiting = 0
    if isinstance(pending, queue.Queue):  # the live view's own queue drains itself
        while True:
            try:
                pending.get_nowait()
            except queue.Empty:
                break
            waiting += 1
    pending.put(None)
    setattr(receiver, _DECODER_THREAD, None)
    return thread, waiting


def guard_decoder_stop(
    receiver: Any,
    detached: Callable[[threading.Thread, int], None] | None = None,
) -> bool:
    """Make aiortc stop this receiver's decoder without waiting for it.

    aiortc stops the decoder from several places: RTCPeerConnection.close()
    (also the one it starts by itself once the last transport has closed),
    its transport when the connection drops, and, before 1.18, an RTCP BYE.
    All of them go through one private method of the receiver, which joins
    the thread on the event loop. That method is replaced on this receiver.

    detached is told about each thread that was left to end by itself, so
    that the session's close can wait for it off the event loop.
    """
    original = getattr(receiver, _STOP_DECODER, None)
    if not (
        callable(original)
        and hasattr(receiver, _DECODER_THREAD)
        and hasattr(receiver, _DECODER_QUEUE)
    ):
        # Without them aiortc stops its decoder the way it always did
        if not _UNKNOWN_AIORTC_REPORTED:
            _UNKNOWN_AIORTC_REPORTED.add("decoder")
            _LOGGER.warning(
                "The installed aiortc is not laid out as this integration "
                "expects: closing a video connection can make Home Assistant "
                "wait for the video decoder. Please report this"
            )
        return False

    def stop_decoder() -> None:
        try:
            thread, waiting = _detach_decoder(receiver)
        except Exception:  # the decoder must be stopped all the same
            _LOGGER.warning(
                "Could not stop the video decoder without waiting for it; "
                "leaving it to aiortc",
                exc_info=True,
            )
            original()
            return
        if thread is not None and detached is not None:
            detached(thread, waiting)

    setattr(receiver, _STOP_DECODER, stop_decoder)
    return True


def install_hole_skipping_jitter_buffer(
    receiver: Any, on_packet: Callable[[], None] | None = None
) -> bool:
    """Swap a fresh video RTCRtpReceiver's jitter buffer for one that skips
    lost packets quickly. Must run before any packet is received."""
    buffer_cls = make_hole_skipping_jitter_buffer(on_packet=on_packet)
    attr = "_RTCRtpReceiver__jitter_buffer"
    current = getattr(receiver, attr, None)
    if buffer_cls is None or current is None or not current._is_video:
        _LOGGER.debug("Cannot install hole-skipping jitter buffer")
        return False
    setattr(receiver, attr, buffer_cls(capacity=current.capacity, is_video=True))
    return True


if AIORTC_AVAILABLE:
    patch_aiortc_h264_depayloader()
    patch_aiortc_h264_decoder()
    patch_aiortc_h264_keyframe_check()

# What aiortc's parser accepts (aiortc.rtcicetransport STUN/TURN_REGEX):
# no IPv6 brackets, optional port, optional ?transport=.
_AIORTC_ICE_URI = re.compile(
    r"(?P<scheme>stuns?|turns?):(?P<host>[^?:\[\]]+)(:(?P<port>[0-9]+))?"
    r"(\?transport=(?P<transport>[a-z]+))?"
)


def normalize_ice_uri(uri: str) -> str | None:
    """Adapt one Tuya ICE URI to what aiortc can use, or None to drop it.

    Tuya's p2pConfig.ices contains URIs aiortc cannot handle:
    - IPv6 hosts such as "stun:[2a05:...]:3478": aiortc raises
      "malformed uri" and the whole PeerConnection fails to start.
    - TURN URIs without "?transport=": aiortc silently ignores them,
      leaving no relay, so the camera is usually unreachable.
    TURN URIs without a transport get "?transport=udp" (the TURN default).
    """
    match = _AIORTC_ICE_URI.fullmatch(uri.strip())
    if match is None:
        return None
    if match["scheme"].startswith("turn") and match["transport"] is None:
        transport = "tcp" if match["scheme"] == "turns" else "udp"
        return f"{uri.strip()}?transport={transport}"
    return uri.strip()


def build_aiortc_ice_servers(p2p_ices: list[dict[str, Any]]) -> list[Any]:
    """Convert Tuya p2pConfig.ices to aiortc RTCIceServer objects.

    URIs aiortc cannot parse are dropped (logged at debug level), and
    servers left with no usable URI are skipped.
    """
    servers = []
    for ice in p2p_ices:
        raw = ice.get("urls") or []
        uris = [raw] if isinstance(raw, str) else list(raw)
        usable = []
        for uri in uris:
            normalized = normalize_ice_uri(uri)
            if normalized is None:
                _LOGGER.debug("Skipping ICE URI aiortc cannot use")
            else:
                usable.append(normalized)
        if not usable:
            continue
        servers.append(
            RTCIceServer(
                urls=usable if len(usable) > 1 else usable[0],
                username=ice.get("username"),
                credential=ice.get("credential"),
            )
        )
    return servers


_SDP_DIRECTIONS = frozenset({"sendrecv", "sendonly", "recvonly", "inactive"})
_CANDIDATE_TYPES = ("host", "srflx", "prflx", "relay")
# Codec names an answer may put into the report, by lower-case spelling.
# Anything else is text chosen by the other side and is shown as "other".
_CODEC_NAMES = {
    name.lower(): name
    for name in (
        "H264", "H265", "HEVC", "VP8", "VP9", "AV1", "PCMU", "PCMA", "opus",
        "G722", "AAC", "rtx", "red", "ulpfec", "flexfec",
    )
}
_REPORT_MEDIA_MAX = 4
# The channel a Tuya camera sends its video through when the offer asks for
# it with datachannel_enable, as go2rtc's Tuya source does for H.265 cameras.
DATACHANNEL_LABEL = "fmp4Stream"
DATACHANNEL_MAX_RETRANSMITS = 5
# close_reason of the camera's hang-up when a call comes too soon after the
# previous one ended. It takes calls again some 30-40 s later.
CLOSE_REASON_BUSY = 93
# aiortc's private decoder fields, the same in every version supported
_DECODER_THREAD = "_RTCRtpReceiver__decoder_thread"
_DECODER_QUEUE = "_RTCRtpReceiver__decoder_queue"
_STOP_DECODER = "_RTCRtpReceiver__stop_decoder"
# Seconds to wait, off the event loop, for the decoder to finish the
# picture it is in. After that it is left to end by itself.
DECODER_STOP_TIMEOUT = 10.0
# A close that takes longer than this many seconds is reported
SLOW_CLOSE = 1.0
# Filled once the missing fields were reported, to say it once per run
_UNKNOWN_AIORTC_REPORTED: set[str] = set()
_PC_STATES = frozenset(
    {"new", "checking", "connecting", "connected", "completed", "disconnected",
     "failed", "closed"}
)

_DECLARED_STREAMS = {2: "main", 4: "sub"}
_DECLARED_CODECS = {2: "h264", 4: "hevc"}


def declared_video(config: Any) -> list[tuple[str, str, int, int]]:
    """Read what the camera says it sends from the cloud's description of it.

    Returns (stream, codec, width, height) for at most four streams: fixed
    words and small numbers only, so the result can be logged.
    """
    skill = config.get("skill") if isinstance(config, dict) else None
    if isinstance(skill, str):
        try:
            skill = json.loads(skill)
        except ValueError:
            return []
    videos = skill.get("videos") if isinstance(skill, dict) else None
    if not isinstance(videos, list):
        return []

    def number(value: Any) -> int | None:
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        return value

    streams: list[tuple[str, str, int, int]] = []
    for video in videos[:4]:
        if not isinstance(video, dict):
            continue
        size = [number(video.get(key)) for key in ("width", "height")]
        width, height = (
            value if value is not None and 0 <= value <= 9999 else 0
            for value in size
        )
        streams.append(
            (
                _DECLARED_STREAMS.get(number(video.get("streamType")), "other"),
                _DECLARED_CODECS.get(number(video.get("codecType")), "other"),
                width,
                height,
            )
        )
    return streams


def declared_text(streams: list[tuple[str, str, int, int]]) -> str:
    """Put declared streams into words for the log and the attributes."""
    return ", ".join(
        f"{stream} {codec} {width}x{height}"
        for stream, codec, width, height in streams
    )


def _one_fingerprint(sdp: str) -> str:
    """Leave the SHA-256 fingerprint only, as browsers and go2rtc send it.

    aiortc lists three per media section, half a kilobyte each time, and
    the camera is said to take a message of at most 8 kB.
    """
    if "\r\na=fingerprint:sha-256 " not in sdp:
        return sdp
    return re.sub(r"\r\na=fingerprint:sha-(?:384|512) [^\r\n]*", "", sdp)


def summarize_answer(sdp: str) -> str:
    """Describe an SDP answer with nothing that identifies a network.

    Media kinds, codec names, directions and how many candidates of each
    type: no addresses, ports, ICE credentials or fingerprints.
    """
    media: list[str] = []
    candidates = dict.fromkeys(_CANDIDATE_TYPES, 0)
    kind: str | None = None
    codecs: list[str] = []
    direction = "sendrecv"
    rejected = False

    def flush() -> None:
        if kind is not None and len(media) < _REPORT_MEDIA_MAX:
            text = f"{kind} {'/'.join(codecs) or 'no codec'} {direction}"
            if kind == "data":
                text = "data channel"
            media.append(text + (" rejected" if rejected else ""))

    for line in sdp.replace("\r", "").split("\n"):
        if line.startswith("m="):
            flush()
            words = line[2:].split()
            name = words[0] if words else ""
            kind = {"video": "video", "audio": "audio", "application": "data"}.get(
                name, "other"
            )
            codecs, direction = [], "sendrecv"
            rejected = len(words) > 1 and words[1] == "0"
        elif line.startswith("a=candidate:"):
            words = line.split()
            if "typ" in words[:-1]:
                found = words[words.index("typ") + 1]
                if found in candidates:
                    candidates[found] += 1
        elif kind is None:
            continue
        elif line.startswith("a=rtpmap:"):
            name = line.partition(" ")[2].partition("/")[0]
            name = _CODEC_NAMES.get(name.lower(), "other")
            if name not in codecs:
                codecs.append(name)
        elif line.startswith("a=") and line[2:] in _SDP_DIRECTIONS:
            direction = line[2:]
    flush()
    found = ", ".join(f"{count} {name}" for name, count in candidates.items() if count)
    return f"{'; '.join(media) or 'no media'}; candidates: {found or 'none'}"


async def _async_drain(track: Any) -> None:
    """Read and drop what a track delivers until it ends."""
    try:
        while True:
            await track.recv()
    except Exception:  # noqa: BLE001 - MediaStreamError when the track ends
        return


class ServerWebRTCSession:
    """Base class for a server-side WebRTC session receiving camera video.

    Subclasses override the media hooks:
    - _setup_media(): called once the PeerConnection exists
    - _setup_video_receiver(receiver): called before its decoder starts
    - _async_on_video_track(track): called when the camera's video arrives
    - _async_close_media(): called first during async_stop()
    """

    _label = "WebRTC"

    def __init__(
        self,
        coordinator: TuyaPeepholeCoordinator,
        use_relays: bool = False,
        datachannel: bool = False,
    ) -> None:
        """Initialize the session.

        Args:
            coordinator: The Tuya Peephole coordinator instance.
            datachannel: Ask for the video through the camera's media data
                channel instead of the video track.
            use_relays: Connect through Tuya's STUN/TURN servers too. Its
                media server is normally reachable directly, and video then
                starts sooner, so this is for networks that block that.
        """
        self._coordinator = coordinator
        self.use_relays = use_relays
        self.datachannel = datachannel
        self._channel: Any = None  # RTCDataChannel
        self._channel_stage = "not opened"
        self.channel_closed = False
        self.channel_codec: str | None = None  # "hevc", "h264" or "other"
        self.channel_packets = 0
        self._video_ssrc: int | None = None
        self._drains: list[asyncio.Task[None]] = []
        # The camera's own hang-up (a "disconnect" message) and its reason
        self.hung_up = False
        self.close_reason: int | None = None
        self._unrouted: dict[int, int] = {}  # payload type: packets refused
        self._rtp_seen: list[int] | None = None  # [RTP packets decrypted]
        self._receiver: Any = None  # RTCRtpReceiver of the video
        # Decoder threads that aiortc was kept from waiting for
        self._detached: list[tuple[threading.Thread, int]] = []
        self.connected = False  # whether the PeerConnection ever connected
        self._pc: Any = None  # RTCPeerConnection (typed as Any for optional dep)
        self._session_id: str | None = None
        self._answer_event = asyncio.Event()
        self._answer_sdp: str | None = None
        self._started = False
        self._stopped = False
        self._stop_task: asyncio.Task[None] | None = None

        # Facts for the one-line report at the end (never signaling data)
        self._began: float | None = None
        self._stage = "start"
        self._outcome = ""
        self._reported = False
        self.answer_after: float | None = None
        self.answer_media = ""
        self.connected_after: float | None = None
        self.offered = False  # whether the camera was asked for a stream
        self.declared: list[tuple[str, str, int, int]] = []
        self.offer_size = 0  # characters of the offer message as sent
        self._route_text = ""
        # The owner's own facts. Asked for when the report is written, which
        # can be before the owner notices that the connection failed.
        self.report_extra: Callable[[], str] | None = None

        # MQTT signaling state
        self._subscribe_topic: str | None = None
        self._publish_topic: str | None = None
        self._signaling_cb: Callable[..., None] | None = None
        self._uid: str | None = None
        self._moto_id: str | None = None

    # --- Media hooks (override in subclasses) ---

    def _setup_media(self) -> None:
        """Prepare media sinks after the PeerConnection is created."""

    def _setup_video_receiver(self, receiver: Any) -> None:
        """Adjust the receiver before media starts."""

    async def _async_on_video_track(self, track: Any) -> None:
        """Handle the camera's video track."""

    async def _async_close_media(self) -> None:
        """Release media sinks during stop."""

    def _on_channel_video(self, data: bytes) -> None:
        """Handle one RTP packet of video from the data channel."""

    def _on_remote_end(self) -> None:
        """React to the camera hanging up or closing the data channel."""

    # --- Session lifecycle ---

    async def async_start(self) -> bool:
        """Create PeerConnection, negotiate SDP with the camera, start media.

        Returns True if the session started successfully, False on any error.
        """
        if not AIORTC_AVAILABLE:
            _LOGGER.debug(
                "aiortc is not installed -- cannot create %s session",
                self._label,
            )
            return False

        loop = asyncio.get_running_loop()
        self._began = loop.time()
        self._stage = "cloud config"
        try:
            # Step 1: Fetch WebRTC config from Tuya API
            webrtc_config = (
                await self._coordinator.api.async_get_webrtc_config(
                    self._coordinator.device_id
                )
            )
            moto_id = webrtc_config["motoId"]
            auth = webrtc_config["auth"]
            p2p_ices = webrtc_config.get("p2pConfig", {}).get("ices", [])
            self.declared = declared_video(webrtc_config)

            # Step 2: uid is the msid the live MQTT connection logged in
            # with. The camera answers on /av/u/{msid} and the broker only
            # delivers that topic to client web_{msid}; a freshly fetched
            # msid (each /api/jarvis/mqtt call mints a new one) never
            # receives the answer.
            uid = self._coordinator.msid
            if not uid:
                _LOGGER.debug(
                    "Cannot start %s session: MQTT msid unknown", self._label
                )
                self._outcome = "MQTT session unknown"
                return False
            self._uid = uid
            self._moto_id = moto_id

            # Step 3: Build ICE server configuration
            self._stage = "offer"
            config = RTCConfiguration(
                iceServers=(
                    build_aiortc_ice_servers(p2p_ices)
                    if self.use_relays
                    else []  # None would make aiortc use a default server
                )
            )

            # Step 4: Create PeerConnection and media sinks
            self._pc = RTCPeerConnection(configuration=config)
            self._setup_media()

            # Step 5: Add recvonly video transceiver. With the data channel
            # the offer has the shape that worked on this kind of peephole
            # with aiortc (this integration's early feat/live-restream
            # branch): audio first, or the camera sends a corrupt answer
            # (also noted in go2rtc's Tuya source), and receive-only.
            if self.datachannel:
                self._pc.addTransceiver("audio", direction="recvonly")
            transceiver = self._pc.addTransceiver(
                "video", direction="recvonly"
            )
            self._receiver = transceiver.receiver
            install_hole_skipping_jitter_buffer(
                self._receiver,
                None if self.datachannel else self._coordinator.live_stream.on_packet,
            )
            self._guard_decoders()
            self._setup_video_receiver(self._receiver)
            if self.datachannel:
                self._setup_channel()

            # Step 6: Register track handler
            @self._pc.on("track")
            async def on_track(track: Any) -> None:
                if self._stopped:
                    return
                if track.kind == "video":
                    _LOGGER.debug(
                        "%s session received video track", self._label
                    )
                    await self._async_on_video_track(track)
                else:
                    # Nobody listens: keep its queue from growing for days
                    self._drains.append(loop.create_task(_async_drain(track)))

            # Step 7: Register connection state change handler
            @self._pc.on("connectionstatechange")
            async def on_state_change() -> None:
                state = self._pc.connectionState
                _LOGGER.debug(
                    "%s PeerConnection state: %s", self._label, state
                )
                if state == "connected":
                    self.connected = True
                    if self.connected_after is None:
                        self.connected_after = loop.time() - self._began
                        # aioice forgets the pair once the connection drops
                        self._route_text = self._route()
                if state == "failed":
                    _LOGGER.debug(
                        "%s PeerConnection failed, stopping session",
                        self._label,
                    )
                    self._outcome = self._outcome or "connection failed"
                    await self.async_stop()

            # Step 8: Create SDP offer
            offer = await self._pc.createOffer()
            await self._pc.setLocalDescription(offer)

            # Step 9: Generate signaling session ID
            self._session_id = generate_session_id()

            # Step 10: Subscribe to answer topic via MQTT
            mqtt_client = self._coordinator.mqtt_client
            if mqtt_client is None or not mqtt_client.is_connected:
                _LOGGER.debug(
                    "Cannot start %s session: MQTT not connected",
                    self._label,
                )
                self._outcome = "MQTT not connected"
                return False

            self._subscribe_topic = (
                WEBRTC_SUBSCRIBE_TOPIC_TEMPLATE.format(msid=uid)
            )
            self._publish_topic = WEBRTC_PUBLISH_TOPIC_TEMPLATE.format(
                moto_id=moto_id,
                device_id=self._coordinator.device_id,
            )

            # Register per-topic callback for signaling messages. Keep a
            # reference so only this session's callback is removed later.
            session_id = self._session_id
            self._signaling_cb = (
                lambda client, userdata, msg: self._on_signaling_message(
                    msg.payload
                )
            )
            mqtt_client.message_callback_add(
                self._subscribe_topic, self._signaling_cb
            )
            mqtt_client.subscribe(self._subscribe_topic, qos=1)

            # Step 11: Build and publish offer
            cleaned_sdp = strip_sdp_extmap(offer.sdp)
            if self.datachannel:
                cleaned_sdp = _one_fingerprint(cleaned_sdp)
            offer_payload = build_offer_payload(
                sdp=cleaned_sdp,
                auth=auth,
                ice_servers=p2p_ices,
                stream_type=WEBRTC_STREAM_TYPE_HD,
                datachannel_enable=self.datachannel,
            )
            offer_message = build_protocol_302_message(
                msg_type="offer",
                uid=uid,
                device_id=self._coordinator.device_id,
                session_id=session_id,
                moto_id=moto_id,
                msg_payload=offer_payload,
            )
            mqtt_client.publish(
                self._publish_topic, offer_message, qos=1
            )
            self.offer_size = len(offer_message)
            _LOGGER.debug("%s offer published", self._label)
            self._stage = "answer"
            self.offered = True

            # Step 12: Wait for SDP answer
            try:
                await asyncio.wait_for(
                    self._answer_event.wait(),
                    timeout=WEBRTC_SESSION_TIMEOUT,
                )
            except TimeoutError:
                _LOGGER.debug(
                    "%s SDP answer timed out after %ds",
                    self._label,
                    WEBRTC_SESSION_TIMEOUT,
                )
                self._outcome = f"no answer in {WEBRTC_SESSION_TIMEOUT} s"
                return False

            # Step 13: Set remote description from received answer
            if self._answer_sdp is None:
                _LOGGER.debug(
                    "%s answer SDP is None after event", self._label
                )
                # The camera can hang up instead of answering
                self._outcome = "no answer" if self.hung_up else "empty answer"
                return False
            self.answer_after = loop.time() - self._began
            self.answer_media = summarize_answer(self._answer_sdp)
            self._stage = "remote description"

            await self._pc.setRemoteDescription(
                RTCSessionDescription(
                    sdp=self._answer_sdp, type="answer"
                )
            )
            # Only now: bundling has just moved the receiver to the transport
            # of the first media section, which is audio with a data channel
            self._count_unrouted()

            self._started = True
            self._stage = "media"
            _LOGGER.debug("%s session started", self._label)
            return True

        except Exception as err:  # noqa: BLE001 - redact signaling data
            # SDP parsing errors can contain the original signaling data.
            _LOGGER.debug(
                "Failed to start %s session (%s)", self._label, type(err).__name__
            )
            self._outcome = f"failed at {self._stage} ({type(err).__name__})"
            return False
        finally:
            if not self._started:
                await self.async_stop()

    async def async_video_packets(self) -> int:
        """Return how many video packets have arrived so far."""
        if self._receiver is None:
            return 0
        stats = (await self._receiver.getStats()).values()
        return self.channel_packets + sum(
            s.packetsReceived for s in stats if s.type == "inbound-rtp"
        )

    def _on_signaling_message(self, payload: bytes) -> None:
        """Handle incoming MQTT protocol 302 message (answer or candidate).

        Args:
            payload: Raw MQTT payload bytes.
        """
        if self._session_id is None:
            return

        parsed = parse_protocol_302_message(payload, self._session_id)
        if parsed is None:
            return

        msg_type = parsed["type"]
        msg_data = parsed["msg"]

        if msg_type == "answer":
            sdp = msg_data.get("sdp", "")
            _LOGGER.debug(
                "%s received SDP answer (len=%d)", self._label, len(sdp)
            )
            self._answer_sdp = sdp
            self._answer_event.set()

        elif msg_type == "candidate":
            _LOGGER.debug("%s received ICE candidate", self._label)

        elif msg_type == "disconnect":
            reason = msg_data.get("close_reason") if isinstance(msg_data, dict) else None
            if (
                isinstance(reason, str)
                and reason.isascii()
                and reason.isdigit()
                and len(reason) <= 4
            ):
                reason = int(reason)
            if (
                isinstance(reason, bool)
                or not isinstance(reason, int)
                or not 0 <= reason <= 9999
            ):
                reason = None
            self.close_reason = reason
            self.hung_up = True
            _LOGGER.debug("%s: the camera hung up", self._label)
            # A hang-up can come instead of the answer
            self._answer_event.set()
            self._on_remote_end()

    # --- Video through the data channel ---

    def _setup_channel(self) -> None:
        """Open the camera's media channel; its handshake follows go2rtc's:

        client -> {"type": "codec", "msg": ""}
        camera -> {"type": "codec", "msg": "hev1.1.6.L123.b0"}
        client -> {"type": "start", "msg": "frame"}
        camera -> {"type": "recv", "msg": "{\"video\":{\"ssrc\":0},...}"}
        client -> {"type": "complete", "msg": ""}

        after which the camera sends RTP packets as binary messages.
        """
        channel = self._pc.createDataChannel(
            DATACHANNEL_LABEL,
            ordered=True,
            maxRetransmits=DATACHANNEL_MAX_RETRANSMITS,
        )
        self._channel = channel

        @channel.on("open")
        def on_open() -> None:
            self._channel_stage = "opened"
            self._send_control("codec")

        @channel.on("message")
        def on_message(message: Any) -> None:
            if isinstance(message, str):
                self._on_control(message)
            elif (
                self._video_ssrc is not None
                and len(message) >= 12
                and int.from_bytes(message[8:12], "big") == self._video_ssrc
                and not self._stopped
            ):
                self.channel_packets += 1
                self._on_channel_video(message)

        @channel.on("close")
        def on_close() -> None:
            if not self._stopped:
                self.channel_closed = True
                self._on_remote_end()

    def _send_control(self, kind: str, text: str = "") -> None:
        channel = self._channel
        if channel is None or channel.readyState != "open":
            return
        try:
            channel.send(json.dumps({"type": kind, "msg": text}))
        except Exception:  # noqa: BLE001 - the channel closed meanwhile
            _LOGGER.debug("%s: could not send to the data channel", self._label)

    def _on_control(self, text: str) -> None:
        """Handle a control message of the camera's media channel."""
        try:
            message = json.loads(text)
            kind, body = message.get("type"), message.get("msg")
        except (ValueError, AttributeError):
            return
        if kind == "codec":
            name = body.lower() if isinstance(body, str) else ""
            if name.startswith(("hev1", "hvc1", "hevc", "h265")):
                self.channel_codec = "hevc"
            elif name.startswith(("avc1", "avc3", "h264")):
                self.channel_codec = "h264"
            else:
                self.channel_codec = "other"
            self._channel_stage = "codec told"
            self._send_control("start", "frame")
        elif kind == "recv":
            try:
                streams = json.loads(body) if isinstance(body, str) else body
                ssrc = streams["video"]["ssrc"]
            except (ValueError, KeyError, TypeError):
                return
            if isinstance(ssrc, bool) or not isinstance(ssrc, int):
                return
            self._video_ssrc = ssrc
            self._channel_stage = "streams told"
            self._send_control("complete")

    def _channel_text(self) -> str:
        """Progress of the data channel, for the report."""
        if self._video_ssrc is not None:
            found = f"{self.channel_packets} video packets"
        else:
            found = {
                "not opened": "not opened",
                "opened": "opened, the camera did not reply",
                "codec told": "the camera did not describe its streams",
            }.get(self._channel_stage, "state unknown")
        if self.channel_codec is not None:
            found = f"codec {self.channel_codec}, {found}"
        if self.channel_closed:
            found += ", closed by the camera"
        return f"data channel: {found}"

    def _count_unrouted(self) -> None:
        """Count RTP packets aiortc drops because nothing claims them.

        A packet whose payload type the answer did not announce never
        reaches the receiver or its statistics, so a camera that sends
        another type than it announced would look silent.
        """
        try:
            router = self._receiver.transport._rtp_router
            route = router.route_rtp
        except Exception:  # noqa: BLE001 - private aiortc field
            return
        counts = self._unrouted
        seen = [0]

        def counted(packet: Any) -> Any:
            # Only packets that were decrypted and parsed get this far
            seen[0] += 1
            receiver = route(packet)
            if receiver is None:
                kind = getattr(packet, "payload_type", None)
                if isinstance(kind, int) and (kind in counts or len(counts) < 16):
                    counts[kind] = counts.get(kind, 0) + 1
            return receiver

        try:
            router.route_rtp = counted
        except Exception:  # noqa: BLE001 - private aiortc field
            return
        self._rtp_seen = seen

    async def _async_traffic_text(self) -> str:
        """How much arrived over the connection at all, and what was refused."""
        parts = []
        try:
            stats = [
                s
                for s in (await self._receiver.getStats()).values()
                if getattr(s, "type", "") == "transport"
            ]
            received = sum(s.bytesReceived for s in stats)
            datagrams = sum(s.packetsReceived for s in stats)
            text = f"{received // 1024} kB in {datagrams} datagrams received in all"
            if self._rtp_seen is not None:
                # Far fewer than the datagrams, on the video track, means
                # that what came could not be decrypted or was not RTP
                text += f", {self._rtp_seen[0]} of them RTP"
            parts.append(text)
        except Exception:
            # Statistics are optional
            _LOGGER.debug("No transport statistics", exc_info=True)
        if self._unrouted:
            total = sum(self._unrouted.values())
            kinds = ", ".join(str(kind) for kind in sorted(self._unrouted)[:6])
            parts.append(f"{total} packets not accepted (payload type {kinds})")
        return ", ".join(parts)

    def _hang_up_text(self) -> str:
        if self.close_reason is None:
            return "camera hung up (no reason given)"
        busy = ", busy" if self.close_reason == CLOSE_REASON_BUSY else ""
        return f"camera hung up (reason {self.close_reason}{busy})"

    async def async_stop(self) -> None:
        """Share teardown between a peer failure, cancellation and the owner."""
        if self._stop_task is None:
            self._stopped = True
            self._stop_task = asyncio.create_task(self._async_close())
        task = self._stop_task
        cancelled = False
        while not task.done():
            try:
                # wait() neither cancels the task with its waiter nor
                # raises what the task raised
                await asyncio.wait({task})
            except asyncio.CancelledError:
                # The owner must keep camera_lock until the peer really
                # closed, and a second cancellation must not cut the close
                # short with the transports half closed.
                cancelled = True
        if cancelled:
            if not task.cancelled():
                task.exception()  # looked at, so not reported as unseen
            raise asyncio.CancelledError
        task.result()

    def _route(self) -> str:
        """Kind of route the media takes: candidate types, never addresses."""
        try:
            ice = self._receiver.transport.transport
            pair = next(iter(ice._connection._nominated.values()))
            kinds = (pair.local_candidate.type, pair.remote_candidate.type)
        except Exception:  # noqa: BLE001 - private aiortc and aioice fields
            return "route unknown"
        if all(kind in _CANDIDATE_TYPES for kind in kinds):
            return "/".join(kinds)
        return "route unknown"

    async def async_video_counts(self) -> tuple[int, bool]:
        """Video packets so far, and whether the camera's RTCP reports came."""
        if self._receiver is None:
            return 0, False
        try:
            stats = list((await self._receiver.getStats()).values())
        except Exception:  # noqa: BLE001 - statistics are optional
            return 0, False
        packets = sum(
            s.packetsReceived for s in stats if getattr(s, "type", "") == "inbound-rtp"
        )
        reports = any(getattr(s, "type", "") == "remote-outbound-rtp" for s in stats)
        return packets, reports

    async def _async_report(self) -> None:
        """Log one line about this session at the normal level.

        Debug logging of this integration stays off on real systems, since
        signaling carries keys. This line has only timings, counts and
        names, and is what tells apart a camera that did not answer, one
        that could not be reached, and one that connected but sent nothing.
        """
        if self._began is None or self._reported:
            return
        self._reported = True
        wake = getattr(self._coordinator, "wake_note", None)
        parts = [f"wake {wake}"] if isinstance(wake, str) else []
        if self.declared:
            parts.append(f"camera declares {declared_text(self.declared)}")
        if self.offer_size:
            # The camera is said to take a message of at most 8 kB
            parts.append(f"offer {self.offer_size / 1000:.1f} kB")
        if self.answer_after is None:
            parts.append(self._outcome or f"stopped at {self._stage}")
        else:
            parts.append(f"answer in {self.answer_after:.1f} s ({self.answer_media})")
            if self.connected_after is None:
                states = [
                    state
                    for state in (
                        getattr(self._pc, "connectionState", None),
                        getattr(self._pc, "iceConnectionState", None),
                    )
                    if isinstance(state, str) and state in _PC_STATES
                ]
                parts.append(f"never connected ({'/'.join(states) or 'state unknown'})")
            else:
                route = self._route_text or self._route()
                parts.append(f"connected in {self.connected_after:.1f} s ({route})")
            if self.datachannel:
                parts.append(self._channel_text())
            packets, reports = await self.async_video_counts()
            where = " on the track" if self.datachannel else ""
            parts.append(
                f"{packets} video packets{where}, "
                f"sender reports {'yes' if reports else 'no'}"
            )
            traffic = await self._async_traffic_text()
            if traffic:
                parts.append(traffic)
            if self._outcome:
                parts.append(self._outcome)
        if self.hung_up:
            parts.append(self._hang_up_text())
        if self.report_extra is not None:
            parts.append(self.report_extra())
        lasted = asyncio.get_running_loop().time() - self._began
        parts.append(f"lasted {lasted:.1f} s")
        _LOGGER.info("%s session: %s", self._label, "; ".join(parts))

    def _guard_decoders(self) -> None:
        """Keep aiortc from waiting for a decoder on the event loop."""
        for transceiver in self._pc.getTransceivers():
            guard_decoder_stop(
                transceiver.receiver,
                lambda thread, waiting: self._detached.append((thread, waiting)),
            )

    async def _async_stop_decoder(self) -> str:
        """End aiortc's decoder threads without the event loop waiting.

        RTCPeerConnection.close() would join them on the event loop (see
        guard_decoder_stop). They are stopped here first, and the wait for
        them, and for any that aiortc stopped earlier by itself, runs in
        the executor.

        Returns what to say about it in a report of a slow close.
        """
        for transceiver in self._pc.getTransceivers():
            stop = getattr(transceiver.receiver, "__dict__", {}).get(_STOP_DECODER)
            if stop is not None:  # ours: an unguarded one is left to aiortc
                stop()
        detached, self._detached = self._detached, []
        if not detached:
            return ""

        def join() -> float:
            # Timed here: the event loop may be held up by something else
            began = time.monotonic()
            for thread, _ in detached:
                thread.join(max(0.0, began + DECODER_STOP_TIMEOUT - time.monotonic()))
            return time.monotonic() - began

        took = await asyncio.get_running_loop().run_in_executor(None, join)
        # A thread that is still busy ends by itself when its picture is
        # done; nothing of this session is left for it to touch.
        if any(thread.is_alive() for thread, _ in detached):
            text = f"decoder still busy after {took:.1f} s"
        else:
            text = f"decoder {took:.1f} s"
        waiting = sum(count for _, count in detached)
        if waiting:
            text += (
                f", {waiting} picture{'' if waiting == 1 else 's'} "
                f"{'was' if waiting == 1 else 'were'} waiting for it"
            )
        return text

    async def _async_close(self) -> None:
        """Close all remaining resources, even if an earlier step failed."""
        loop = asyncio.get_running_loop()
        began = loop.time()
        decoder = ""
        try:
            await self._async_report()
        except Exception:  # noqa: BLE001 - a report must never block cleanup
            _LOGGER.debug("Could not report the %s session", self._label)
        try:
            await self._async_close_media()
        except Exception:  # noqa: BLE001 - continue cleanup without logging secrets
            _LOGGER.debug("Error closing %s media", self._label)

        for drain in self._drains:
            drain.cancel()
        self._drains = []

        # Send disconnect via MQTT protocol 302
        mqtt_client = self._coordinator.mqtt_client
        if (
            mqtt_client is not None
            and mqtt_client.is_connected
            and self._publish_topic
            and self._session_id
        ):
            try:
                uid = self._uid or self._coordinator.msid
                moto_id = self._moto_id
                if moto_id is None:
                    webrtc_config = (
                        await self._coordinator.api.async_get_webrtc_config(
                            self._coordinator.device_id
                        )
                    )
                    moto_id = webrtc_config["motoId"]

                message = build_protocol_302_message(
                    msg_type="disconnect",
                    uid=uid,
                    device_id=self._coordinator.device_id,
                    session_id=self._session_id,
                    moto_id=moto_id,
                    msg_payload=build_disconnect_payload(),
                )
                mqtt_client.publish(self._publish_topic, message, qos=0)
            except Exception:  # noqa: BLE001 - continue cleanup without logging secrets
                _LOGGER.debug("Error sending %s disconnect", self._label)

        # Remove this session's MQTT callback and unsubscribe
        if (
            mqtt_client is not None
            and self._subscribe_topic is not None
        ):
            try:
                mqtt_client.message_callback_remove(
                    self._subscribe_topic, self._signaling_cb
                )
                mqtt_client.unsubscribe(self._subscribe_topic)
            except Exception:  # noqa: BLE001 - continue cleanup without logging secrets
                _LOGGER.debug("Error during %s MQTT cleanup", self._label)

        # Close PeerConnection
        before_decoder = loop.time()
        if self._pc is not None:
            try:
                decoder = await self._async_stop_decoder()
            except Exception:  # noqa: BLE001 - aiortc then stops it itself
                _LOGGER.debug("Could not stop the %s decoder", self._label)
            finally:
                # Also when cancelled during the wait for the decoder
                try:
                    await self._pc.close()
                except Exception:  # noqa: BLE001 - continue cleanup without logging secrets
                    _LOGGER.debug("Error closing %s PeerConnection", self._label)

        now = loop.time()
        if now - began >= SLOW_CLOSE:
            # Tells a decoder that was behind from a wait somewhere else
            parts = [f"before the connection {before_decoder - began:.1f} s"]
            if decoder:
                parts.append(decoder)
            parts.append(f"connection {now - before_decoder:.1f} s in all")
            _LOGGER.info(
                "%s session: closing took %.1f s (%s)",
                self._label,
                now - began,
                "; ".join(parts),
            )
        _LOGGER.debug("%s session stopped", self._label)
