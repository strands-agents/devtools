"""New ownership rules cover native dashboard entry points and exact portal run receipts."""

import json
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from test_dashboard_api import FakeReader, _evt, handler

from strandly.ops.portal import Portal
from strandly.ops.portal_store import SQLiteRecords


class Runtime:
    workspace = ""

    def __init__(self):
        self.launched = []

    def validate(self, choice, sid):
        if choice["model"] == "refused":
            raise ValueError("Unsupported model")
        return {"model": choice["model"] or "test/default", "effort": choice["effort"] or "auto"}

    def state(self, sid, rid):
        return {}

    def launch(self, row, turn):
        self.launched.append((row["id"], turn["id"]))

    def artifacts(self, sid, parts, q):
        return {"items": []}


@pytest.fixture
def peers(tmp_path):
    db = SQLiteRecords(tmp_path / "test.db")
    runtime = Runtime()
    return (Portal(db, "alice", "cloud", runtime), Portal(db, "bob", "cloud", runtime))


def ask(portal, resource, **fields):
    return portal.handle(
        "POST",
        resource.split("/"),
        {"requestId": uuid.uuid4().hex, "message": "First question", **fields},
        {},
    )


def test_track_preserves_identity_history_audience_and_deduplicates_concurrent_requests(peers):
    alice, bob = peers
    _, chat = ask(alice, "conversations")
    sid = chat["id"]
    request = uuid.uuid4().hex

    def track(_):
        return ask(
            alice,
            f"conversations/{sid}/track",
            message="Fix it",
            goal="Checks pass",
            attempts=2,
            requestId=request,
            audience="team",
        )

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(track, range(5)))
    assert any(code == 200 for code, _ in results)
    assert track(None)[1]["id"] == sid
    assert ask(alice, f"conversations/{sid}/track")[1]["audience"] == "private"
    turns = alice.dispatch("GET", ["conversations", sid, "turns"], {}, {})["items"]
    assert {t["message"] for t in turns} == {"First question", "Fix it"}
    assert alice.runtime.launched == [(sid, chat["lastRun"]), (sid, request)]
    assert bob.dispatch("GET", ["tasks"], {}, {})["items"] == []
    for tail in (
        [],
        ["turns"],
        ["artifacts"],
        ["artifacts", request, "download"],
        ["runs", request],
    ):
        assert bob.handle("GET", ["conversations", sid, *tail], {}, {})[0] == 404
    for tail in (["turns"], ["runs", request, "cancel"], ["settings"]):
        assert bob.handle("POST", ["conversations", sid, *tail], {}, {})[0] == 404


def test_legacy_visibility_and_native_route_access(peers):
    alice, bob = peers
    _, row = ask(alice, "conversations")
    sid = row["id"]
    ledger = FakeReader(
        [
            {
                "session_id": id_,
                "task_id": uuid.uuid4().hex,
                "started_at": "2026-01-01",
                "status": "completed",
            }
            for id_ in (sid, "previous-session")
        ]
    )
    for portal, expected in (
        (alice, {sid, "previous-session"}),
        (bob, {"previous-session"}),
        (None, {"previous-session"}),
    ):
        code, data = handler.route(_evt("/api/sessions"), ledger, portal=portal)
        assert code == 200 and {s["session_id"] for s in data["sessions"]} == expected
        assert (
            next(s for s in data["sessions"] if s["session_id"] == "previous-session")["audience"]
            == "legacy"
        )
    for method, path in (
        ("GET", f"/api/sessions/{sid}"),
        ("PATCH", f"/api/sessions/{sid}"),
        ("GET", "/api/chat"),
        ("POST", "/api/chat"),
        ("POST", "/api/chat/uploads"),
        ("GET", "/api/workproducts"),
        ("POST", "/api/chat/transcribe"),
        ("GET", "/api/chat/transcribe/job"),
    ):
        evt = _evt(
            path, method, params={"id": sid}, query={"session_id": sid, "task_id": row["lastRun"]}
        )
        evt["body"] = json.dumps({"sessionId": sid, "message": "Continue", "action": "cancel"})
        assert handler.route(evt, ledger, portal=bob)[0] == 404


