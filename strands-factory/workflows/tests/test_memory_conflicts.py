"""memory_conflicts: the pipeline, the code arbiter and the ledger, with real Strands Agents over
fake models (``memory_fakes``), a fake Decider, a fake DynamoDB table and a fake GitHub."""

from __future__ import annotations

import base64
import io
import json
import re
import tarfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from memory_fakes import FakeDecider, FakeModel

from strandly_workflows.memory_conflicts.core import ledger, pipeline
from strandly_workflows.memory_conflicts.core.pipeline import (
    HumanArbiter,
    Models,
    Record,
    Ruling,
    Scope,
)
from strandly_workflows.memory_conflicts.pr_review import code_arbiter

T0 = datetime(2026, 12, 1, tzinfo=UTC)
T1 = datetime(2026, 12, 20, tzinfo=UTC)
FRESH = datetime(2026, 12, 15, tzinfo=UTC)
SCOPE = Scope(name="s", namespaces=("/x/",), group_key="module", domain="DOMAIN", fields=("module",),
              scan_fields=("area",), sort_key="area")


def rec(i: str, text: str = "", module: str = "m", created: datetime = T0, **meta: str) -> Record:
    return Record(id=i, text=text or f"rule {i}", namespace="/x/standards/", metadata={"module": module, **meta},
                  source_time=created, created_at=created, updated_at=created)


def labels(text: str) -> dict[str, str]:
    """``{record id: "R<n>"}`` from a scan body (records are rendered ``R<n> ...: rule <id>``)."""
    return {m.group(2): m.group(1) for m in re.finditer(r"^(R\d+) .*: rule (\S+)$", text, re.M)}


def reading(verdict: str = "conflict", case: str = "the case") -> dict[str, Any]:
    return {"case": case, "r1_says": "x", "r2_says": "y", "verdict": verdict}


def models(scan: Any = None, read: Any = None, p: float = 0.95, strong: Any = None) -> Models:
    def fast(system: str, text: str, out: str) -> dict[str, Any]:
        return (scan or (lambda t: {"conflicts": []}))(text) if out == "ScanResult" else (read or (lambda t: reading()))(text)

    return Models(fast=FakeModel(fast), strong=FakeModel(lambda s, t, o: (strong or (lambda t: reading()))(t)),
                  decider=FakeDecider(lambda state, q: p))


# --- records ---------------------------------------------------------------------------------


def test_from_summary_reads_text_metadata_and_dates() -> None:
    r = pipeline.from_summary({
        "memoryRecordId": "mem-1", "content": {"text": " [RULE] do x "}, "namespaces": ["/a/standards/"],
        "timestamp": datetime(2026, 5, 1, tzinfo=UTC),
        "metadata": {"module": {"stringValue": "agent"}, "source_prs": {"stringListValue": ["1", "2"]},
                     "x-amz-agentcore-memory-createdAt": {"dateTimeValue": datetime(2026, 12, 18, tzinfo=UTC)},
                     "x-amz-agentcore-memory-updatedAt": {"dateTimeValue": "2026-12-19T00:00:00Z"}}})
    assert (r.text, r.strategy, r.meta("module"), r.meta("source_prs")) == ("[RULE] do x", "standards", "agent", "1,2")
    assert r.created_at == datetime(2026, 12, 18, tzinfo=UTC) and r.updated_at == datetime(2026, 12, 19, tzinfo=UTC)
    assert r.touched_in(datetime(2026, 12, 19, tzinfo=UTC), T1) and not r.touched_in(T1, datetime(2027, 1, 1, tzinfo=UTC))


def test_list_records_pages_through_every_namespace() -> None:
    class Client:
        def list_memory_records(self, **kw: Any) -> dict[str, Any]:
            ids, token = {None: ([kw["namespace"] + "1"], "t"), "t": ([kw["namespace"] + "2"], None)}[kw.get("nextToken")]
            return {"memoryRecordSummaries": [{"memoryRecordId": i} for i in ids]} | ({"nextToken": token} if token else {})

    assert [r.id for r in pipeline.list_records(Client(), "m", ["a", "b"])] == ["a1", "a2", "b1", "b2"]


