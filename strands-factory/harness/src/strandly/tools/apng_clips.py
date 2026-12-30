"""Cut short animated PNG clips out of a run's ``video.webm``. It runs inside the sandbox, never on the host.

    python3 apng_clips.py <run-dir> <step>:<start-ms>:<end-ms> ...

For each span the Playwright ffmpeg (no GIF encoder, no APNG muxer) decodes the video to small PNG frames twice,
in a fixed 256-colour palette without dithering (the clip that is shown) and in 256 levels of grey (its twin that
the comparison reads, because the codec's noise moves a flat colour to a neighbouring palette colour, 36 to 85
levels away, but a grey by a few levels). Each keeps every frame the video has in the first ``CLIP_BURST_MS`` of the
clip (a change that lasts 50 ms, such as a scrollbar that flashes while a menu opens, is one or two frames) and then
one per ``FRAME_RATE``-th of a second, and :func:`assemble` copies their image data into one APNG,
``<run-dir>/clip-NN.png`` and ``<run-dir>/compare-NN.png``, each frame shown from its time to the next frame's
(ffmpeg names each file by the frame's time). Frames are added until the clip has ``MAX_CLIP_BYTES``; the last one
is shown until the cut. The twin is made first and the shown clip keeps only the frames before the twin's cut, so it
never covers more time than the twin. Nothing is decoded here. A one-frame clip is a one-frame APNG, which browsers show as a still.
The logged offsets are on the driver's clock and are taken when an action starts. The video's clock starts
later, 860 to 900 ms in eight runs in the sandbox image, which :func:`_video_lag` measures from the black flash
the driver makes at the start of the run; a span is moved earlier by that lag (at most ``MAX_LAG_MS``) and by
``CLIP_LEAD_MS``, so a clip begins just before the action's effect. When the flash is not found in the video (no
dark frame, or one that never turns light again) the lag is ``DEFAULT_LAG_MS``.
Only the standard library is used, ffmpeg runs without a shell, and every file is written under ``<run-dir>``.
One line ``<step> <clip bytes> <twin bytes>`` is printed per step written.
"""

from __future__ import annotations

import glob
import json
import struct
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path

FRAME_WIDTH = 400
FRAME_RATE = 8
CLIP_BURST_MS = 1000
CLIP_LEAD_MS = 150
DEFAULT_LAG_MS = 880
MAX_LAG_MS = 2000
FLASH_FILE = "video-flash.json"
_FLASH_SECONDS = 4
_FLASH_RATE = 25
_DARK = 64
MAX_SECONDS = 6
MAX_CLIP_BYTES = 200_000
FFMPEG_TIMEOUT_SECONDS = 60

_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_FFMPEG = "/opt/ms-playwright/ffmpeg-*/ffmpeg-linux"
_FRAME_OVERHEAD = 64


def _chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def _split(png: bytes) -> tuple[bytes, bytes, bytes]:
    """The IHDR, PLTE and concatenated IDAT data of one PNG; anything else is refused."""
    if not png.startswith(_SIGNATURE):
        raise ValueError("a frame is not a PNG")
    header, palette, pixels, offset = b"", b"", b"", len(_SIGNATURE)
    while offset + 8 <= len(png):
        (length,) = struct.unpack(">I", png[offset : offset + 4])
        kind, data = png[offset + 4 : offset + 8], png[offset + 8 : offset + 8 + length]
        if len(data) != length:
            raise ValueError("a frame is truncated")
        if kind == b"IHDR":
            header = data
        elif kind == b"PLTE":
            palette = data
        elif kind == b"IDAT":
            pixels += data
        offset += 12 + length
    if len(header) != 13 or not pixels or (header[9] == 3) != bool(palette):
        raise ValueError("a frame is not a PNG with a header, a matching palette and pixels")
    return header, palette, pixels


def assemble(frames: list[bytes], delays_ms: list[int]) -> bytes:
    """One APNG that shows ``frames`` (PNG files of the same size), each for its delay in milliseconds."""
    if not frames or len(frames) != len(delays_ms):
        raise ValueError("no frames, or not one delay per frame")
    parts = [_split(frame) for frame in frames]
    header, palette, _ = parts[0]
    if any(part[:2] != (header, palette) for part in parts):
        raise ValueError("the frames differ in size, format or palette")
    width, height = struct.unpack(">II", header[:8])
    out = [_SIGNATURE, _chunk(b"IHDR", header)]
    out += [_chunk(b"PLTE", palette)] if palette else []
    out.append(_chunk(b"acTL", struct.pack(">II", len(parts), 0)))
    sequence = 0
    for index, ((_, _, pixels), delay) in enumerate(zip(parts, delays_ms, strict=True)):
        control = struct.pack(">IIIIIHHBB", sequence, width, height, 0, 0, delay, 1000, 0, 0)
        out.append(_chunk(b"fcTL", control))
        sequence += 1
        if index == 0:
            out.append(_chunk(b"IDAT", pixels))
        else:
            out.append(_chunk(b"fdAT", struct.pack(">I", sequence) + pixels))
            sequence += 1
    out.append(_chunk(b"IEND", b""))
    return b"".join(out)


def _brightness(png: bytes) -> int:
    """The mean of the pixels of an 8-bit grey PNG made without row filters."""
    header, _, pixels = _split(png)
    width = struct.unpack(">I", header[:4])[0]
    raw = zlib.decompress(pixels)
    rows = [raw[start + 1 : start + 1 + width] for start in range(0, len(raw), width + 1)]
    return sum(map(sum, rows)) // max(1, sum(map(len, rows)))


