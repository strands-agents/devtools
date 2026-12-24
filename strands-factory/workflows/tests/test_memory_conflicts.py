"""memory_conflicts: the pipeline, the code arbiter, the table and the decisions PR, with real Strands Agents over
fake models (``memory_fakes``), a fake Decider, a fake DynamoDB table and a fake GitHub."""

from __future__ import annotations

import io
import re
import tarfile
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from memory_fakes import FakeDecider, FakeGitHub, FakeModel, FakeTable, labels, reading

from strandly_workflows.memory_conflicts.core import decisions_pr, pipeline, table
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
    assert [(c.a.id, c.b.id, c.why, c.group) for c in out] == [("a", "b", "R2 breaks R1, unlike another record", "m")]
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


def triage(records: list[Record], arbiter: Any, *, since: datetime = T0, known: set[str] = frozenset(),
           **kw: Any) -> tuple[list[pipeline.Conflict], dict[str, Any]]:
    """Run the pipeline; return what it saved, and its stats."""
    saved: list[pipeline.Conflict] = []
    kw.setdefault("models", models())
    stats = pipeline.run(records, since=since, until=T1, known=set(known), scope=SCOPE,
                         arbiter=lambda: arbiter, save=saved.append, **kw)
    return saved, stats


def ids(conflicts: list[pipeline.Conflict]) -> list[tuple[str, str]]:
    return sorted(tuple(sorted((c.a.id, c.b.id))) for c in conflicts)  # type: ignore[misc]


def test_a_run_saves_the_new_conflicts_of_changed_groups_only() -> None:
    rs = [rec("a", created=FRESH), rec("b"), rec("c"), rec("x", module="other"), rec("y", module="other")]
    m = models(scan=pairs_scan(("a", "b"), ("a", "c"), ("b", "c"), ("x", "y")))
    saved, stats = triage(rs, FixedArbiter("r2"), since=datetime(2026, 12, 10, tzinfo=UTC),
                          known={pipeline.pair_id("a", "c")}, models=m)
    # b-c and x-y involve no changed record; a-c is already known.
    assert ids(saved) == [("a", "b")]
    assert saved[0].ruling.keep == "r2"
    assert not any("Group: other" in text for _, text in m.fast.calls)
    assert stats["auto"] == 1


def test_a_conflict_the_arbiter_leaves_open_needs_a_person() -> None:
    saved, stats = triage([rec("a", created=FRESH), rec("b")], HumanArbiter(),
                          models=models(scan=pairs_scan(("a", "b"))))
    assert [c.ruling.keep for c in saved] == [None]
    assert stats["needs_human"] == 1


def test_a_stalled_judge_call_is_retried_once_then_the_pair_is_left_out() -> None:
    def read(text: str) -> dict[str, Any]:
        if "rule c" in text:
            raise TimeoutError("stalled")
        return reading()

    rs = [rec("a", created=FRESH), rec("b"), rec("c")]
    saved, stats = triage(rs, FixedArbiter("r1"), models=models(scan=pairs_scan(("a", "b"), ("a", "c")), read=read))
    assert ids(saved) == [("a", "b")]
    assert stats["judge_failed"] == 1


def test_a_stalled_arbitration_is_retried_once_then_goes_to_a_person() -> None:
    rs = [rec("a", created=FRESH), rec("b")]
    m = models(scan=pairs_scan(("a", "b")))
    saved, _ = triage(rs, FixedArbiter("r1", fail=1), models=m)
    assert [c.ruling.keep for c in saved] == ["r1"]
    saved, _ = triage(rs, FixedArbiter("r1", fail=2), models=m)
    assert [c.ruling.keep for c in saved] == [None]
    assert "stalled" in saved[0].ruling.details["error"]


def test_a_run_with_nothing_to_arbitrate_never_builds_the_arbiter() -> None:
    def boom(*a: Any) -> Any:
        raise AssertionError("not needed")

    m = Models(fast=FakeModel(boom), strong=FakeModel(boom), decider=FakeDecider(boom))
    saved: list[pipeline.Conflict] = []
    stats = pipeline.run([rec("a"), rec("b")], since=datetime(2026, 12, 10, tzinfo=UTC), until=T1, known=set(),
                         scope=SCOPE, models=m, arbiter=boom, save=saved.append)
    assert saved == [] and stats["groups_scanned"] == 0


def test_a_run_that_dies_while_arbitrating_has_already_saved_what_it_settled() -> None:
    saved: list[pipeline.Conflict] = []

    def save(c: pipeline.Conflict) -> None:
        if saved:
            raise RuntimeError("the runtime went away")
        saved.append(c)

    rs = [rec("a", created=FRESH), rec("b"), rec("c")]
    with pytest.raises(RuntimeError):
        pipeline.run(rs, since=T0, until=T1, known=set(), scope=SCOPE, workers=1,
                     models=models(scan=pairs_scan(("a", "b"), ("a", "c"))),
                     arbiter=lambda: FixedArbiter("r1"), save=save)
    assert len(saved) == 1  # known to the next run, which then has one pair fewer to do


