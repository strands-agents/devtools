"""Tests for write_executor replaying deferred operations."""
import json
from unittest.mock import MagicMock

import pytest

import github_tools

from .. import write_executor

REPO = "owner/repo"
REVIEWER = write_executor.Run(
    issue_id=7, mode="reviewer", branch="fix", default_branch="main", repo=REPO, targets=frozenset({7})
)
IMPLEMENTER = write_executor.Run(
    issue_id=7, mode="implementer", branch="agent-tasks/7", default_branch="main", repo=REPO, targets=frozenset({7, 12})
)
NO_MODE = write_executor.Run(
    issue_id=7, mode="", branch="fix", default_branch="main", repo=REPO, targets=frozenset({7})
)


@pytest.fixture
def requests_sent(monkeypatch):
    sent = []

    def github_request(method, endpoint, *args, **kwargs):
        sent.append((method, endpoint))
        if endpoint == "pulls":
            raise RuntimeError("pull request creation failed")
        return MagicMock()

    monkeypatch.setenv("GITHUB_WRITE", "true")
    monkeypatch.setattr(github_tools, "_github_request", github_request)
    return sent


def replay(tmp_path, run, function, args=(), **kwargs):
    path = tmp_path / "write_operations.jsonl"
    path.write_text(json.dumps({"function": function, "args": list(args), "kwargs": kwargs}) + "\n")
    write_executor.process_jsonl_file(path, run)


def test_sends_the_runs_own_writes(tmp_path, requests_sent):
    replay(tmp_path, REVIEWER, "add_pr_comment", pr_number=7, body="Looks good")
    replay(tmp_path, REVIEWER, "reply_to_review_comment", (7, 99, "Done"))

    assert requests_sent == [("POST", "issues/7/comments"), ("POST", "pulls/7/comments/99/replies")]


def test_implementer_writes_to_its_branchs_pull_request(tmp_path, requests_sent):
    replay(tmp_path, IMPLEMENTER, "update_pull_request", pr_number=12, body="Updated")

    assert requests_sent == [("PATCH", "pulls/12")]


def test_implementer_targets_add_its_branchs_pull_request_and_task_issue(monkeypatch):
    monkeypatch.setattr(write_executor, "_github_request", lambda method, endpoint, repo, params: [{"number": 12}])

    assert write_executor._run_targets(5, "implementer", "agent-tasks/5", "", REPO) == {5, 12}
    assert write_executor._run_targets(12, "implementer", "agent-tasks/5", "", REPO) == {12, 5}
    assert write_executor._run_targets(7, "reviewer", "agent-tasks/5", "", REPO) == {7}
    assert write_executor._run_targets(7, "implementer", "agent-tasks/5", "fork/repo", REPO) == {7}


def test_pull_request_fallback_comments_on_the_runs_issue(tmp_path, requests_sent):
    replay(
        tmp_path,
        IMPLEMENTER,
        "create_pull_request",
        title="feat: x",
        head="agent-tasks/7",
        base="main",
        fallback_issue_id=1,
    )

    assert requests_sent == [("POST", "pulls"), ("POST", "issues/7/comments")]


@pytest.mark.parametrize(
    ("run", "function", "args", "kwargs"),
    [
        (REVIEWER, "update_issue", (), {"issue_number": 7, "state": "closed"}),
        (NO_MODE, "add_pr_comment", (), {"pr_number": 7, "body": "x"}),
        (REVIEWER, "add_pr_comment", (), {"pr_number": 1, "body": "x"}),
        (REVIEWER, "add_pr_comment", (1, "x"), {}),
        (REVIEWER, "reply_to_review_comment", (), {"pr_number": 7, "comment_id": "../../../issues/99/comments?", "reply_text": "x"}),
        (REVIEWER, "add_pr_comment", (), {"pr_number": 7, "body": "x", "repo": "owner/other"}),
        (IMPLEMENTER, "create_pull_request", (), {"title": "feat: x", "head": "owner:evil", "base": "main"}),
        (IMPLEMENTER, "create_pull_request", (), {"title": "feat: x", "head": "agent-tasks/7", "base": "release"}),
    ],
    ids=["mode", "no-mode", "target", "positional-target", "comment-id", "repo", "head", "base"],
)
def test_rejects_writes_outside_the_run(tmp_path, requests_sent, run, function, args, kwargs):
    replay(tmp_path, run, function, args, **kwargs)

    assert requests_sent == []