def test_personal_presets_pin_revisions_and_team_members_share_the_same_task(peers):
    alice, bob = peers
    _, preset = ask(
        alice,
        "profiles",
        name="Iris",
        instructions="Check CI",
        mode="replace",
        personality="Terse",
        appearance={"dimension": "3D", "color": "Iris", "accessory": "glasses"},
        model="test/one",
        effort="high",
    )
    assert bob.handle("GET", ["profiles", preset["id"]], {}, {})[0] == 404
    _, task = ask(alice, "tasks", profileId=preset["id"], audience="team", goal="Build passes")
    _, newer = alice.handle(
        "PUT",
        ["profiles", preset["id"]],
        {**preset, "personality": "custom", "voice": "Use plain words."},
        {},
    )
    assert newer["version"] == 2
    assert alice.handle("PUT", ["profiles", preset["id"]], preset, {})[0] == 409
    assert bob.dispatch("GET", ["tasks"], {}, {"view": "team"})["items"][0]["id"] == task["id"]
    assert bob.dispatch("GET", ["tasks"], {}, {})["items"] == []
    assert ask(bob, f"conversations/{task['id']}/turns")[0] == 200
    assert alice.conversation(task["id"])["persona"]["version"] == 1
    assert (
        ask(alice, "conversations", profileId=preset["id"])[1]["persona"]["voice"]
        == "Use plain words."
    )
    assert ask(alice, "tasks")[1]["audience"] == "private"
    old = alice.db.get("profiles#alice", preset["id"])
    del old["personality"]
    old["version"] += 1
    alice.db.save(old)
    assert alice.preset(preset["id"])["personality"] == "deployment"


def test_model_refusal_is_atomic_and_the_next_turn_uses_committed_settings(peers):
    alice, _ = peers
    _, chat = ask(alice, "conversations", model="test/one", effort="low")
    sid = chat["id"]
    assert ask(alice, f"conversations/{sid}/settings", model="refused")[0] == 400
    assert alice.conversation(sid)["model"] == "test/one"
    assert ask(alice, f"conversations/{sid}/settings", model="test/two", effort="high")[0] == 200
    ask(alice, f"conversations/{sid}/turns")
    turns = alice.db.page("turn#" + sid)
    assert {(t["effective"]["model"], t["effective"]["effort"]) for t in turns} == {
        ("test/one", "low"),
        ("test/two", "high"),
    }


@pytest.mark.parametrize(
    "verdict,terminal,goal,want",
    [
        ("PASS", "completed", "Check it", "Done"),
        ("BYPASS", "completed", "", "Done"),
        ("BYPASS", "completed", "Check it", "Needs review"),
        ("RETRY", "completed", "Check it", "Needs review"),
        ("unavailable", "completed", "Check it", "Needs review"),
        ("NEEDS_INPUT", "completed", "", "Needs review"),
        ("cancelled", "cancelled", "", "Needs review"),
        ("background", "completed", "Check it", "In progress"),
        ("", "failed", "", "Failed"),
    ],
)
async def test_run_projection_and_replay_safe_outputs(tmp_path, verdict, terminal, goal, want):
    from strandly.core.config import Config
    from strandly.serve.portal_run import PortalRun

    payload = {
        "sessionId": "desk-" + "a" * 40,
        "resultId": "b" * 32,
        "portalAssignment": {"goal": goal, "attempts": 1},
    }
    run = PortalRun(Config({}, local_store=str(tmp_path)), payload)
    if verdict:
        await run.judged(verdict, "Observed reason")
    await run.finish({"status": terminal, "result": "Actual report", "error": "Execution error"})
    saved = json.loads(next(tmp_path.rglob("progress.json")).read_text())
    assert saved["status"] == want and saved["runId"] == payload["resultId"]
    if verdict:
        assert saved["goalEvents"][0]["disposition"] == verdict
    aid = await run.output("report.txt", b"example")
    assert await run.output("report.txt", b"example") == aid
    manifest = json.loads(next(tmp_path.rglob(aid + ".json")).read_text())
    assert manifest["size"] == 7 and next(tmp_path.rglob(aid + ".data")).read_bytes() == b"example"


def test_tracking_historical_chat_preserves_shared_audience_and_transcript_boundary(peers):
    alice, bob = peers
    sid = "portal-original-conversation"
    history = [
        {"id": "1", "role": "user", "text": "Why did CI fail?"},
        {"id": "2", "role": "assistant", "text": "The fixture moved."},
    ]
    alice.legacy_history = bob.legacy_history = lambda key: history if key == sid else []
    assert alice.conversation(sid)["audience"] == "team"
    _, tracked = ask(alice, f"conversations/{sid}/track", message="Fix CI", effort="high")
    assert tracked["id"] == sid and tracked["firstMessage"] == history[0]["text"]
    history.append({"id": "3", "role": "user", "text": "Fix CI"})
    assert bob.dispatch("GET", ["conversations", sid, "history"], {}, {})["items"] == history[:2]
    ask(bob, f"conversations/{sid}/settings", effort="low")
    assert bob.conversation(sid)["assignmentModel"]["effort"] == "high"
    assert len(bob.dispatch("GET", ["tasks"], {}, {"view": "team"})["items"]) == 1


