"""Real PyAV remux and filesystem tests for video-only recordings."""

from dataclasses import replace
from itertools import pairwise
from pathlib import Path

import pytest

from custom_components.tuya_peephole.mp4 import Mp4Writer
from custom_components.tuya_peephole.preroll import AccessUnitParser

av = pytest.importorskip("av")
FIXTURE = Path(__file__).parent / "fixtures" / "camera_hevc.h265"


@pytest.fixture
def pictures():
    """Two six-picture GOPs, including a burst and a three-second gap."""
    units = AccessUnitParser().feed(FIXTURE.read_bytes(), 10.0)
    times = [10, 10, 10.2, 10.3, 10.4, 10.5, 13.5, 13.6, 13.7, 13.8, 13.9, 14]
    return [replace(unit, time=t) for unit, t in zip(units, times, strict=True)]


def test_faststart_hevc(mock_hass, tmp_path, pictures):
    path = tmp_path / "new" / "clips" / "test.mp4"
    writer = Mp4Writer(mock_hass, str(path))
    writer.prepare()
    writer.write(pictures[:6])
    writer.write(pictures[6:])
    assert not path.exists()
    size = writer.finish(14.1)
    data = path.read_bytes()
    assert len(data) == size
    assert data.index(b"moov") < data.index(b"mdat")
    assert list(path.parent.iterdir()) == [path]
    mock_hass.config.is_allowed_path.assert_called_once_with(str(path))

    with av.open(path) as clip:
        assert len(clip.streams) == 1
        stream = clip.streams.video[0]
        assert stream.codec_tag == "hvc1"
        assert stream.duration * stream.time_base == pytest.approx(4.1)
        packets = [packet for packet in clip.demux(video=0) if packet.size]
        assert [i for i, p in enumerate(packets) if p.is_keyframe] == [0, 6]
        assert all(a.dts < b.dts for a, b in pairwise(packets))
        assert packets[6].dts * stream.time_base == pytest.approx(3.5)
    with av.open(path) as clip:
        frames = list(clip.decode(video=0))
        assert len(frames) == len(pictures)
        assert all(not frame.is_corrupt for frame in frames)


def test_disallowed_path_does_not_create_parent(mock_hass, tmp_path):
    mock_hass.config.is_allowed_path.return_value = False
    path = tmp_path / "denied" / "clip.mp4"
    writer = Mp4Writer(mock_hass, str(path))
    with pytest.raises(PermissionError):
        writer.prepare()
    writer.abort()
    assert not path.parent.exists()


@pytest.mark.parametrize("race", [False, True])
def test_existing_file_survives(mock_hass, tmp_path, pictures, race):
    path = tmp_path / "clip.mp4"
    writer = Mp4Writer(mock_hass, str(path))
    if race:
        writer.prepare()
        writer.write(pictures)
    path.write_bytes(b"original")
    with pytest.raises(FileExistsError):
        if race:
            writer.finish(14.1)
        else:
            writer.prepare()
    writer.abort()
    assert path.read_bytes() == b"original"
    assert list(tmp_path.iterdir()) == [path]


def test_abort_cleans_partial_file(mock_hass, tmp_path, pictures):
    writer = Mp4Writer(mock_hass, str(tmp_path / "clip.mp4"))
    writer.prepare()
    writer.write(pictures)
    writer.abort()
    writer.abort()
    assert not list(tmp_path.iterdir())


def test_missing_video_cannot_publish(mock_hass, tmp_path, pictures):
    writer = Mp4Writer(mock_hass, str(tmp_path / "clip.mp4"))
    writer.prepare()
    with pytest.raises(ValueError, match="key frame"):
        writer.write(pictures[1:])
    with pytest.raises(ValueError, match="No video"):
        writer.finish(14.1)
    writer.abort()
    assert not list(tmp_path.iterdir())
