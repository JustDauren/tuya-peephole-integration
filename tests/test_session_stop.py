"""Stopping a WebRTC session from several places at once."""
from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest

from custom_components.tuya_peephole.webrtc_session import ServerWebRTCSession


class _SlowSession(ServerWebRTCSession):
    """A session whose media takes a while to close (an MP4 being finalized)."""

    _label = "Test"

    def __init__(self) -> None:
        coordinator = MagicMock()
        coordinator.mqtt_client = None
        super().__init__(coordinator)
        self.release = asyncio.Event()
        self.closing = asyncio.Event()
        self.closed = 0

    async def _async_close_media(self) -> None:
        self.closing.set()
        await self.release.wait()
        self.closed += 1


@pytest.mark.asyncio
async def test_second_stop_waits_for_the_first() -> None:
    """A connection failure starts the stop; the recorder's timer calls it
    again and must not go on to rename the file while it is being closed."""
    session = _SlowSession()
    first = asyncio.ensure_future(session.async_stop())
    await session.closing.wait()

    second = asyncio.ensure_future(session.async_stop())
    await asyncio.sleep(0.05)
    assert not second.done()

    session.release.set()
    await asyncio.gather(first, second)
    assert session.closed == 1


@pytest.mark.asyncio
async def test_cancelled_caller_does_not_leave_the_session_half_closed() -> None:
    session = _SlowSession()
    first = asyncio.ensure_future(session.async_stop())
    await session.closing.wait()

    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert session.closed == 0

    session.release.set()
    await session.async_stop()  # returns once the close has really finished
    assert session.closed == 1


@pytest.mark.asyncio
async def test_stop_after_stop_returns_at_once() -> None:
    session = _SlowSession()
    session.release.set()
    await session.async_stop()
    await session.async_stop()
    assert session.closed == 1