def test_records_render_as_they_were_measured() -> None:
    r = rec("a", "text", area="api")
    assert r.scan_line(3, ("area", "nope")) == "R3 [standards] area=api: text"
    assert r.judge_text(1, ("module",)) == "R1 [standards] module=m source_time=2026-12-01\n    text"


# --- scan ------------------------------------------------------------------------------------


def test_scan_maps_labels_dedupes_across_passes_and_drops_bad_labels() -> None:
    bodies: list[str] = []

    def scan(text: str) -> dict[str, Any]:
        bodies.append(text)
        at = labels(text)
        return {"conflicts": [{"a": at["a"], "b": at["b"], "kind": "tension", "why": f"{at['b']} breaks {at['a']}, unlike R99"},
                              {"a": "R99", "b": at["a"], "kind": "tension", "why": "bad label"},
                              {"a": at["c"], "b": at["c"], "kind": "tension", "why": "self"}]}

    rs = [rec("a", area="z"), rec("b", area="a"), rec("c", area="m")]
    out = pipeline.scan("m", rs, models(scan=scan).fast, SCOPE)
    assert [(c.key, c.why, c.group) for c in out] == [(("a", "b"), "R2 breaks R1, unlike another record", "m")]
    assert len(bodies) == pipeline.SCAN_PASSES
    assert [line.split(": rule ")[1] for line in bodies[0].splitlines()[2:]] == ["b", "c", "a"]  # pass 1 by sort_key


def test_scan_skips_a_group_of_one() -> None:
    assert pipeline.scan("m", [rec("a")], models().fast, SCOPE) == []


# --- judge -----------------------------------------------------------------------------------


@pytest.mark.parametrize(("p", "verdict", "by"), [(0.95, "conflict", "decider"), (0.9, "conflict", "decider"),
                                                   (0.05, "compatible", "decider"), (0.5, "intended_exception", "strong"),
                                                   (0.89, "intended_exception", "strong")])
def test_the_decider_stands_outside_the_measured_band_and_opus_judges_inside(p: float, verdict: str, by: str) -> None:
    m = models(p=p, strong=lambda t: reading("intended_exception", "opus case"))
    j = pipeline.judge(rec("a"), rec("b"), m, SCOPE)
    assert (j.verdict, j.by, j.p_conflict) == (verdict, by, p)
    assert len(m.strong.calls) == (by == "strong")


def test_the_decider_sees_the_domain_the_pair_and_the_readers_case() -> None:
    m = models(read=lambda t: reading(case="CASE"))
    pipeline.judge(rec("a", "alpha"), rec("b", "beta"), m, SCOPE)
    ((state, question),) = m.decider.calls
    assert state.startswith("DOMAIN\n\nR1 [standards] module=m") and "alpha" in state and "beta" in state
    assert question.startswith("Case: CASE\nR1 says: x\nR2 says: y")
    assert "DOMAIN" in m.fast.calls[0][0]  # the reader's system prompt


# --- the run ---------------------------------------------------------------------------------


class FixedArbiter:
    name = "fixed"

    def __init__(self, keep: str | None = "r2", fail: int = 0) -> None:
        self.keep, self.fail, self.calls = keep, fail, 0

    def arbitrate(self, a: Record, b: Record, why: str) -> Ruling:
        self.calls += 1
        if self.calls <= self.fail:
            raise TimeoutError("stalled stream")
        return Ruling(self.keep, {"saw": why})  # type: ignore[arg-type]


