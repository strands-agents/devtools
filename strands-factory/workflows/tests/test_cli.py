"""strandly-workflows CLI: list, a local in-memory run, and reading runs."""

import json

import pytest
from pydantic import BaseModel, ConfigDict

from strandly_workflows import cli
from strandly_workflows.registry import workflow


class P(BaseModel):
    model_config = ConfigDict(extra="forbid")
    n: int = 1


def test_list_shows_the_shipped_workflows(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["list"]) == 0
    assert "pr-review-refresh" in capsys.readouterr().out


def test_run_locally_prints_the_record_and_exits_by_status(scratch_registry: None, capsys: pytest.CaptureFixture[str]) -> None:
    workflow(name="t-cli", params=P)(lambda p, c: {"n": p.n, "trigger": c.trigger})
    assert cli.main(["run", "t-cli", "--params", '{"n": 3}']) == 0
    row = json.loads(capsys.readouterr().out)
    assert row["status"] == "succeeded" and row["summary"] == {"n": 3, "trigger": "manual"}
    workflow(name="t-cli-fail")(lambda p, c: 1 / 0)
    assert cli.main(["run", "t-cli-fail"]) == 1
    assert cli.main(["run", "t-cli", "--params", '{"bogus": 1}']) == 2
    assert cli.main(["run", "t-cli", "--params", "not json"]) == 2
