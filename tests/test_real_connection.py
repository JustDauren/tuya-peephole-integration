"""The session report against a real, connected aiortc peer connection.

The report reads private fields of aiortc and aioice (the nominated
candidate pair) and the receiver's statistics. Two real peer connections on
this machine show that those still exist in the installed versions.
"""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest

from custom_components.tuya_peephole import webrtc_session as ws

from .real_aiortc import load_real_aiortc

_REAL = load_real_aiortc()
if _REAL is None or _REAL.version < (1, 18):
    # The standby tap relies on the receiver passing frames on only from a
    # keyframe, which aiortc does since 1.18.
    pytest.skip("needs real aiortc 1.18 or later", allow_module_level=True)

pytestmark = pytest.mark.asyncio


async def test_route_and_counts_of_a_real_connection():
    aiortc = _REAL.aiortc
    config = aiortc.RTCConfiguration(iceServers=[])
    viewer = aiortc.RTCPeerConnection(config)
    camera = aiortc.RTCPeerConnection(config)
    try:
        transceiver = viewer.addTransceiver("video", direction="recvonly")
        camera.addTrack(_REAL.mediastreams.VideoStreamTrack())
        await viewer.setLocalDescription(await viewer.createOffer())
        await camera.setRemoteDescription(viewer.localDescription)
        await camera.setLocalDescription(await camera.createAnswer())
        answer = camera.localDescription.sdp
        await viewer.setRemoteDescription(camera.localDescription)

        session = ws.ServerWebRTCSession(MagicMock())
        session._receiver = transceiver.receiver
        session._pc = viewer
        assert await session.async_video_counts() == (0, False)

        packets, reports = 0, False
        async with asyncio.timeout(15):
            while not (packets and reports):
                await asyncio.sleep(0.2)
                packets, reports = await session.async_video_counts()
        route = session._route()
        summary = ws.summarize_answer(answer)
    finally:
        await viewer.close()
        await camera.close()
    print("route", route, "| packets", packets, "| sender reports", reports)
    print("answer:", summary)
    assert route == "host/host"
    assert summary.startswith("video ") and " sendonly" in summary
    assert "host" in summary.partition("candidates: ")[2]
    assert session._route() == "route unknown"  # after the connection closed