def pairs_scan(*wanted: tuple[str, str]) -> Any:
    def scan(text: str) -> dict[str, Any]:
        at = labels(text)
        return {"conflicts": [{"a": at[a], "b": at[b], "kind": "tension", "why": f"{a}-{b}"}
                              for a, b in wanted if a in at and b in at]}
    return scan


def test_run_scans_only_changed_groups_and_judges_only_new_unknown_pairs() -> None:
    rs = [rec("a", created=FRESH), rec("b"), rec("c"), rec("x", module="other"), rec("y", module="other")]
    m = models(scan=pairs_scan(("a", "b"), ("a", "c"), ("b", "c"), ("x", "y")))
    out = pipeline.run(rs, since=datetime(2026, 12, 10, tzinfo=UTC), until=T1, known={("a", "c")}, scope=SCOPE,
                       models=m, arbiter=FixedArbiter("r2"))
    assert [(tuple(sorted((c.a.id, c.b.id))), c.ruling.keep, c.arbiter, c.judged.by) for c in out.conflicts] == [
        (("a", "b"), "r2", "fixed", "decider")]
    assert not any("Group: other" in t for _, t in m.fast.calls)  # no record of "other" changed
    assert (out.stats["proposed"], out.stats["candidates"], out.stats["auto"]) == (3, 1, 1)


def test_a_conflict_the_arbiter_leaves_open_needs_a_person() -> None:
    out = pipeline.run([rec("a", created=FRESH), rec("b")], since=T0, until=T1, known=set(), scope=SCOPE,
                       models=models(scan=pairs_scan(("a", "b"))), arbiter=HumanArbiter())
    assert [(c.ruling.keep, c.arbiter) for c in out.conflicts] == [(None, "human")] and out.stats["needs_human"] == 1


def test_a_stalled_call_is_retried_once_then_judging_leaves_the_pair_out_and_arbitration_asks_a_person() -> None:
    calls = {"read": 0}

    def read(text: str) -> dict[str, Any]:
        calls["read"] += 1
        if "rule c" in text:
            raise TimeoutError("stalled")
        return reading()

    rs = [rec("a", created=FRESH), rec("b"), rec("c")]
    once = FixedArbiter("r1", fail=1)
    out = pipeline.run(rs, since=T0, until=T1, known=set(), scope=SCOPE, arbiter=once, workers=1,
                       models=models(scan=pairs_scan(("a", "b"), ("a", "c")), read=read))
    assert [(tuple(sorted((c.a.id, c.b.id))), c.ruling.keep) for c in out.conflicts] == [(("a", "b"), "r1")]
    assert once.calls == 2 and out.stats["judge_failed"] == 1 and calls["read"] == 3  # a-b once, a-c twice

    always = FixedArbiter("r1", fail=9)
    out = pipeline.run(rs[:2], since=T0, until=T1, known=set(), scope=SCOPE, models=models(scan=pairs_scan(("a", "b"))),
                       arbiter=always)
    assert [(c.ruling.keep, "stalled" in c.ruling.details["error"]) for c in out.conflicts] == [(None, True)]


def test_a_run_with_no_changed_record_calls_no_model() -> None:
    def boom(*a: Any) -> Any:
        raise AssertionError("no model call")

    m = Models(fast=FakeModel(boom), strong=FakeModel(boom), decider=FakeDecider(boom))
    out = pipeline.run([rec("a"), rec("b")], since=datetime(2026, 12, 10, tzinfo=UTC), until=T1, known=set(), scope=SCOPE,
                       models=m, arbiter=HumanArbiter())
    assert out.conflicts == [] and out.stats["groups_scanned"] == 0


# --- the code arbiter ------------------------------------------------------------------------


@pytest.fixture
def snap(tmp_path: Path) -> code_arbiter.Snapshot:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("def f():\n    raise TypeError('unsupported')\n")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "x.js").write_text("raise TypeError('unsupported')\n")
    (tmp_path / "blob.bin").write_bytes(b"\0\1\2")
    return code_arbiter.Snapshot(tmp_path, ref="o/r@abc")


