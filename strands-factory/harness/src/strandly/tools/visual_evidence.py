"""The ``publish_visual_evidence`` tool: base and head screenshots of one demo, side by side, as a PR artifact.

The demonstrator subagent drives the base build with ``computer`` and replays the same actions on the
head build. This tool reads both runs' ``actions.jsonl`` and step screenshots from the sandbox itself, so
the model never supplies image bytes or HTML, builds one page with :func:`build_evidence_page` and hands it
to ``publish_artifact``, which sanitizes it like every other page.

A step is marked as differing when its two screenshots are not byte for byte the same, or when its two
motion clips differ. The clips are compared by brightness, in each clip's grey twin (``compare-NN.png``, 256
levels, made from the same video frames as the shown clip). The shown clip has 256 colours in steps of 36 to 85 levels, so
the video codec's noise can move a whole flat area to the next colour, which cannot be told from a change. A clip
differs when some frame of one has a tile of ``MOTION_TILE`` x ``MOTION_TILE`` pixels of which at least
``MOTION_TILE_PIXELS`` are further than ``MOTION_BRIGHTNESS_DISTANCE`` levels from every pixel the other clip shows in that place within
``MOTION_SHIFT_MS`` of the frame (the two runs' timing differs by a frame or so, and an animation caught at another
moment shows the same brightness in the same places). The codec's noise is a few levels. A change of colour that keeps
the brightness is not seen; the screenshots show it. Only the time both clips cover is compared: a replay is paced to the base run's
gaps between actions, capped at 6 s, and a clip can be cut by its time or size limit, so one clip may be longer
than the other. A change that lasts 50 ms, like a scrollbar that flashes while a menu opens, is in the clips and differs, because they
keep every frame of the first second after the action. Animations, clocks and random data mark a step too; the page
says so. A motion clip is an animated PNG that ``apng_clips.py`` cuts in the sandbox from the run's ``video.webm``
between the step's ``video_ms`` offset (taken when the action starts) and the next logged one that is not a
``wait``; a ``wait`` has no clip, its time belongs to the clip of the step before it. When the images do not fit in
the page, the clips go first (those of steps that differ last) and the page names them; then the steps that differ
and the steps with a note are kept first, then the others in order, and the page names the steps it left out.
"""

from __future__ import annotations

import asyncio
import base64
import html
import json
import re
import shlex
import struct
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from strandly.tools import apng_clips
from strandly.tools.computer import _RUN, VISUAL_DIR
from strandly.tools.github_client import _rest_call
from strandly.tools.pr_picture import Rest, _result, publish_artifact
from strandly.tools.pr_picture_page import MAXIMUM_LISTED_FILES, MAXIMUM_PAGE_BYTES

if TYPE_CHECKING:
    from strands.sandbox.base import Sandbox

    from strandly.core.config import GitHubSettings

VISUAL_EVIDENCE_TOOL_NAME = "publish_visual_evidence"
ARTIFACT_NAME = "Visual Verify"
# `build_page` wraps the page in a notice and a table of up to MAXIMUM_LISTED_FILES changed files.
PAGE_RESERVE_BYTES = MAXIMUM_LISTED_FILES * 1_000
PAGE_BUDGET_BYTES = MAXIMUM_PAGE_BYTES - PAGE_RESERVE_BYTES
MAXIMUM_SUMMARY_CHARACTERS = 2_000
CLIP_TIMEOUT_SECONDS = 180
MOTION_SHIFT_MS = 250
MOTION_TILE = 4
MOTION_TILE_PIXELS = 4
MOTION_BRIGHTNESS_DISTANCE = 40
MAXIMUM_CLIP_PIXELS = 1_000_000

_SCREENSHOT = re.compile(r"step-[0-9]{2,}\.png")
_PNG = b"\x89PNG\r\n\x1a\n"
_JPEG = b"\xff\xd8\xff"
_SCRIPT = Path(apng_clips.__file__)
_DIFFERS_COLOR, _SAME_COLOR = "#b91c1c", "#6b7280"

