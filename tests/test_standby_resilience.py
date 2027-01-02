"""Standby on a camera that misbehaves: reports, history across gaps, pauses."""

# The coord fixture is shared with test_record_clip.py
# ruff: noqa: F811

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.tuya_peephole import live_stream as ls
from custom_components.tuya_peephole import webrtc_session as ws
from custom_components.tuya_peephole.camera import TuyaPeepholeCamera
from custom_components.tuya_peephole.const import EVENT_RECORDING_SAVED
from custom_components.tuya_peephole.mp4 import keyframe_is_whole
from custom_components.tuya_peephole.preroll import Preroll

from .test_record_clip import (  # noqa: F401 - coord is a fixture
    _PICTURES,
    _event,
    _Session,
    _standby,
    _until,
    coord,
)

pytestmark = pytest.mark.asyncio

# Made-up values in the shape of a camera's answer
ANSWER = "".join(
    f"{line}\r\n"
    for line in (
        "v=0",
        "o=- 4611731400430051336 2 IN IP4 127.0.0.1",
        "s=-",
        "t=0 0",
        "a=group:BUNDLE 0",
        "m=video 9 UDP/TLS/RTP/SAVPF 99",
        "c=IN IP4 0.0.0.0",
        "a=ice-ufrag:AbCd",
        "a=ice-pwd:secretsecretsecretsecret",
        "a=fingerprint:sha-256 AA:BB:CC:DD",
        "a=setup:active",
        "a=mid:0",
        "a=sendonly",
        "a=rtpmap:99 H264/90000",
        "a=fmtp:99 profile-level-id=42e01f",
        "a=candidate:1 1 udp 2130706431 192.0.2.17 40123 typ host",
        "a=candidate:2 1 udp 1694498815 198.51.100.9 40124 typ srflx raddr 192.0.2.17 rport 40123",
        "m=audio 0 UDP/TLS/RTP/SAVPF 0",
        "a=rtpmap:0 PCMU/8000",
        "a=inactive",
    )
)
SECRETS = ("192.0.2", "198.51.100", "AbCd", "secretsecret", "AA:BB", "40123", "42e01f")


# ---------------------------------------------------------------- reports


async def test_answer_summary_names_media_and_nothing_else():
    text = ws.summarize_answer(ANSWER)
    assert text == (
        "video H264 sendonly; audio PCMU inactive rejected; "
        "candidates: 1 host, 1 srflx"
    )
    # A codec "name" can be any text the other side chooses
    smuggled = ANSWER.replace("H264/90000", "c0000211/90000")
    assert ws.summarize_answer(smuggled).startswith("video other sendonly;")
    many = ws.summarize_answer("m=video 9 x\r\n" * 40)
    assert many.count("video") == 4
    assert not any(secret in text for secret in SECRETS)
    assert ws.summarize_answer("") == "no media; candidates: none"
    # Hostile or broken input never ends up in the log verbatim
    odd = "m=<script> 9 x\r\na=rtpmap:99 H2 64!/9\r\na=candidate:1 1 udp 1 h p typ evil"
    assert ws.summarize_answer(odd) == "other other sendrecv; candidates: none"


def _stat(kind, **fields):
    return SimpleNamespace(type=kind, **fields)


async def _report(
    caplog, *, answered=True, connected=True, stats=(), extra="", declared=()
):
    coordinator = MagicMock()
    coordinator.wake_note = "confirmed in 1.2 s"
    coordinator.mqtt_client = None
    session = ws.ServerWebRTCSession(coordinator)
    loop = asyncio.get_running_loop()
    session._began = loop.time() - 8
    session.declared = list(declared)
    if answered:
        session.answer_after = 0.8
        session.answer_media = ws.summarize_answer(ANSWER)
    else:
        session._outcome = "no answer in 10 s"
    if connected:
        session.connected_after = 1.3
    pair = SimpleNamespace(
        local_candidate=SimpleNamespace(type="host"),
        remote_candidate=SimpleNamespace(type="host"),
    )

    async def get_stats():
        return {index: stat for index, stat in enumerate(stats)}

    session._receiver = SimpleNamespace(
        getStats=get_stats,
        transport=SimpleNamespace(
            transport=SimpleNamespace(
                _connection=SimpleNamespace(_nominated={1: pair})
            )
        ),
    )
    session._pc = SimpleNamespace(connectionState="connecting", iceConnectionState="checking")
    session.report_extra = (lambda: extra) if extra else None
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=ws.__name__):
        await session._async_report()
        await session._async_report()  # only once
    lines = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.INFO and " session: " in r.getMessage()
    ]
    assert len(lines) == 1
    assert not any(secret in lines[0] for secret in SECRETS)
    return lines[0]


