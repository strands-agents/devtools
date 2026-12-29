"""``publish_visual_evidence``: the page of two runs, the size budget, the publish call and the tool's gating."""

from __future__ import annotations

import base64
import json
import random
import re
import shlex
from typing import Any

import pytest
from test_apng_clips import grey_png, indexed_png

from strandly.core.config import Config, GitHubSettings
from strandly.core.constants import SUBAGENT_SCOPABLE_TOOLS
from strandly.core.context import RuntimeContext
from strandly.tools import apng_clips
from strandly.tools.computer import VISUAL_DIR
from strandly.tools.pr_picture_page import (
    MAXIMUM_LISTED_FILES,
    MAXIMUM_PAGE_BYTES,
    ChangedFile,
    build_page,
)
from strandly.tools.toolset import build_tools
from strandly.tools.visual_evidence import (
    ARTIFACT_NAME,
    PAGE_BUDGET_BYTES,
    EvidenceError,
    Run,
    _spans,
    build_evidence_page,
    load_run,
    make_visual_evidence_tool,
    parse_log,
    publish_visual_evidence,
)

HEAD = "a" * 40
SETTINGS = GitHubSettings(allowed_owners=("acme",), internal_owners=("acme",), token="t")
FILES = [{"filename": "src/app.py", "status": "modified", "additions": 3, "deletions": 1}]


def _png(label: str, size: int = 0) -> bytes:
    return b"\x89PNG\r\n\x1a\n" + label.encode() + b"." * size


def _jpeg(label: str) -> bytes:
    return b"\xff\xd8\xff\xe0" + label.encode()


def _log(*entries: dict[str, Any]) -> bytes:
    return ("\n".join(json.dumps(entry) for entry in entries) + "\n").encode()


def _shot(step: int, action: str = "screenshot", **args: Any) -> dict[str, Any]:
    return {
        "step": step,
        "action": action,
        "args": args,
        "screenshot": f"step-{step:02d}.png",
        "note": None,
    }


def _note(step: int, text: str) -> dict[str, Any]:
    return {"step": step, "action": "note", "args": {}, "screenshot": None, "note": text}


def _launch(url: str = "http://127.0.0.1:8000/") -> dict[str, Any]:
    return _shot(1, "launch", url=url)


class _Done:
    def __init__(self, exit_code: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.exit_code, self.stdout, self.stderr = exit_code, stdout, stderr


class FakeSandbox:
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.reads: list[str] = []
        self.commands: list[str] = []
        self.made_clips: dict[int, bytes] = {}
        self.clip_result: _Done | None = None

    async def write_file(self, path: str, content: bytes, **kwargs: Any) -> None:
        self.files[path] = content

    async def execute(self, command: str, **kwargs: Any) -> _Done:
        """Plays ``apng_clips.py``: writes ``made_clips`` and their twins next to the log and reports their sizes."""
        self.commands.append(command)
        if self.clip_result:
            return self.clip_result
        run_dir = shlex.split(command)[2]
        for step, clip in self.made_clips.items():
            self.files[f"{run_dir}/clip-{step:02d}.png"] = self.files[f"{run_dir}/compare-{step:02d}.png"] = clip
        return _Done(stdout="".join(f"{step} {len(clip)} {len(clip)}\n" for step, clip in self.made_clips.items()))

    async def read_file(self, path: str, **kwargs: Any) -> bytes:
        self.reads.append(path)
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path]

    def add_run(self, run: str, entries: list[dict[str, Any]], images: dict[str, bytes]) -> None:
        self.files[f"{VISUAL_DIR}/{run}/actions.jsonl"] = _log(*entries)
        for name, content in images.items():
            self.files[f"{VISUAL_DIR}/{run}/{name}"] = content


class FakeGitHub:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def __call__(self, method: str, path: str, token: str, **options: Any) -> Any:
        self.calls.append({"method": method, "path": path, **options})
        return FILES if method == "GET" else {"number": 9}


def _text(result: dict[str, Any]) -> str:
    return str(result["content"][0]["text"])


def _runs(
    base_images: dict[int, bytes],
    head_images: dict[int, bytes],
    notes: dict[int, str] | None = None,
) -> tuple[Run, Run]:
    steps = sorted(base_images)
    entries: list[dict[str, Any]] = []
    for step in steps:
        entries.append(_launch() if step == steps[0] else _shot(step, "click", x=10, y=20))
        if notes and step in notes:
            entries.append(_note(step, notes[step]))
    head_entries = [entry for entry in entries if entry["action"] != "note"]
    return Run("base-1", entries, base_images), Run("head-1", head_entries, head_images)