_DESCRIPTION = (
    f"Publish the base and head screenshots of a demo as the `{ARTIFACT_NAME}` artifact of a pull request. "
    "Name the two runs you made with `computer` (`base_run`, and `head_run` from `replay`). The tool reads "
    f"their logs and screenshots from {VISUAL_DIR}/<run>/ itself, builds the page, marks the steps where "
    "the two differ, and uploads it for the head commit. `summary` is a short plain-text account of what "
    "you saw. Steps also show a short motion clip of what happened between that action and the next one. "
    "Returns the artifact link."
)
_SCHEMA = {
    "json": {
        "type": "object",
        "properties": {
            "repository": {"type": "string", "description": "The repository as owner/name."},
            "number": {"type": "integer", "description": "The pull request number."},
            "head_sha": {
                "type": "string",
                "description": "The full 40-character head commit of the PR.",
            },
            "base_run": {
                "type": "string",
                "description": "The run name of the base build's session.",
            },
            "head_run": {
                "type": "string",
                "description": "The run name of the head build's replay.",
            },
            "summary": {
                "type": "string",
                "description": f"Plain text, at most {MAXIMUM_SUMMARY_CHARACTERS} characters: what changed on screen.",
            },
        },
        "required": ["repository", "number", "head_sha", "base_run", "head_run", "summary"],
    }
}


class EvidenceError(ValueError):
    pass


@dataclass(frozen=True)
class Run:
    """One run's log entries, its screenshots (step number to PNG or JPEG bytes), its motion clips (APNG bytes)
    and their grey twins that the comparison reads."""

    name: str
    entries: Sequence[Mapping[str, Any]]
    images: Mapping[int, bytes]
    clips: Mapping[int, bytes] = field(default_factory=dict)
    twins: Mapping[int, bytes] = field(default_factory=dict)
    clip_error: str = ""


@dataclass(frozen=True)
class _Row:
    step: int
    label: str
    notes: Sequence[str]
    base: bytes | None
    head: bytes | None
    base_clip: bytes | None = None
    head_clip: bytes | None = None
    motion_differs: bool = False
    show_clips: bool = False

    @property
    def has_clips(self) -> bool:
        return self.base_clip is not None and self.head_clip is not None

    @property
    def differs(self) -> bool:
        return self.base != self.head or self.motion_differs


def parse_log(raw: bytes, run: str) -> list[dict[str, Any]]:
    """The entries of one ``actions.jsonl``; a log that is not the computer tool's, or has no launch, is an error."""
    try:
        entries = [json.loads(line) for line in raw.decode().splitlines() if line.strip()]
        for entry in entries:
            valid = (
                type(entry["step"]) is int
                and isinstance(entry["action"], str)
                and isinstance(entry.get("note"), (str, type(None)))
                and (entry.get("video_ms") is None or (type(entry["video_ms"]) is int and entry["video_ms"] >= 0))
                and isinstance(entry.get("args") or {}, dict)
                and (entry.get("screenshot") is None or _SCREENSHOT.fullmatch(entry["screenshot"]))
            )
            if not valid:
                raise TypeError
    except (ValueError, KeyError, TypeError) as error:
        raise EvidenceError(
            f"{VISUAL_DIR}/{run}/actions.jsonl is not a computer action log"
        ) from error
    if not entries or entries[0]["action"] != "launch":
        raise EvidenceError(f"run {run} has no logged launch")
    return entries


def _describe(entry: Mapping[str, Any]) -> str:
    action, args = str(entry["action"]), entry.get("args") or {}
    if action == "launch":
        return "open the app"
    if action == "click":
        return f"click at {args.get('x')}, {args.get('y')}"
    if action == "type":
        return f"type “{str(args.get('text'))[:80]}”"
    if action == "key":
        return f"press {args.get('name')}"
    if action == "wait":
        return f"wait {args.get('seconds')} s"
    return action


