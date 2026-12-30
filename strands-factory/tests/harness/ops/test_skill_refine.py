"""skill-refine's rules: the bar an entry must clear, when it needs a decision (and the grace period
after one), what a decision holds, and that the table keeps it through the authoring-feedback runs."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from fake_findings import FakeDynamo
from strandly.core.context import SKILL_REFINE_TRIGGER
from strandly.ops import authoring_feedback as af
from strandly.ops import skill_refine as sr

NOW = datetime(2026, 12, 29, 8, tzinfo=timezone.utc)
OLD = NOW - timedelta(days=60)
PR = "https://github.com/strands-agents/devtools/pull/180"


def entry(eid: str, at: list[datetime], proposal: dict | None = None, prs: int = 3, people: int = 2) -> af.Entry:
    """Evidence at ``at``, spread over ``prs`` PRs and ``people`` authors."""
    return af.Entry(id=eid, pattern=f"pattern {eid}", proposal=proposal,
                    evidence=[{"url": f"https://x/{eid}/{k}", "pr": k % prs, "author": f"p{k % people}",
                               "kind": "comment", "at": t.isoformat()} for k, t in enumerate(at)])


def decided(when: datetime) -> dict:
    return {"outcome": "proposed", "note": "n", "pr": PR, "at": when.isoformat(), "evidence_at_mark": 5}


def test_the_trigger_source_matches_the_harness_gate() -> None:
    assert sr.TRIGGER_SOURCE == SKILL_REFINE_TRIGGER


@pytest.mark.parametrize("evidence, prs, people, ok", [
    (5, 3, 2, True),
    (4, 3, 2, False),  # too little evidence
    (9, 2, 2, False),  # too few PRs
    (9, 3, 1, False),  # one person's preference
])
def test_only_a_pattern_clears_the_bar(evidence: int, prs: int, people: int, ok: bool) -> None:
    e = entry("a", [OLD] * evidence, prs=prs, people=people)
    assert sr.eligible(e) is ok and sr.needs_decision(e) is ok


def test_corrections_inside_the_grace_period_do_not_reopen_a_decision() -> None:
    when = NOW - timedelta(days=30)
    inside = when + sr.GRACE - timedelta(days=1)  # PRs written before the edit could take effect
    outside = when + sr.GRACE + timedelta(days=1)
    assert not sr.needs_decision(entry("a", [OLD] * 5 + [inside] * 5, decided(when)))
    assert not sr.needs_decision(entry("b", [OLD] * 5 + [outside] * (sr.MIN_RECUR - 1), decided(when)))
    back = entry("c", [OLD] * 5 + [outside] * sr.MIN_RECUR, decided(when))
    assert sr.needs_decision(back) and sr.since(back) == sr.MIN_RECUR


def test_top_is_eligible_entries_most_evidence_first() -> None:
    entries = [entry("five", [OLD] * 5), entry("seven", [OLD] * 7), entry("solo", [OLD] * 9, people=1)]
    assert [e.id for e in sr.top(entries)] == ["seven", "five"]


@pytest.mark.parametrize("outcome, note, pr, error", [
    ("fixed", "n", None, "outcome must be one of"),
    ("proposed", " ", PR, "needs a note"),
    ("proposed", "n", None, "needs pr"),
    ("proposed", "n", "https://github.com/someone/devtools/pull/1", "needs pr"),
    ("needs-person", "n", PR, "only a proposed decision has a pr"),
])
def test_a_bad_decision_says_what_is_wrong(outcome: str, note: str, pr: str | None, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        sr.proposal(entry("a", [OLD] * 5), outcome, note, pr)


def test_an_entry_below_the_bar_takes_no_decision() -> None:
    with pytest.raises(ValueError, match="below the bar"):
        sr.proposal(entry("a", [OLD] * 2), "proposed", "n", PR)


def test_a_decision_records_the_time_and_the_evidence_it_saw() -> None:
    p = sr.proposal(entry("a", [OLD] * 6), "not-a-skill-problem", " one reviewer's taste ", None, now=NOW)
    assert p == {"outcome": "not-a-skill-problem", "note": "one reviewer's taste", "pr": None,
                 "at": NOW.isoformat(), "evidence_at_mark": 6}


def test_describe_shows_the_decision_and_whether_it_held() -> None:
    when = NOW - timedelta(days=40)
    text = sr.describe(entry("c", [OLD] * 5 + [NOW] * 3, decided(when)))
    assert f"proposed in {PR}" in text and "3 evidence more than 21 days after that (decide again" in text
    assert text.count("evidence: https://x/c/") == sr.EVIDENCE_SHOWN
    assert "no decision yet" in sr.describe(entry("a", [OLD] * 5))


def _store_with_an_entry() -> tuple[af.FindingsTable, str]:
    store = af.FindingsTable(FakeDynamo(), "findings")
    batch = [af.Interaction(url="https://x/1", pr=1, pr_title="t", kind="comment", author="alice", at=NOW, text="fix")]
    store.apply("harness-sdk", batch, [{"op": "new", "pattern": "p", "evidence": ["i1"]}])
    return store, store.load("harness-sdk")[0].id


def test_a_mark_survives_the_next_authoring_feedback_apply() -> None:
    store, eid = _store_with_an_entry()
    assert store.mark("harness-sdk", eid, decided(NOW))
    later = [af.Interaction(url="https://x/2", pr=2, pr_title="t", kind="comment", author="bob",
                            at=NOW + timedelta(days=1), text="again")]
    store.apply("harness-sdk", later, [{"op": "attach", "entry": eid, "evidence": ["i1"]}])
    (loaded,) = store.load("harness-sdk")
    assert loaded.proposal == decided(NOW) and len(loaded.evidence) == 2


def test_marking_an_entry_that_is_gone_says_so() -> None:
    store, _ = _store_with_an_entry()
    assert store.mark("harness-sdk", "gone", decided(NOW)) is False
    assert len(store.load("harness-sdk")) == 1