def _data_images(page: str) -> list[bytes]:
    return [
        base64.b64decode(match)
        for match in re.findall(r'src="data:image/(?:png|jpeg);base64,([A-Za-z0-9+/=]+)"', page)
    ]


def _through_build_page(page: str) -> str:
    files = [ChangedFile("src/app.py", "modified", 3, 1)]
    return build_page(page, repository="acme/tool", number=7, files=files, total_files=1)


def test_pairs_steps_by_number_shows_notes_and_marks_the_steps_that_differ() -> None:
    base, head = _runs(
        {1: _png("b1"), 2: _png("b2"), 4: _png("b4")},
        {1: _png("b1"), 2: _png("h2"), 4: _png("b4")},
        notes={2: "The count should be 1 after Add."},
    )

    page = build_evidence_page(base, head, "Add now counts")

    assert page.index("Step 1") < page.index("Step 2") < page.index("Step 4")
    assert "1 of 3 steps differ: 2." in page
    assert page.count("DIFFERS") == 1
    assert page.count(">same<") == 2
    assert "The count should be 1 after Add." in page
    assert "Add now counts" in page
    assert _data_images(page) == [
        _png("b1"),
        _png("b1"),
        _png("b2"),
        _png("h2"),
        _png("b4"),
        _png("b4"),
    ]


def test_a_note_belongs_to_the_screenshot_before_it() -> None:
    base, head = _runs(
        {1: _png("a"), 2: _png("b")}, {1: _png("a"), 2: _png("b")}, notes={1: "first look"}
    )

    page = build_evidence_page(base, head, "s")

    assert page.index("Step 1") < page.index("first look") < page.index("Step 2")


def test_a_step_missing_from_the_head_run_is_shown_as_differing() -> None:
    base, head = _runs({1: _png("a"), 2: _png("b")}, {1: _png("a")})

    page = build_evidence_page(base, head, "s")

    assert "1 of 2 steps differ: 2." in page
    assert "No screenshot in this run." in page


def test_the_page_embeds_png_and_jpeg_and_the_sanitizer_keeps_the_images() -> None:
    base, head = _runs({1: _png("a")}, {1: _jpeg("b")})

    published = _through_build_page(build_evidence_page(base, head, "s"))

    assert "data:image/png;base64," in published and "data:image/jpeg;base64," in published
    assert _data_images(published) == [_png("a"), _jpeg("b")]
    assert "DIFFERS" in published
    assert "src/app.py" in published


def test_an_image_that_is_not_a_png_or_jpeg_is_refused() -> None:
    base, head = _runs({1: b"<html>"}, {1: b"<html>"})

    with pytest.raises(EvidenceError, match="neither a PNG nor a JPEG"):
        build_evidence_page(base, head, "s")


def test_the_summary_notes_and_labels_are_escaped() -> None:
    base, head = _runs({1: _png("a")}, {1: _png("b")}, notes={1: "<script>alert(1)</script>"})

    page = build_evidence_page(base, head, "<img src=x onerror=alert(1)>")

    assert "<script>" not in page and "<img src=x" not in page
    assert "&lt;script&gt;" in page and "&lt;img src=x onerror=alert(1)&gt;" in page


def test_steps_that_do_not_fit_are_left_out_in_the_documented_order_and_named() -> None:
    images = {step: _png(f"b{step}", 100_000) for step in range(1, 7)}
    head_images = {**images, 5: _png("h5", 100_000)}
    base, head = _runs(images, head_images, notes={3: "the note"})

    page = build_evidence_page(base, head, "s", budget=700_000)

    assert [n for n in range(1, 7) if f"Step {n}:" in page] == [3, 5]
    assert "Left out to keep the page under 2 MB:</strong> steps 1, 2, 4, 6." in page
    assert page.index("Step 3") < page.index("Step 5")
    assert len(page.encode()) <= 700_000


def test_a_step_that_differs_is_named_when_it_has_to_be_left_out() -> None:
    images = {step: _png(f"b{step}", 100_000) for step in (1, 2, 3)}
    base, head = _runs(
        images, {1: _png("h1", 100_000), 2: _png("h2", 100_000), 3: _png("h3", 100_000)}
    )

    page = build_evidence_page(base, head, "s", budget=700_000)

    assert "steps 3 (differs)." in page


def test_nothing_is_published_when_not_even_one_step_fits() -> None:
    base, head = _runs({1: _png("a", 100_000)}, {1: _png("b", 100_000)})

    with pytest.raises(EvidenceError, match="too large"):
        build_evidence_page(base, head, "s", budget=100_000)


