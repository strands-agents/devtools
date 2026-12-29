"""``publish_visual_evidence``: the page of two runs, the size budget, the publish call and the tool's gating."""

from __future__ import annotations

import base64
import json
import re
from typing import Any

import pytest

from strandly.core.config import Config, GitHubSettings
from strandly.core.constants import SUBAGENT_SCOPABLE_TOOLS
from strandly.core.context import RuntimeContext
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
    build_evidence_page,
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


class FakeSandbox:
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.reads: list[str] = []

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
