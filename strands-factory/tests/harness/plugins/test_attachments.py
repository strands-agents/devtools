"""The ``Attachments`` plugin: copy a turn's uploads into the sandbox and name them on the ask.

Hermetic: a fake sandbox records writes and a dict stands in for the session bucket.
"""

from __future__ import annotations

from typing import Any

import pytest
from strands import Agent

from strandly.core.context import RUN_CONTEXT_STATE_KEY, RuntimeContext
from strandly.plugins.attachments import (
    SANDBOX_UPLOADS_DIR,
    Attachments,
    copy_attachments,
    render_attachments,
)

SID = "portal-alice-20300101-abcdef"
UID = "0123456789abcdef0123456789abcdef"
UID2 = "fedcba9876543210fedcba9876543210"


class FakeSandbox:
    def __init__(self, fail: set[str] | None = None):
        self.files: dict[str, bytes] = {}
        self._fail = fail or set()

    async def write_file(self, path: str, content: bytes, **_: Any) -> None:
        if path in self._fail:
            raise OSError("disk full")
        self.files[path] = content


class NoSuchKey(Exception):
    response = {"Error": {"Code": "NoSuchKey"}}


def _bucket(objects: dict[str, bytes]):
    reads: list[str] = []

    async def read(key: str) -> bytes:
        reads.append(key)
        if key not in objects:
            raise NoSuchKey(key)
        return objects[key]

    return read, reads


def _item(uid: str = UID, name: str = "a.txt", **over: Any) -> dict[str, Any]:
    return {"uploadId": uid, "name": name, "size": 5, "contentType": "text/plain",
            "key": f"uploads/{SID}/{uid}/{name}", **over}


@pytest.mark.asyncio
async def test_copies_each_file_to_its_sandbox_path():
    read, _ = _bucket({f"uploads/{SID}/{UID}/a.txt": b"hello", f"uploads/{SID}/{UID2}/b.png": b"\x89PNG"})
    sandbox = FakeSandbox()
    results = await copy_attachments(
        [_item(), _item(UID2, "b.png", size=4, contentType="image/png")], SID, sandbox, read
    )
    assert sandbox.files == {
        f"{SANDBOX_UPLOADS_DIR}/{UID}/a.txt": b"hello",
        f"{SANDBOX_UPLOADS_DIR}/{UID2}/b.png": b"\x89PNG",
    }
    assert SANDBOX_UPLOADS_DIR == "/mnt/workspace/uploads"
    assert [r["path"] for r in results] == list(sandbox.files)


@pytest.mark.asyncio
async def test_a_key_outside_the_sessions_prefix_is_refused_and_never_read():
    read, reads = _bucket({})
    other = _item(key=f"uploads/portal-bob/{UID}/a.txt")
    traversal = _item(UID2, key=f"uploads/{SID}/../portal-bob/{UID2}/a.txt")
    results = await copy_attachments([other, traversal, _item(name="../x")], SID, FakeSandbox(), read)
    assert reads == []
    assert all(r["error"].startswith("it was refused") for r in results)


@pytest.mark.asyncio
async def test_a_sessionless_turn_copies_nothing():
    read, reads = _bucket({})
    [result] = await copy_attachments([_item()], None, FakeSandbox(), read)
    assert reads == [] and "error" in result


@pytest.mark.asyncio
async def test_one_failing_file_does_not_stop_the_others():
    read, _ = _bucket({f"uploads/{SID}/{UID}/a.txt": b"hello", f"uploads/{SID}/{UID2}/b.txt": b"world"})
    sandbox = FakeSandbox(fail={f"{SANDBOX_UPLOADS_DIR}/{UID2}/b.txt"})
    missing = _item("ab" * 16, "gone.txt")
    results = await copy_attachments([_item(), _item(UID2, "b.txt"), missing], SID, sandbox, read)
    assert list(sandbox.files) == [f"{SANDBOX_UPLOADS_DIR}/{UID}/a.txt"]
    assert "path" in results[0]
    assert results[1]["error"] == "it could not be copied (OSError)"
    assert results[2]["error"] == "the upload was not found (it never finished, or it expired)"


@pytest.mark.asyncio
async def test_no_bucket_reports_every_file():
    [result] = await copy_attachments([_item()], SID, FakeSandbox(), None)
    assert result["error"] == "it could not be copied (RuntimeError)"