def test_the_default_budget_keeps_the_published_document_under_the_page_limit() -> None:
    images = {step: _png(f"b{step}", 90_000) for step in range(1, 13)}
    base, head = _runs(images, {step: _png(f"h{step}", 90_000) for step in images})
    files = [
        ChangedFile("a/" * 50 + "x" * 140 + str(i), "modified", 100_000, 100_000)
        for i in range(MAXIMUM_LISTED_FILES)
    ]

    page = build_evidence_page(base, head, "s")
    document = build_page(page, repository="acme/tool", number=7, files=files, total_files=5000)

    assert len(page.encode()) <= PAGE_BUDGET_BYTES
    assert len(document.encode()) <= MAXIMUM_PAGE_BYTES
    assert "Left out to keep the page under 2 MB" in document


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"not json\n",
        b'{"step": 1}\n',
        b'{"step": "1", "action": "launch"}\n',
        b"[1]\n",
        b'{"step":1,"action":"launch","screenshot":"../x.png"}\n',
    ],
)
def test_a_log_that_is_not_a_computer_log_is_an_error(raw: bytes) -> None:
    with pytest.raises(EvidenceError):
        parse_log(raw, "r1")


def test_a_log_line_whose_args_are_not_an_object_is_an_error() -> None:
    bad_click = {"step": 2, "action": "click", "args": "x", "screenshot": "step-02.png"}

    with pytest.raises(EvidenceError, match="not a computer action log"):
        parse_log(_log(_launch(), bad_click), "r1")


def test_a_log_without_a_launch_is_an_error() -> None:
    with pytest.raises(EvidenceError, match="no logged launch"):
        parse_log(_log(_note(1, "x")), "r1")


def _sandbox_with_runs(
    base_images: dict[str, bytes] | None = None, head_images: dict[str, bytes] | None = None
) -> FakeSandbox:
    sandbox = FakeSandbox()
    entries = [_launch(), _shot(2, "click", x=5, y=6), _note(3, "Add should count")]
    sandbox.add_run(
        "base-1", entries, base_images or {"step-01.png": _png("b1"), "step-02.png": _png("b2")}
    )
    sandbox.add_run(
        "head-1", entries[:2], head_images or {"step-01.png": _png("b1"), "step-02.png": _png("h2")}
    )
    return sandbox


async def _publish(sandbox: FakeSandbox, github: FakeGitHub, **overrides: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "repository": "acme/tool",
        "number": 7,
        "head_sha": HEAD,
        "base_run": "base-1",
        "head_run": "head-1",
        "summary": "Add now counts.",
        **overrides,
    }
    return await publish_visual_evidence(SETTINGS, sandbox, rest=github, **arguments)  # type: ignore[arg-type]


async def test_publishes_the_page_as_visual_verify_for_the_head_commit() -> None:
    sandbox, github = _sandbox_with_runs(), FakeGitHub()

    result = await _publish(sandbox, github)

    upload = github.calls[-1]
    assert upload["method"] == "PUT"
    assert (
        upload["path"] == f"/repos/acme/tool/pulls/7/artifacts/{ARTIFACT_NAME.replace(' ', '%20')}"
    )
    assert upload["body"]["commit_oid"] == HEAD
    body = upload["body"]["body"]
    assert _data_images(body) == [_png("b1"), _png("b1"), _png("b2"), _png("h2")]
    assert (
        "1 of 2 steps differ: 2." in body
        and "Add should count" in body
        and "Add now counts." in body
    )
    assert json.loads(_text(result))["url"] == "https://github.com/acme/tool/pull/7/artifacts/9"
    assert all(path.startswith(f"{VISUAL_DIR}/") for path in sandbox.reads)


async def test_prefers_the_smaller_jpeg_copy_of_a_screenshot() -> None:
    sandbox = _sandbox_with_runs()
    sandbox.files[f"{VISUAL_DIR}/base-1/step-02.jpg"] = _jpeg("b2")
    sandbox.files[f"{VISUAL_DIR}/head-1/step-02.jpg"] = _jpeg("h2")
    github = FakeGitHub()

    await _publish(sandbox, github)

    assert _data_images(github.calls[-1]["body"]["body"])[2:] == [_jpeg("b2"), _jpeg("h2")]


async def test_the_summary_is_escaped_in_the_published_page() -> None:
    github = FakeGitHub()

    await _publish(_sandbox_with_runs(), github, summary="<b onclick=x>hi</b> & more")

    body = github.calls[-1]["body"]["body"]
    assert "&lt;b onclick=x&gt;hi&lt;/b&gt; &amp; more" in body


@pytest.mark.parametrize("run", ["../etc", "a/b", "", ".hidden", "x" * 65, "a b"])
@pytest.mark.parametrize("which", ["base_run", "head_run"])
async def test_run_names_are_validated_like_the_computer_tool_and_nothing_is_read(
    which: str, run: str
) -> None:
    sandbox, github = _sandbox_with_runs(), FakeGitHub()

    result = await _publish(sandbox, github, **{which: run})

    assert result["status"] == "error"
    assert sandbox.reads == [] and github.calls == []