def test_a_scan_label_that_names_no_record_is_dropped() -> None:
    def scan(text: str) -> dict[str, Any]:
        at = labels(text)
        return {"conflicts": [{"a": bad, "b": at["a"], "kind": "tension", "why": "?"}
                              for bad in ("R0", "R-1", "R3", "Rx", "")]}

    assert pipeline.scan("m", [rec("a"), rec("b")], models(scan=scan).fast, SCOPE) == []


# --- the code arbiter ------------------------------------------------------------------------


@pytest.fixture
def snap() -> code_arbiter.Code:
    return code_arbiter.Code("o/r@abc", {"src/a.py": "def f():\n    raise TypeError('unsupported')\n"})


def test_code_grep_read_and_quote_check(snap: code_arbiter.Code) -> None:
    assert snap.grep("TypeError") == "src/a.py:2:    raise TypeError('unsupported')"
    assert snap.grep("(").startswith("invalid regex") and snap.grep("TypeError", "*.ts") == "no matches"
    assert snap.read("./src/a.py", 2, 2) == "2:     raise TypeError('unsupported')"
    assert snap.read("/etc/hosts").startswith("no such file")
    assert snap.quoted("src/a.py", "raise   TypeError('unsupported')") and not snap.quoted("src/a.py", "raise")
    assert not snap.quoted("src/b.py", "raise TypeError('unsupported')")


def test_download_reads_the_default_branch_text_files_into_memory() -> None:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in (("o-r-abc123/main.py", b"print(1)\n"), ("o-r-abc123/node_modules/x.js", b"x\n"),
                           ("o-r-abc123/blob.bin", b"\0\1")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/repos/o/r/commits/HEAD":
            return httpx.Response(200, json={"sha": "abc123"})
        assert req.url.path == "/repos/o/r/tarball/abc123"
        return httpx.Response(200, content=buf.getvalue())

    code = code_arbiter.download(httpx.Client(transport=httpx.MockTransport(handler)), "o/r")
    assert code.ref == "o/r@abc123" and code.files == {"main.py": "print(1)\n"}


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
        snap: code_arbiter.Code, first: FakeModel, second: FakeModel, keep: str | None) -> None:
    ruling = code_arbiter.CodeArbiter(snap, (first, second), SCOPE).arbitrate(rec("a"), rec("b"), "why")
    assert ruling.keep == keep and ruling.details["ref"] == "o/r@abc" and len(ruling.details["passes"]) == 2
    assert "The conflict: why" in first.calls[0][1] and "DOMAIN" in first.calls[0][0]


# --- the table ------------------------------------------------------------------------------


def conflict(a: str, b: str, keep: str | None) -> pipeline.Conflict:
    first = rec(a, trust_tier="senior", **{"x-amz-agentcore-memory-createdAt": "t"})
    judged = pipeline.Judgement("conflict", "decider", 0.95, "case")
    return pipeline.Conflict(first, rec(b), "m", f"{a} vs {b}", judged,
                             Ruling(keep, {"ref": "o/r@abc"}), "code")  # type: ignore[arg-type]


def entry(a: str, b: str, keep: str | None = None) -> table.Entry:
    return table.Entry.of(conflict(a, b, keep), run_id="r1", at=T1)


def test_an_entry_records_the_conflict_and_the_ruling() -> None:
    auto, human = entry("a", "b", "r2"), entry("c", "d")
    assert (auto.status, auto.decision) == ("auto", "keep_r2")
    assert (human.status, human.decision) == ("needs_human", None)
    assert auto.r1.metadata == {"module": "m", "trust_tier": "senior"}  # the memory's own keys dropped
    assert auto.arbitration == {"by": "code", "ref": "o/r@abc"}
    assert auto.id == pipeline.pair_id("b", "a")


def test_the_table_records_each_conflict_once() -> None:
    t = table.DecisionsTable(FakeTable(), "s")
    for e in (entry("a", "b", "r1"), entry("c", "d"), entry("e", "f"), entry("a", "b")):
        t.put(e)
    assert t.known() == {entry("a", "b").id, entry("c", "d").id, entry("e", "f").id}
    assert sorted(e.r1.id for e in t.needs_human()) == ["c", "e"]
    assert next(iter(t.table.items.values()))["status"] == "auto"  # the first put of a-b stands


# --- the file --------------------------------------------------------------------------------


def question(a: str, b: str, **update: Any) -> decisions_pr.Question:
    return decisions_pr.Question.of(entry(a, b), "2027-01-01").model_copy(update=update)


def test_a_question_reads_top_down_and_ends_with_the_decision() -> None:
    e = entry("a", "b").model_copy(update={"arbitration": {"passes": [{"follows": "R1"}, {"follows": "not_in_code"}]}})
    q = decisions_pr.Question.of(e, "2027-01-01")
    assert list(q.model_dump()) == ["id", "module", "conflict", "case", "r1", "r2", "code", "records", "asked", "decision"]
    assert q.code == "agent 1: R1; agent 2: not_in_code"
    # The suggestions go on the decision line, so it must come after everything they choose between.
    assert decisions_pr.dump([q]).splitlines()[-1] == "  decision: null"


