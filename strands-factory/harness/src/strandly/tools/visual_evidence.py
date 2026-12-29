"""The ``publish_visual_evidence`` tool: base and head screenshots of one demo, side by side, as a PR artifact.

The demonstrator subagent drives the base build with ``computer`` and replays the same actions on the
head build. This tool reads both runs' ``actions.jsonl`` and step screenshots from the sandbox itself, so
the model never supplies image bytes or HTML, builds one page with :func:`build_evidence_page` and hands it
to ``publish_artifact``, which sanitizes it like every other page.

A step is marked as differing when its two screenshots are not byte for byte the same. Animations,
clocks and random data therefore mark a step too; the page says so. When the images do not fit in the
page, the steps that differ and the steps with a note are kept first, then the others in order, and the
page names the steps it left out.
"""

from __future__ import annotations

import asyncio
import base64
import html
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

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

_SCREENSHOT = re.compile(r"step-[0-9]{2,}\.png")
_PNG = b"\x89PNG\r\n\x1a\n"
_JPEG = b"\xff\xd8\xff"
_DIFFERS_COLOR, _SAME_COLOR = "#b91c1c", "#6b7280"

_DESCRIPTION = (
    f"Publish the base and head screenshots of a demo as the `{ARTIFACT_NAME}` artifact of a pull request. "
    "Name the two runs you made with `computer` (`base_run`, and `head_run` from `replay`). The tool reads "
    f"their logs and screenshots from {VISUAL_DIR}/<run>/ itself, builds the page, marks the steps where "
    "the two differ, and uploads it for the head commit. `summary` is a short plain-text account of what "
    "you saw. Returns the artifact link."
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
    """One run's log entries and its screenshots (step number to PNG or JPEG bytes)."""

    name: str
    entries: Sequence[Mapping[str, Any]]
    images: Mapping[int, bytes]


@dataclass(frozen=True)
class _Row:
    step: int
    label: str
    notes: Sequence[str]
    base: bytes | None
    head: bytes | None

    @property
    def differs(self) -> bool:
        return self.base != self.head


def parse_log(raw: bytes, run: str) -> list[dict[str, Any]]:
    """The entries of one ``actions.jsonl``; a log that is not the computer tool's, or has no launch, is an error."""
    try:
        entries = [json.loads(line) for line in raw.decode().splitlines() if line.strip()]
        for entry in entries:
            valid = (
                type(entry["step"]) is int
                and isinstance(entry["action"], str)
                and isinstance(entry.get("note"), (str, type(None)))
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


def _rows(base: Run, head: Run) -> list[_Row]:
    rows: list[_Row] = []
    for entry in base.entries:
        if entry.get("screenshot"):
            step = entry["step"]
            rows.append(
                _Row(step, _describe(entry), [], base.images.get(step), head.images.get(step))
            )
        elif entry.get("note") and rows:
            last = rows[-1]
            rows[-1] = _Row(
                last.step, last.label, [*last.notes, entry["note"]], last.base, last.head
            )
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
    return (
        f'<section style="margin:0 0 20px;padding:12px;border:2px solid {color};border-radius:6px;'
        f'background:{background}">'
        f'<h2 style="margin:0 0 8px;font:600 16px/1.4 system-ui,sans-serif;color:#1f2937">'
        f"Step {row.step}: {html.escape(row.label)} "
        f'<span style="padding:2px 8px;border-radius:4px;background:{color};color:#ffffff;font-size:13px">'
        f"{badge}</span></h2>"
        '<table style="width:100%;table-layout:fixed;border-collapse:collapse">'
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
        "screenshots are not identical, so animations, clocks and random data mark a step too.</p>"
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
    kept.sort(key=lambda r: r.step)
    kept_steps = {row.step for row in kept}
    left_out = [row for row in rows if row.step not in kept_steps]
    omitted = (
        f'<p style="margin:0 0 16px;color:{_DIFFERS_COLOR}"><strong>Left out to keep the page under '
        f"{MAXIMUM_PAGE_BYTES // 1_000_000} MB:</strong> steps {_step_list(left_out)}.</p>"
        if left_out
        else ""
    )
    body = heading + omitted + "".join(_render_row(row) for row in kept)
    return f'<div style="font:15px/1.5 system-ui,sans-serif">{body}</div>'


async def load_run(sandbox: Sandbox, name: str) -> Run:
    run_dir = f"{VISUAL_DIR}/{name}"
    try:
        entries = parse_log(await sandbox.read_file(f"{run_dir}/actions.jsonl"), name)
    except FileNotFoundError as error:
        raise EvidenceError(f"run {name} has no actions.jsonl") from error
    images: dict[int, bytes] = {}
    for entry in entries:
        if entry.get("screenshot"):
            png = f"{run_dir}/{entry['screenshot']}"
            for path in (f"{png[:-4]}.jpg", png):
                try:
                    images[entry["step"]] = await sandbox.read_file(path)
                    break
                except FileNotFoundError:
                    continue
    return Run(name, entries, images)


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
