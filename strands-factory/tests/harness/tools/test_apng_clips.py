"""``apng_clips.py``: PNG frames in, one valid APNG out, and the ffmpeg command it runs."""

from __future__ import annotations

import random
import struct
import zlib
from pathlib import Path
from typing import Any

import pytest

from strandly.tools import apng_clips

SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def indexed_png(pixels: bytes, width: int, palette: bytes = b"\x00\x00\x00\xff\xff\xff") -> bytes:
    """A palette PNG whose rows are ``pixels`` split every ``width`` bytes, unfiltered."""
    height = len(pixels) // width
    rows = b"".join(b"\x00" + pixels[row * width : (row + 1) * width] for row in range(height))
    header = struct.pack(">IIBBBBB", width, height, 8, 3, 0, 0, 0)
    return (
        SIGNATURE
        + _chunk(b"IHDR", header)
        + _chunk(b"PLTE", palette)
        + _chunk(b"IDAT", zlib.compress(rows))
        + _chunk(b"IEND", b"")
    )


def grey_png(pixels: bytes, width: int) -> bytes:
    """An 8-bit grey PNG whose rows are ``pixels`` split every ``width`` bytes, unfiltered."""
    rows = b"".join(b"\x00" + pixels[row : row + width] for row in range(0, len(pixels), width))
    header = struct.pack(">IIBBBBB", width, len(pixels) // width, 8, 0, 0, 0, 0)
    return SIGNATURE + _chunk(b"IHDR", header) + _chunk(b"IDAT", zlib.compress(rows)) + _chunk(b"IEND", b"")


def _chunks(png: bytes) -> list[tuple[bytes, bytes]]:
    chunks, offset = [], len(SIGNATURE)
    while offset < len(png):
        (length,) = struct.unpack(">I", png[offset : offset + 4])
        kind, data = png[offset + 4 : offset + 8], png[offset + 8 : offset + 8 + length]
        (crc,) = struct.unpack(">I", png[offset + 8 + length : offset + 12 + length])
        assert crc == zlib.crc32(kind + data)
        chunks.append((kind, data))
        offset += 12 + length
    return chunks


FRAMES = [indexed_png(bytes([i % 2] * 12), 4) for i in range(3)]


def test_frames_become_one_apng_with_numbered_frame_chunks():
    clip = apng_clips.assemble(FRAMES, [40] * 3)

    assert clip.startswith(SIGNATURE)
    chunks = _chunks(clip)
    assert [kind for kind, _ in chunks] == [
        b"IHDR", b"PLTE", b"acTL", b"fcTL", b"IDAT", b"fcTL", b"fdAT", b"fcTL", b"fdAT", b"IEND",
    ]
    first_header = dict(_chunks(FRAMES[0]))[b"IHDR"]
    assert chunks[0][1] == first_header
    assert struct.unpack(">II", chunks[2][1]) == (3, 0)
    numbered = [struct.unpack(">I", data[:4])[0] for kind, data in chunks if kind in (b"fcTL", b"fdAT")]
    assert numbered == [0, 1, 2, 3, 4]


def _delays(clip: bytes) -> list[tuple[int, int]]:
    return [struct.unpack(">HH", data[20:24]) for kind, data in _chunks(clip) if kind == b"fcTL"]


def test_every_frame_keeps_its_own_delay_and_the_chunks_stay_valid():
    clip = apng_clips.assemble(FRAMES, [40, 1, 3000])

    assert _delays(clip) == [(40, 1000), (1, 1000), (3000, 1000)]
    chunks = _chunks(clip)
    assert [kind for kind, _ in chunks].count(b"fcTL") == 3
    numbered = [struct.unpack(">I", data[:4])[0] for kind, data in chunks if kind in (b"fcTL", b"fdAT")]
    assert numbered == [0, 1, 2, 3, 4]


def test_the_pixels_of_every_frame_are_copied_unchanged():
    clip = apng_clips.assemble(FRAMES, [40] * 3)

    data = [data for kind, data in _chunks(clip) if kind in (b"IDAT", b"fdAT")]
    pixels = [data[0], *(part[4:] for part in data[1:])]
    assert pixels == [dict(_chunks(frame))[b"IDAT"] for frame in FRAMES]


def test_one_frame_makes_a_one_frame_apng():
    chunks = _chunks(apng_clips.assemble(FRAMES[:1], [40]))

    assert struct.unpack(">II", dict(chunks)[b"acTL"]) == (1, 0)
    assert [kind for kind, _ in chunks].count(b"fcTL") == 1


@pytest.mark.parametrize("frame", [b"", b"GIF89a" + b"x" * 40, SIGNATURE + b"short"])
def test_input_that_is_not_a_png_is_rejected(frame):
    with pytest.raises(ValueError):
        apng_clips.assemble([FRAMES[0], frame], [40, 40])


def test_no_frames_and_frames_of_different_sizes_are_rejected():
    with pytest.raises(ValueError):
        apng_clips.assemble([], [])
    with pytest.raises(ValueError):
        apng_clips.assemble(FRAMES, [40, 40])
    with pytest.raises(ValueError):
        apng_clips.assemble([FRAMES[0], indexed_png(bytes(8), 2)], [40, 40])


def _ffmpeg_writing(
    monkeypatch, commands: list[list[str]], frames: dict[int, bytes], greys: dict[int, bytes] | None = None
) -> None:
    """Plays ffmpeg: writes ``frames`` (milliseconds into the clip to PNG), or ``greys`` when it is asked for grey
    frames, named as ``-frame_pts`` names them."""

    def run(command: list[str], **kwargs: Any) -> None:
        commands.append(command)
        assert kwargs["check"] is True
        assert "shell" not in kwargs
        written = greys if greys is not None and command[command.index("-pix_fmt") + 1] == "gray" else frames
        for time, frame in written.items():
            Path(command[-1] % time).write_bytes(frame)

    monkeypatch.setattr(apng_clips.subprocess, "run", run)


def test_ffmpeg_decodes_only_the_requested_span_into_the_run_directory(tmp_path, monkeypatch):
    commands: list[list[str]] = []
    _ffmpeg_writing(monkeypatch, commands, {0: FRAMES[0], 40: FRAMES[1], 120: FRAMES[2]})

    sizes = apng_clips._clip(tmp_path, "/ffmpeg", 4, 1500, 3000)

    assert [command[command.index("-pix_fmt") + 1] for command in commands] == ["gray", "pal8"]
    for command in commands:
        assert command[0] == "/ffmpeg"
        assert command[command.index("-ss") + 1] == "1.500"
        assert command[command.index("-t") + 1] == "1.500"
        assert command[command.index("-i") + 1] == f"{tmp_path}/video.webm"
        assert f"scale={apng_clips.FRAME_WIDTH}:" in command[command.index("-vf") + 1]
        assert "-r" not in command
        assert command[command.index("-fps_mode") + 1] == "passthrough"
        assert command[command.index("-frame_pts") + 1] == "1"
        assert command[command.index("-enc_time_base") + 1] == "1/1000"
        assert command[-1].startswith(f"{tmp_path}/")
    for name, size in zip(("clip-04.png", "compare-04.png"), sizes, strict=True):
        clip = (tmp_path / name).read_bytes()
        assert len(clip) == size
        assert struct.unpack(">II", dict(_chunks(clip))[b"acTL"]) == (3, 0)
        assert _delays(clip) == [(40, 1000), (80, 1000), (1380, 1000)]
    assert sorted(tmp_path.iterdir()) == [tmp_path / "clip-04.png", tmp_path / "compare-04.png"]


def test_every_frame_of_the_first_second_is_kept_and_later_ones_are_sampled_at_the_frame_rate(tmp_path, monkeypatch):
    source = {time: indexed_png(bytes([time // 40 % 2] * 12), 4) for time in range(0, 3000, 40)}
    _ffmpeg_writing(monkeypatch, [], source)

    apng_clips._clip(tmp_path, "/ffmpeg", 1, 0, 3000)

    for name in ("clip-01.png", "compare-01.png"):
        delays = [number for number, _ in _delays((tmp_path / name).read_bytes())]
        burst = apng_clips.CLIP_BURST_MS // 40
        assert delays[:burst] == [40] * burst
        period = 1000 // apng_clips.FRAME_RATE
        assert all(period - 40 <= delay <= period + 40 for delay in delays[burst:-1])
        assert len(delays) == burst + (3000 - apng_clips.CLIP_BURST_MS) // period
        assert sum(delays) == 3000


def test_a_clip_is_cut_to_the_longest_span_and_to_the_size_limit_and_its_last_frame_ends_at_the_cut(tmp_path, monkeypatch):
    commands: list[list[str]] = []
    big = indexed_png(random.Random(0).randbytes(60_000), 300)
    _ffmpeg_writing(monkeypatch, commands, {time: big for time in range(0, 6000, 40)})

    sizes = apng_clips._clip(tmp_path, "/ffmpeg", 1, 0, 60_000)

    assert [command[command.index("-t") + 1] for command in commands] == [f"{apng_clips.MAX_SECONDS:.3f}"] * 2
    for name, size in zip(("clip-01.png", "compare-01.png"), sizes, strict=True):
        clip = (tmp_path / name).read_bytes()
        count = struct.unpack(">II", dict(_chunks(clip))[b"acTL"])[0]
        assert 0 < size <= apng_clips.MAX_CLIP_BYTES
        assert 0 < count < 50
        assert [number for number, _ in _delays(clip)] == [40] * count
        assert sum(number for number, _ in _delays(clip)) == 40 * count


def _small_and_big_frames():
    small = {time: indexed_png(bytes([time // 40 % 2] * 12), 4) for time in range(0, 400, 40)}
    big = {time: indexed_png(random.Random(time).randbytes(60_000), 300) for time in range(0, 400, 40)}
    return small, big


def test_the_shown_clip_ends_where_its_grey_twin_is_cut_at_the_size_limit(tmp_path, monkeypatch):
    small, big = _small_and_big_frames()
    _ffmpeg_writing(monkeypatch, [], small, big)

    apng_clips._clip(tmp_path, "/ffmpeg", 1, 0, 400)

    shown, twin = ((tmp_path / name).read_bytes() for name in ("clip-01.png", "compare-01.png"))
    assert 0 < len(_delays(twin)) < 10
    assert sum(number for number, _ in _delays(twin)) == 40 * len(_delays(twin))
    assert _delays(shown) == _delays(twin)


def test_the_shown_clip_cut_before_its_grey_twin_is_not_longer_than_it(tmp_path, monkeypatch):
    small, big = _small_and_big_frames()
    _ffmpeg_writing(monkeypatch, [], big, small)

    apng_clips._clip(tmp_path, "/ffmpeg", 1, 0, 400)

    shown, twin = ((tmp_path / name).read_bytes() for name in ("clip-01.png", "compare-01.png"))
    assert sum(number for number, _ in _delays(twin)) == 400
    assert 0 < sum(number for number, _ in _delays(shown)) < 400


def _grey_png(level: int) -> bytes:
    rows = (b"\x00" + bytes([level]) * 4) * 2
    header = struct.pack(">IIBBBBB", 4, 2, 8, 0, 0, 0, 0)
    return SIGNATURE + _chunk(b"IHDR", header) + _chunk(b"IDAT", zlib.compress(rows)) + _chunk(b"IEND", b"")


def _lag(tmp_path, monkeypatch, levels: list[int], flash: str | None) -> int:
    if flash is not None:
        (tmp_path / apng_clips.FLASH_FILE).write_text(flash)

    def run(command: list[str], **kwargs: Any) -> None:
        assert command[command.index("-i") + 1] == f"{tmp_path}/video.webm"
        for index, level in enumerate(levels):
            Path(command[-1] % (index + 1)).write_bytes(_grey_png(level))

    monkeypatch.setattr(apng_clips.subprocess, "run", run)
    return apng_clips._video_lag(tmp_path, "/ffmpeg")


def test_the_video_lag_is_when_the_driver_flash_ended_less_when_the_video_saw_it_end(tmp_path, monkeypatch):
    levels = [255] * 5 + [0] * 7 + [255] * 20
    assert _lag(tmp_path, monkeypatch, levels, '{"flash_end_ms": 1135}') == 1135 - 12 * 40
    # A video that starts during the flash begins with dark frames.
    assert _lag(tmp_path, monkeypatch, [0] * 6 + [255] * 20, '{"flash_end_ms": 1135}') == 1135 - 6 * 40
    assert _lag(tmp_path, monkeypatch, levels, '{"flash_end_ms": 100}') == 0
    assert _lag(tmp_path, monkeypatch, levels, '{"flash_end_ms": 99999}') == apng_clips.MAX_LAG_MS
    assert list(tmp_path.iterdir()) == [tmp_path / apng_clips.FLASH_FILE]


@pytest.mark.parametrize(
    ("levels", "flash"),
    [
        ([255] * 20, '{"flash_end_ms": 1135}'),
        ([255] * 5 + [0] * 15, '{"flash_end_ms": 1135}'),
        ([255] * 5 + [0] * 5 + [255] * 5, None),
        ([255] * 5 + [0] * 5 + [255] * 5, "not json"),
        ([255] * 5 + [0] * 5 + [255] * 5, '{"flash_end_ms": "1135"}'),
        ([255] * 5 + [0] * 5 + [255] * 5, '{"flash_end_ms": 1.5}'),
        ([255] * 5 + [0] * 5 + [255] * 5, "{}"),
    ],
)
def test_without_a_usable_flash_the_usual_video_lag_is_assumed(tmp_path, monkeypatch, levels, flash):
    assert _lag(tmp_path, monkeypatch, levels, flash) == apng_clips.DEFAULT_LAG_MS


def test_the_logged_span_is_moved_back_by_the_video_lag_and_a_lead_and_never_before_the_start(tmp_path, monkeypatch):
    cut: list[tuple[int, int, int]] = []
    monkeypatch.setattr(apng_clips, "_FFMPEG", "/bin/true")
    monkeypatch.setattr(apng_clips, "_video_lag", lambda run_dir, ffmpeg: 300)
    monkeypatch.setattr(apng_clips, "_clip", lambda run_dir, ffmpeg, step, start, end: cut.append((step, start, end)) or (0, 0))

    apng_clips.main([str(tmp_path), "1:1000:2000", "2:100:900", "3:0:100"])

    shift = 300 + apng_clips.CLIP_LEAD_MS
    assert cut == [(1, 1000 - shift, 2000 - shift), (2, 0, 900 - shift)]
