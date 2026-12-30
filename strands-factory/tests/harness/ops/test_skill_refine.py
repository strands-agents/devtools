"""skill-refine's rules: the bar an entry must clear, when it needs a decision (and the grace period
after one), and what a well-formed decision holds."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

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


def test_pending_is_eligible_entries_that_need_a_decision_most_evidence_first() -> None:
    entries = [entry("five", [OLD] * 5), entry("seven", [OLD] * 7), entry("solo", [OLD] * 9, people=1),
               entry("settled", [OLD] * 9, decided(NOW))]
    assert [e.id for e in sr.pending(entries)] == ["seven", "five"]


def test_decided_entries_never_hide_a_newly_eligible_one() -> None:
    """Review finding: cutting to the top N before filtering let decided entries hold every slot."""
    settled = [entry(f"d{k}", [OLD] * 9, decided(NOW)) for k in range(sr.SHOWN + 2)]
    new = entry("new", [OLD] * 5)
    assert [e.id for e in sr.pending([*settled, new])] == ["new"]
    listed = sr.shown([*settled, new])
    assert listed[0].id == "new" and len(listed) == sr.SHOWN


@pytest.mark.parametrize("change", [
    {"outcome": "fixed"},
    {"note": " "},
    {"pr": None},
    {"pr": "https://github.com/someone/devtools/pull/1"},
    {"pr": PR + "\n"},
    {"pr": "https://github.com/strands-agents/devtools/pull/0"},
    {"outcome": "needs-person"},
    {"at": None},
])
def test_a_malformed_decision_is_not_counted(change: dict) -> None:
    assert sr.valid(decided(NOW)) and not sr.valid({**decided(NOW), **change})


def test_a_decision_without_a_pr_is_well_formed() -> None:
    assert sr.valid({**decided(NOW), "outcome": "not-a-skill-problem", "pr": None})
    assert not sr.valid(None) and not sr.valid("proposed")


def test_describe_shows_the_decision_and_whether_it_held() -> None:
    when = NOW - timedelta(days=40)
    text = sr.describe(entry("c", [OLD] * 5 + [NOW] * 3, decided(when)))
    assert f"proposed in {PR}" in text and "3 evidence more than 21 days after it took effect (decide again" in text
    assert text.count("evidence: https://x/c/") == sr.EVIDENCE_SHOWN
    assert "no decision yet" in sr.describe(entry("a", [OLD] * 5))


def test_the_grace_period_counts_from_the_merge_once_the_pr_has_closed() -> None:
    """Review finding: corrections on PRs written while the edit's PR was still open counted against it."""
    marked, merged = NOW - timedelta(days=40), NOW - timedelta(days=10)
    between = marked + sr.GRACE + timedelta(days=1)  # past 21 days from the mark, before the merge
    at = [OLD] * 5 + [between] * sr.MIN_RECUR
    assert sr.needs_decision(entry("a", at, decided(marked)))
    stamped = {**decided(marked), "closed_at": merged.isoformat(), "merged": True}
    e = entry("a", at, stamped)
    assert not sr.needs_decision(e) and "its PR merged" in sr.describe(e)


@pytest.mark.parametrize("ref, ok", [("skill-refine", True), ("skill-refine/2026-12-30", True),
                                     ("skill-refined", False), ("feat/skill-refine", False)])
def test_refine_branches(ref: str, ok: bool) -> None:
    assert sr.is_refine_branch(ref) is ok


def test_a_z_timestamp_parses_on_every_supported_python() -> None:
    """GitHub's "…Z" form, as an older stamp may hold it; fromisoformat rejects it on Python 3.10."""
    marked = NOW - timedelta(days=60)
    stamped = {**decided(marked), "closed_at": (NOW - timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ"), "merged": True}
    assert sr.since(entry("a", [OLD] * 5 + [NOW] * 3, stamped)) == 0
