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
from types import SimpleNamespace

import pytest

from custom_components.tuya_peephole import webrtc_session as ws
from custom_components.tuya_peephole.live_session import _DecoderQueue
from custom_components.tuya_peephole.snapshot import SnapshotSession

_THREAD = "_RTCRtpReceiver__decoder_thread"
_STOP = "_RTCRtpReceiver__stop_decoder"


class _Thread(threading.Thread):
    """Remembers which threads waited for it."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.joined_from: list[int] = []

    def join(self, timeout=None) -> None:
        self.joined_from.append(threading.get_ident())
        super().join(timeout)


class RTCRtpReceiver:
    """The part of aiortc's receiver that stops its decoder thread.

    Named like aiortc's class so that the private names come out the same:
    every way aiortc stops the decoder goes through self.__stop_decoder().
    """

    def __init__(self, per_picture: float, pictures: int, pending=None) -> None:
        self.decoded = 0
        self.per_picture = per_picture
        self.release = threading.Event()
        self.__decoder_queue = queue.Queue() if pending is None else pending
        for number in range(pictures):
            self.__decoder_queue.put(("codec", number))
        self.__decoder_thread = _Thread(target=self._worker, daemon=True)
        self.thread = self.__decoder_thread
        self.__decoder_thread.start()

    def _worker(self) -> None:  # the shape of aiortc's decoder_worker
        source = self.__decoder_queue
        get = source._frames.get if isinstance(source, _DecoderQueue) else source.get
        while True:
            task = get()
            if task is None:
                return
            self.release.wait(self.per_picture)
            self.decoded += 1

    async def stop(self) -> None:  # from RTCPeerConnection.close()
        self.__stop_decoder()

    def _handle_disconnect(self) -> None:  # from the DTLS transport
        self.__stop_decoder()

    def handle_bye(self) -> None:  # aiortc 1.14 on an RTCP BYE
        self.__stop_decoder()

    def __stop_decoder(self) -> None:
        if self.__decoder_thread:
            self.__decoder_queue.put(None)
            self.__decoder_thread.join()
            self.__decoder_thread = None


def _receiver(per_picture: float, pictures: int, pending=None) -> RTCRtpReceiver:
    return RTCRtpReceiver(per_picture, pictures, pending)


class _PeerConnection:
    """Closes the way aiortc does: every receiver stops its decoder."""

    def __init__(self, *receivers: object) -> None:
        self._receivers = receivers
        self.closed = False

    def getTransceivers(self) -> list:  # aiortc's name
        return [SimpleNamespace(receiver=receiver) for receiver in self._receivers]

    async def close(self) -> None:
        for receiver in self._receivers:
            stop = getattr(receiver, "stop", None)
            if stop is not None:
                await stop()
        self.closed = True


def _session(coordinator, *receivers: object) -> SnapshotSession:
    coordinator.mqtt_client = None
    session = SnapshotSession(coordinator)
    session._receiver = receivers[0]
    session._pc = _PeerConnection(*receivers)
    session._guard_decoders()
    return session


def _loop_never_joined(*receivers: RTCRtpReceiver) -> bool:
    """No decoder thread was waited for from this (the event loop's) thread."""
    me = threading.get_ident()
    return all(me not in receiver.thread.joined_from for receiver in receivers)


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
    receiver = _receiver(per_picture=0.1, pictures=20)  # two seconds of work
    thread = receiver.thread
    session = _session(mock_recording_coordinator, receiver)

    began = time.monotonic()
    stall = await _longest_stall(session.async_stop)

    assert _loop_never_joined(receiver)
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
    receiver = _receiver(per_picture=1.0, pictures=5)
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
    receiver = _receiver(per_picture=0.0, pictures=0)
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
    receiver = _receiver(per_picture=30, pictures=3)  # stuck in one picture
    thread = receiver.thread
    session = _session(mock_recording_coordinator, receiver)
    await asyncio.sleep(0.05)

    try:
        with caplog.at_level(logging.INFO, logger=ws.__name__):
            began = time.monotonic()
            stall = await _longest_stall(session.async_stop)
        assert time.monotonic() - began < 3.0
        assert _loop_never_joined(receiver)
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
@pytest.mark.parametrize("way", ["_handle_disconnect", "handle_bye", "stop"])
async def test_no_way_aiortc_stops_the_decoder_joins_it_on_the_event_loop(
    mock_recording_coordinator, monkeypatch, caplog, way
) -> None:
    """aiortc stops the decoder by itself too: from its transport when the
    connection drops, on an RTCP BYE (1.14), and from the close() it starts
    on its own when the last transport has closed. The session's close runs
    only afterwards, and still accounts for the thread."""
    monkeypatch.setattr(ws, "SLOW_CLOSE", 0.0)
    receiver = _receiver(per_picture=0.1, pictures=20)
    session = _session(mock_recording_coordinator, receiver)

    began = time.monotonic()
    stopped = getattr(receiver, way)()
    if asyncio.iscoroutine(stopped):
        await stopped

    assert time.monotonic() - began < 0.5
    assert _loop_never_joined(receiver)
    assert getattr(receiver, _THREAD) is None

    with caplog.at_level(logging.INFO, logger=ws.__name__):
        await session.async_stop()
    assert _loop_never_joined(receiver)
    assert not receiver.thread.is_alive() and receiver.decoded <= 2
    lines = [r.getMessage() for r in caplog.records if "closing took" in r.message]
    assert len(lines) == 1 and "pictures were waiting for it" in lines[0]


@pytest.mark.asyncio
async def test_the_audio_decoder_is_not_joined_on_the_event_loop_either(
    mock_recording_coordinator,
) -> None:
    """With the data channel the offer has an audio receiver too."""
    audio = _receiver(per_picture=0.1, pictures=20)
    video = _receiver(per_picture=0.1, pictures=20)
    session = _session(mock_recording_coordinator, video, audio)

    stall = await _longest_stall(session.async_stop)

    assert _loop_never_joined(video, audio)
    assert stall < 0.5
    assert not video.thread.is_alive() and not audio.thread.is_alive()
    assert session._pc.closed


@pytest.mark.asyncio
async def test_the_live_view_queue_is_closed_without_a_join_on_the_event_loop(
    mock_recording_coordinator,
) -> None:
    """The live view puts its own queue in aiortc's place."""
    tap = _DecoderQueue(lambda unit: None)
    receiver = _receiver(per_picture=0.0, pictures=0, pending=tap)
    session = _session(mock_recording_coordinator, receiver)

    await session.async_stop()

    assert _loop_never_joined(receiver)
    assert not receiver.thread.is_alive()
    assert tap._closed


@pytest.mark.asyncio
async def test_a_guard_that_fails_leaves_the_stop_to_aiortc(
    mock_recording_coordinator, monkeypatch, caplog
) -> None:
    """The guard must never be the reason a decoder is not stopped."""
    receiver = _receiver(per_picture=0.0, pictures=0)
    _session(mock_recording_coordinator, receiver)

    def broken(_receiver):
        raise RuntimeError("boom")

    monkeypatch.setattr(ws, "_detach_decoder", broken)
    with caplog.at_level(logging.WARNING, logger=ws.__name__):
        receiver._handle_disconnect()

    assert not receiver.thread.is_alive()  # aiortc's own stop ran
    assert getattr(receiver, _THREAD) is None
    assert [r for r in caplog.records if r.levelno == logging.WARNING]


@pytest.mark.asyncio
async def test_close_is_finished_even_if_cancelled_while_the_decoder_ends(
    mock_recording_coordinator,
) -> None:
    receiver = _receiver(per_picture=0.4, pictures=3)
    session = _session(mock_recording_coordinator, receiver)
    await asyncio.sleep(0.05)

    closing = asyncio.create_task(session._async_close())
    await asyncio.sleep(0.05)  # waiting for the decoder now
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing

    assert session._pc.closed
    assert _loop_never_joined(receiver)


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
    receiver = _receiver(per_picture=0.0, pictures=0)

    with caplog.at_level(logging.WARNING, logger=ws.__name__):
        assert ws.guard_decoder_stop(receiver)

    assert not [r for r in caplog.records if r.levelno == logging.WARNING]
    getattr(receiver, _STOP)()
    receiver.thread.join(2)
    assert not receiver.thread.is_alive()


@pytest.mark.asyncio
async def test_a_second_cancel_does_not_break_off_the_close(
    mock_recording_coordinator,
) -> None:
    """The owner of a session is cancelled while it waits for the close, and
    then once more (an unload during a timeout). The close still runs to its
    end: cut short, it would leave the transports half closed."""
    mock_recording_coordinator.mqtt_client = None
    session = SnapshotSession(mock_recording_coordinator)
    release = asyncio.Event()
    closed = []

    async def close() -> None:
        await release.wait()
        closed.append(True)

    session._async_close = close
    owner = asyncio.create_task(session.async_stop())
    await asyncio.sleep(0.01)
    for _ in range(2):
        owner.cancel()
        await asyncio.sleep(0.01)
    assert not owner.done()  # it holds on until the close is over
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await owner
    assert closed == [True]


@pytest.mark.asyncio
async def test_a_cancelled_owner_is_cancelled_even_if_the_close_then_fails(
    mock_recording_coordinator,
) -> None:
    """Whoever was cancelled must end as cancelled, not with an error of the
    close it waited for, and that error must not surface in the log as one
    nobody looked at."""
    mock_recording_coordinator.mqtt_client = None
    session = SnapshotSession(mock_recording_coordinator)
    release = asyncio.Event()
    logged: list = []
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(lambda loop, context: logged.append(context))

    async def close() -> None:
        await release.wait()
        raise RuntimeError("close failed")

    session._async_close = close
    try:
        owner = asyncio.create_task(session.async_stop())
        await asyncio.sleep(0.01)
        owner.cancel()
        await asyncio.sleep(0.01)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await owner
        await asyncio.sleep(0.01)
        # One that was not cancelled still learns that the close failed
        with pytest.raises(RuntimeError):
            await session.async_stop()
    finally:
        loop.set_exception_handler(None)
    assert logged == []