async def test_report_of_a_camera_that_connects_but_sends_nothing(caplog):
    line = await _report(caplog)
    assert line.startswith("WebRTC session: wake confirmed in 1.2 s; answer in 0.8 s (video H264 sendonly;")
    assert "connected in 1.3 s (host/host)" in line
    assert "0 video packets, sender reports no" in line
    assert "lasted 8." in line


async def test_report_counts_packets_and_sender_reports(caplog):
    line = await _report(
        caplog,
        stats=(
            _stat("inbound-rtp", packetsReceived=412),
            _stat("remote-outbound-rtp"),
        ),
        extra="first packet after 1.9 s, no complete keyframe; ended: no complete picture for 24 s",
    )
    assert "412 video packets, sender reports yes" in line
    assert "no complete keyframe" in line


async def test_report_without_answer_or_connection(caplog):
    line = await _report(caplog, answered=False, connected=False)
    assert "no answer in 10 s" in line and "video packets" not in line
    caplog.clear()
    line = await _report(caplog, connected=False)
    assert "never connected (connecting/checking)" in line


async def test_last_result_tells_silence_from_missing_keyframes(coord):
    live = coord.live_stream
    camera = TuyaPeepholeCamera(coord)
    first = await _standby(coord)
    first.disconnect()
    await _until(lambda: len(coord.sessions) == 2)
    assert camera.extra_state_attributes["last_result"] == "connected_without_packets"
    live.on_packet()
    coord.sessions[-1].disconnect()
    await _until(lambda: len(coord.sessions) == 3)
    assert live.last_result == "packets_without_keyframe"
    third = coord.sessions[-1]
    third.send(0, -2)
    third.send(1, -1)
    third.send(6)
    assert "3 pictures, 2 keyframes at most 2.0 s apart" in live._delivery.text()
    third.disconnect()
    await _until(lambda: len(coord.sessions) == 4)
    assert live.last_result == "video"
    assert live.keyframe_interval == pytest.approx(2, abs=0.1)
    assert "ended: connection closed" in third.report_extra()
    await live.async_shutdown()