def test_snapshot_grep_read_and_quote_check(snap: code_arbiter.Snapshot) -> None:
    assert set(snap.files) == {"src/a.py"}
    assert snap.grep("TypeError") == "src/a.py:2:    raise TypeError('unsupported')" and snap.grep("(").startswith("invalid regex")
    assert snap.grep("TypeError", "*.ts") == "no matches"
    assert snap.read("./src/a.py", 2, 2) == "2:     raise TypeError('unsupported')"
    assert snap.has_quote("src/a.py", "raise   TypeError('unsupported')") and not snap.has_quote("src/a.py", "raise")
    assert not snap.has_quote("src/b.py", "raise TypeError('unsupported')")


def test_download_extracts_the_commit_ref_points_at(tmp_path: Path) -> None:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        data = b"print(1)\n"
        info = tarfile.TarInfo("o-r-abc123/main.py")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/repos/o/r/commits/main":
            return httpx.Response(200, json={"sha": "abc123"})
        assert req.url.path == "/repos/o/r/tarball/abc123" and req.headers["Authorization"] == "Bearer tok"
        return httpx.Response(200, content=buf.getvalue())

    root, sha = code_arbiter.download("o/r", "main", tmp_path / "x", "tok",
                                      client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert sha == "abc123" and (root / "main.py").read_text() == "print(1)\n"


def verdict(follows: str, quote: str = "raise TypeError('unsupported')") -> FakeModel:
    return FakeModel(lambda s, t, o: {"follows": follows, "reason": "r",
                                      "evidence": [{"path": "src/a.py", "quote": quote,
                                                    "supports": follows if follows in ("R1", "R2") else "neither"}]})


@pytest.mark.parametrize(("first", "second", "keep"), [
    (verdict("R2"), verdict("R2"), "r2"),
    (verdict("R1"), verdict("R1"), "r1"),
    (verdict("R1"), verdict("R2"), None),
    (verdict("R1"), verdict("not_in_code"), None),
    (verdict("R1"), verdict("R1", quote="a line that is not in the file"), None),
])
def test_the_code_arbiter_settles_only_when_both_agents_name_the_same_rule_with_a_real_quote(
        snap: code_arbiter.Snapshot, first: FakeModel, second: FakeModel, keep: str | None) -> None:
    ruling = code_arbiter.CodeArbiter(snap, (first, second), SCOPE).arbitrate(rec("a"), rec("b"), "why")
    assert ruling.keep == keep and ruling.details["ref"] == "o/r@abc" and len(ruling.details["passes"]) == 2
    assert "The conflict: why" in first.calls[0][1] and "DOMAIN" in first.calls[0][0]


# --- ledger: entries, the file, the table ----------------------------------------------------


def conflict(a: str, b: str, keep: str | None) -> pipeline.Conflict:
    first = rec(a, trust_tier="senior", **{"x-amz-agentcore-memory-createdAt": "t"})
    return pipeline.Conflict(first, rec(b), "m", f"{a} vs {b}", pipeline.Judgement("conflict", "decider", 0.95, "case"),
                             Ruling(keep, {"ref": "o/r@abc"}), "code")  # type: ignore[arg-type]


def entry(a: str, b: str, keep: str | None = None) -> ledger.Entry:
    return ledger.Entry.of(conflict(a, b, keep), run_id="r1", at=T1)


def test_an_entry_records_the_conflict_and_the_ruling() -> None:
    auto, human = entry("a", "b", "r2"), entry("c", "d")
    assert (auto.status, auto.decision, human.status, human.decision) == ("auto", "keep_r2", "needs_human", None)
    assert auto.r1.metadata == {"module": "m", "trust_tier": "senior"}  # the memory's own keys dropped
    assert auto.arbitration == {"by": "code", "ref": "o/r@abc"} and auto.judged["by"] == "decider"
    assert auto.id == ledger.entry_id("b", "a") and auto.pair == ("a", "b")


def question(a: str, b: str, **update: Any) -> ledger.Question:
    return ledger.Question.of(entry(a, b)).model_copy(update=update)


def test_a_question_carries_only_what_a_person_needs_to_choose() -> None:
    e = entry("a", "b").model_copy(update={"arbitration": {"by": "code", "passes": [{"follows": "R1"}, {"follows": "not_in_code"}]}})
    q = ledger.Question.of(e)
    assert list(q.model_dump().items()) == [  # in reading order: the answer last, after what it chooses between
        ("id", e.id), ("module", "m"), ("conflict", "a vs b"), ("case", "case"), ("r1", "rule a"), ("r2", "rule b"),
        ("code", "agent 1: R1; agent 2: not_in_code"), ("records", ["a", "b"]), ("asked", []), ("decision", None)]
    lines = ledger.dump([q]).splitlines()
    assert lines[-2:] == ["  asked: []", "  decision: null"]


def test_the_file_round_trips_and_its_answered_entries_are_the_human_calls() -> None:
    answered = question("a", "b", decision="keep_both")
    text = ledger.dump([answered, question("c", "d")])
    assert text.startswith("# Memory conflicts decided by people") and ledger.load(text) == [answered, question("c", "d")]
    assert [q.id for q in ledger.human_calls(text)] == [answered.id] and ledger.load(None) == []


class FakeTable:
    """Just enough of a boto3 DynamoDB Table: query by hash key (paged), conditional put, update."""

    def __init__(self) -> None:
        self.items: dict[tuple[str, str], dict[str, Any]] = {}

    def query(self, **kw: Any) -> dict[str, Any]:
        scope = kw["KeyConditionExpression"]._values[1]
        items = sorted((i for (s, _), i in self.items.items() if s == scope), key=lambda i: i["id"])
        start = kw.get("ExclusiveStartKey", {}).get("id", "")
        page = [i for i in items if i["id"] > start][:2]
        return {"Items": page} | ({"LastEvaluatedKey": {"id": page[-1]["id"]}} if len(page) == 2 else {})

    def put_item(self, Item: dict[str, Any], ConditionExpression: str) -> None:  # noqa: N803
        from botocore.exceptions import ClientError

        if (Item["scope"], Item["id"]) in self.items:
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "PutItem")
        self.items[(Item["scope"], Item["id"])] = dict(Item)

    def update_item(self, Key: dict[str, str], UpdateExpression: str, ExpressionAttributeValues: dict[str, Any]) -> None:  # noqa: N803
        self.items[(Key["scope"], Key["id"])]["asked_in"] = ExpressionAttributeValues[":u"]