async def test_the_same_run_cannot_be_both_sides() -> None:
    github = FakeGitHub()

    result = await _publish(_sandbox_with_runs(), github, head_run="base-1")

    assert result["status"] == "error" and github.calls == []


@pytest.mark.parametrize("summary", ["", "   ", "x" * 2001])
async def test_an_empty_or_long_summary_is_refused(summary: str) -> None:
    github = FakeGitHub()

    result = await _publish(_sandbox_with_runs(), github, summary=summary)

    assert result["status"] == "error" and github.calls == []


async def test_a_missing_log_is_a_clear_error_and_nothing_is_published() -> None:
    sandbox, github = _sandbox_with_runs(), FakeGitHub()
    del sandbox.files[f"{VISUAL_DIR}/head-1/actions.jsonl"]

    result = await _publish(sandbox, github)

    assert result["status"] == "error"
    assert "run head-1 has no actions.jsonl" in _text(result)
    assert github.calls == []


@pytest.mark.parametrize("raw", [b"{not json\n", b""])
async def test_a_malformed_log_is_a_clear_error_and_nothing_is_published(raw: bytes) -> None:
    sandbox, github = _sandbox_with_runs(), FakeGitHub()
    sandbox.files[f"{VISUAL_DIR}/base-1/actions.jsonl"] = raw

    result = await _publish(sandbox, github)

    assert result["status"] == "error"
    assert "is not a computer action log" in _text(result) or "no logged launch" in _text(result)
    assert github.calls == []


async def test_a_run_without_a_launch_publishes_nothing() -> None:
    sandbox, github = _sandbox_with_runs(), FakeGitHub()
    sandbox.add_run("head-1", [_shot(2, "click", x=1, y=1)], {"step-02.png": _png("h")})

    result = await _publish(sandbox, github)

    assert result["status"] == "error" and "no logged launch" in _text(result)
    assert github.calls == []


async def test_a_run_without_screenshots_publishes_nothing() -> None:
    sandbox, github = _sandbox_with_runs(), FakeGitHub()
    sandbox.add_run(
        "base-2",
        [{"step": 1, "action": "launch", "args": {}, "screenshot": None, "note": None}],
        {},
    )

    result = await _publish(sandbox, github, base_run="base-2")

    assert result["status"] == "error" and "no screenshots" in _text(result)
    assert github.calls == []


async def test_publish_artifact_refusals_come_back_unchanged() -> None:
    github = FakeGitHub()

    result = await _publish(_sandbox_with_runs(), github, head_sha="abc1234")

    assert result["status"] == "error" and "40-character" in _text(result)
    assert github.calls == []


@pytest.fixture
def _no_mcp(monkeypatch: pytest.MonkeyPatch) -> None:
    import strandly.mcp_clients as mcp_clients

    monkeypatch.setattr(mcp_clients, "build_mcp_clients", lambda config: [])


def _tool_names(*, depth: int, github: bool, allowed: frozenset[str] | None = None) -> set[str]:
    values = {"STRANDLY_GITHUB_TOKEN": "t"} if github else {}
    tools = build_tools(
        Config(values=values),
        RuntimeContext(event=None),
        FakeSandbox(),
        spawn_depth=depth,
        allowed_tools=allowed,
    )
    return {str(getattr(tool, "tool_name", "")) for tool in tools}


@pytest.mark.usefixtures("_no_mcp")
@pytest.mark.parametrize(
    ("depth", "github", "present"),
    [(0, True, False), (0, False, False), (1, False, False), (1, True, True), (2, True, True)],
)
def test_the_tool_is_for_subagents_with_github_only(
    depth: int, github: bool, present: bool
) -> None:
    assert ("publish_visual_evidence" in _tool_names(depth=depth, github=github)) is present


@pytest.mark.usefixtures("_no_mcp")
def test_a_scoped_subagent_gets_the_tool_only_when_its_scope_names_it() -> None:
    assert "publish_visual_evidence" in SUBAGENT_SCOPABLE_TOOLS
    assert "publish_visual_evidence" in _tool_names(
        depth=1, github=True, allowed=frozenset({"publish_visual_evidence"})
    )
    assert "publish_visual_evidence" not in _tool_names(
        depth=1, github=True, allowed=frozenset({"shell"})
    )


def test_the_tool_takes_no_image_or_html_argument() -> None:
    spec = make_visual_evidence_tool(SETTINGS, FakeSandbox()).tool_spec
    properties = spec["inputSchema"]["json"]["properties"]

    assert set(properties) == {
        "repository",
        "number",
        "head_sha",
        "base_run",
        "head_run",
        "summary",
    }


