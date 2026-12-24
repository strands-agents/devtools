"""memory_conflicts: records, scan, judge, evidence, decisions, GitHub publishing, triage (all faked)."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from strandly_workflows.memory_conflicts.core import (
    arbiter,
    decisions,
    github,
    judge,
    records,
    scan,
    triage,
)
from strandly_workflows.memory_conflicts.core.decisions import Entry, RecordRef
from strandly_workflows.memory_conflicts.core.records import Record
from strandly_workflows.memory_conflicts.pr_review import evidence
from strandly_workflows.memory_conflicts.pr_review.evidence import (
    CodeFinding,
    CodeVerdict,
    Snapshot,
)

T0 = datetime(2026, 12, 1, tzinfo=UTC)
T1 = datetime(2026, 12, 20, tzinfo=UTC)


def rec(i: str, text: str = "", module: str = "models", created: datetime = T0, **meta: str) -> Record:
    return Record(id=i, text=text or f"rule {i}", namespace="/x/standards/",
                  metadata={"module": module, **meta}, source_time=created, created_at=created, updated_at=created)


# --- records -------------------------------------------------------------------------------------


def test_from_summary_reads_text_metadata_and_dates() -> None:
    r = records.from_summary({
        "memoryRecordId": "mem-1", "content": {"text": " [RULE] x "}, "namespaces": ["/a/preferences/"],
        "timestamp": datetime(2025, 10, 6, 18, tzinfo=UTC),
        "metadata": {"module": {"stringValue": "agent"}, "source_prs": {"stringListValue": ["966", "12"]},
                     "x-amz-agentcore-memory-createdAt": {"dateTimeValue": datetime(2026, 12, 18, tzinfo=UTC)},
                     "x-amz-agentcore-memory-updatedAt": {"dateTimeValue": "2026-12-19 10:00:00-05:00"}},
    })
    assert (r.id, r.text, r.strategy, r.meta("module"), r.meta("source_prs")) == ("mem-1", "[RULE] x", "preferences", "agent", "966,12")
    assert r.created_at == datetime(2026, 12, 18, tzinfo=UTC) and r.updated_at.isoformat() == "2026-12-19T10:00:00-05:00"
    assert r.touched_in(datetime(2026, 12, 19, tzinfo=UTC), T1) and not r.touched_in(T1, datetime(2027, 1, 1, tzinfo=UTC))


def test_list_records_paginates_every_namespace() -> None:
    calls: list[dict[str, Any]] = []

    class Client:
        def list_memory_records(self, **kw: Any) -> dict[str, Any]:
            calls.append(kw)
            page = {"memoryRecordSummaries": [{"memoryRecordId": f"{kw['namespace']}{kw.get('nextToken', 0)}"}]}
            return page | ({"nextToken": "1"} if "nextToken" not in kw else {})

    out = records.list_records(Client(), "mem", ["/a/", "/b/"])
    assert [r.id for r in out] == ["/a/0", "/a/1", "/b/0", "/b/1"] and len(calls) == 4


def test_parts_keep_a_group_whole_when_it_fits_and_overlap_when_it_does_not() -> None:
    rs = [rec(f"r{i:03d}", "x" * 400) for i in range(30)]
    assert list(records.parts(rs, 1_000_000)) == [rs]
    windows = list(records.parts(rs, 1_000))
    assert len(windows) > 1 and windows[-1][-1] is rs[-1]
    for left, right in zip(windows, windows[1:], strict=False):
        assert {r.id for r in left} & {r.id for r in right}  # consecutive windows share records


# --- scan ----------------------------------------------------------------------------------------


def test_scan_group_maps_labels_dedupes_across_passes_and_drops_bad_labels() -> None:
    rs = [rec("a"), rec("b"), rec("c")]
    seen: list[str] = []

    def fake(prompt: str, body: str) -> list[dict[str, Any]]:
        seen.append(body)
        labels = {line.split(" ", 1)[0]: line for line in body.splitlines() if line.startswith("R")}
        ra = next(k for k, v in labels.items() if "rule a" in v)
        rb = next(k for k, v in labels.items() if "rule b" in v)
        return [{"a": ra, "b": rb, "kind": "contradiction", "why": "w"},
                {"a": ra, "b": ra, "kind": "tension", "why": "self"}, {"a": "R9", "b": "R1", "kind": "tension", "why": "oob"}]

    out = scan.scan_group("models", rs, fake, domain="d", token_budget=100_000, passes=2)
    assert len(seen) == 2 and [c.key for c in out] == [("a", "b")] and out[0].group == "models"


def test_scan_group_skips_a_group_of_one() -> None:
    assert scan.scan_group("g", [rec("a")], lambda p, b: pytest.fail("no call"), domain="d", token_budget=10) == []


# --- judge ---------------------------------------------------------------------------------------


def _reading(verdict: str = "conflict") -> judge.Reading:
    return judge.Reading(case="c", r1_says="x", r2_says="y", verdict=verdict)


@pytest.mark.parametrize(("p", "verdict", "by"), [(0.95, "conflict", "decider"), (0.05, "compatible", "decider"),
                                                   (0.5, "intended_exception", "strong")])
def test_the_decider_is_final_outside_the_band_and_the_strong_model_judges_inside(p: float, verdict: str, by: str) -> None:
    strong_calls: list[str] = []

    def strong(prompt: str, text: str) -> judge.Reading:
        strong_calls.append(text)
        return _reading("intended_exception")

    j = judge.judge_pair(rec("a"), rec("b"), domain="D", read=lambda p_, t: _reading(), decide=lambda s, q: p, strong=strong)
    assert (j.verdict, j.judged_by) == (verdict, by) and bool(strong_calls) == (by == "strong")


def test_the_decider_sees_the_domain_and_the_readers_case() -> None:
    got: dict[str, str] = {}
    judge.judge_pair(rec("a"), rec("b"), domain="DOMAIN", read=lambda p, t: _reading(),
                     decide=lambda s, q: got.update(state=s, q=q) or 0.95, strong=lambda p, t: _reading())
    assert got["state"].startswith("DOMAIN") and "Case: c" in got["q"] and "R1 says: x" in got["q"]


# --- evidence ------------------------------------------------------------------------------------


@pytest.fixture
def snap(tmp_path: Path) -> Snapshot:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("def f():\n    raise   TypeError('unsupported')\n")
    (tmp_path / ".github").mkdir()
    (tmp_path / ".github" / "ci.yml").write_text("on: push\n")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "x.js").write_text("raise TypeError")
    (tmp_path / "blob.bin").write_bytes(b"\0\1raise")
    return Snapshot(tmp_path, ref="o/r@abc")


def test_snapshot_grep_read_and_quote_check(snap: Snapshot) -> None:
    assert set(snap.files) == {"src/a.py", ".github/ci.yml"}  # vendored and binary files skipped
    assert snap.grep(r"raise\s+TypeError") == "src/a.py:2:    raise   TypeError('unsupported')"
    assert snap.grep("on:", glob="*.py") == "no matches" and snap.grep("(") .startswith("invalid regex")
    assert snap.read("./src/a.py", 2, 2) == "2:     raise   TypeError('unsupported')"
    assert snap.read("../etc/passwd").startswith("no such text file")
    assert snap.has_quote("src/a.py", "raise TypeError('unsupported')")  # whitespace-normalized
    assert not snap.has_quote("src/a.py", "raise ValueError") and not snap.has_quote("src/a.py", "raise")
    assert snap.has_quote(".github/ci.yml", "on: push")


def test_find_marks_quotes_and_turns_an_agent_failure_into_an_error_finding(snap: Snapshot) -> None:
    verdict = CodeVerdict(follows="R1", reason="r", evidence=[
        evidence.Evidence(path="src/a.py", quote="raise TypeError('unsupported')", supports="R1"),
        evidence.Evidence(path="src/a.py", quote="made up line here", supports="R2")])
    f = evidence.find(rec("a"), rec("b"), "w", domain="d", snapshot=snap, run=lambda p, t, s: verdict)
    assert [e["verified"] for e in f.evidence] == [True, False] and f.supported()

    calls: list[int] = []

    def boom(p: str, t: str, s: Snapshot) -> CodeVerdict:
        calls.append(1)
        raise RuntimeError("throttled")

    err = evidence.find(rec("a"), rec("b"), "w", domain="d", snapshot=snap, run=boom)
    assert err.follows == "error" and "throttled" in err.reason and not err.supported() and len(calls) == 2

    def flaky(p: str, t: str, s: Snapshot) -> CodeVerdict:
        calls.append(1)
        if len(calls) == 3:
            raise TimeoutError("stalled stream")
        return verdict

    assert evidence.find(rec("a"), rec("b"), "w", domain="d", snapshot=snap, run=flaky).follows == "R1"  # retried once


def _finding(follows: str, verified: bool = True, supports: str | None = None) -> CodeFinding:
    return CodeFinding(follows, "r", [{"path": "p", "quote": "q", "supports": supports or follows, "verified": verified}])


@pytest.mark.parametrize(("first", "second", "expected"), [
    (_finding("R1"), _finding("R1"), True),
    (_finding("R2"), _finding("R2"), True),
    (_finding("R1"), _finding("R2"), False),
    (_finding("R1"), _finding("both_scoped"), False),
    (_finding("R1"), _finding("R1", verified=False), False),  # a pass with no verified support
    (_finding("R1"), _finding("R1", supports="R2"), False),
    (_finding("not_in_code"), _finding("not_in_code"), False),
])
def test_passes_agree_only_on_the_same_record_with_verified_support(first, second, expected) -> None:
    assert evidence.agree(first, second) is expected


def _verdict(follows: str, quote: str = "raise TypeError('unsupported')") -> CodeVerdict:
    return CodeVerdict(follows=follows, reason="r", evidence=[evidence.Evidence(path="src/a.py", quote=quote, supports=follows)])


def test_the_code_arbiter_decides_when_both_passes_agree_and_shows_its_evidence(snap: Snapshot) -> None:
    agree = evidence.CodeArbiter(snap, (lambda p, t, s: _verdict("R2"), lambda p, t, s: _verdict("R2")), domain="d")
    ruling = agree.arbitrate(rec("a"), rec("b"), "w")
    assert (ruling.status, ruling.decision) == (arbiter.AUTO, "keep_r2") and agree.name == "code"
    assert ruling.details["ref"] == "o/r@abc" and [p["follows"] for p in ruling.details["passes"]] == ["R2", "R2"]
    split = evidence.CodeArbiter(snap, (lambda p, t, s: _verdict("R1"), lambda p, t, s: _verdict("R2")), domain="d")
    assert split.arbitrate(rec("a"), rec("b"), "w") == arbiter.Arbitration(arbiter.HUMAN, None, split.arbitrate(rec("a"), rec("b"), "w").details)


def test_an_arbitration_carries_a_decision_exactly_when_it_is_auto() -> None:
    with pytest.raises(ValueError):
        arbiter.Arbitration(arbiter.AUTO)
    with pytest.raises(ValueError):
        arbiter.Arbitration(arbiter.HUMAN, "keep_r1")
    assert arbiter.HumanArbiter().arbitrate(rec("a"), rec("b"), "w") == arbiter.Arbitration(arbiter.HUMAN)


def test_a_view_shows_the_memorys_metadata_or_a_scopes_chosen_keys() -> None:
    r = rec("a", "text", enforcement="blocking", **{"x-amz-agentcore-memory-createdAt": "t"})
    default = records.View().render(1, r)
    assert "enforcement=blocking" in default and "module=models" in default and "x-amz" not in default
    chosen = records.View(keys=("enforcement",), scan_keys=(), scan_chars=2)
    assert "module=" not in chosen.render(1, r) and chosen.render_compact(1, r) == "R1 [standards] : te"
    ordered = records.View(sort_key="area").order([rec("b", area="z"), rec("a", area="z"), rec("c", area="a")])
    assert [x.id for x in ordered] == ["c", "a", "b"]


# --- decisions -----------------------------------------------------------------------------------


def entry(a: str, b: str, status: str = decisions.NEEDS_HUMAN, decision: str | None = "") -> Entry:
    proposed = {decisions.AUTO: "keep_r1", decisions.DISMISSED: "keep_both"}.get(status)
    return Entry(id=decisions.entry_id(a, b), status=status, conflict=f"{a} vs {b}",  # type: ignore[arg-type]
                 r1=RecordRef(id=a, text=a), r2=RecordRef(id=b, text=b), proposed=proposed,  # type: ignore[arg-type]
                 decision=proposed if decision == "" else decision)  # type: ignore[arg-type]


def test_labels_are_the_answered_entries_with_who_answered() -> None:
    f = decisions.DecisionsFile(scope="s", entries=[
        entry("a", "b"),                                    # waiting for a person: no label yet
        entry("a", "c", decision="keep_r2"),                # a person answered
        entry("a", "d", decisions.AUTO),                    # auto, let stand
        entry("a", "e", decisions.AUTO, decision="keep_r2"),  # auto, corrected
        entry("a", "f", decisions.DISMISSED),               # dismissed, let stand
        entry("a", "g", decisions.DISMISSED, decision="keep_r1"),  # dismissed, but it was a conflict
    ])
    got = [(lb.r2.id, lb.conflict, lb.keep, lb.by) for lb in decisions.labels(f)]
    assert got == [("c", True, "r2", "human"), ("d", True, "r1", "pipeline"), ("e", True, "r2", "human"),
                   ("f", False, None, "pipeline"), ("g", True, "r1", "human")]


def test_entry_ids_ignore_order_and_add_skips_known_ids() -> None:
    assert decisions.entry_id("a", "b") == decisions.entry_id("b", "a") != decisions.entry_id("a", "c")
    f = decisions.DecisionsFile(scope="s", entries=[entry("a", "b")])
    assert [e.id for e in f.add([entry("b", "a"), entry("a", "c")])] == [decisions.entry_id("a", "c")]


def test_dump_and_load_round_trip_with_the_header() -> None:
    f = decisions.DecisionsFile(scope="harness-sdk", entries=[entry("a", "b"), entry("c", "d", decisions.AUTO)])
    text = decisions.dump(f)
    assert text.startswith("# Memory conflict decisions") and decisions.load(text, scope="x") == f
    assert decisions.load(None, scope="s").entries == [] and decisions.load("", scope="s").scope == "s"


# --- github --------------------------------------------------------------------------------------


class FakeRepo:
    """Just enough of the GitHub REST API: refs, one file per ref, pulls."""

    def __init__(self, base_file: str | None = None, open_pr: bool = False, branch_file: str | None = None) -> None:
        self.refs = {"main": "sha-main"} | ({"strandly/memory-decisions": "sha-old"} if open_pr or branch_file else {})
        self.files = {"main": base_file, "strandly/memory-decisions": branch_file}
        self.prs = [{"number": 7, "html_url": "https://gh/pr/7"}] if open_pr else []
        self.log: list[str] = []

    def handler(self, req: httpx.Request) -> httpx.Response:
        path, m = req.url.path, req.method
        self.log.append(f"{m} {path}")
        if path.endswith("/pulls") and m == "GET":
            return httpx.Response(200, json=self.prs)
        if path.endswith("/pulls") and m == "POST":
            self.prs = [{"number": 8, "html_url": "https://gh/pr/8"}]
            return httpx.Response(201, json=self.prs[0])
        if "/pulls/" in path:
            return httpx.Response(200, json={})
        if "/git/ref/heads/" in path:
            name = path.split("/git/ref/heads/", 1)[1]
            return httpx.Response(200, json={"object": {"sha": self.refs[name]}}) if name in self.refs else httpx.Response(404)
        if path.endswith("/git/refs") or "/git/refs/heads/" in path:
            self.refs["strandly/memory-decisions"] = "sha-main"
            self.files["strandly/memory-decisions"] = self.files["main"]
            return httpx.Response(201, json={})
        if "/contents/" in path and m == "GET":
            text = self.files.get(req.url.params["ref"])
            if text is None:
                return httpx.Response(404)
            return httpx.Response(200, json={"content": base64.b64encode(text.encode()).decode(), "sha": "blob"})
        if "/contents/" in path and m == "PUT":
            body = json.loads(req.content)
            self.files[body["branch"]] = base64.b64decode(body["content"]).decode()
            return httpx.Response(200, json={})
        return httpx.Response(500)


TARGET = github.Target(repo="org/platform", path="review-memory/x/decisions.yaml")


def gh_for(fake: FakeRepo) -> github.GitHub:
    return github.GitHub("tok", client=httpx.Client(transport=httpx.MockTransport(fake.handler)))


def test_publish_opens_a_pr_from_a_fresh_branch_when_none_is_open() -> None:
    base = decisions.dump(decisions.DecisionsFile(scope="x", entries=[entry("a", "b")]))
    fake = FakeRepo(base_file=base)
    out = github.publish(gh_for(fake), TARGET, [entry("a", "b"), entry("c", "d")], scope="x", run_id="r1")
    assert out == github.Published(pr_url="https://gh/pr/8", created=True, added=1)
    written = decisions.load(fake.files["strandly/memory-decisions"], scope="x")
    assert [e.r1.id for e in written.entries] == ["a", "c"]  # the base's entry kept, the new one added
    assert "POST /repos/org/platform/git/refs" in fake.log


def test_publish_adds_to_the_open_pr_and_does_nothing_when_nothing_is_new() -> None:
    branch = decisions.dump(decisions.DecisionsFile(scope="x", entries=[entry("a", "b")]))
    fake = FakeRepo(open_pr=True, branch_file=branch)
    out = github.publish(gh_for(fake), TARGET, [entry("c", "d", decisions.AUTO)], scope="x", run_id="r2")
    assert out == github.Published(pr_url="https://gh/pr/7", created=False, added=1)
    assert not any("git/refs" in line for line in fake.log)  # the open PR's branch is not reset
    writes = len([line for line in fake.log if line.startswith("PUT")])
    assert github.publish(gh_for(fake), TARGET, [entry("a", "b")], scope="x", run_id="r3") is None
    assert len([line for line in fake.log if line.startswith("PUT")]) == writes


def test_known_ids_cover_the_base_and_the_open_branch() -> None:
    base = decisions.dump(decisions.DecisionsFile(scope="x", entries=[entry("a", "b")]))
    branch = decisions.dump(decisions.DecisionsFile(scope="x", entries=[entry("a", "b"), entry("c", "d")]))
    assert github.known_ids(gh_for(FakeRepo(base, open_pr=True, branch_file=branch)), TARGET, scope="x") == {
        decisions.entry_id("a", "b"), decisions.entry_id("c", "d")}
    assert github.known_ids(gh_for(FakeRepo(base)), TARGET, scope="x") == {decisions.entry_id("a", "b")}


def test_pr_body_lists_what_needs_a_person_and_what_the_code_settled_and_counts_new_dismissals() -> None:
    old, new = entry("e", "f", decisions.DISMISSED), entry("g", "h", decisions.DISMISSED)
    f = decisions.DecisionsFile(scope="x", entries=[entry("a", "b"), entry("c", "d", decisions.AUTO), old, new])
    body = github.pr_body(f, "p.yaml", {old.id})
    assert "**1 need you.** In `p.yaml`" in body and "**1 settled automatically**" in body and "keep_r1" in body
    assert "1 more pair(s) were judged not to conflict" in body and "Nothing needs you" not in body
    only = github.pr_body(decisions.DecisionsFile(scope="x", entries=[new]), "p.yaml")
    assert "need you" not in only and "Nothing needs you: merge to record these." in only


# --- triage --------------------------------------------------------------------------------------


def test_triage_scans_only_changed_groups_and_keeps_only_new_unknown_pairs(snap: Snapshot) -> None:
    fresh = datetime(2026, 12, 15, tzinfo=UTC)
    rs = [rec("a", module="m1", created=fresh), rec("b", module="m1"), rec("c", module="m1"),
          rec("x", module="m2"), rec("y", module="m2")]
    scanned: list[str] = []

    def scan_fn(prompt: str, body: str) -> list[dict[str, Any]]:
        scanned.append(body.splitlines()[0])
        ids = [line.split(": rule ", 1)[1] for line in body.splitlines() if ": rule " in line]
        at = {i: f"R{n + 1}" for n, i in enumerate(ids)}
        return [{"a": at["a"], "b": at["b"], "kind": "contradiction", "why": "w1"},  # new, unknown
                {"a": at["a"], "b": at["c"], "kind": "contradiction", "why": "w2"},  # new but known
                {"a": at["b"], "b": at["c"], "kind": "tension", "why": "w3"}]      # neither record changed

    code = evidence.CodeArbiter(snap, (lambda p, t, s: _verdict("R2"), lambda p, t, s: _verdict("R2")), domain="d")
    models = triage.Models(scan=scan_fn, read=lambda p, t: _reading(), decide=lambda s, q: 0.95,
                           strong=lambda p, t: pytest.fail("not needed"))
    out = triage.run(rs, since=datetime(2026, 12, 10, tzinfo=UTC), until=T1, known={decisions.entry_id("a", "c")},
                     models=models, arbiter=code, settings=triage.Settings(domain="d", group_key="module", scan_passes=1),
                     run_id="run-1")
    assert scanned == ["Group: m1"]  # m2 had no changed record
    assert [(e.r1.id, e.r2.id, e.status, e.decision, e.proposed) for e in out.entries] == [("a", "b", "auto", "keep_r2", "keep_r2")]
    e = out.entries[0]
    assert e.arbitration["by"] == "code" and e.arbitration["ref"] == "o/r@abc" and e.judged["by"] == "decider"
    assert e.triaged["run_id"] == "run-1" and e.r1.metadata == {"module": "m1"}
    assert out.stats["candidates"] == 1 and out.stats["auto"] == 1


def test_without_a_measured_arbiter_every_conflict_goes_to_a_person(snap: Snapshot) -> None:
    rs = [rec("a", created=datetime(2026, 12, 15, tzinfo=UTC)), rec("b")]
    models = triage.Models(scan=lambda p, b: [{"a": "R1", "b": "R2", "kind": "tension", "why": "w"}],
                           read=lambda p, t: _reading(), decide=lambda s, q: 0.95, strong=lambda p, t: _reading())
    out = triage.run(rs, since=datetime(2026, 12, 10, tzinfo=UTC), until=T1, known=set(), models=models,
                     arbiter=arbiter.HumanArbiter(), settings=triage.Settings(domain="d", group_key="module"), run_id="r")
    assert [(e.status, e.decision, e.arbitration) for e in out.entries] == [("needs_human", None, {"by": "human"})]


def test_every_judged_pair_is_recorded_and_a_failing_call_sends_its_pair_to_a_person() -> None:
    rs = [rec("a", created=datetime(2026, 12, 15, tzinfo=UTC)), rec("b"), rec("c"), rec("d")]
    pairs = {"b": "dismiss", "c": "judge fails", "d": "arbiter fails"}
    calls: dict[str, int] = {}

    def scan_fn(prompt: str, body: str) -> list[dict[str, Any]]:
        ids = [line.split(": rule ", 1)[1] for line in body.splitlines() if ": rule " in line]
        at = {i: f"R{n + 1}" for n, i in enumerate(ids)}
        return [{"a": at["a"], "b": at[x], "kind": "tension", "why": pairs[x]} for x in pairs]

    def read(prompt: str, text: str) -> judge.Reading:
        if "rule c" in text:
            calls["judge"] = calls.get("judge", 0) + 1
            raise TimeoutError("stalled")
        return _reading("compatible" if "rule b" in text else "conflict")

    class Flaky:
        name = "code"

        def arbitrate(self, a: Record, b: Record, why: str) -> arbiter.Arbitration:
            calls["arbiter"] = calls.get("arbiter", 0) + 1
            raise TimeoutError("stalled")

    models = triage.Models(scan=scan_fn, read=read, decide=lambda s, q: 0.5, strong=read)
    out = triage.run(rs, since=datetime(2026, 12, 10, tzinfo=UTC), until=T1, known=set(), models=models,
                     arbiter=Flaky(), settings=triage.Settings(domain="d", group_key="module", scan_passes=1), run_id="r")
    by = {e.r2.id: e for e in out.entries}
    assert (by["b"].status, by["b"].decision, by["b"].proposed, by["b"].judged["verdict"]) == ("dismissed", "keep_both", "keep_both", "compatible")
    assert (by["c"].status, by["c"].judged["by"], by["c"].decision) == ("needs_human", "error", None) and "stalled" in by["c"].judged["case"]
    assert (by["d"].status, by["d"].arbitration["by"]) == ("needs_human", "code") and "stalled" in by["d"].arbitration["error"]
    assert calls == {"judge": 2, "arbiter": 2}  # each retried once
    assert (out.stats["conflicts"], out.stats["dismissed"], out.stats["errors"]) == (2, 1, 2)


def test_triage_with_no_changed_record_calls_no_model(snap: Snapshot) -> None:
    fail = lambda *a: pytest.fail("no model call")  # noqa: E731
    out = triage.run([rec("a"), rec("b")], since=datetime(2026, 12, 10, tzinfo=UTC), until=T1, known=set(),
                     models=triage.Models(fail, fail, fail, fail), arbiter=arbiter.HumanArbiter(),
                     settings=triage.Settings(domain="d", group_key="module"), run_id="r")
    assert out.entries == [] and out.stats["groups_scanned"] == 0