@pytest.mark.parametrize("make", [lambda: ledger.MemoryStore(), lambda: ledger.DynamoStore(FakeTable(), "s")])
def test_the_table_knows_every_conflict_and_hands_out_each_unasked_one_once(make: Any) -> None:
    store = make()
    store.put([entry("a", "b", "r1"), entry("c", "d"), entry("e", "f"), entry("g", "h")])
    store.put([entry("a", "b")])  # recorded once: the first record stands
    assert store.known() == {("a", "b"), ("c", "d"), ("e", "f"), ("g", "h")}
    assert sorted(e.r1.id for e in store.pending()) == ["c", "e", "g"]
    store.mark_asked([entry("c", "d").id], "https://gh/pr/1")
    assert sorted(e.r1.id for e in store.pending()) == ["e", "g"]


# --- ledger: the monthly PR ------------------------------------------------------------------


class FakeGitHub:
    """Refs, one file per (repo, branch), pulls and reviews, for an upstream repo and a bot's fork."""

    def __init__(self, base_file: str | None = None, open_pr: bool = False) -> None:
        self.refs = {("up/repo", "main"): "sha-main"}
        self.files: dict[tuple[str, str], str | None] = {("up/repo", "main"): base_file}
        self.prs: list[dict[str, Any]] = [{"number": 7, "html_url": "https://gh/pr/7"}] if open_pr else []
        if open_pr:
            self.refs[("bot/repo", "b")] = "sha-pr"
            self.files[("bot/repo", "b")] = base_file
        self.created: list[dict[str, Any]] = []
        self.reviews: list[dict[str, Any]] = []
        self.fail_reviews = 0
        self.log: list[str] = []

    def handler(self, req: httpx.Request) -> httpx.Response:
        m, path = req.method, req.url.path
        self.log.append(f"{m} {path}")
        repo = "/".join(path.split("/")[2:4])
        body = json.loads(req.content) if req.content else {}
        if path.endswith("/pulls") and m == "GET":
            assert req.url.params["head"] == "bot:b"
            return httpx.Response(200, json=self.prs)
        if path.endswith("/pulls") and m == "POST":
            self.created.append(body)
            self.prs = [{"number": 8, "html_url": "https://gh/pr/8"}]
            return httpx.Response(201, json=self.prs[0])
        if path.endswith("/reviews"):
            if self.fail_reviews:
                self.fail_reviews -= 1
                return httpx.Response(403, json={"message": "secondary rate limit"})
            self.reviews.append(body)
            return httpx.Response(200, json={})
        if path.endswith("/comments") and m == "GET":
            every = [c for r in self.reviews for c in r["comments"]]
            page = int(req.url.params.get("page", "1"))
            return httpx.Response(200, json=every[(page - 1) * 100:page * 100])
        if "/pulls/" in path:
            return httpx.Response(200, json={})
        if "/git/ref/heads/" in path:
            sha = self.refs.get((repo, path.split("/git/ref/heads/", 1)[1]))
            return httpx.Response(200, json={"object": {"sha": sha}}) if sha else httpx.Response(404)
        if path.endswith("/git/refs") or "/git/refs/heads/" in path:
            assert repo == "bot/repo" and body["sha"] == "sha-main"
            self.refs[(repo, "b")] = body["sha"]
            self.files[(repo, "b")] = self.files[("up/repo", "main")]
            return httpx.Response(201, json={})
        if "/contents/" in path and m == "GET":
            text = self.files.get((repo, req.url.params["ref"]))
            return httpx.Response(404) if text is None else httpx.Response(
                200, json={"content": base64.b64encode(text.encode()).decode(), "sha": "blob"})
        if "/contents/" in path and m == "PUT":
            assert repo == "bot/repo"
            self.files[(repo, body["branch"])] = base64.b64decode(body["content"]).decode()
            return httpx.Response(200, json={})
        return httpx.Response(500)

    def file(self) -> str:
        return self.files[("bot/repo", "b")] or ""