async def test_the_registered_tool_refuses_a_bad_run_name_before_reading() -> None:
    sandbox = _sandbox_with_runs()
    tool = make_visual_evidence_tool(SETTINGS, sandbox)

    result = await tool(
        repository="acme/tool",
        number=7,
        head_sha="b" * 40,
        base_run="../x",
        head_run="head-1",
        summary="s",
    )

    assert result["status"] == "error"
    assert sandbox.reads == []


def _grey_clip(*frames: bytes, width: int = 40, delays: list[int] | None = None) -> bytes:
    """A grey clip like the twins ``apng_clips.py`` makes: each frame's bytes are brightness levels."""
    return apng_clips.assemble([grey_png(frame, width) for frame in frames], delays or [125] * len(frames))


def _clip(*frames: bytes, width: int = 40, delays: list[int] | None = None) -> bytes:
    """A grey clip whose frames are made of the levels 0 and 1, which it shows as black and light grey."""
    return _grey_clip(*(frame.translate(_LEVELS) for frame in frames), width=width, delays=delays)


_LEVELS = bytes([0, 200, *range(2, 256)])
QUIET = bytes(1000)
BUSY = bytes(950) + bytes([1]) * 50
NOISY = bytes(999) + b"\x01"


def _timed(entries: list[dict[str, Any]], *offsets: int | None) -> list[dict[str, Any]]:
    return [{**entry, "video_ms": offset} for entry, offset in zip(entries, offsets, strict=True)]


def _clip_runs(
    base_clips: dict[int, bytes],
    head_clips: dict[int, bytes],
    base_twins: dict[int, bytes] | None = None,
    head_twins: dict[int, bytes] | None = None,
) -> tuple[Run, Run]:
    """Two runs with these clips; the twins that the comparison reads are the clips unless they are given."""
    images = {1: _png("s1"), 2: _png("s2")}
    base, head = _runs(images, images)
    return (
        Run(base.name, base.entries, base.images, base_clips, base_clips if base_twins is None else base_twins),
        Run(head.name, head.entries, head.images, head_clips, head_clips if head_twins is None else head_twins),
    )


def test_clips_of_both_runs_are_shown_with_the_stills_kept_and_pass_the_sanitizer() -> None:
    base_clips = {1: _clip(QUIET, QUIET), 2: _clip(QUIET, BUSY)}
    head_clips = {1: _clip(QUIET, QUIET), 2: _clip(QUIET, QUIET)}
    base, head = _clip_runs(base_clips, head_clips)

    page = _through_build_page(build_evidence_page(base, head, "s"))

    assert page.count("Base (motion)") == page.count("Head (motion)") == 2
    assert sorted(_data_images(page)) == sorted(
        [*base.images.values(), *head.images.values(), *base_clips.values(), *head_clips.values()]
    )
    assert re.findall(r'src="(data:image/png;base64,[A-Za-z0-9+/=]+)"', page)


def test_a_step_differs_when_its_clips_differ_clearly_but_not_for_codec_noise() -> None:
    base, head = _clip_runs(
        {1: _clip(QUIET, QUIET), 2: _clip(QUIET, QUIET)},
        {1: _clip(QUIET, NOISY), 2: _clip(QUIET, BUSY)},
    )

    page = build_evidence_page(base, head, "s")

    assert "1 of 2 steps differ: 2." in page
    assert "Step 1: open the app <span" in page and "same</span>" in page


def test_a_change_a_frame_or_two_earlier_or_later_is_not_a_difference_but_a_missing_one_is() -> None:
    q, b = QUIET, BUSY
    base, head = _clip_runs(
        {1: _clip(q, q, b, q, q, q, q), 2: _clip(q, q, b, q, q, q, q)},
        {1: _clip(q, q, q, b, q, q, q), 2: _clip(q, q, q, q, q, q, q)},
    )

    page = build_evidence_page(base, head, "s")

    assert "1 of 2 steps differ: 2." in page

    base, head = _clip_runs({1: _clip(q, q, b, b, b, b, b, b, q)}, {1: _clip(q, q, b, q, q, q, q, q, q)})
    assert "1 of 2 steps differ: 1." in build_evidence_page(base, head, "s")


def _bar(columns: int) -> bytes:
    """A 40 x 25 frame with the left ``columns`` columns in colour 1."""
    return bytes([1] * columns + [0] * (40 - columns)) * 25


def test_an_animation_caught_at_other_moments_is_not_a_difference() -> None:
    base, head = _clip_runs(
        {1: _clip(*map(_bar, (0, 0, 8, 16, 24, 32, 32, 32)), delays=[40] * 8)},
        {1: _clip(*map(_bar, (0, 0, 4, 12, 20, 28, 32, 32)), delays=[40] * 8)},
    )

    assert "0 of 2 steps differ." in build_evidence_page(base, head, "s")


