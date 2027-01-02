"""Closing a session must never make the event loop wait for the decoder.

aiortc ends its decoder thread inside RTCPeerConnection.close() with a plain
Thread.join() on the event loop. A decoder that is behind then stops all of
Home Assistant until it has caught up.
"""

from __future__ import annotations

import asyncio
import logging
import queue
import threading
import time

import pytest

from custom_components.tuya_peephole import webrtc_session as ws
from custom_components.tuya_peephole.snapshot import SnapshotSession

_THREAD = "_RTCRtpReceiver__decoder_thread"
_QUEUE = "_RTCRtpReceiver__decoder_queue"


class _Receiver:
    """The two private fields of aiortc's receiver that closing touches."""

    def __init__(self, per_picture: float, pictures: int) -> None:
        self.decoded = 0
        self.release = threading.Event()
        pending: queue.Queue = queue.Queue()
        for number in range(pictures):
            pending.put(("codec", number))

        def worker() -> None:  # the shape of aiortc's decoder_worker
            while True:
                task = pending.get()
                if task is None:
                    return
                self.release.wait(per_picture)
                self.decoded += 1

        thread = threading.Thread(target=worker, daemon=True)
        setattr(self, _QUEUE, pending)
        setattr(self, _THREAD, thread)
        thread.start()


class _PeerConnection:
    """Closes the way aiortc does: it joins the decoder on the event loop."""

    def __init__(self, receiver: object) -> None:
        self._receiver = receiver
        self.closed = False

    async def close(self) -> None:
        thread = getattr(self._receiver, _THREAD, None)
        if thread:
            getattr(self._receiver, _QUEUE).put(None)
            thread.join()
            setattr(self._receiver, _THREAD, None)
        self.closed = True


def _session(coordinator, receiver: object) -> SnapshotSession:
    coordinator.mqtt_client = None
    session = SnapshotSession(coordinator)
    session._receiver = receiver
    session._pc = _PeerConnection(receiver)
    return session


async def _longest_stall(action) -> float:
    """Run action and return the longest time the event loop stood still."""
    loop = asyncio.get_running_loop()
    worst = 0.0
    running = True

    async def tick() -> None:
        nonlocal worst
        last = loop.time()
        while running:
            await asyncio.sleep(0.005)
            now = loop.time()
            worst = max(worst, now - last)
            last = now

    ticker = asyncio.create_task(tick())
    await asyncio.sleep(0.02)
    try:
        await action()
    finally:
        running = False
        await ticker
    return worst


@pytest.mark.asyncio
async def test_close_does_not_stop_the_event_loop_for_a_decoder_that_is_behind(
    mock_recording_coordinator,
) -> None:
    receiver = _Receiver(per_picture=0.1, pictures=20)  # two seconds of work
    thread = getattr(receiver, _THREAD)
    session = _session(mock_recording_coordinator, receiver)

    began = time.monotonic()
    stall = await _longest_stall(session.async_stop)

    assert stall < 0.5
    # The pictures nobody will look at are dropped, not decoded
    assert time.monotonic() - began < 1.0
    assert receiver.decoded <= 2
    assert not thread.is_alive()
    assert session._pc.closed
    assert getattr(receiver, _THREAD) is None


@pytest.mark.asyncio
async def test_a_slow_close_says_where_the_time_went(
    mock_recording_coordinator, monkeypatch, caplog
) -> None:
    monkeypatch.setattr(ws, "SLOW_CLOSE", 0.1)
    receiver = _Receiver(per_picture=1.0, pictures=5)
    session = _session(mock_recording_coordinator, receiver)
    await asyncio.sleep(0.05)  # the decoder is inside its first picture

    with caplog.at_level(logging.INFO, logger=ws.__name__):
        await session.async_stop()

    lines = [r.getMessage() for r in caplog.records if "closing took" in r.message]
    assert len(lines) == 1
    assert lines[0].startswith("Snapshot session: closing took ")
    assert "; decoder " in lines[0]
    assert "4 pictures were waiting for it" in lines[0]


@pytest.mark.asyncio
async def test_a_quick_close_writes_nothing(
    mock_recording_coordinator, caplog
) -> None:
    receiver = _Receiver(per_picture=0.0, pictures=0)
    session = _session(mock_recording_coordinator, receiver)

    with caplog.at_level(logging.INFO, logger=ws.__name__):
        await session.async_stop()

    assert session._pc.closed
    assert not [r for r in caplog.records if "closing took" in r.message]


