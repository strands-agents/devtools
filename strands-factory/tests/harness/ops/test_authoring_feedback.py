"""The authoring-feedback table as the workflows read it: entries, the cursor, and a decision's stamp."""

from __future__ import annotations

import json
from datetime import datetime, timezone

from fake_findings import FakeDynamo
from strandly.ops import authoring_feedback as af

REPO = "harness-sdk"


def _store() -> af.FindingsTable:
    return af.FindingsTable(FakeDynamo(), "findings")


def _stored(store: af.FindingsTable, eid: str, evidence: int, **extra: dict) -> None:
    ev = [{"url": f"https://x/{eid}/{k}", "key": f"https://x/{eid}/{k}", "pr": k, "author": "alice",
           "kind": "comment", "at": "2026-12-01T00:00:00+00:00"} for k in range(evidence)]
    store.client.put_item(TableName="findings", Item={
        "repo": {"S": REPO}, "id": {"S": eid}, "pattern": {"S": f"pattern {eid}"},
        "evidence": {"S": json.dumps(ev)}, **extra})


def test_load_lists_the_entries_most_evidence_first_without_the_cursor() -> None:
    store = _store()
    _stored(store, "small", 1)
    _stored(store, "big", 4, proposal={"S": json.dumps({"outcome": "needs-person", "note": "n", "at": "2026-12-02T00:00:00+00:00"})})
    store.client.put_item(TableName="findings", Item={"repo": {"S": REPO}, "id": {"S": af.CURSOR_ID},
                                                      "until": {"S": "2026-12-01T00:00:00+00:00"}})
    big, small = store.load(REPO)
    assert (big.id, small.id) == ("big", "small")
    assert big.proposal == {"outcome": "needs-person", "note": "n", "at": "2026-12-02T00:00:00+00:00"} and small.proposal is None
    assert big.summary() == "4 evidence, 4 PRs, 1 people, last seen 2026-12-01"


def test_the_cursor_reads_either_timestamp_form() -> None:
    """Strandly writes the cursor from the shell, so it may use GitHub's "…Z" form."""
    store = _store()
    assert store.cursor(REPO) is None
    for until in ("2026-12-01T07:00:00+00:00", "2026-12-01T07:00:00Z"):
        store.client.put_item(TableName="findings", Item={"repo": {"S": REPO}, "id": {"S": af.CURSOR_ID},
                                                          "until": {"S": until}})
        assert store.cursor(REPO) == datetime(2026, 12, 1, 7, tzinfo=timezone.utc)


def test_mark_sets_only_the_proposal() -> None:
    store = _store()
    _stored(store, "a", 2, evidence_count={"N": "2"})
    assert store.mark(REPO, "a", {"outcome": "proposed"})
    item = store.client.items[(REPO, "a")]
    assert json.loads(item["proposal"]["S"]) == {"outcome": "proposed"} and item["evidence_count"] == {"N": "2"}


def test_marking_an_entry_that_is_gone_says_so() -> None:
    store = _store()
    assert store.mark(REPO, "gone", {"outcome": "proposed"}) is False
    assert store.load(REPO) == []


def test_both_runs_get_the_writer_role_and_nothing_else_does() -> None:
    """The sandbox only reads the table; these two triggers' turns get the writer role's credentials."""
    from strandly.core.workflow_credentials import WORKFLOW_ROLES
    from strandly.ops import skill_refine

    key = "STRANDLY_AUTHORING_FEEDBACK_ROLE_ARN"
    assert WORKFLOW_ROLES[af.TRIGGER_SOURCE] == WORKFLOW_ROLES[skill_refine.TRIGGER_SOURCE] == key
    assert [t for t, k in WORKFLOW_ROLES.items() if k == key] == [af.TRIGGER_SOURCE, skill_refine.TRIGGER_SOURCE]


def test_each_skill_writes_with_its_runs_profile() -> None:
    """The shell's default credentials only read; a run's writes go through the profile named after its trigger."""
    from strandly.ops import skill_refine
    from strandly.skills.loader import builtin_skills_dir

    for skill, trigger in (("authoring-feedback", af.TRIGGER_SOURCE), ("skill-refine", skill_refine.TRIGGER_SOURCE)):
        text = (builtin_skills_dir() / skill / "SKILL.md").read_text()
        assert f'profile_name="{trigger.split(":", 1)[1]}"' in text


def test_a_row_in_the_wrong_shape_is_skipped_not_fatal(caplog: object) -> None:
    """Strandly writes the rows from the shell; one bad row must not fail every later run."""
    store = _store()
    _stored(store, "good", 2)
    bad = {
        "list-evidence": {"evidence": {"L": []}},
        "pr-url": {"evidence": {"S": json.dumps([{"url": "u", "pr": "https://x/pull/1", "author": "a", "at": "2026-12-01T00:00:00Z"}])}},
        "map-proposal": {"proposal": {"M": {}}},
        "bad-at": {"proposal": {"S": json.dumps({"outcome": "proposed", "at": "2026-12-30 19:40 UTC"})}},
        "no-at": {"proposal": {"S": json.dumps({"outcome": "proposed"})}},
        "no-note": {"proposal": {"S": json.dumps({"outcome": "proposed", "at": "2026-12-30T00:00:00Z"})}},
        "no-kind": {"evidence": {"S": json.dumps([{"url": "u", "pr": 1, "author": "a", "at": "2026-12-01T00:00:00Z"}])}},
    }
    for eid, attrs in bad.items():
        _stored(store, eid, 2)
        store.client.items[(REPO, eid)].update(attrs)
    assert [e.id for e in store.load(REPO)] == ["good"]


def test_load_normalizes_authors_and_timestamps() -> None:
    store = _store()
    _stored(store, "a", 1)
    row = store.client.items[(REPO, "a")]
    row["evidence"] = {"S": json.dumps([{"url": "u", "pr": 1, "author": "Alice", "kind": "comment",
                                         "at": "2026-12-01T07:00:00Z"}])}
    (entry,) = store.load(REPO)
    assert entry.evidence[0]["author"] == "alice" and entry.evidence[0]["at"] == "2026-12-01T07:00:00+00:00"
