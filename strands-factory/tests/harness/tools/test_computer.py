"""The ``computer`` tool: requests to the driver, the run log, replay and gating, over a fake sandbox."""

from __future__ import annotations

import json
import shlex
from datetime import datetime
from typing import Any

import pytest

from strandly.core.config import Config
from strandly.core.constants import SUBAGENT_SCOPABLE_TOOLS
from strandly.core.context import RuntimeContext
from strandly.tools import computer as computer_module
from strandly.tools.computer import VISUAL_DIR, Computer, make_computer_tool
from strandly.tools.toolset import build_tools

PNG = b"\x89PNG\r\n\x1a\n" + b"screen"
URL = "http://127.0.0.1:8000/"


class FakeSandbox:
    """Files in a dict; a driver that answers every ``call`` from ``replies`` or with success."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.commands: list[str] = []
        self.requests: list[dict[str, Any]] = []
        self.failures: dict[str, str] = {}
        self.crash_on: set[str] = set()
        self.screenshot = PNG
        self.video_ms: Any = None

    async def write_file(self, path: str, content: bytes, **kwargs: Any) -> None:
        self.files[path] = content

    async def read_file(self, path: str, **kwargs: Any) -> bytes:
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path]

    async def execute(self, command: str, **kwargs: Any) -> Any:
        self.commands.append(command)
        words = shlex.split(command)
        if " call " in command:
            request = json.loads(self.files[words[-1]])
            self.requests.append(request)
            if request["action"] in self.crash_on:
                raise OSError("sandbox connection lost")
            if request["action"] in self.failures:
                return _Result(1, json.dumps({"ok": False, "error": self.failures[request["action"]]}))
            if "screenshot" in request:
                self.files[request["screenshot"]] = self.screenshot
            reply: dict[str, Any] = {"ok": True}
            if self.video_ms is not None:
                reply["video_ms"] = self.video_ms
                self.video_ms = self.video_ms + 1250 if type(self.video_ms) is int else self.video_ms
            return _Result(0, json.dumps(reply))
        if "-e" in words and words[words.index("-e") + 1] in self.files:
            return _Result(1, "", "exists")
        return _Result(0)


class _Result:
    def __init__(self, exit_code: int, stdout: str = "", stderr: str = "") -> None:
        self.exit_code, self.stdout, self.stderr = exit_code, stdout, stderr


def _log(sandbox: FakeSandbox, run: str) -> list[dict[str, Any]]:
    raw = sandbox.files[f"{VISUAL_DIR}/{run}/actions.jsonl"].decode()
    return [json.loads(line) for line in raw.splitlines()]


def _text(result: dict[str, Any]) -> str:
    return result["content"][0]["text"]


@pytest.fixture
def sandbox() -> FakeSandbox:
    return FakeSandbox()


@pytest.fixture
def computer(sandbox: FakeSandbox) -> Computer:
    return Computer(sandbox)  # type: ignore[arg-type]


async def test_launch_starts_the_driver_in_an_owner_only_directory_and_shows_the_page(computer, sandbox):
    result = await computer.act("launch", url=URL, run="r1")

    assert result["status"] == "success"
    assert result["content"][1] == {"image": {"format": "png", "source": {"bytes": PNG}}}
    prepare, start = sandbox.commands[0], sandbox.commands[1]
    assert "install -d -m 700 /tmp/computer-r1" in prepare
    assert f"mkdir -p {VISUAL_DIR}/r1" in prepare
    assert "rm -f /tmp/computer-r1/driver.sock" in prepare
    assert "setsid node /tmp/computer-r1/driver.cjs serve /tmp/computer-r1 " in start
    assert sandbox.files["/tmp/computer-r1/driver.cjs"] == computer_module._DRIVER_PATH.read_bytes()
    assert sandbox.requests == [
        {"action": "launch", "url": URL, "screenshot": f"{VISUAL_DIR}/r1/step-01.png"}
    ]


@pytest.mark.parametrize(
    ("action", "arguments", "sent"),
    [
        ("screenshot", {}, {}),
        ("click", {"x": 10, "y": 20}, {"x": 10, "y": 20}),
        ("type", {"text": "hello"}, {"text": "hello"}),
        ("key", {"name": "Control+a"}, {"name": "Control+a"}),
        ("wait", {"seconds": 2.5}, {"seconds": 2.5}),
        ("wait", {"seconds": 60}, {"seconds": 60}),
    ],
)
async def test_each_action_is_one_request_and_returns_its_screenshot(computer, sandbox, action, arguments, sent):
    await computer.act("launch", url=URL, run="r1")

    result = await computer.act(action, **arguments)

    assert sandbox.requests[-1] == {"action": action, **sent, "screenshot": f"{VISUAL_DIR}/r1/step-02.png"}
    assert result["content"][1]["image"]["source"]["bytes"] == PNG


@pytest.mark.parametrize("seconds", [60.1, 61, 3600, -1, "5", None])
async def test_wait_beyond_the_limit_is_rejected_without_reaching_the_driver(computer, sandbox, seconds):
    await computer.act("launch", url=URL, run="r1")
    before = len(sandbox.requests)

    result = await computer.act("wait", seconds=seconds)

    assert result["status"] == "error"
    assert len(sandbox.requests) == before


@pytest.mark.parametrize("x, y", [(1280, 0), (0, 800), (-1, 5)])
async def test_click_outside_the_viewport_is_rejected(computer, sandbox, x, y):
    await computer.act("launch", url=URL, run="r1")

    result = await computer.act("click", x=x, y=y)

    assert result["status"] == "error"
    assert len(sandbox.requests) == 1


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://127.0.0.1:3000/app?x=1#top",
        "http://localhost",
        "http://localhost:8080/index.html",
        "HTTP://LOCALHOST:8080/",
    ],
)
async def test_loopback_urls_are_accepted(computer, url):
    assert (await computer.act("launch", url=url, run="r1"))["status"] == "success"


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "https://example.com",
        "https://127.0.0.1/",
        "http://example.com/",
        "http://localhost.evil.com/",
        "http://127.0.0.1.evil.com/",
        "http://127.0.0.1@evil.com/",
        "http://localhost:80@evil.com/",
        "http://evil.com\\@127.0.0.1/",
        "http://127.0.0.1:80:80/",
        "http://[::1]/",
        "http://0.0.0.0/",
        "http://127.0.0.2/",
        "http://127.0.0.1/ space",
        "http://127.0.0.1/\nx",
        "javascript:alert(1)",
        "",
        None,
    ],
)
async def test_other_urls_are_rejected_before_anything_runs(computer, sandbox, url):
    result = await computer.act("launch", url=url, run="r1")

    assert result["status"] == "error"
    assert sandbox.commands == []
    assert sandbox.files == {}


@pytest.mark.parametrize("run", ["", "../x", "a/b", ".hidden", "a b", "x" * 65, None])
async def test_run_names_cannot_leave_the_visual_directory(computer, sandbox, run):
    result = await computer.act("launch", url=URL, run=run)

    assert result["status"] == "error"
    assert sandbox.commands == []


async def test_every_action_is_logged_with_its_step_screenshot_and_note(computer, sandbox):
    await computer.act("launch", url=URL, run="r1")
    await computer.act("click", x=5, y=6)
    await computer.act("note", text="the title reads Hello")
    await computer.act("type", text="abc")

    entries = _log(sandbox, "r1")

    assert [(e["step"], e["action"]) for e in entries] == [(1, "launch"), (2, "click"), (3, "note"), (4, "type")]
    assert [e["args"] for e in entries] == [{"url": URL}, {"x": 5, "y": 6}, {}, {"text": "abc"}]
    assert [e["screenshot"] for e in entries] == ["step-01.png", "step-02.png", None, "step-04.png"]
    assert [e["note"] for e in entries] == [None, None, "the title reads Hello", None]
    assert all(datetime.fromisoformat(e["timestamp"]).tzinfo for e in entries)
    assert all(f"{VISUAL_DIR}/r1/{e['screenshot']}" in sandbox.files for e in entries if e["screenshot"])


async def test_a_note_has_no_screenshot_and_asks_nothing_of_the_driver(computer, sandbox):
    await computer.act("launch", url=URL, run="r1")

    result = await computer.act("note", text="seen")

    assert len(result["content"]) == 1
    assert len(sandbox.requests) == 1


async def test_a_failed_action_is_reported_and_not_logged(computer, sandbox):
    await computer.act("launch", url=URL, run="r1")
    sandbox.failures["key"] = "Unknown key: Foo"

    result = await computer.act("key", name="Foo")
    await computer.act("screenshot")

    assert result["status"] == "error"
    assert "Unknown key: Foo" in _text(result)
    assert [(e["step"], e["action"]) for e in _log(sandbox, "r1")] == [(1, "launch"), (2, "screenshot")]


async def test_a_screenshot_that_is_not_a_png_is_never_returned(computer, sandbox):
    sandbox.screenshot = b"<html>not an image"

    result = await computer.act("launch", url=URL, run="r1")

    assert result["status"] == "error"
    assert all("image" not in block for block in result["content"])


async def test_typed_text_and_notes_travel_only_in_the_json_request(computer, sandbox):
    hostile = "'; rm -rf / #$(id) `id`"
    await computer.act("launch", url=URL, run="r1")
    await computer.act("type", text=hostile)
    await computer.act("note", text=hostile)

    assert sandbox.requests[-1]["text"] == hostile
    assert not any("rm -rf" in command for command in sandbox.commands)


async def test_actions_need_an_open_run(computer, sandbox):
    for action in ("screenshot", "click", "note", "close"):
        result = await computer.act(action, x=1, y=1, text="t")
        assert result["status"] == "error"
        assert "launch" in _text(result)
    assert sandbox.commands == []


async def test_only_one_run_is_open_at_a_time(computer, sandbox):
    await computer.act("launch", url=URL, run="r1")

    result = await computer.act("launch", url=URL, run="r2")

    assert result["status"] == "error"
    assert "r1" in _text(result)


async def test_close_saves_the_video_and_allows_a_new_run(computer, sandbox):
    await computer.act("launch", url=URL, run="r1")

    closed = await computer.act("close")

    assert sandbox.requests[-1] == {"action": "close"}
    assert f"{VISUAL_DIR}/r1/video.webm" in _text(closed)
    assert [e["action"] for e in _log(sandbox, "r1")] == ["launch", "close"]
    assert (await computer.act("launch", url=URL, run="r2"))["status"] == "success"
    assert (await computer.act("screenshot"))["status"] == "success"


async def test_a_run_name_with_a_log_is_not_reused(computer, sandbox):
    await computer.act("launch", url=URL, run="r1")
    await computer.act("close")

    result = await computer.act("launch", url=URL, run="r1")

    assert result["status"] == "error"
    assert [e["action"] for e in _log(sandbox, "r1")] == ["launch", "close"]


async def test_a_refused_launch_leaves_the_socket_of_the_run_it_collides_with_alone(computer, sandbox):
    await computer.act("launch", url=URL, run="r1")
    await computer.act("close")
    sandbox.commands.clear()

    await computer.act("launch", url=URL, run="r1")

    assert len(sandbox.commands) == 1
    prepare = sandbox.commands[0]
    assert prepare.index("test ! -e") < prepare.index("mkdir") < prepare.index("rm -f")


async def test_a_launch_that_fails_closes_the_browser_and_frees_the_tool(computer, sandbox):
    sandbox.failures["launch"] = "net::ERR_CONNECTION_REFUSED"

    result = await computer.act("launch", url=URL, run="r1")

    assert result["status"] == "error"
    assert "ERR_CONNECTION_REFUSED" in _text(result)
    assert [request["action"] for request in sandbox.requests] == ["launch", "close"]
    del sandbox.failures["launch"]
    assert (await computer.act("launch", url=URL, run="r2"))["status"] == "success"


async def _recorded_run(computer: Computer, sandbox: FakeSandbox) -> None:
    await computer.act("launch", url="http://127.0.0.1:8000/base", run="base")
    await computer.act("click", x=100, y=200)
    await computer.act("note", text="the total reads 3")
    await computer.act("type", text="hi")
    await computer.act("key", name="Enter")
    await computer.act("wait", seconds=3)
    await computer.act("screenshot")
    await computer.act("close")
    sandbox.requests.clear()
    sandbox.commands.clear()


async def test_replay_reissues_the_logged_actions_against_the_new_url_without_a_model(computer, sandbox):
    await _recorded_run(computer, sandbox)

    result = await computer.act("replay", source_run="base", run="head", url="http://localhost:9000/head")

    assert result["status"] == "success"
    assert result["content"][-1]["image"]["source"]["bytes"] == PNG
    assert [{k: v for k, v in request.items() if k != "screenshot"} for request in sandbox.requests] == [
        {"action": "launch", "url": "http://localhost:9000/head"},
        {"action": "click", "x": 100, "y": 200},
        {"action": "type", "text": "hi"},
        {"action": "key", "name": "Enter"},
        {"action": "wait", "seconds": 3.0},
        {"action": "screenshot"},
        {"action": "close"},
    ]


async def test_replay_logs_the_same_step_numbers_so_screenshots_line_up(computer, sandbox):
    await _recorded_run(computer, sandbox)

    await computer.act("replay", source_run="base", run="head", url=URL)

    base, head = _log(sandbox, "base"), _log(sandbox, "head")
    assert [(e["step"], e["action"]) for e in head] == [
        (e["step"], e["action"]) for e in base if e["action"] != "note"
    ]
    assert head[0]["args"] == {"url": URL}
    assert all(e["note"] is None for e in head)
    assert f"{VISUAL_DIR}/head/step-04.png" in sandbox.files
    assert f"{VISUAL_DIR}/head/step-03.png" not in sandbox.files


async def test_replay_leaves_the_tool_ready_for_another_run(computer, sandbox):
    await _recorded_run(computer, sandbox)
    await computer.act("replay", source_run="base", run="head", url=URL)

    assert (await computer.act("launch", url=URL, run="again"))["status"] == "success"


async def test_replay_that_hits_an_error_stops_there_and_closes_the_browser(computer, sandbox):
    await _recorded_run(computer, sandbox)
    sandbox.failures["type"] = "page crashed"

    result = await computer.act("replay", source_run="base", run="head", url=URL)

    assert result["status"] == "error"
    assert "step 4" in _text(result)
    assert "page crashed" in _text(result)
    assert [request["action"] for request in sandbox.requests] == ["launch", "click", "type", "close"]
    del sandbox.failures["type"]
    assert (await computer.act("launch", url=URL, run="after"))["status"] == "success"


async def test_replay_that_dies_on_a_sandbox_error_still_closes_the_browser_and_frees_the_tool(computer, sandbox):
    await _recorded_run(computer, sandbox)
    sandbox.crash_on = {"type"}

    with pytest.raises(OSError, match="connection lost"):
        await computer.act("replay", source_run="base", run="head", url=URL)

    assert [request["action"] for request in sandbox.requests] == ["launch", "click", "type", "close"]
    sandbox.crash_on = set()
    assert (await computer.act("launch", url=URL, run="after"))["status"] == "success"


async def test_a_launch_that_dies_on_a_sandbox_error_closes_the_browser_and_frees_the_tool(computer, sandbox):
    sandbox.crash_on = {"launch"}

    with pytest.raises(OSError, match="connection lost"):
        await computer.act("launch", url=URL, run="r1")

    assert [request["action"] for request in sandbox.requests] == ["launch", "close"]
    sandbox.crash_on = set()
    assert (await computer.act("launch", url=URL, run="r2"))["status"] == "success"


async def test_a_launch_whose_close_also_dies_still_frees_the_tool(computer, sandbox):
    sandbox.crash_on = {"launch", "close"}

    with pytest.raises(OSError, match="connection lost"):
        await computer.act("launch", url=URL, run="r1")

    sandbox.crash_on = set()
    assert (await computer.act("launch", url=URL, run="r2"))["status"] == "success"


async def test_a_launch_that_cannot_start_the_driver_frees_the_tool(computer, sandbox, monkeypatch):
    async def broken_write(path: str, content: bytes, **kwargs: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(sandbox, "write_file", broken_write)
    with pytest.raises(OSError, match="disk full"):
        await computer.act("launch", url=URL, run="r1")

    monkeypatch.undo()
    assert (await computer.act("launch", url=URL, run="r2"))["status"] == "success"


@pytest.mark.parametrize("url", ["https://example.com/", "http://evil.com/", "file:///x", None])
async def test_replay_applies_the_url_restriction_too(computer, sandbox, url):
    await _recorded_run(computer, sandbox)

    result = await computer.act("replay", source_run="base", run="head", url=url)

    assert result["status"] == "error"
    assert sandbox.commands == []


async def test_replay_of_a_missing_run_is_refused(computer, sandbox):
    result = await computer.act("replay", source_run="nope", run="head", url=URL)

    assert result["status"] == "error"
    assert sandbox.commands == []


@pytest.mark.parametrize(
    "log",
    [
        b"not json\n",
        b'{"step": 1}\n',
        b'{"step": "1", "action": "launch"}\n',
        b'{"step": 1, "action": "click", "args": {"x": 1, "y": 1}}\n',
        b'{"step": 1, "action": "launch", "args": "x"}\n',
        b"",
    ],
)
async def test_replay_of_a_log_that_is_not_a_computer_log_is_refused(computer, sandbox, log):
    sandbox.files[f"{VISUAL_DIR}/odd/actions.jsonl"] = log

    result = await computer.act("replay", source_run="odd", run="head", url=URL)

    assert result["status"] == "error"
    assert sandbox.commands == []


async def test_replay_revalidates_the_logged_arguments(computer, sandbox):
    log = (
        '{"step": 1, "action": "launch", "args": {"url": "http://127.0.0.1/"}}\n'
        '{"step": 2, "action": "wait", "args": {"seconds": 600}}\n'
    )
    sandbox.files[f"{VISUAL_DIR}/odd/actions.jsonl"] = log.encode()

    result = await computer.act("replay", source_run="odd", run="head", url=URL)

    assert result["status"] == "error"
    assert "step 2" in _text(result)
    assert [request["action"] for request in sandbox.requests] == ["launch", "close"]


def _tool_names(sandbox: Any, *, depth: int, allowed: frozenset[str] | None = None) -> set[str]:
    tools = build_tools(
        Config(values={}), RuntimeContext(event=None), sandbox, spawn_depth=depth, allowed_tools=allowed
    )
    return {getattr(tool, "tool_name", "") for tool in tools}


@pytest.fixture
def _no_mcp(monkeypatch):
    import strandly.mcp_clients as mcp_clients

    monkeypatch.setattr(mcp_clients, "build_mcp_clients", lambda config: [])


@pytest.mark.usefixtures("_no_mcp")
def test_the_top_agent_never_gets_computer_and_a_subagent_does(sandbox):
    assert "computer" not in _tool_names(sandbox, depth=0)
    assert "computer" in _tool_names(sandbox, depth=1)
    assert "computer" in _tool_names(sandbox, depth=2)


@pytest.mark.usefixtures("_no_mcp")
def test_a_scoped_subagent_gets_computer_only_when_its_scope_names_it(sandbox):
    assert "computer" in SUBAGENT_SCOPABLE_TOOLS
    assert "computer" in _tool_names(sandbox, depth=1, allowed=frozenset({"shell", "computer"}))
    assert "computer" not in _tool_names(sandbox, depth=1, allowed=frozenset({"shell"}))
    assert "computer" not in _tool_names(sandbox, depth=0, allowed=frozenset({"computer"}))


async def test_the_registered_tool_runs_an_action_and_advertises_them_all(sandbox):
    tool = make_computer_tool(sandbox)

    result = await tool(action="launch", url=URL, run="r1")

    assert tool.tool_name == "computer"
    assert result["content"][1]["image"]["source"]["bytes"] == PNG
    schema = tool.tool_spec["inputSchema"]["json"]
    assert set(schema["properties"]["action"]["enum"]) == {
        "launch", "screenshot", "click", "type", "key", "wait", "note", "close", "replay",
    }


def test_the_driver_listens_only_on_a_unix_socket_and_never_opens_a_debugging_port():
    source = computer_module._DRIVER_PATH.read_text()

    assert "remote-debugging" not in source
    assert "0.0.0.0" not in source
    assert "--force-webrtc-ip-handling-policy=disable_non_proxied_udp" in source
    assert source.count(".listen(") == 1
    assert "server.listen(socketPath" in source


def test_the_browser_draws_scrollbars_and_keeps_its_proxy_and_webrtc_flag():
    source = computer_module._DRIVER_PATH.read_text()
    launch = source[source.index("chromium.launch({") :].split("});")[0]

    assert "ignoreDefaultArgs: ['--hide-scrollbars']" in launch
    assert "--force-webrtc-ip-handling-policy=disable_non_proxied_udp" in launch
    assert "proxy: { server: 'http://127.0.0.1:1', bypass: '127.0.0.1,localhost' }" in launch


async def test_every_action_and_the_close_log_their_offset_in_the_video(computer, sandbox):
    sandbox.video_ms = 400

    await computer.act("launch", url=URL, run="r1")
    await computer.act("click", x=1, y=2)
    await computer.act("note", text="seen")
    await computer.act("close")

    assert [(entry["action"], entry["video_ms"]) for entry in _log(sandbox, "r1")] == [
        ("launch", 400),
        ("click", 1650),
        ("note", None),
        ("close", 2900),
    ]


@pytest.mark.parametrize("offset", [None, -5, "12", 1.5, True])
async def test_a_missing_or_invalid_offset_is_logged_as_none(computer, sandbox, offset):
    sandbox.video_ms = offset

    await computer.act("launch", url=URL, run="r1")

    entry = _log(sandbox, "r1")[0]
    assert entry["video_ms"] is None
    assert entry["screenshot"] == "step-01.png"


async def test_replay_logs_the_offsets_of_its_own_video(computer, sandbox):
    await _recorded_run(computer, sandbox)
    sandbox.video_ms = 100

    await computer.act("replay", source_run="base", run="head", url=URL)

    offsets = [entry["video_ms"] for entry in _log(sandbox, "head") if entry["action"] != "note"]
    assert offsets == sorted(offsets)
    assert offsets[0] == 100 and None not in offsets


class _Clock:
    """A host clock that only moves when a replayed action runs (``took`` seconds) or the replay sleeps."""

    def __init__(self, sandbox: FakeSandbox, took: float) -> None:
        self.now, self.pauses, self._took = 0.0, [], took
        execute = sandbox.execute

        async def timed(command: str, **kwargs: Any) -> Any:
            if " call " in command:
                self.now += self._took
            return await execute(command, **kwargs)

        sandbox.execute = timed  # type: ignore[method-assign]

    async def sleep(self, seconds: float) -> None:
        self.pauses.append(seconds)
        self.now += seconds


def _paced(monkeypatch, sandbox: FakeSandbox, took: float) -> _Clock:
    clock = _Clock(sandbox, took)
    monkeypatch.setattr(computer_module, "_clock", lambda: clock.now)
    monkeypatch.setattr(computer_module, "_sleep", clock.sleep)
    return clock


async def test_replay_starts_each_action_as_long_after_the_previous_as_the_base_did(computer, sandbox, monkeypatch):
    sandbox.video_ms = 0
    await _recorded_run(computer, sandbox)
    clock = _paced(monkeypatch, sandbox, took=0.5)

    await computer.act("replay", source_run="base", run="head", url=URL)

    # Six gaps of 1.25 s in the base log (launch to close), minus the 0.5 s each replayed action took.
    assert clock.pauses == [0.75] * 6


async def test_replay_does_not_wait_when_the_action_took_longer_than_the_base_gap(computer, sandbox, monkeypatch):
    sandbox.video_ms = 0
    await _recorded_run(computer, sandbox)
    clock = _paced(monkeypatch, sandbox, took=2)

    await computer.act("replay", source_run="base", run="head", url=URL)

    assert clock.pauses == []


async def test_replay_waits_at_most_the_clip_limit_for_a_gap_the_model_thought_through(computer, sandbox, monkeypatch):
    sandbox.video_ms = 0
    await _recorded_run(computer, sandbox)
    log = f"{VISUAL_DIR}/base/actions.jsonl"
    entries = [json.loads(line) for line in sandbox.files[log].decode().splitlines()]
    entries[1]["video_ms"] = 60_000
    sandbox.files[log] = ("\n".join(map(json.dumps, entries)) + "\n").encode()
    clock = _paced(monkeypatch, sandbox, took=0)

    await computer.act("replay", source_run="base", run="head", url=URL)

    assert clock.pauses[0] == computer_module.MAX_SECONDS


async def test_replay_of_a_log_without_offsets_does_not_wait(computer, sandbox, monkeypatch):
    await _recorded_run(computer, sandbox)
    clock = _paced(monkeypatch, sandbox, took=0)

    await computer.act("replay", source_run="base", run="head", url=URL)

    assert clock.pauses == []


def test_the_description_tells_the_model_to_wait_for_motion_after_the_action_that_starts_it():
    assert "motion clip" in computer_module._DESCRIPTION
    assert "`wait` 2-4 seconds after the action that starts it" in computer_module._DESCRIPTION