TARGET = ledger.Target(repo="up/repo", path="d/x.yaml", fork="bot/repo", branch="b")


def gh(fake: FakeGitHub) -> ledger.GitHub:
    return ledger.GitHub("tok", client=httpx.Client(transport=httpx.MockTransport(fake.handler)))


def test_a_new_month_opens_one_pr_from_the_fork_with_the_choice_then_three_buttons_per_conflict() -> None:
    fake = FakeGitHub()
    out = ledger.publish(gh(fake), TARGET, [entry("a", "b"), entry("c", "d")], scope="s", today="2027-01-01")
    assert out == ledger.Published(pr_url="https://gh/pr/8", created=True, asked=2)
    (pr,) = fake.created
    assert (pr["head"], pr["base"], pr["maintainer_can_modify"]) == ("bot:b", "main", True)
    assert "2 memory conflict(s) need a person" in pr["body"] and "Commit suggestion" in pr["body"]
    assert [e.asked for e in ledger.load(fake.file())] == [["2027-01-01"]] * 2
    (review,) = fake.reviews
    lines = fake.file().splitlines()
    assert len(review["comments"]) == 8
    for c in review["comments"]:
        assert c["path"] == "d/x.yaml" and lines[c["line"] - 1] == "  decision: null"
    context, *buttons = review["comments"][:4]
    assert "```suggestion" not in context["body"]  # the choice, once, first
    assert all(s in context["body"] for s in ("a vs b", "case", "rule a", "rule b"))
    assert [re.search(r"decision: (\w+)", b["body"]).group(1) for b in buttons] == ["keep_r1", "keep_r2", "keep_both"]  # type: ignore[union-attr]
    assert not any("rule a" in b["body"] for b in buttons)  # buttons repeat nothing