def _frames(clip: bytes) -> list[tuple[int, int, bytes]]:
    """The start and end in milliseconds and the pixel bytes of every frame of a clip made by ``apng_clips.py``."""
    width, height = struct.unpack(">II", clip[16:24])
    if width * height > MAXIMUM_CLIP_PIXELS:
        raise ValueError("a clip is too large to compare")
    packed: list[bytes] = []
    delays: list[int] = []
    offset = 8
    while offset < len(clip):
        length, kind = struct.unpack(">I4s", clip[offset : offset + 8])
        body = clip[offset + 8 : offset + 8 + length]
        if kind == b"fcTL":
            packed.append(b"")
            number, denominator = struct.unpack(">HH", body[20:24])
            delays.append(number * 1000 // (denominator or 100))
        elif kind in (b"IDAT", b"fdAT"):
            if not packed:
                raise ValueError("a clip has image data before its first frame header")
            packed[-1] += body[4:] if kind == b"fdAT" else body
        offset += 12 + length
    frames, start = [], 0
    for data, delay in zip(packed, delays, strict=True):
        raw = zlib.decompressobj().decompress(data, (width + 1) * height)
        rows = [raw[row : row + width + 1] for row in range(0, (width + 1) * height, width + 1)]
        if len(raw) != (width + 1) * height or any(row[0] for row in rows):
            raise ValueError("a clip frame is not made of unfiltered rows")
        frames.append((start, start + delay, b"".join(row[1:] for row in rows)))
        start += delay
    return frames


def _tiles(frame: bytes, width: int) -> list[bytes]:
    rows = [frame[row : row + width] for row in range(0, len(frame), width)]
    return [
        b"".join(row[left : left + MOTION_TILE] for row in rows[top : top + MOTION_TILE])
        for top in range(0, len(rows), MOTION_TILE)
        for left in range(0, width, MOTION_TILE)
    ]


def _unexplained(
    frames: list[tuple[int, int, bytes]], others: list[tuple[int, int, bytes]], width: int, end: int
) -> bool:
    """Whether some frame before ``end`` has a tile of which ``MOTION_TILE_PIXELS`` pixels are further than
    ``MOTION_BRIGHTNESS_DISTANCE`` from every pixel the other clip shows in that place within ``MOTION_SHIFT_MS``.
    A short-lived change brings brightness (a scrollbar) that the other clip's frames around that time do not have
    in the place. A quarter of a tile is enough: a scrollbar of 5 pixels at the clip's size fills one or two columns
    of a tile."""
    other_tiles = [(start, stop, _tiles(frame, width)) for start, stop, frame in others]
    for start, _, frame in frames:
        if start >= end:
            break
        near = [
            tiles
            for first, stop, tiles in other_tiles
            if first <= start + MOTION_SHIFT_MS and stop > start - MOTION_SHIFT_MS
        ]
        for position, tile in enumerate(_tiles(frame, width)):
            if any(tile == tiles[position] for tiles in near):
                continue
            shown = {
                level
                for tiles in near
                for seen in set(tiles[position])
                for level in range(seen - MOTION_BRIGHTNESS_DISTANCE, seen + MOTION_BRIGHTNESS_DISTANCE + 1)
            }
            if sum(pixel not in shown for pixel in tile) >= MOTION_TILE_PIXELS:
                return True
    return False


def _motion_differs(base: bytes | None, head: bytes | None) -> bool:
    """Whether two grey twin clips differ; ``False`` when either is missing."""
    if base is None or head is None or base == head:
        return False
    try:
        if base[24:26] != b"\x08\x00" or base[16:26] != head[16:26]:
            return True
        one, other = _frames(base), _frames(head)
        width, end = struct.unpack(">I", base[16:20])[0], min(one[-1][1], other[-1][1])
        return _unexplained(one, other, width, end) or _unexplained(other, one, width, end)
    except (ValueError, IndexError, struct.error, zlib.error):
        return True


def _rows(base: Run, head: Run) -> list[_Row]:
    rows: list[_Row] = []
    for entry in base.entries:
        if entry.get("screenshot"):
            step = entry["step"]
            rows.append(
                _Row(
                    step, _describe(entry), [], base.images.get(step), head.images.get(step),
                    base.clips.get(step), head.clips.get(step),
                    _motion_differs(base.twins.get(step), head.twins.get(step)),
                )
            )
        elif entry.get("note") and rows:
            last = rows[-1]
            rows[-1] = replace(last, notes=[*last.notes, entry["note"]])
    return rows


def _data_uri(image: bytes) -> str:
    if image.startswith(_PNG):
        kind = "png"
    elif image.startswith(_JPEG):
        kind = "jpeg"
    else:
        raise EvidenceError("a screenshot is neither a PNG nor a JPEG")
    return f"data:image/{kind};base64,{base64.b64encode(image).decode()}"


def _cell(image: bytes | None, alt: str, differs: bool) -> str:
    border = _DIFFERS_COLOR if differs else "#d1d5db"
    if image is None:
        return f'<td style="padding:8px;vertical-align:top;color:{_DIFFERS_COLOR}">No screenshot in this run.</td>'
    return (
        '<td style="padding:8px;vertical-align:top">'
        f'<img src="{_data_uri(image)}" alt="{html.escape(alt)}" '
        f'style="display:block;width:100%;height:auto;border:2px solid {border}"></td>'
    )


def _render_row(row: _Row) -> str:
    color = _DIFFERS_COLOR if row.differs else _SAME_COLOR
    badge = "DIFFERS" if row.differs else "same"
    background = "#fef2f2" if row.differs else "#ffffff"
    notes = "".join(
        f'<p style="margin:8px 0 0;color:#1f2937"><strong>Note:</strong> {html.escape(note)}</p>'
        for note in row.notes
    )
    motion = (
        '<tr><th style="text-align:left;padding:4px 8px">Base (motion)</th>'
        '<th style="text-align:left;padding:4px 8px">Head (motion)</th></tr>'
        f"<tr>{_cell(row.base_clip, f'Base, step {row.step}, motion', row.differs)}"
        f"{_cell(row.head_clip, f'Head, step {row.step}, motion', row.differs)}</tr>"
        if row.show_clips
        else ""
    )
    return (
        f'<section style="margin:0 0 20px;padding:12px;border:2px solid {color};border-radius:6px;'
        f'background:{background}">'
        f'<h2 style="margin:0 0 8px;font:600 16px/1.4 system-ui,sans-serif;color:#1f2937">'
        f"Step {row.step}: {html.escape(row.label)} "
        f'<span style="padding:2px 8px;border-radius:4px;background:{color};color:#ffffff;font-size:13px">'
        f"{badge}</span></h2>"
        '<table style="width:100%;table-layout:fixed;border-collapse:collapse">'
        f"{motion}"
        '<tr><th style="text-align:left;padding:4px 8px">Base</th>'
        '<th style="text-align:left;padding:4px 8px">Head</th></tr>'
        f"<tr>{_cell(row.base, f'Base, step {row.step}', row.differs)}"
        f"{_cell(row.head, f'Head, step {row.step}', row.differs)}</tr></table>{notes}</section>"
    )


def _step_list(rows: Sequence[_Row]) -> str:
    return ", ".join(f"{row.step}" + (" (differs)" if row.differs else "") for row in rows)


def build_evidence_page(base: Run, head: Run, summary: str, budget: int = PAGE_BUDGET_BYTES) -> str:
    """The page for two runs: each step's base and head screenshot side by side, notes, differing steps marked."""
    rows = _rows(base, head)
    if not rows:
        raise EvidenceError(f"run {base.name} has no screenshots")
    differing = [row.step for row in rows if row.differs]
    heading = (
        '<h1 style="margin:0 0 8px;font:700 22px/1.3 system-ui,sans-serif;color:#1f2937">Visual Verify</h1>'
        f'<p style="margin:0 0 8px;color:#1f2937">{html.escape(summary)}</p>'
        f'<p style="margin:0 0 8px;color:#1f2937"><strong>{len(differing)} of {len(rows)} steps differ'
        f"{': ' + ', '.join(map(str, differing)) if differing else ''}.</strong> "
        f"Base run {html.escape(base.name)}, head run {html.escape(head.name)}. A step differs when its two "
        "screenshots are not identical or its two motion clips differ clearly, so animations, clocks and "
        "random data mark a step too.</p>"
    )
    for run in (base, head):
        if run.clip_error:
            heading += (
                f'<p style="margin:0 0 8px;color:{_DIFFERS_COLOR}">No motion clips for run '
                f"{html.escape(run.name)}: {html.escape(run.clip_error)}</p>"
            )
    kept: list[_Row] = []
    used = len(heading.encode()) + 2_100 + 20 * len(rows)
    for row in sorted(rows, key=lambda r: (not (r.differs or r.notes), r.step)):
        size = len(_render_row(row).encode())
        if used + size <= budget:
            kept.append(row)
            used += size
    if not kept:
        raise EvidenceError("the screenshots are too large to fit one step in the page")
    shown: set[int] = set()
    for row in sorted((row for row in kept if row.has_clips), key=lambda r: (not r.differs, r.step)):
        extra = len(_render_row(replace(row, show_clips=True)).encode()) - len(_render_row(row).encode())
        if used + extra <= budget:
            shown.add(row.step)
            used += extra
    kept = sorted(
        (replace(row, show_clips=row.step in shown) for row in kept), key=lambda r: r.step
    )
    kept_steps = {row.step for row in kept}
    left_out = [row for row in rows if row.step not in kept_steps]
    no_clips = [row for row in kept if row.has_clips and not row.show_clips]
    omitted = "".join(
        f'<p style="margin:0 0 16px;color:{_DIFFERS_COLOR}"><strong>Left out to keep the page under '
        f"{MAXIMUM_PAGE_BYTES // 1_000_000} MB:</strong> {what} {_step_list(rows_)}.</p>"
        for what, rows_ in (("steps", left_out), ("motion clips of steps", no_clips))
        if rows_
    )
    body = heading + omitted + "".join(_render_row(row) for row in kept)
    return f'<div style="font:15px/1.5 system-ui,sans-serif">{body}</div>'


def _spans(entries: Sequence[Mapping[str, Any]]) -> list[tuple[int, int, int]]:
    """``(step, start, end)`` in video milliseconds: from each screenshot step to the next logged offset.

    A ``wait`` is time the previous step's effect plays out in, so it has no clip of its own and the clip of the
    step before it runs on through it, to the first offset of a step that is not a ``wait``.
    """
    timed = [entry for entry in entries if entry.get("video_ms") is not None]
    spans = []
    for index, entry in enumerate(timed):
        if not entry.get("screenshot") or entry.get("action") == "wait":
            continue
        following = next((later for later in timed[index + 1 :] if later.get("action") != "wait"), None)
        if following and following["video_ms"] > entry["video_ms"]:
            spans.append((entry["step"], entry["video_ms"], following["video_ms"]))
    return spans


async def _load_clips(
    sandbox: Sandbox, run_dir: str, entries: Sequence[Mapping[str, Any]]
) -> tuple[dict[int, bytes], dict[int, bytes], str]:
    """Make the run's motion clips and their grey twins in the sandbox and read them back; the reason when that fails."""
    spans = _spans(entries)
    if not spans:
        return {}, {}, ""
    script = f"{run_dir}/{_SCRIPT.name}"
    await sandbox.write_file(script, _SCRIPT.read_bytes())
    command = " ".join(
        ["python3", shlex.quote(script), shlex.quote(run_dir), *(shlex.quote(f"{s}:{a}:{b}") for s, a, b in spans)]
    )
    done = await sandbox.execute(command, timeout=CLIP_TIMEOUT_SECONDS)
    if done.exit_code != 0:
        return {}, {}, (done.stderr or done.stdout).strip()[-200:]
    clips: dict[int, bytes] = {}
    twins: dict[int, bytes] = {}
    wanted = {step for step, _, _ in spans}
    for line in done.stdout.splitlines():
        words = line.split()
        if len(words) != 3 or not all(word.isdecimal() for word in words):
            return {}, {}, "the clip script printed an unexpected line"
        step, clip_size, twin_size = (int(word) for word in words)
        if step in wanted and 0 < clip_size <= apng_clips.MAX_CLIP_BYTES and 0 < twin_size <= apng_clips.MAX_CLIP_BYTES:
            clip = await sandbox.read_file(f"{run_dir}/clip-{step:02d}.png")
            twin = await sandbox.read_file(f"{run_dir}/compare-{step:02d}.png")
            if len(clip) <= apng_clips.MAX_CLIP_BYTES and len(twin) <= apng_clips.MAX_CLIP_BYTES:
                clips[step], twins[step] = clip, twin
    return clips, twins, ""


async def load_run(sandbox: Sandbox, name: str) -> Run:
    run_dir = f"{VISUAL_DIR}/{name}"
    try:
        entries = parse_log(await sandbox.read_file(f"{run_dir}/actions.jsonl"), name)
    except FileNotFoundError as error:
        raise EvidenceError(f"run {name} has no actions.jsonl") from error
    images: dict[int, bytes] = {}
    clips, twins, clip_error = await _load_clips(sandbox, run_dir, entries)
    for entry in entries:
        if entry.get("screenshot"):
            png = f"{run_dir}/{entry['screenshot']}"
            for path in (f"{png[:-4]}.jpg", png):
                try:
                    images[entry["step"]] = await sandbox.read_file(path)
                    break
                except FileNotFoundError:
                    continue
    return Run(name, entries, images, clips, twins, clip_error)


async def publish_visual_evidence(
    gh: GitHubSettings,
    sandbox: Sandbox,
    repository: str,
    number: int,
    head_sha: str,
    base_run: str,
    head_run: str,
    summary: str,
    rest: Rest = _rest_call,
) -> dict[str, Any]:
    for run in (base_run, head_run):
        if not isinstance(run, str) or not _RUN.fullmatch(run):
            return _result(
                "error",
                "run must be 1-64 letters, digits, '.', '_' or '-', starting with a letter or digit",
            )
    if base_run == head_run:
        return _result("error", "base_run and head_run must be different runs")
    if (
        not isinstance(summary, str)
        or not summary.strip()
        or len(summary) > MAXIMUM_SUMMARY_CHARACTERS
    ):
        return _result(
            "error", f"summary must be 1-{MAXIMUM_SUMMARY_CHARACTERS} characters of plain text"
        )
    try:
        page = build_evidence_page(
            await load_run(sandbox, base_run), await load_run(sandbox, head_run), summary.strip()
        )
    except EvidenceError as error:
        return _result("error", str(error))
    return await asyncio.to_thread(
        publish_artifact, gh, repository, number, head_sha, ARTIFACT_NAME, page, rest
    )


def make_visual_evidence_tool(gh: GitHubSettings, sandbox: Sandbox) -> Any:
    from strands import tool

    @tool(name=VISUAL_EVIDENCE_TOOL_NAME, description=_DESCRIPTION, inputSchema=_SCHEMA)
    async def publish_visual_evidence_tool(
        repository: str, number: int, head_sha: str, base_run: str, head_run: str, summary: str
    ) -> dict[str, Any]:
        return await publish_visual_evidence(
            gh, sandbox, repository, number, head_sha, base_run, head_run, summary
        )

    return publish_visual_evidence_tool