def test_local_cloud_file_transfers_keep_login_out_of_object_requests(monkeypatch):
    import base64

    import httpx

    from strandly.serve import portal_local

    aid = "1" * 32
    url = "https://example-bucket.s3.us-west-2.amazonaws.com"
    ticket = {
        "url": url,
        "fields": {"key": "object"},
        "uploadId": aid,
        "size": 3,
        "contentType": "text/plain",
        "name": "note.txt",
    }
    requests = []
    monkeypatch.setattr(
        portal_local, "cloud_request", lambda *args: (200, json.dumps(ticket).encode())
    )

    def capture(method, dest, **kwargs):
        requests.append((method, dest, kwargs))
        return httpx.Response(200, request=httpx.Request(method, dest), content=b"abc")

    monkeypatch.setattr(httpx, "get", lambda dest, **kw: capture("GET", dest, **kw))
    monkeypatch.setattr(httpx, "post", lambda dest, **kw: capture("POST", dest, **kw))
    meta = {"data": base64.b64encode(b"abc").decode(), "size": 3}
    code, data = portal_local.cloud_transfer(
        "POST", ["cloud", "api", "chat", "uploads"], json.dumps(meta).encode()
    )
    assert code == 200 and json.loads(data)["uploadId"] == aid
    assert portal_local.cloud_transfer(
        "GET", ["cloud", "api", "conversations", "desk-id", "files", aid], b""
    ) == (200, b"abc")
    assert all(dest == url and "headers" not in kw for _, dest, kw in requests)


@pytest.mark.parametrize(
    "verdicts,expected", [(["RETRY", "PASS"], "Done"), (["RETRY", "RETRY"], "Needs review")]
)
async def test_real_goal_retries_update_the_same_portal_run(
    tmp_path, monkeypatch, verdicts, expected
):
    import strands
    from strands import Agent

    from harness.plugins._interrupt_fixtures import ScriptedModel, text_response_events
    from strandly.core.config import Config
    from strandly.plugins.goal import CriticEvaluation, build_goal_loop
    from strandly.serve.portal_run import PortalRun, current

    remaining = iter(verdicts)

    class Critic:
        def __init__(self, **kwargs):
            pass

        async def invoke_async(self, prompt):
            verdict = CriticEvaluation(
                verdict=next(remaining), reason="Checked output", feedback="Complete the report"
            )
            return type("Result", (), {"structured_output": verdict})()

    monkeypatch.setattr(strands, "Agent", Critic)
    model = ScriptedModel([text_response_events("draft"), text_response_events("final")])
    actor = Agent(
        model=model,
        plugins=[build_goal_loop("Produce a report", max_attempts=2)],
        callback_handler=None,
    )
    run = PortalRun(
        Config({}, local_store=str(tmp_path)),
        {
            "sessionId": "desk-example",
            "resultId": "c" * 32,
            "portalAssignment": {"goal": "Produce a report", "attempts": 2},
        },
    )
    token = current.set(run)
    try:
        result = await actor.invoke_async("Write a report")
        await run.finish({"status": "completed", "result": str(result)})
    finally:
        current.reset(token)
    state = json.loads(next(tmp_path.rglob("progress.json")).read_text())
    assert state["status"] == expected
    assert [(e["attempt"], e["disposition"]) for e in state["goalEvents"]] == list(
        enumerate(verdicts, 1)
    )
    assert any(
        json.loads(f.read_text())["name"] == "Attempt 1.log"
        for f in tmp_path.glob("session/*/outputs/*.json")
    )


def test_cloud_heartbeat_distinguishes_a_long_model_call_from_a_missing_worker(monkeypatch):
    from datetime import datetime, timezone

    from strandly.ops.portal_cloud import CloudRuntime

    cloud = CloudRuntime(None, None, "bucket", lambda: {})
    state = {"status": "In progress", "updated": "2026-01-01T00:00:00+00:00"}
    pulse = {"updated": datetime.now(timezone.utc).isoformat()}
    monkeypatch.setattr(
        cloud, "read", lambda key: pulse if key.endswith("heartbeat.json") else state
    )
    assert cloud.state("s", "r")["status"] == "In progress"
    pulse.clear()
    assert cloud.state("s", "r")["status"] == "Needs review"