def test_an_open_pr_gets_only_the_new_conflicts_and_nothing_new_touches_nothing() -> None:
    existing = ledger.dump([question("a", "b")])
    fake = FakeGitHub(base_file=existing, open_pr=True)
    fake.reviews.append({"comments": ledger.review_comments(existing, [question("a", "b")], TARGET.path)})  # already suggested
    out = ledger.publish(gh(fake), TARGET, [entry("a", "b"), entry("c", "d")], scope="s", today="2027-01-01")
    assert out == ledger.Published(pr_url="https://gh/pr/7", created=False, asked=1)
    assert not any("git/refs" in line for line in fake.log)  # the open PR's branch is kept
    assert [len(r["comments"]) for r in fake.reviews] == [4, 4]
    writes = sum(line.startswith("PUT") for line in fake.log)
    assert ledger.publish(gh(fake), TARGET, [entry("c", "d")], scope="s", today="2027-01-01") is None
    assert sum(line.startswith("PUT") for line in fake.log) == writes


def test_a_new_month_asks_again_what_the_last_one_left_unanswered() -> None:
    answered = question("a", "b", decision="keep_r1", asked=["2027-01-01"])
    still_open = question("c", "d", asked=["2027-01-01"])
    fake = FakeGitHub(base_file=ledger.dump([answered, still_open]))
    out = ledger.publish(gh(fake), TARGET, [], scope="s", today="2027-02-01")
    assert out is not None and out.asked == 1
    written = {q.records[0]: q for q in ledger.load(fake.file())}
    assert written["c"].asked == ["2027-01-01", "2027-02-01"] and written["a"].asked == ["2027-01-01"]
    line = ledger._decision_lines(fake.file(), {still_open.id})[still_open.id]
    assert [c["line"] for c in fake.reviews[0]["comments"]] == [line] * 4
    assert ledger.publish(gh(FakeGitHub(base_file=ledger.dump([answered]))), TARGET, [], scope="s", today="2027-02-01") is None


def test_a_big_month_is_reviewed_in_paced_batches_and_a_refused_review_is_finished_by_the_next_run() -> None:
    fake = FakeGitHub()
    fake.fail_reviews = 1
    many = [entry(f"a{i:02}", f"b{i:02}") for i in range(ledger.REVIEW_BATCH * 2 + 1)]
    with pytest.raises(httpx.HTTPStatusError):
        ledger.publish(gh(fake), TARGET, many, scope="s", today="2027-01-01", sleep=lambda s: None)
    assert fake.created and fake.reviews == []  # the PR is open, its suggestions are not
    pauses: list[float] = []
    out = ledger.publish(gh(fake), TARGET, many, scope="s", today="2027-01-01", sleep=pauses.append)
    assert out == ledger.Published(pr_url="https://gh/pr/8", created=False, asked=0)
    assert [len(r["comments"]) for r in fake.reviews] == [4 * ledger.REVIEW_BATCH, 4 * ledger.REVIEW_BATCH, 4]
    assert pauses == [ledger.REVIEW_PAUSE_SECONDS] * 2
    assert ledger.publish(gh(fake), TARGET, many, scope="s", today="2027-01-01") is None  # all asked, all suggested