async def test_cut_keyframes_are_counted(coord):
    pytest.importorskip("av")
    live = coord.live_stream
    session = await _standby(coord)
    session.send(0)
    delivery = live._delivery
    await _until(lambda: delivery.checked == 1)
    assert delivery.damaged == 0
    whole = _PICTURES[0]
    cut = replace(whole, data=whole.data[: len(whole.data) * 6 // 10])
    assert keyframe_is_whole(whole.data, whole.codec)
    assert not keyframe_is_whole(cut.data, cut.codec)
    live.on_unit(replace(cut, time=asyncio.get_running_loop().time()))
    await _until(lambda: delivery.checked == 2)
    assert delivery.damaged == 1
    assert "(1 of 2 checked were cut short)" in delivery.text()
    await live.async_shutdown()


# ------------------------------------------------- history across a gap


async def test_clip_during_a_reconnect_keeps_the_seconds_before(coord, tmp_path):
    av = pytest.importorskip("av")
    path = tmp_path / "gap.mp4"
    live = coord.live_stream
    first = await _standby(coord)
    first.send(0, -8)
    first.send(1, -7)
    first.send(2, -6)
    first.disconnect()
    await _until(lambda: len(coord.sessions) == 2)
    assert not live.video_arriving
    live.record_clip(str(path), 0.3, 10)
    second = coord.sessions[-1]
    second.send(1)  # a connection never starts mid-sequence; must be ignored
    second.send(6)
    second.send(7)
    data = await _event(coord, EVENT_RECORDING_SAVED)
    assert data["cold"] is False
    assert data["lookback"] == pytest.approx(8, abs=0.2)
    with av.open(str(path)) as clip:
        frames = list(clip.decode(video=0))
    assert len(frames) == 5 and all(not frame.is_corrupt for frame in frames)
    await live.async_shutdown()


async def test_clip_after_a_lost_packet_resumes_at_a_keyframe(coord, tmp_path):
    av = pytest.importorskip("av")
    path = tmp_path / "loss.mp4"
    live = coord.live_stream
    session = await _standby(coord)
    session.send(0, -6)
    session.send(1, -5)  # then nothing for 5 s: the receiver waits for a keyframe
    assert not live.video_arriving
    live.record_clip(str(path), 0.3, 10)
    session.send(2)  # older library versions pass this one on; not decodable
    session.send(6)
    session.send(7)
    data = await _event(coord, EVENT_RECORDING_SAVED)
    assert data["cold"] is False and data["lookback"] == pytest.approx(6, abs=0.2)
    with av.open(str(path)) as clip:
        frames = list(clip.decode(video=0))
    assert len(frames) == 4 and all(not frame.is_corrupt for frame in frames)
    await live.async_shutdown()


async def test_history_older_than_the_seconds_asked_for_is_left_out(coord, tmp_path):
    live = coord.live_stream
    session = await _standby(coord)
    session.send(0, -30)
    session.send(1, -12)
    live.record_clip(str(tmp_path / "old.mp4"), 0.05, 10)
    session.send(6)
    data = await _event(coord, EVENT_RECORDING_SAVED)
    assert data["cold"] and data["lookback"] == 0
    await live.async_shutdown()


# ---------------------------------------------------------------- pauses


async def _delays(coord, monkeypatch, count):
    live = coord.live_stream
    delays = []

    async def backoff(delay):
        delays.append(delay)
        if len(delays) == count:
            await asyncio.Event().wait()

    monkeypatch.setattr(live, "_async_backoff", backoff)
    return live, delays


async def test_silent_camera_is_asked_less_and_less_often(coord, monkeypatch):
    live, delays = await _delays(coord, monkeypatch, 11)
    coord.connect = False
    live.configure(True, 15)
    await _until(lambda: len(delays) == 11)
    assert delays == [5, 10, 20, 40, 80, 160, 320, 640, 1280, 1800, 1800]
    await live.async_shutdown()


async def test_silent_camera_with_a_viewer_is_asked_every_five_minutes(
    coord, monkeypatch
):
    live, delays = await _delays(coord, monkeypatch, 9)
    coord.connect = False
    live.configure(True, 15)
    with live.open():
        await _until(lambda: len(delays) == 9)
    assert delays[-3:] == [300, 300, 300]
    await live.async_shutdown()


async def test_camera_that_hangs_up_early_is_not_called_back_at_once(
    coord, monkeypatch
):
    monkeypatch.setattr(ls, "SHORT_SESSION", 30)
    live, delays = await _delays(coord, monkeypatch, 4)
    live.configure(True, 15)
    for expected in (1, 2, 3):
        await _until(lambda expected=expected: len(coord.sessions) == expected)
        coord.sessions[-1].send()
        coord.sessions[-1].disconnect()
    await _until(lambda: len(delays) == 3)
    assert delays == [5, 10, 20]
    await live.async_shutdown()


async def test_early_hang_up_during_a_clip_reconnects_at_once(
    coord, monkeypatch, tmp_path
):
    monkeypatch.setattr(ls, "SHORT_SESSION", 30)
    live, delays = await _delays(coord, monkeypatch, 1)
    session = await _standby(coord)
    session.send()
    live.record_clip(str(tmp_path / "now.mp4"), 0.3, 0)
    session.disconnect()
    await _until(lambda: len(coord.sessions) == 2)
    assert delays == []
    coord.sessions[-1].send()
    await _event(coord, EVENT_RECORDING_SAVED)
    await live.async_shutdown()


async def test_camera_waking_by_itself_ends_a_long_pause(coord, monkeypatch):
    live = coord.live_stream
    coord.connect = False
    monkeypatch.setattr(ls, "RETRY_MIN", 1000)
    live.configure(True, 15)
    await _until(lambda: live._waiting_since is not None)
    sessions = len(coord.sessions)
    live.camera_woke()  # the answer to our own wake packets: ignored
    await asyncio.sleep(0.02)
    assert len(coord.sessions) == sessions
    live._waiting_since -= ls.WAKE_ECHO
    live.camera_woke()
    await _until(lambda: len(coord.sessions) > sessions)
    await live.async_shutdown()


# --------------------------------------------- found by the two readers


async def test_ring_leaves_out_a_gop_from_before_a_long_pause():
    ring = Preroll(seconds=600)
    for index, time in ((0, 0), (1, 1), (6, 100), (7, 101)):
        ring.append(replace(_PICTURES[index], time=time))
    assert [unit.time for unit in ring.snapshot(95)] == [100, 101]
    assert [unit.time for unit in ring.snapshot(0.5)] == [0, 1, 100, 101]
    # A short pause (the wait for a keyframe) keeps what came before it
    ring = Preroll(seconds=600)
    for index, time in ((0, 0), (1, 1), (6, 9), (7, 10)):
        ring.append(replace(_PICTURES[index], time=time))
    assert [unit.time for unit in ring.snapshot(5)] == [0, 1, 9, 10]
    # The ring itself forgets a GOP that ended longer ago than it keeps
    ring = Preroll(seconds=15)
    for index, time in ((0, 0), (1, 1), (6, 100), (7, 101)):
        ring.append(replace(_PICTURES[index], time=time))
    assert [unit.time for unit in ring.snapshot(0)] == [100, 101]


async def test_clip_just_after_a_reconnect_has_no_minutes_old_pictures(
    coord, tmp_path, monkeypatch
):
    live = coord.live_stream
    live._ring.resize(600)  # so that only snapshot() can leave the old GOP out
    monkeypatch.setattr(live._ring, "_seconds", 600)
    first = await _standby(coord)
    first.send(0, -292)
    first.send(1, -291)
    first.disconnect()
    await _until(lambda: len(coord.sessions) == 2)
    second = coord.sessions[-1]
    second.send(0, -2)
    second.send(1, -1)
    second.send(2, -0.1)
    live.record_clip(str(tmp_path / "fresh.mp4"), 0.3, 10)
    second.send(3)
    data = await _event(coord, EVENT_RECORDING_SAVED)
    assert data["lookback"] == pytest.approx(2, abs=0.2)
    assert data["duration"] == pytest.approx(2.3, abs=0.2)
    await live.async_shutdown()


async def test_first_pictures_of_a_connection_wait_for_its_keyframe(coord):
    live = coord.live_stream
    first = await _standby(coord)
    first.send(0)
    first.disconnect()
    await _until(lambda: len(coord.sessions) == 2)
    second = coord.sessions[-1]
    second.send(1)
    second.send(2)
    assert live._ring._count == 1 and not live.video_arriving
    second.send(6)
    second.send(7)
    assert live._ring._count == 3 and live.video_arriving
    await live.async_shutdown()


async def test_clip_starts_over_when_the_camera_returns_with_another_format(
    coord, tmp_path
):
    av = pytest.importorskip("av")
    path = tmp_path / "format.mp4"
    live = coord.live_stream
    first = await _standby(coord)
    first.send(0, -6)
    first.send(1, -5)
    first.disconnect()
    await _until(lambda: len(coord.sessions) == 2)
    live.record_clip(str(path), 0.3, 10)
    other = (b"another", b"format")
    now = asyncio.get_running_loop().time
    for index in (0, 1, 2):
        live.on_unit(replace(_PICTURES[index], time=now(), config=other))
    data = await _event(coord, EVENT_RECORDING_SAVED)
    assert data["cold"] is True and data["lookback"] == 0
    with av.open(str(path)) as clip:
        frames = list(clip.decode(video=0))
    assert len(frames) == 3 and all(not frame.is_corrupt for frame in frames)
    await live.async_shutdown()


async def test_viewer_arriving_during_failed_attempts_is_not_left_waiting(
    coord, monkeypatch
):
    live, delays = await _delays(coord, monkeypatch, 10)
    coord.connect = False
    held = []
    start = _Session.async_start

    async def async_start(self):
        # second attempt of the batch that follows the ninth pause
        if len(coord.sessions) == 9 * ls.LIVE_ATTEMPTS + 1:
            held.append(live.open())
        return await start(self)

    monkeypatch.setattr(_Session, "async_start", async_start)
    live.configure(True, 15)
    await _until(lambda: len(delays) == 10)
    assert delays[8] == 1280 and held
    assert delays[9] == 300  # not the 1800 s due without a viewer
    held[0].__exit__()
    await live.async_shutdown()


async def test_motion_ends_a_pause_at_once(coord, monkeypatch):
    live = coord.live_stream
    coord.connect = False
    monkeypatch.setattr(ls, "RETRY_MIN", 1000)
    live.configure(True, 15)
    await _until(lambda: live._waiting_since is not None)
    sessions = len(coord.sessions)
    live.camera_woke(motion=True)
    await _until(lambda: len(coord.sessions) > sessions)
    await live.async_shutdown()


async def test_pause_depends_on_how_long_video_came_not_on_the_silent_tail(
    coord, monkeypatch
):
    monkeypatch.setattr(ls, "SHORT_SESSION", 30)
    live, delays = await _delays(coord, monkeypatch, 2)
    first = await _standby(coord)
    first.send(0, -40)
    first.send(1)  # 40 s of video
    first.disconnect()
    await _until(lambda: len(coord.sessions) == 2)
    assert delays == []
    second = coord.sessions[-1]
    second.send(0)  # a single picture
    second.disconnect()
    await _until(lambda: delays == [5])
    await live.async_shutdown()


async def test_failure_before_asking_the_camera_is_not_called_no_answer(
    coord, monkeypatch
):
    live = coord.live_stream
    coord.connect = False
    monkeypatch.setattr(_Session, "offered", False, raising=False)
    monkeypatch.setattr(ls, "RETRY_MIN", 1000)
    live.configure(True, 15)
    await _until(lambda: live._waiting_since is not None)
    assert live.last_result == "not_started"
    await live.async_shutdown()


# ------------------------------- the camera's hang-up and the two transports


def _refusing(monkeypatch, reason=93, times=10**6):
    """Make the fake camera hang up instead of answering."""
    start = _Session.async_start
    left = [times]

    async def async_start(self):
        if left[0] <= 0:
            return await start(self)
        left[0] -= 1
        await start(self)
        self.connected = False
        self.hung_up = True
        self.close_reason = reason
        return False

    monkeypatch.setattr(_Session, "async_start", async_start)


async def _pauses(coord, monkeypatch, count):
    """Record every pause, and stand still in the one numbered count."""
    live = coord.live_stream
    pauses = []

    def recorder(kind):
        async def pause(delay):
            pauses.append((kind, delay))
            if len(pauses) == count:
                await asyncio.Event().wait()

        return pause

    monkeypatch.setattr(live, "_async_backoff", recorder("wait"))
    monkeypatch.setattr(live, "_async_busy_pause", recorder("busy"))
    return live, pauses


async def test_busy_camera_is_not_called_again_at_once(coord, monkeypatch):
    live, pauses = await _pauses(coord, monkeypatch, 3)
    _refusing(monkeypatch)
    live.configure(True, 15)
    await _until(lambda: len(pauses) == 3)
    # Two pauses inside the batch of three calls, and the pause after the
    # batch is not shorter than the camera needs either
    assert pauses == [
        ("busy", ls.BUSY_DELAY),
        ("busy", 2 * ls.BUSY_DELAY),
        ("busy", ls.BUSY_DELAY_MAX),
    ]
    assert len(coord.sessions) == ls.LIVE_ATTEMPTS
    assert live.last_result == "camera_busy"
    # A refusal says nothing about the route or about the way of asking
    assert [s.use_relays for s in coord.sessions] == [False] * ls.LIVE_ATTEMPTS
    assert [s.datachannel for s in coord.sessions] == [False] * ls.LIVE_ATTEMPTS
    coord.mark_camera_asleep.assert_not_called()
    await live.async_shutdown()


async def test_nobody_can_cut_the_pause_after_a_refusal_short(coord, monkeypatch):
    monkeypatch.setattr(ls, "BUSY_DELAY", 0.3)
    _refusing(monkeypatch, times=1)
    live = coord.live_stream
    loop = asyncio.get_running_loop()
    live.configure(True, 15)
    await _until(lambda: len(coord.sessions) == 1 and coord.sessions[0].stopped)
    began = loop.time()
    # Motion at the door, a clip and a viewer all ask for video now
    live.camera_woke(motion=True)
    live.record_clip(str(coord.hass.config.path("door.mp4")), 1, 0)
    with live.open():
        await asyncio.sleep(0.1)
        assert len(coord.sessions) == 1
        await _until(lambda: len(coord.sessions) == 2)
        assert loop.time() - began >= 0.25
    await live.async_shutdown()


async def test_pause_after_a_refusal_starts_over_once_video_came(coord, monkeypatch):
    live, pauses = await _pauses(coord, monkeypatch, 2)
    _refusing(monkeypatch, times=1)
    live.configure(True, 15)
    await _until(lambda: len(coord.sessions) == 2)
    assert pauses == [("busy", ls.BUSY_DELAY)]
    second = coord.sessions[-1]
    second.send(0, -40)
    second.send(1)
    assert live.video_arriving
    _refusing(monkeypatch, times=1)
    second.disconnect()
    await _until(lambda: len(pauses) == 2)
    assert pauses == [("busy", ls.BUSY_DELAY)] * 2
    await live.async_shutdown()


async def test_hang_up_for_another_reason_is_told_apart(coord, monkeypatch):
    live, pauses = await _pauses(coord, monkeypatch, 1)
    _refusing(monkeypatch, reason=7)
    live.configure(True, 15)
    await _until(lambda: len(pauses) == 1)
    assert pauses == [("wait", ls.RETRY_MIN)]  # no pause inside the batch
    assert live.last_result == "camera_hung_up"
    await live.async_shutdown()


async def test_hang_up_after_video_counts_as_video_and_is_named(coord):
    live = coord.live_stream
    first = await _standby(coord)
    first.send(0)
    first.hung_up = True
    first.close_reason = 93
    first.disconnect()
    await _until(lambda: len(coord.sessions) == 2)
    assert live.last_result == "video"
    assert live._busy is False  # the refusal code matters only without video
    assert first.report_extra().endswith("ended: camera hung up")
    await live.async_shutdown()


def _ways(coord):
    return ["channel" if s.datachannel else "track" for s in coord.sessions]


async def test_auto_tries_the_other_way_after_two_calls_without_pictures(
    coord, monkeypatch
):
    live, pauses = await _pauses(coord, monkeypatch, 2)
    coord.connect = False
    live.configure(True, 15, "auto")
    await _until(lambda: len(pauses) == 2)
    assert _ways(coord) == ["track", "track", "channel"] * 2
    assert live.video_transport is None
    assert TuyaPeepholeCamera(coord).extra_state_attributes["video_transport"] is None
    await live.async_shutdown()


async def test_auto_makes_the_way_that_delivers_its_home(coord, monkeypatch):
    live = coord.live_stream
    pauses = []
    gate = asyncio.Event()

    async def pause(delay):
        pauses.append(delay)
        await gate.wait()
        gate.clear()

    monkeypatch.setattr(live, "_async_backoff", pause)
    works = {"channel"}
    start = _Session.async_start

    async def async_start(self):
        await start(self)
        way = "channel" if self.datachannel else "track"
        self.connected = way in works
        return self.connected

    monkeypatch.setattr(_Session, "async_start", async_start)
    live.configure(True, 15, "auto")
    await _until(lambda: len(coord.sessions) == 3)
    assert _ways(coord) == ["track", "track", "channel"]
    third = coord.sessions[-1]
    third.send(0, -40)
    third.send(1)
    assert live.video_arriving
    # Now nothing works for a while, as when the camera sleeps
    works.clear()
    third.disconnect()
    await _until(lambda: len(pauses) == 1)
    assert live.video_transport == "data_channel"
    # Two calls out of three use the way that is known to work
    assert _ways(coord)[3:] == ["channel", "channel", "track"]
    gate.set()
    await _until(lambda: len(pauses) == 2)
    assert _ways(coord)[6:] == ["channel", "channel", "track"]
    # The camera is back
    works.add("channel")
    gate.set()
    await _until(lambda: len(coord.sessions) == 10)
    tenth = coord.sessions[-1]
    await _until(lambda: tenth.connected)
    assert tenth.datachannel
    tenth.send(0, -40)
    tenth.send(1)
    # One call without pictures does not move it away from there
    works.clear()
    tenth.disconnect()
    await _until(lambda: len(pauses) == 3)
    assert _ways(coord)[10:] == ["channel", "channel", "track"]
    await live.async_shutdown()


async def test_a_call_that_was_cut_short_says_nothing_about_the_way(coord):
    live = coord.live_stream
    live.configure(False, 15, "auto")
    for _ in range(3):
        with live.open():
            await _until(lambda: live._session is not None)
            session = live._session
            await _until(lambda session=session: session.connected)
        # The viewer left before a picture came, and the stream stops
        await _until(
            lambda session=session: live._task is None and session.stopped
        )
    assert _ways(coord) == ["track"] * 3
    assert live._way_failures == 0
    await live.async_shutdown()


@pytest.mark.parametrize(("option", "channel"), [("track", False), ("data_channel", True)])
async def test_option_fixes_the_way_of_asking(coord, monkeypatch, option, channel):
    live, pauses = await _pauses(coord, monkeypatch, 1)
    coord.connect = False
    live.configure(True, 15, option)
    await _until(lambda: len(pauses) == 1)
    assert [s.datachannel for s in coord.sessions] == [channel] * ls.LIVE_ATTEMPTS
    # Calls that fail under a fixed way do not count against it later
    assert live._way_failures == 0 and live._use_channel is False
    await live.async_shutdown()


async def test_changing_the_option_applies_at_once(coord):
    live = coord.live_stream
    first = await _standby(coord)
    first.send(0, -40)
    first.send(1)
    assert live.video_arriving
    # The same way as the open connection: nothing to do
    live.configure(True, 15, "track")
    first.frames.put_nowait(None)
    await asyncio.sleep(0.05)
    assert len(coord.sessions) == 1 and not first.stopped
    # The other way: the connection ends and the next one asks that way
    live.configure(True, 15, "data_channel")
    first.frames.put_nowait(None)
    await _until(lambda: len(coord.sessions) == 2)
    second = coord.sessions[-1]
    assert first.stopped and second.datachannel is True
    assert first.report_extra().endswith("ended: stopped")
    second.send(0, -40)
    second.send(1)
    # Back to "auto": it keeps what works
    live.configure(True, 15, "auto")
    second.frames.put_nowait(None)
    await asyncio.sleep(0.05)
    assert len(coord.sessions) == 2 and not second.stopped
    second.disconnect()
    await _until(lambda: len(coord.sessions) == 3)
    assert coord.sessions[-1].datachannel is True
    assert live.video_transport == "data_channel"
    await live.async_shutdown()


async def test_changing_the_option_ends_a_long_pause(coord, monkeypatch):
    live = coord.live_stream
    coord.connect = False
    monkeypatch.setattr(ls, "RETRY_MIN", 3600)
    live.configure(True, 15, "track")
    await _until(lambda: live._waiting_since is not None)
    count = len(coord.sessions)
    live.configure(True, 15, "data_channel")
    await _until(lambda: len(coord.sessions) > count)
    assert coord.sessions[-1].datachannel is True
    await live.async_shutdown()


# ------------------------------------------ what the camera says it sends


def _skill(*videos, text=True):
    import json

    skill = {"webrtc": 3, "lowPower": 1, "videos": list(videos), "audios": []}
    return {"skill": json.dumps(skill) if text else skill}


async def test_declared_streams_become_fixed_words_and_small_numbers():
    main = {"streamType": 2, "codecType": 4, "width": 2304, "height": 1296}
    sub = {"streamType": 4, "codecType": 2, "width": 640, "height": 360}
    for text in (True, False):
        streams = ws.declared_video(_skill(main, sub, text=text))
        assert streams == [("main", "hevc", 2304, 1296), ("sub", "h264", 640, 360)]
    assert ws.declared_text(streams) == "main hevc 2304x1296, sub h264 640x360"
    hostile = [
        {"streamType": "192.0.2.7", "codecType": [4], "width": "wide", "height": -1},
        {"streamType": True, "codecType": 99, "width": 10**9, "height": 2.5},
        "not a stream",
        {},
    ]
    text = ws.declared_text(ws.declared_video(_skill(*hostile)))
    assert text == "other other 0x0, other other 0x0, other other 0x0"
    assert len(ws.declared_video(_skill(*[main] * 9))) == 4
    for rubbish in (None, {}, {"skill": "{"}, {"skill": "[]"}, {"skill": {"videos": 5}}, []):
        assert ws.declared_video(rubbish) == []
    assert ws.declared_text([]) == ""


async def test_declared_streams_reach_the_report_and_the_attributes(coord, caplog):
    main = {"streamType": 2, "codecType": 4, "width": 2304, "height": 1296}
    coord.api.cached_webrtc_config = _skill(main)
    live = coord.live_stream
    live.configure(True, 15, "auto")
    await _until(lambda: coord.sessions)
    attributes = TuyaPeepholeCamera(coord).extra_state_attributes
    assert attributes["camera_declares"] == "main hevc 2304x1296"
    # The declaration is told, and "auto" still starts with the video track
    assert coord.sessions[0].datachannel is False
    await live.async_shutdown()
    text = await _report(caplog, declared=ws.declared_video(_skill(main)))
    assert "; camera declares main hevc 2304x1296; answer in " in text


# ------------------------------------- a snapshot with nothing running yet


async def test_cold_snapshot_goes_the_way_that_gives_video(coord, monkeypatch):
    from custom_components.tuya_peephole import snapshot

    standalone = MagicMock()
    monkeypatch.setattr(snapshot, "_async_capture_from_stream", standalone)
    monkeypatch.setattr(snapshot, "SNAPSHOT_NO_FRAME_TIMEOUT", 0.3)
    live = coord.live_stream
    live.configure(False, 15, "data_channel")
    assert live.prefers_channel and not live.active
    image = asyncio.create_task(snapshot.async_capture_snapshot(coord))
    await _until(lambda: coord.sessions and coord.sessions[0].decoding)
    session = coord.sessions[0]
    assert session.datachannel is True
    session.decoded = 100  # past the first, sometimes grey pictures
    session.send()
    assert await asyncio.wait_for(image, 5) == b"jpeg"
    # Nobody else wanted the stream: it closes by itself
    await _until(lambda: not live.active and session.stopped)
    # Without a picture it gives up: its own session would ask the other way
    coord.sessions.clear()
    assert await snapshot.async_capture_snapshot(coord) is None
    assert coord.sessions and all(s.datachannel for s in coord.sessions)
    standalone.assert_not_called()
    await live.async_shutdown()


async def test_cold_snapshot_keeps_its_own_session_on_the_video_track(
    coord, monkeypatch
):
    from custom_components.tuya_peephole import snapshot

    async def standalone(coordinator):
        return b"own"

    monkeypatch.setattr(snapshot, "_async_capture_from_stream", standalone)
    live = coord.live_stream
    assert not live.prefers_channel
    assert await snapshot.async_capture_snapshot(coord) == b"own"
    assert coord.sessions == []
    # Once the data channel has delivered under "auto", snapshots follow it
    live.configure(False, 15, "auto")
    live._home_channel = True
    assert live.prefers_channel
    live.configure(False, 15, "track")
    assert not live.prefers_channel
    await live.async_shutdown()


async def test_data_channel_is_not_tried_unless_chosen(coord, monkeypatch):
    live, pauses = await _pauses(coord, monkeypatch, 2)
    coord.connect = False
    live.configure(True, 15)
    await _until(lambda: len(pauses) == 2)
    assert _ways(coord) == ["track"] * 6
    assert live._way_failures == 0 and not live.prefers_channel
    await live.async_shutdown()


# ------------------------------------------------- the camera's session limit


async def test_standby_takes_silence_at_the_learned_limit_for_the_end(
    coord, monkeypatch
):
    """Standby on a peephole that stops sending after the same time in every
    session: the first two stops are waited out, the ones after them are not,
    and cutting a session short teaches nothing new."""
    monkeypatch.setattr(ls, "LIVE_SILENCE_TIMEOUT", 2.0)
    monkeypatch.setattr(ls, "LIVE_LIMIT_MIN", 0.3)
    monkeypatch.setattr(ls, "LIVE_LIMIT_WINDOW", 0.25)
    monkeypatch.setattr(ls, "LIVE_LIMIT_SILENCE_TIMEOUT", 0.2)
    await _standby(coord)
    loop = asyncio.get_running_loop()

    async def run(session, video, until) -> float:
        """Pictures for a while, then nothing; return the wait that followed."""
        end = loop.time() + video
        async with asyncio.timeout(5):
            while not until():
                if loop.time() < end:
                    session.send(0)
                else:
                    session.frames.put_nowait(None)  # the receive loop's tick
                await asyncio.sleep(0.005)
        return loop.time() - end

    first = await run(coord.sessions[0], 0.6, lambda: len(coord.sessions) == 2)
    second = await run(coord.sessions[1], 0.6, lambda: len(coord.sessions) == 3)
    limit = coord.live_stream._session_limit
    coord.live_stream._limit_candidate = 0.31  # an odd stop, left over
    third = await run(coord.sessions[2], 0.6, lambda: len(coord.sessions) == 4)
    assert first >= 1.9
    assert second >= 1.9
    assert third < 1.0
    assert "as before" not in coord.sessions[1].report_extra()
    assert coord.sessions[2].report_extra().endswith("of video, as before")
    assert coord.live_stream._session_limit == limit
    assert coord.live_stream._limit_candidate is None
    await coord.live_stream.async_shutdown()
