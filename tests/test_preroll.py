"""Encoded history, picture boundaries and random access on the camera stream."""

from pathlib import Path

import pytest

from custom_components.tuya_peephole import preroll
from custom_components.tuya_peephole.preroll import (
    AccessUnit,
    AccessUnitParser,
    Preroll,
)
from custom_components.tuya_peephole.webrtc_session import (
    split_annexb,
    split_hevc_access_units,
)

_START = b"\x00\x00\x00\x01"
_BURST = (Path(__file__).parent / "fixtures" / "camera_hevc.h265").read_bytes()
_PICTURES = split_hevc_access_units(_BURST)
_VPS, _SPS, _PPS, _SEI, _IDR = split_annexb(_PICTURES[0])


def test_burst_and_keyframe_alignment() -> None:
    units = AccessUnitParser().feed(_BURST, 1.5)
    assert [u.time for u in units] == [1.5] * 12
    assert [u.data for u in units] == _PICTURES
    assert [i for i, u in enumerate(units) if u.keyframe] == [0, 6]
    assert all(u.config == (_VPS, _SPS, _PPS) for u in units)
    assert all(u.codec == "hevc" for u in units)


def test_sets_and_slices_can_arrive_separately() -> None:
    parser = AccessUnitParser()
    assert not parser.feed(_START + _VPS + _START + _SPS + _START + _IDR, 1)
    assert not parser.feed(_START + _PPS, 2)
    assert not parser.feed(_PICTURES[1], 3)
    # The first slice is missing. Wait for an intact random access picture.
    assert not parser.feed(_START + _IDR[:2] + b"\x01", 4)
    for now in (5, 6):
        (unit,) = parser.feed(_START + _IDR, now)
        assert unit.keyframe
        assert split_annexb(unit.data) == [_VPS, _SPS, _PPS, _IDR]
    # A fresh connection cannot use the previous session's parameter sets.
    assert not AccessUnitParser().feed(_START + _IDR, 7)


def test_new_configuration_requires_a_keyframe_and_discards_old_history() -> None:
    ring, parser = Preroll(), AccessUnitParser()
    for unit in parser.feed(_BURST, 1):
        ring.append(unit)
    assert not parser.feed(_START + _PPS + b"\x01", 2)
    assert not parser.feed(_PICTURES[1], 3)
    (new,) = parser.feed(_START + _IDR, 4)
    assert new.config[-1] == _PPS + b"\x01"
    ring.append(new)
    assert ring.snapshot(0) == [new]


def test_parameter_cache_rejects_unbounded_sets() -> None:
    parser = AccessUnitParser()
    assert parser.feed(_PICTURES[0], 1)
    assert not parser.feed(_START + _PPS + b"x" * 65536, 2)
    assert not parser.feed(_START + _IDR, 3)
    assert parser.feed(_PICTURES[0], 4)


def test_expanded_burst_cannot_exceed_the_memory_limit(monkeypatch) -> None:
    parser = AccessUnitParser()
    assert parser.feed(_PICTURES[0], 1)
    burst = (_START + _IDR) * 3
    monkeypatch.setattr(preroll, "_MAX_BURST_BYTES", len(burst))
    assert not parser.feed(burst, 2)
    assert not parser.feed(_PICTURES[1], 3)
    assert parser.feed(_START + _IDR, 4)


def test_real_h264_nal_types() -> None:
    parser = AccessUnitParser()
    sets = b"\x67\x42\x00\x1f", b"\x68\xce"
    for nal in sets:
        assert not parser.feed(_START + nal, 1)
    (key,) = parser.feed(_START + b"\x65\x88", 2)
    (inter,) = parser.feed(_START + b"\x41\x9a", 3)
    assert key.codec == "h264" and key.keyframe and not inter.keyframe
    assert key.config == inter.config == sets
    assert split_annexb(key.data) == [*sets, b"\x65\x88"]


def _unit(now, key=False, size=1):
    return AccessUnit(b"x" * size, now, key, "hevc", (_VPS, _SPS, _PPS))


@pytest.mark.parametrize(("since", "first"), [(0, 0), (3, 0), (4, 4), (5, 4), (10, 8)])
def test_snapshot_uses_keyframe_at_or_before_cutoff(since, first) -> None:
    ring = Preroll()
    for now in range(10):
        ring.append(_unit(now, now % 4 == 0))
    units = ring.snapshot(since)
    assert units[0].keyframe
    assert [unit.time for unit in units] == list(range(first, 10))


def test_time_retains_the_gop_spanning_the_cutoff() -> None:
    ring = Preroll(seconds=5)
    for now in range(9):
        ring.append(_unit(now, now % 4 == 0))
    assert ring.snapshot(0)[0].time == 0  # cutoff 3
    ring.append(_unit(9))
    assert ring.snapshot(0)[0].time == 4  # cutoff 4
    ring.resize(1)
    assert ring.snapshot(0)[0].time == 8
    ring.resize(0)
    ring.append(_unit(10, True))
    assert not ring.snapshot(0)
    ring.resize(5)
    ring.append(_unit(11))
    assert not ring.snapshot(0)


def test_byte_budget_evicts_whole_gops_including_an_oversized_one() -> None:
    ring = Preroll(max_bytes=10)
    ring.append(_unit(0, True, 3))
    ring.append(_unit(1, size=3))
    ring.append(_unit(2, True, 4))
    assert len(ring.snapshot(0)) == 3
    ring.append(_unit(3))
    assert [u.time for u in ring.snapshot(0)] == [2, 3]
    ring.append(_unit(4, size=6))
    ring.append(_unit(5))
    assert not ring.snapshot(0)
    ring.append(_unit(6, True, 11))
    assert not ring.snapshot(0)
    ring.append(_unit(7, True, 10))
    assert ring.snapshot(0) == [_unit(7, True, 10)]


def test_missing_keyframes_cannot_grow_the_ring(monkeypatch) -> None:
    monkeypatch.setattr(preroll, "_MAX_UNITS", 3)
    ring = Preroll()
    for index in range(4):
        ring.append(_unit(0, index == 0))
    assert not ring.snapshot(0)
    ring.append(_unit(1, True))
    ring.append(_unit(301))
    assert not ring.snapshot(0)