def test_a_small_change_that_lasts_one_frame_is_a_difference() -> None:
    quiet = bytes(200 * 100)
    strip = bytes([0] * 196 + [1] * 4) * 4 + bytes(200 * 96)
    base, head = _clip_runs(
        {1: _clip(*[quiet] * 5, strip, *[quiet] * 5, width=200, delays=[40] * 11)},
        {1: _clip(*[quiet] * 11, width=200, delays=[40] * 11)},
    )

    assert "1 of 2 steps differ: 1." in build_evidence_page(base, head, "s")


def test_frames_are_compared_by_their_time_not_their_number() -> None:
    q, b = QUIET, BUSY
    base = _clip(q, b, q, delays=[1000, 125, 1500])

    near, far = _clip(q, b, q, delays=[1200, 125, 1300]), _clip(q, b, q, delays=[1600, 125, 900])

    assert "0 of 2 steps differ." in build_evidence_page(*_clip_runs({1: base}, {1: near}), "s")
    assert "1 of 2 steps differ: 1." in build_evidence_page(*_clip_runs({1: base}, {1: far}), "s")


def _shown(blue: int) -> bytes:
    """A shown clip of one flat colour whose blue is ``blue`` (a level of the clips' 3-3-2 palette)."""
    palette = bytes([108, 108, 85] if blue == 85 else [144, 144, 170])
    return apng_clips.assemble([indexed_png(bytes(1000), 40, palette)] * 3, [125] * 3)


def test_a_flat_area_that_codec_noise_moves_to_the_next_blue_level_of_the_palette_is_not_a_difference() -> None:
    flat = bytes([128]) * 1000
    twin = _grey_clip(flat, flat, flat)
    nudged = _grey_clip(*[bytes([130]) * 1000] * 3)

    base, head = _clip_runs({1: _shown(85)}, {1: _shown(170)}, {1: twin}, {1: nudged})
    assert "0 of 2 steps differ." in build_evidence_page(base, head, "s")


def test_a_flat_area_that_changes_brightness_clearly_is_a_difference() -> None:
    flat = _grey_clip(*[bytes([128]) * 1000] * 3)
    darker = _grey_clip(*[bytes([128 - 2 * 40]) * 1000] * 3)

    assert "1 of 2 steps differ: 1." in build_evidence_page(*_clip_runs({1: flat}, {1: darker}), "s")


def test_a_clip_cut_by_the_size_limit_is_compared_only_up_to_its_cut() -> None:
    q, b = QUIET, BUSY
    cut = _clip(q, q, q, delays=[100, 100, 200])
    full = _clip(q, q, q, q, b, b, delays=[100, 100, 200, 600, 300, 300])
    held = _clip(q, q, q, delays=[100, 100, 1500])

    assert "0 of 2 steps differ." in build_evidence_page(*_clip_runs({1: cut}, {1: full}), "s")
    assert "1 of 2 steps differ: 1." in build_evidence_page(*_clip_runs({1: held}, {1: full}), "s")


def test_clips_of_unequal_length_are_compared_only_over_the_frames_both_have() -> None:
    q, b = QUIET, BUSY
    # The base run's gap included the model's thinking time, the replay's did not.
    base, head = _clip_runs({1: _clip(*[q] * 20)}, {1: _clip(*[q] * 5)})
    assert "0 of 2 steps differ." in build_evidence_page(base, head, "s")

    base, head = _clip_runs({1: _clip(q, q, b, *[q] * 17)}, {1: _clip(q, q, q, q, q)})
    assert "1 of 2 steps differ: 1." in build_evidence_page(base, head, "s")

    base, head = _clip_runs({1: _clip(q, q, q, q, q)}, {1: _clip(q, q, b, *[q] * 17)})
    assert "1 of 2 steps differ: 1." in build_evidence_page(base, head, "s")


def test_clips_that_are_not_comparable_count_as_different() -> None:
    base, head = _clip_runs({1: _clip(QUIET)}, {1: _clip(bytes(800))})
    assert "1 of 2 steps differ: 1." in build_evidence_page(base, head, "s")

    base, head = _clip_runs({1: _clip(QUIET)}, {1: _clip(QUIET)[:-30]})
    assert "1 of 2 steps differ: 1." in build_evidence_page(base, head, "s")

    # A clip that is not grey (its pixels are palette indexes, not brightness) cannot be compared.
    base, head = _clip_runs({1: _clip(QUIET)}, {1: _shown(85)})
    assert "1 of 2 steps differ: 1." in build_evidence_page(base, head, "s")

    # Image data before the first frame header (a clip not made by apng_clips.py) is malformed, not a crash.
    clip = _clip(QUIET)
    control = clip.index(b"fcTL") - 4
    shifted = clip[:control] + clip[control + 38 :] + clip[control : control + 38]
    base, head = _clip_runs({1: _clip(QUIET)}, {1: shifted})
    assert "1 of 2 steps differ: 1." in build_evidence_page(base, head, "s")