@pytest.mark.asyncio
async def test_close_gives_up_on_a_decoder_that_does_not_stop(
    mock_recording_coordinator, monkeypatch, caplog
) -> None:
    monkeypatch.setattr(ws, "SLOW_CLOSE", 0.1)
    monkeypatch.setattr(ws, "DECODER_STOP_TIMEOUT", 0.15)
    receiver = _Receiver(per_picture=30, pictures=3)  # stuck in one picture
    thread = getattr(receiver, _THREAD)
    session = _session(mock_recording_coordinator, receiver)
    await asyncio.sleep(0.05)

    try:
        with caplog.at_level(logging.INFO, logger=ws.__name__):
            began = time.monotonic()
            stall = await _longest_stall(session.async_stop)
        assert time.monotonic() - began < 3.0
        assert stall < 0.5
        assert session._pc.closed
        assert thread.is_alive()
        lines = [r.getMessage() for r in caplog.records if "closing took" in r.message]
        assert len(lines) == 1 and "decoder still busy" in lines[0]
    finally:
        receiver.release.set()
        thread.join(2)
    assert not thread.is_alive()


@pytest.mark.asyncio
async def test_a_lost_connection_does_not_join_the_decoder_on_the_event_loop() -> None:
    """aiortc stops the decoder from its transport when the camera hangs up
    or the connection drops, before the session's own close runs."""
    receiver = _Receiver(per_picture=0.1, pictures=20)
    thread = getattr(receiver, _THREAD)
    calls = []

    def aiortc_handle_disconnect() -> None:  # the shape of aiortc's
        calls.append("original")
        worker = getattr(receiver, _THREAD)
        if worker:
            getattr(receiver, _QUEUE).put(None)
            worker.join()
            setattr(receiver, _THREAD, None)

    receiver._handle_disconnect = aiortc_handle_disconnect
    assert ws.guard_decoder_stop(receiver)

    began = time.monotonic()
    receiver._handle_disconnect()

    assert time.monotonic() - began < 0.5
    assert calls == ["original"]
    assert getattr(receiver, _THREAD) is None
    await asyncio.get_running_loop().run_in_executor(None, thread.join, 2)
    assert not thread.is_alive() and receiver.decoded <= 2


@pytest.mark.asyncio
async def test_close_is_finished_even_if_cancelled_while_the_decoder_ends(
    mock_recording_coordinator,
) -> None:
    receiver = _Receiver(per_picture=0.4, pictures=3)
    session = _session(mock_recording_coordinator, receiver)
    await asyncio.sleep(0.05)

    closing = asyncio.create_task(session._async_close())
    await asyncio.sleep(0.05)  # waiting for the decoder now
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing

    assert session._pc.closed


@pytest.mark.asyncio
async def test_close_without_the_decoder_fields_still_closes(
    mock_recording_coordinator,
) -> None:
    """Another aiortc may name its fields differently, or never have started."""
    session = _session(mock_recording_coordinator, object())

    await session.async_stop()

    assert session._pc.closed


@pytest.mark.asyncio
async def test_snapshot_report_says_when_the_first_picture_was_decoded(
    mock_recording_coordinator,
) -> None:
    session = SnapshotSession(mock_recording_coordinator)
    assert session.report_extra() == "no picture decoded"

    class _Track:
        def __init__(self) -> None:
            self._frames = ["a", "b"]

        async def recv(self):
            if not self._frames:
                await asyncio.Event().wait()
            return self._frames.pop(0)

    session._began = asyncio.get_running_loop().time() - 2.0
    await session._async_on_video_track(_Track())
    await session.async_wait_frame(timeout=3)

    text = session.report_extra()
    assert text.startswith("first picture decoded after 2.")
    assert text.endswith(" s")
    await session._async_close_media()


def test_an_aiortc_without_the_known_fields_is_reported_once(
    monkeypatch, caplog
) -> None:
    """After an aiortc update that renames them the protection is gone.
    That must not happen silently."""
    monkeypatch.setattr(ws, "_UNKNOWN_AIORTC_REPORTED", set())

    class _Renamed:
        def _handle_disconnect(self) -> None:
            pass

    with caplog.at_level(logging.WARNING, logger=ws.__name__):
        assert not ws.guard_decoder_stop(_Renamed())
        assert not ws.guard_decoder_stop(_Renamed())

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "aiortc" in warnings[0].getMessage()
    assert "wait for the video decoder" in warnings[0].getMessage()


def test_a_known_aiortc_is_not_reported(monkeypatch, caplog) -> None:
    monkeypatch.setattr(ws, "_UNKNOWN_AIORTC_REPORTED", set())
    receiver = _Receiver(per_picture=0.0, pictures=0)
    receiver._handle_disconnect = lambda: None

    with caplog.at_level(logging.WARNING, logger=ws.__name__):
        assert ws.guard_decoder_stop(receiver)

    assert not [r for r in caplog.records if r.levelno == logging.WARNING]
    getattr(receiver, _QUEUE).put(None)
    getattr(receiver, _THREAD).join(2)