def test_render_names_each_file_and_each_failure():
    text = render_attachments([
        {"name": "a.txt", "contentType": "text/plain", "size": 2048, "path": "/mnt/workspace/uploads/x/a.txt"},
        {"name": "b.txt", "error": "the upload was not found"},
    ])
    assert text is not None
    assert text.startswith("# Attached files\n")
    assert "- `a.txt` (text/plain, 2.0 KB) at `/mnt/workspace/uploads/x/a.txt`" in text
    assert "- `b.txt` did not arrive: the upload was not found. Tell the user." in text
    assert render_attachments([]) is None


def _recording_model(text_model, seen: list[list]):
    model = text_model("ok")
    original = model.stream

    async def stream(*args, **kwargs):
        seen.append(kwargs.get("messages", args[0] if args else []))
        async for ev in original(*args, **kwargs):
            yield ev

    model.stream = stream
    return model


def _injected(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [b["injected"] for m in messages for b in m["content"] if "injected" in b]


@pytest.mark.asyncio
async def test_the_turn_copies_lazily_and_injects_a_block_apart_from_the_ask(text_model):
    read, reads = _bucket({f"uploads/{SID}/{UID}/a.txt": b"hello"})
    sandbox = FakeSandbox()
    seen: list[list] = []
    agent = Agent(model=_recording_model(text_model, seen), plugins=[Attachments(sandbox, read)])
    assert reads == [] and sandbox.files == {}  # nothing happens at build time

    ctx = RuntimeContext(session_id=SID, event={"prompt": "summarize it", "attachments": [_item()]})
    async for _ in agent.stream_async("summarize it", invocation_state={RUN_CONTEXT_STATE_KEY: ctx}):
        pass

    assert list(sandbox.files) == [f"{SANDBOX_UPLOADS_DIR}/{UID}/a.txt"]
    assert agent.messages[0]["content"][0] == {"text": "summarize it"}
    [block] = _injected(agent.messages)
    assert block["source"] == "attachments:injector"
    assert f"{SANDBOX_UPLOADS_DIR}/{UID}/a.txt" in block["text"]
    assert "hello" not in block["text"]  # contents are never inlined
    assert "# Attached files" in str(seen[0][-1])


@pytest.mark.asyncio
async def test_a_turn_without_attachments_copies_and_injects_nothing(text_model):
    read, reads = _bucket({})
    sandbox = FakeSandbox()
    agent = Agent(model=text_model("ok"), plugins=[Attachments(sandbox, read)])
    ctx = RuntimeContext(session_id=SID, event={"prompt": "hi"})
    async for _ in agent.stream_async("hi", invocation_state={RUN_CONTEXT_STATE_KEY: ctx}):
        pass
    async for _ in agent.stream_async("again"):
        pass
    assert reads == [] and sandbox.files == {} and _injected(agent.messages) == []


@pytest.mark.asyncio
async def test_the_next_turn_does_not_copy_or_inject_again(text_model):
    read, reads = _bucket({f"uploads/{SID}/{UID}/a.txt": b"hello"})
    agent = Agent(model=text_model("ok"), plugins=[Attachments(FakeSandbox(), read)])
    first = RuntimeContext(session_id=SID, event={"attachments": [_item()]})
    async for _ in agent.stream_async("one", invocation_state={RUN_CONTEXT_STATE_KEY: first}):
        pass
    second = RuntimeContext(session_id=SID, event={"prompt": "two"})
    async for _ in agent.stream_async("two", invocation_state={RUN_CONTEXT_STATE_KEY: second}):
        pass
    assert reads == [f"uploads/{SID}/{UID}/a.txt"]
    assert len(_injected(agent.messages)) == 1


@pytest.mark.asyncio
async def test_session_object_reader_reads_the_session_bucket_lazily():
    from types import SimpleNamespace

    from strandly.core.uploads import MAX_UPLOAD_BYTES
    from strandly.plugins.attachments import session_object_reader

    calls: list[Any] = []

    class Body:
        def read(self, amt: int) -> bytes:
            calls.append(("read", amt))
            return b"data"

    class S3:
        def get_object(self, **kwargs: Any) -> dict[str, Any]:
            calls.append(("get", kwargs))
            return {"Body": Body()}

    sessions: list[str] = []
    config = SimpleNamespace(session_bucket="b", boto_session=lambda: sessions.append("s") or SimpleNamespace(client=lambda name: S3()))
    read = session_object_reader(config)  # type: ignore[arg-type]
    assert read is not None and sessions == []
    assert await read("uploads/k") == b"data"
    assert calls == [("get", {"Bucket": "b", "Key": "uploads/k"}), ("read", MAX_UPLOAD_BYTES + 1)]
    assert session_object_reader(SimpleNamespace(session_bucket=None)) is None  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_the_files_stay_in_view_through_tool_rounds():
    """A tool result is a newer user message; the block follows it so later calls keep the paths."""
    from strands import tool

    from scripted_model import ScriptedModel, text_events, tool_use_events

    @tool
    def probe() -> str:
        """Return a fixed string."""
        return "probed"

    calls: list[str] = []

    class Recording(ScriptedModel):
        async def stream(self, messages, *args, **kwargs):  # type: ignore[override]
            calls.append(str(messages[-1]))
            async for ev in super().stream(messages, *args, **kwargs):
                yield ev

    read, reads = _bucket({f"uploads/{SID}/{UID}/a.txt": b"hello"})
    model = Recording(tool_use_events("probe", "t1"), text_events("done"))
    agent = Agent(model=model, tools=[probe], plugins=[Attachments(FakeSandbox(), read)], callback_handler=None)
    ctx = RuntimeContext(session_id=SID, event={"attachments": [_item()]})
    async for _ in agent.stream_async("look", invocation_state={RUN_CONTEXT_STATE_KEY: ctx}):
        pass
    path = f"{SANDBOX_UPLOADS_DIR}/{UID}/a.txt"
    assert path in calls[0]
    assert "toolResult" in calls[1] and path in calls[1]
    assert reads == [f"uploads/{SID}/{UID}/a.txt"]


@pytest.mark.asyncio
async def test_a_resumed_pass_keeps_the_block_without_copying_again():
    from strands.hooks import BeforeInvocationEvent

    read, reads = _bucket({f"uploads/{SID}/{UID}/a.txt": b"hello"})
    plugin = Attachments(FakeSandbox(), read)
    ctx = RuntimeContext(session_id=SID, event={"attachments": [_item()]})
    state: dict[str, Any] = {RUN_CONTEXT_STATE_KEY: ctx}
    agent = type("A", (), {})()
    for _ in range(2):
        await plugin._on_invocation(BeforeInvocationEvent(agent=agent, messages=[], invocation_state=state))
    assert len(reads) == 1
    assert plugin._render(None) is not None


@pytest.mark.asyncio
async def test_a_call_cancelled_before_its_model_call_hands_its_files_to_the_next(text_model):
    """A newer message superseded the turn before the model saw the files: the next turn gets them."""
    from strands.hooks import BeforeModelCallEvent

    read, reads = _bucket({f"uploads/{SID}/{UID}/a.txt": b"hello", f"uploads/{SID}/{UID2}/b.txt": b"world"})
    sandbox = FakeSandbox()
    agent = Agent(model=text_model("ok"), plugins=[Attachments(sandbox, read)], callback_handler=None)
    skip = [True]

    def cancel_first(event: BeforeModelCallEvent) -> None:
        if skip[0]:
            skip[0] = False
            event.cancel = "[cancelled before it started]"

    agent.add_hook(cancel_first, BeforeModelCallEvent)
    first = RuntimeContext(session_id=SID, event={"attachments": [_item()]})
    async for _ in agent.stream_async("one", invocation_state={RUN_CONTEXT_STATE_KEY: first}):
        pass
    assert _injected(agent.messages) == []
    second = RuntimeContext(session_id=SID, event={"attachments": [_item(UID2, "b.txt")]})
    async for _ in agent.stream_async("two", invocation_state={RUN_CONTEXT_STATE_KEY: second}):
        pass
    [block] = _injected(agent.messages)
    assert "a.txt" in block["text"] and "b.txt" in block["text"]
    third = RuntimeContext(session_id=SID, event={})
    async for _ in agent.stream_async("three", invocation_state={RUN_CONTEXT_STATE_KEY: third}):
        pass
    assert len(_injected(agent.messages)) == 1  # delivered once, then dropped


@pytest.mark.asyncio
async def test_files_not_started_before_a_cancel_are_skipped():
    read, reads = _bucket({f"uploads/{SID}/{UID}/a.txt": b"hello"})
    [result] = await copy_attachments([_item()], SID, FakeSandbox(), read, cancelled=lambda: True)
    assert reads == [] and result["error"] == "the turn was cancelled first"


@pytest.mark.asyncio
async def test_the_runtime_caps_the_bytes_it_copies_per_message():
    from strandly.core import uploads

    big = b"x" * (uploads.MAX_ATTACHMENT_BYTES_PER_MESSAGE // 3 + 1)
    ids = [f"{i:032x}" for i in range(3)]
    read, _ = _bucket({f"uploads/{SID}/{i}/a.txt": big for i in ids})
    sandbox = FakeSandbox()
    results = await copy_attachments([_item(i, size=1) for i in ids], SID, sandbox, read)
    assert len(sandbox.files) == 2
    assert sorted("error" in r for r in results) == [False, False, True]


@pytest.mark.asyncio
async def test_carried_files_keep_their_own_limits_and_are_not_repeated():
    from strands.hooks import BeforeInvocationEvent

    from strandly.core.uploads import MAX_ATTACHMENTS_PER_MESSAGE

    ids = [f"{i:032x}" for i in range(MAX_ATTACHMENTS_PER_MESSAGE)]
    objects = {f"uploads/{SID}/{i}/a.txt": b"x" for i in [*ids, UID2]}
    read, reads = _bucket(objects)
    plugin = Attachments(FakeSandbox(), read)
    agent = type("A", (), {})()
    first = RuntimeContext(session_id=SID, event={"attachments": [_item(i, size=1) for i in ids]})
    await plugin._on_invocation(BeforeInvocationEvent(agent=agent, messages=[], invocation_state={RUN_CONTEXT_STATE_KEY: first}))
    # No model call answered (a newer message superseded the turn): the next call carries them.
    second = RuntimeContext(session_id=SID, event={"attachments": [_item(ids[0], size=1), _item(UID2, size=1)]})
    await plugin._on_invocation(BeforeInvocationEvent(agent=agent, messages=[], invocation_state={RUN_CONTEXT_STATE_KEY: second}))
    block = plugin._render(None) or ""
    assert "did not arrive" not in block
    assert block.count(f"/{ids[0]}/") == 1 and f"/{UID2}/" in block
    assert len(reads) == 2 * MAX_ATTACHMENTS_PER_MESSAGE + 1


@pytest.mark.asyncio
async def test_a_failed_model_call_keeps_the_files_for_the_next_call():
    from strands.hooks import AfterModelCallEvent, BeforeInvocationEvent

    read, _ = _bucket({f"uploads/{SID}/{UID}/a.txt": b"hello"})
    plugin = Attachments(FakeSandbox(), read)
    agent = type("A", (), {})()
    ctx = RuntimeContext(session_id=SID, event={"attachments": [_item()]})
    await plugin._on_invocation(BeforeInvocationEvent(agent=agent, messages=[], invocation_state={RUN_CONTEXT_STATE_KEY: ctx}))
    plugin._render(None)
    plugin._on_model_call(AfterModelCallEvent(agent=agent, invocation_state={}, exception=RuntimeError("throttled")))
    assert plugin._carried
    plugin._on_model_call(AfterModelCallEvent(agent=agent, invocation_state={}))
    assert plugin._carried  # that call never sent the block
    plugin._render(None)
    plugin._on_model_call(AfterModelCallEvent(agent=agent, invocation_state={}))
    assert plugin._carried == []


@pytest.mark.asyncio
async def test_an_oversized_file_does_not_use_up_the_message_total():
    from strandly.core import uploads

    huge = b"x" * (uploads.MAX_UPLOAD_BYTES + 1)
    read, _ = _bucket({f"uploads/{SID}/{UID}/big.bin": huge, f"uploads/{SID}/{UID2}/a.txt": b"ok"})
    sandbox = FakeSandbox()
    results = await copy_attachments([_item(UID, "big.bin"), _item(UID2)], SID, sandbox, read)
    assert results[0]["error"] == "it is over the size limit" and "path" in results[1]