def test_a_step_with_a_clip_in_one_run_only_shows_no_motion() -> None:
    base, head = _clip_runs({1: _clip(QUIET)}, {})

    page = build_evidence_page(base, head, "s")

    assert "(motion)" not in page
    assert "0 of 2 steps differ" in page


def test_runs_without_clips_render_without_motion() -> None:
    base, head = _clip_runs({}, {})

    page = build_evidence_page(base, head, "s")

    assert "(motion)" not in page and "motion clips of steps" not in page


def _heavy(seed: int) -> bytes:
    pixels = random.Random(seed).randbytes(1000)
    return _clip(pixels, pixels[::-1], pixels)


def _page_size(base: Run, head: Run, budget: int | None = None) -> int:
    return len(build_evidence_page(base, head, "s", *([budget] if budget else [])).encode())


def test_clips_are_the_first_to_go_and_the_page_names_them() -> None:
    base, head = _clip_runs(
        {step: _heavy(step) for step in (1, 2)},
        {step: _heavy(step + 10) for step in (1, 2)},
        {step: _clip(QUIET) for step in (1, 2)},
        {step: _clip(BUSY) for step in (1, 2)},
    )
    stills_only = _page_size(*_clip_runs({}, {}))

    page = build_evidence_page(base, head, "s", budget=stills_only + 3_000)

    assert "Base (motion)" not in page
    assert "Step 1:" in page and "Step 2:" in page
    assert "motion clips of steps 1 (differs), 2 (differs)." in page
    assert _page_size(base, head) > stills_only + 3_000