def _video_lag(run_dir: Path, ffmpeg: str) -> int:
    """How far the video's clock is behind the driver's, from the driver's black flash at the start of the run.

    ``video-flash.json`` has the driver's millisecond when the flash ended; the video shows when, by its own
    clock, the first dark frame turned light again. Without the file or such a frame the usual lag is assumed.
    """
    try:
        flash_end = json.loads((run_dir / FLASH_FILE).read_text())["flash_end_ms"]
    except (OSError, ValueError, KeyError, TypeError):
        return DEFAULT_LAG_MS
    if type(flash_end) is not int:
        return DEFAULT_LAG_MS
    with tempfile.TemporaryDirectory(dir=run_dir) as work:
        subprocess.run(
            [
                ffmpeg, "-v", "error", "-t", str(_FLASH_SECONDS), "-i", str(run_dir / "video.webm"), "-an",
                "-r", str(_FLASH_RATE), "-vf", "scale=4:-2", "-pix_fmt", "gray", "-pred", "none",
                "-f", "image2", f"{work}/flash-%03d.png",
            ],
            check=True,
            timeout=FFMPEG_TIMEOUT_SECONDS,
        )
        dark = [_brightness(Path(name).read_bytes()) < _DARK for name in sorted(glob.glob(f"{work}/flash-*.png"))]
    first = dark.index(True) if True in dark else len(dark)
    if False not in dark[first:]:
        return DEFAULT_LAG_MS
    end = first + dark[first:].index(False)
    return min(max(flash_end - end * 1000 // _FLASH_RATE, 0), MAX_LAG_MS)


def _decode(ffmpeg: str, run_dir: Path, work: str, start_ms: int, span_ms: int, pix_fmt: str) -> dict[int, Path]:
    """The video's frames in the span as PNGs of ``pix_fmt``, by their time in the clip in milliseconds."""
    subprocess.run(
        [
            ffmpeg, "-v", "error", "-ss", f"{start_ms / 1000:.3f}", "-t", f"{span_ms / 1000:.3f}",
            "-i", str(run_dir / "video.webm"), "-an", "-fps_mode", "passthrough", "-enc_time_base", "1/1000",
            "-vf", f"scale={FRAME_WIDTH}:-2:sws_dither=none", "-pix_fmt", pix_fmt, "-pred", "none",
            "-frame_pts", "1", "-f", "image2", f"{work}/{pix_fmt}-%d.png",
        ],
        check=True,
        timeout=FFMPEG_TIMEOUT_SECONDS,
    )
    return {int(Path(name).stem.removeprefix(f"{pix_fmt}-")): Path(name) for name in glob.glob(f"{work}/{pix_fmt}-*.png")}


def _keep(frames: dict[int, Path], span_ms: int) -> tuple[list[bytes], list[int]]:
    """The frames to keep, as PNG bytes and delays: all of the burst, then one per ``FRAME_RATE``-th of
    a second, until ``MAX_CLIP_BYTES``; the last frame is shown until the cut or the end of the span."""
    times, images, total, slot, until = [], [], 0, -1, span_ms
    for ms in sorted(frames):
        if ms >= CLIP_BURST_MS:
            if ms * FRAME_RATE // 1000 == slot:
                continue
            slot = ms * FRAME_RATE // 1000
        total += frames[ms].stat().st_size + _FRAME_OVERHEAD
        if total > MAX_CLIP_BYTES:
            until = ms
            break
        times.append(ms)
        images.append(frames[ms].read_bytes())
    ends = [*times[1:], max(until, times[-1] + 1)] if times else []
    return images, [end - time for time, end in zip(times, ends, strict=True)]


def _clip(run_dir: Path, ffmpeg: str, step: int, start_ms: int, end_ms: int) -> tuple[int, int]:
    """Write ``clip-NN.png`` and ``compare-NN.png`` of the span; their sizes, or zeros when no frame is left."""
    span_ms = min(end_ms - start_ms, MAX_SECONDS * 1000)
    sizes, cut = {}, span_ms
    with tempfile.TemporaryDirectory(dir=run_dir) as work:
        for name, pix_fmt in (("compare", "gray"), ("clip", "pal8")):
            decoded = _decode(ffmpeg, run_dir, work, start_ms, span_ms, pix_fmt)
            frames = {ms: path for ms, path in decoded.items() if ms < cut}
            images, delays = _keep(frames, cut)
            if not images:
                return 0, 0
            cut = min(frames) + sum(delays)
            apng = assemble(images, delays)
            (run_dir / f"{name}-{step:02d}.png").write_bytes(apng)
            sizes[name] = len(apng)
    return sizes["clip"], sizes["compare"]


def main(argv: list[str]) -> int:
    run_dir = Path(argv[0])
    (ffmpeg,) = glob.glob(_FFMPEG)
    shift = _video_lag(run_dir, ffmpeg) + CLIP_LEAD_MS
    for span in argv[1:]:
        step, start_ms, end_ms = (int(part) for part in span.split(":"))
        start_ms, end_ms = max(0, start_ms - shift), end_ms - shift
        if start_ms < end_ms:
            sizes = _clip(run_dir, ffmpeg, step, start_ms, end_ms)
            if all(sizes):
                print(step, *sizes)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
