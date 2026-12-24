"""The PR review memory's scopes, and the code arbiter each one gets."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from strandly_workflows.memory_conflicts.core.github import Target
from strandly_workflows.memory_conflicts.core.records import View
from strandly_workflows.memory_conflicts.core.scope import Scope
from strandly_workflows.memory_conflicts.pr_review import evidence, repo

DOMAIN = ("Records are code-review rules a reviewer agent applies, learned from a repository's past PR reviews. "
          "[RULE] = a standard, [PREFER] = advisory, [WAIVER] = tells reviewers NOT to flag something. Each "
          "record shows its enforcement, source PRs and date.")

#: The configuration the pipeline was measured with.
VIEW = View(keys=("trust_tier", "enforcement", "module", "sdk_language", "source_prs"),
            scan_keys=("enforcement", "review_area", "sdk_language"), sort_key="review_area")


@dataclass(frozen=True)
class ReviewScope(Scope):
    """A reviewed repository's rules; its current code (``code_ref`` of ``code_repo``) decides conflicts."""

    code_repo: str = ""
    code_ref: str = "main"


def _review_namespaces(repo_name: str) -> tuple[str, ...]:
    return tuple(f"/review-knowledge/repo:{repo_name}/{kind}/" for kind in ("standards", "preferences"))


SCOPES: dict[str, ReviewScope] = {
    "harness-sdk": ReviewScope(
        namespaces=_review_namespaces("strands-agents/harness-sdk"),
        group_key="module",
        domain=DOMAIN,
        target=Target(repo="strands-agents/strandly-platform", path="review-memory/harness-sdk/decisions.yaml"),
        view=VIEW,
        code_repo="strands-agents/harness-sdk",
    ),
}


def code_arbiter(
    scope: ReviewScope, scratch: Path, *, token: str, passes: tuple[evidence.EvidenceFn, evidence.EvidenceFn]
) -> evidence.CodeArbiter:
    """Download the scope's code at its ref into ``scratch`` and arbitrate against it."""
    sha = repo.resolve_ref(scope.code_repo, scope.code_ref, token)
    snapshot = evidence.Snapshot(repo.download(scope.code_repo, sha, scratch, token), ref=f"{scope.code_repo}@{sha}")
    return evidence.CodeArbiter(snapshot, passes, domain=scope.domain, view=scope.view)