def test_clips_of_steps_that_differ_are_kept_before_the_others() -> None:
    same = {1: _heavy(1), 2: _heavy(2)}
    base, head = _clip_runs(same, {1: same[1], 2: _heavy(20)}, {step: _clip(QUIET) for step in (1, 2)}, {1: _clip(QUIET), 2: _clip(BUSY)})
    stills_only = _page_size(*_clip_runs({}, {}))
    one_pair = (_page_size(base, head) - stills_only) // 2

    page = build_evidence_page(base, head, "s", budget=stills_only + 2_500 + one_pair * 3 // 2)

    assert page.count("Base (motion)") == 1
    assert page.index("Base (motion)") > page.index("Step 2:")
    assert "motion clips of steps 1." in page


def test_a_step_left_out_is_not_also_listed_as_a_step_without_clips() -> None:
    base_images = {step: _png(f"b{step}", 100_000) for step in (1, 2, 3)}
    base, head = _runs(base_images, {step: _png(f"h{step}", 100_000) for step in (1, 2, 3)})
    base = Run(base.name, base.entries, base.images, {3: _heavy(3)}, {3: _clip(QUIET)})
    head = Run(head.name, head.entries, head.images, {3: _heavy(4)}, {3: _clip(BUSY)})

    page = build_evidence_page(base, head, "s", budget=650_000)

    assert "steps 3 (differs)." in page
    assert "motion clips of steps" not in page


@pytest.mark.parametrize("offset", ["12", -1, 1.5, True, [1]])
def test_a_log_whose_video_offset_is_not_a_non_negative_integer_is_an_error(offset: Any) -> None:
    raw = _log({**_launch(), "video_ms": offset})

    with pytest.raises(EvidenceError, match="not a computer action log"):
        parse_log(raw, "base-1")


def test_a_log_with_video_offsets_or_without_them_is_accepted() -> None:
    assert parse_log(_log({**_launch(), "video_ms": 0}, _shot(2)), "base-1")[1]["step"] == 2
    assert parse_log(_log({**_launch(), "video_ms": None}), "base-1")


def _timed_sandbox() -> FakeSandbox:
    sandbox = FakeSandbox()
    entries = [_launch(), _shot(2, "click", x=5, y=6), _note(3, "n"), _shot(4, "wait", seconds=3)]
    close = {"step": 5, "action": "close", "args": {}, "screenshot": None, "note": None}
    timed = [*_timed(entries, 400, 1650, None, 5100), {**close, "video_ms": 6000}]
    sandbox.add_run("base-1", timed, {f"step-0{n}.png": _png(f"b{n}") for n in (1, 2, 4)})
    return sandbox


async def test_clips_are_made_in_the_sandbox_from_the_logged_offsets_only() -> None:
    sandbox = _timed_sandbox()
    sandbox.made_clips = {1: _clip(QUIET), 2: _clip(QUIET, BUSY)}

    run = await load_run(sandbox, "base-1")

    run_dir = f"{VISUAL_DIR}/base-1"
    assert sandbox.files[f"{run_dir}/apng_clips.py"] == open(apng_clips.__file__, "rb").read()
    assert len(sandbox.commands) == 1
    assert shlex.split(sandbox.commands[0]) == [
        "python3", f"{run_dir}/apng_clips.py", run_dir, "1:400:1650", "2:1650:6000",
    ]
    assert run.clips == run.twins == sandbox.made_clips
    assert run.clip_error == ""


def test_a_wait_has_no_clip_and_its_time_belongs_to_the_step_before() -> None:
    wait = {"action": "wait", "args": {"seconds": 3}}
    entries = [
        {"step": 1, "action": "click", "screenshot": "a", "video_ms": 100},
        {"step": 2, **wait, "screenshot": "b", "video_ms": 900},
        {"step": 3, **wait, "screenshot": "c", "video_ms": 4000},
        {"step": 4, "action": "screenshot", "screenshot": "d", "video_ms": 7000},
        {"step": 5, "action": "close", "screenshot": None, "video_ms": 8000},
    ]
    assert _spans(entries) == [(1, 100, 7000), (4, 7000, 8000)]
    assert _spans(entries[:3]) == []


async def test_a_run_logged_without_offsets_makes_no_clips_and_runs_nothing() -> None:
    sandbox = _sandbox_with_runs()

    run = await load_run(sandbox, "base-1")

    assert run.clips == {} and run.clip_error == ""
    assert sandbox.commands == []
    assert not any(path.endswith(".py") for path in sandbox.files)


async def test_a_failed_clip_script_keeps_the_stills_and_the_page_says_why() -> None:
    sandbox = _timed_sandbox()
    sandbox.clip_result = _Done(1, "", "ffmpeg: not found")

    run = await load_run(sandbox, "base-1")

    assert run.clips == {} and "ffmpeg: not found" in run.clip_error
    assert len(run.images) == 3
    head = Run("head-1", run.entries, run.images)
    assert "No motion clips for run base-1: ffmpeg: not found" in build_evidence_page(run, head, "s")


async def test_a_clip_the_script_reports_too_big_or_for_another_step_is_not_read() -> None:
    sandbox = _timed_sandbox()
    sandbox.made_clips = {2: _clip(QUIET), 9: _clip(QUIET)}
    sandbox.clip_result = _Done(0, f"2 {apng_clips.MAX_CLIP_BYTES + 1} 100\n9 100 100\n")
    sandbox.files[f"{VISUAL_DIR}/base-1/clip-02.png"] = b"x" * 10
    sandbox.files[f"{VISUAL_DIR}/base-1/clip-09.png"] = b"x" * 10

    run = await load_run(sandbox, "base-1")

    assert run.clips == run.twins == {}
    assert not any(path.endswith(("clip-02.png", "clip-09.png")) for path in sandbox.reads)


async def test_a_clip_that_is_bigger_than_the_script_said_is_dropped() -> None:
    sandbox = _timed_sandbox()
    sandbox.made_clips = {2: _clip(QUIET), 4: _clip(BUSY)}
    sandbox.clip_result = _Done(0, "2 100 100\n4 100 100\n")
    run_dir = f"{VISUAL_DIR}/base-1"
    sandbox.files[f"{run_dir}/clip-02.png"] = sandbox.files[f"{run_dir}/compare-02.png"] = _clip(QUIET)
    sandbox.files[f"{run_dir}/clip-04.png"] = b"x" * (apng_clips.MAX_CLIP_BYTES + 1)
    sandbox.files[f"{run_dir}/compare-04.png"] = _clip(BUSY)

    run = await load_run(sandbox, "base-1")

    assert list(run.clips) == list(run.twins) == [2]


@pytest.mark.parametrize("line", ["nonsense", "1", "1 2", "1 2 3 4", "a b c", "-1 5 5", "1 2 2.5"])
async def test_an_unexpected_line_from_the_clip_script_is_an_error_not_an_exception(line: str) -> None:
    sandbox = _timed_sandbox()
    sandbox.clip_result = _Done(0, f"2 100 100\n{line}\n")
    sandbox.files[f"{VISUAL_DIR}/base-1/clip-02.png"] = sandbox.files[f"{VISUAL_DIR}/base-1/compare-02.png"] = _clip(QUIET)

    run = await load_run(sandbox, "base-1")

    assert run.clips == run.twins == {}
    assert run.clip_error == "the clip script printed an unexpected line"
    assert len(run.images) == 3