def test_the_file_round_trips_and_its_answered_questions_are_the_human_calls() -> None:
    answered, open_ = question("a", "b", decision="keep_both"), question("c", "d")
    text = decisions_pr.dump([answered, open_])
    assert decisions_pr.load(text) == [answered, open_]
    assert decisions_pr.human_calls(text) == [answered]


def test_the_next_file_adds_what_it_lacks_and_a_new_pr_asks_again_what_is_unanswered() -> None:
    answered = question("a", "b", decision="keep_r1")
    open_ = question("c", "d")
    entries = [entry("a", "b"), entry("c", "d"), entry("e", "f")]

    same_pr, asked = decisions_pr.next_file([answered, open_], entries, "2027-02-01", new_pr=False)
    assert [q.records[0] for q in same_pr] == ["a", "c", "e"] and asked == 1
    assert same_pr[1].asked == ["2027-01-01"]

    new_pr, asked = decisions_pr.next_file([answered, open_], entries, "2027-02-01", new_pr=True)
    assert asked == 2
    assert new_pr[0].asked == ["2027-01-01"]  # answered: not asked again
    assert new_pr[1].asked == ["2027-01-01", "2027-02-01"]


# --- the monthly PR --------------------------------------------------------------------------


TARGET = decisions_pr.Target(repo="up/repo", path="d/x.yaml", fork="bot/repo", branch="b")


def gh(fake: FakeGitHub) -> decisions_pr.GitHub:
    return decisions_pr.GitHub("tok", client=httpx.Client(transport=httpx.MockTransport(fake.handler)))


def publish(fake: FakeGitHub, entries: list[table.Entry], today: str = "2027-01-01", **kw: Any) -> Any:
    return decisions_pr.publish(gh(fake), TARGET, entries, scope="s", today=today, **kw)


def test_a_new_month_opens_one_pr_from_the_fork_with_each_conflict_then_three_buttons() -> None:
    fake = FakeGitHub()
    assert publish(fake, [entry("a", "b"), entry("c", "d")]) == decisions_pr.Published("https://gh/pr/8", asked=2)

    (pr,) = fake.created
    assert (pr["head"], pr["base"], pr["maintainer_can_modify"]) == ("bot:b", "main", True)
    (review,) = fake.reviews
    lines = fake.file().splitlines()
    assert {lines[c["line"] - 1] for c in review["comments"]} == {"  decision: null"}

    context, *buttons = review["comments"][:4]
    assert "```suggestion" not in context["body"]
    assert all(s in context["body"] for s in ("a vs b", "case", "rule a", "rule b"))
    assert [re.search(r"decision: (\w+)", b["body"]).group(1) for b in buttons] == [  # type: ignore[union-attr]
        "keep_r1", "keep_r2", "keep_both"]


def test_an_open_pr_gets_only_the_new_conflicts_and_a_rerun_changes_nothing() -> None:
    fake = FakeGitHub()
    publish(fake, [entry("a", "b")])
    fake.prs = [{"number": 8, "html_url": "https://gh/pr/8"}]  # still open

    assert publish(fake, [entry("a", "b"), entry("c", "d")]) == decisions_pr.Published("https://gh/pr/8", asked=1)
    assert len(fake.created) == 1
    assert [len(r["comments"]) for r in fake.reviews] == [4, 4]
    assert publish(fake, [entry("a", "b"), entry("c", "d")]) is None


def test_a_pr_closed_without_merging_is_asked_again_next_month() -> None:
    fake = FakeGitHub()
    publish(fake, [entry("a", "b")])
    closed = FakeGitHub()  # the base never got the file; no PR is open
    out = publish(closed, [entry("a", "b")], today="2027-02-01")
    assert out == decisions_pr.Published("https://gh/pr/8", asked=1)
    assert [q.records[0] for q in decisions_pr.load(closed.file())] == ["a"]


def test_a_month_with_every_question_answered_opens_nothing() -> None:
    fake = FakeGitHub(base_file=decisions_pr.dump([question("a", "b", decision="keep_r1")]))
    assert publish(fake, [entry("a", "b")], today="2027-02-01") is None
    assert fake.created == []


def test_a_big_month_is_reviewed_in_paced_batches_and_a_refused_review_is_finished_by_the_next_run() -> None:
    fake = FakeGitHub()
    fake.fail_reviews = 1
    many = [entry(f"a{i:02}", f"b{i:02}") for i in range(decisions_pr.REVIEW_BATCH * 2 + 1)]
    with pytest.raises(httpx.HTTPStatusError):
        publish(fake, many, sleep=lambda s: None)
    assert fake.created and fake.reviews == []  # the PR is open; its suggestions are not

    pauses: list[float] = []
    assert publish(fake, many, sleep=pauses.append) == decisions_pr.Published("https://gh/pr/8", asked=0)
    batch = 4 * decisions_pr.REVIEW_BATCH
    assert [len(r["comments"]) for r in fake.reviews] == [batch, batch, 4]
    assert pauses == [decisions_pr.REVIEW_PAUSE_SECONDS] * 2
    assert publish(fake, many) is None
