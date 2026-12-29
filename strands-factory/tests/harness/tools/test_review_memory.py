"""`review_memory`: list a repository's review rules by module, delete one; only in a memory-cleanup run."""

from __future__ import annotations

from typing import Any

import pytest

from strandly.core.config import Config
from strandly.core.context import RuntimeContext
from strandly.tools.review_memory import make_review_memory_tool
from strandly.tools.toolset import build_tools


def summary(i: str, text: str, module: str, updated: str, kind: str = "standards") -> dict[str, Any]:
    return {
        "memoryRecordId": i,
        "content": {"text": text},
        "namespaces": [f"/review-knowledge/repo:o/r/{kind}/"],
        "metadata": {
            "module": {"stringValue": module},
            "enforcement": {"stringValue": "block"},
            "x-amz-agentcore-memory-updatedAt": {"stringValue": updated},
        },
    }


class FakeMemory:
    def __init__(self) -> None:
        self.deleted: list[str] = []
        self.records = {
            "standards": [summary("a", "[RULE] do X", "models", "2026-12-01T00:00:00Z"),
                          summary("b", "[RULE] do X too", "models", "2026-12-20T00:00:00Z")],
            "preferences": [summary("c", "[PREFER] Y", "tools", "2026-12-21T00:00:00Z", "preferences")],
        }

    def list_memory_records(self, memoryId: str, namespace: str, **kw: Any) -> dict[str, Any]:  # noqa: N803
        assert memoryId == "mem" and namespace.startswith("/review-knowledge/repo:o/r/")
        return {"memoryRecordSummaries": self.records[namespace.rstrip("/").rsplit("/", 1)[-1]]}

    def delete_memory_record(self, memoryId: str, memoryRecordId: str) -> None:  # noqa: N803
        self.deleted.append(memoryRecordId)


def call(tool: Any, **kw: Any) -> str:
    return tool._tool_func(**kw)


def test_it_lists_modules_with_what_changed_and_one_module_s_records() -> None:
    tool = make_review_memory_tool("mem", FakeMemory())
    assert call(tool, action="list", repo="o/r") == "models: 2\ntools: 1"
    assert call(tool, action="list", repo="o/r", since="2026-12-15") == (
        "models: 2, 1 updated since 2026-12-15\ntools: 1, 1 updated since 2026-12-15"
    )
    assert call(tool, action="list", repo="o/r", module="models") == (
        "a [standards] enforcement=block updated=2026-12-01\n    [RULE] do X\n"
        "b [standards] enforcement=block updated=2026-12-20\n    [RULE] do X too"
    )


def test_it_shows_list_metadata_and_records_with_no_module() -> None:
    memory = FakeMemory()
    memory.records["preferences"] = [summary("c", "[PREFER] Y", "", "2026-12-21T00:00:00Z", "preferences")]
    memory.records["preferences"][0]["metadata"]["sdk_language"] = {"stringListValue": ["python", "typescript"]}
    tool = make_review_memory_tool("mem", memory)
    assert call(tool, action="list", repo="o/r") == "(none): 1\nmodels: 2"
    assert call(tool, action="list", repo="o/r", module="(none)") == (
        "c [preferences] enforcement=block sdk_language=python,typescript updated=2026-12-21\n    [PREFER] Y"
    )
    assert call(tool, action="list") == "Give the repository as owner/name."


def test_it_deletes_a_record() -> None:
    memory = FakeMemory()
    assert call(make_review_memory_tool("mem", memory), action="delete", record_id="b") == "Deleted b."
    assert memory.deleted == ["b"]


CONFIG = {"STRANDLY_PR_REVIEW_MEMORY_ID": "mem", "AWS_REGION": "us-west-2"}


@pytest.fixture(autouse=True)
def _no_mcp(monkeypatch: pytest.MonkeyPatch) -> None:
    import strandly.mcp_clients as mcp_clients

    monkeypatch.setattr(mcp_clients, "build_mcp_clients", lambda config: [])


def names(event: dict[str, Any] | None, values: dict[str, str] = CONFIG) -> set[str]:
    tools = build_tools(Config(values=values), RuntimeContext(event=event), sandbox=None)
    return {getattr(t, "tool_name", "") for t in tools}


@pytest.mark.parametrize("trigger", [None, "github:@someone", "portal:chat", "slack:U1", "workflow:other"])
def test_only_a_run_the_memory_cleanup_workflow_started_gets_it(trigger: str | None) -> None:
    assert "review_memory" in names({"triggerSource": "workflow:memory-cleanup"})
    assert "review_memory" not in names({"triggerSource": trigger} if trigger else None)
    assert "review_memory" not in names({"triggerSource": "workflow:memory-cleanup"}, values={"AWS_REGION": "us-west-2"})


def test_a_later_turn_on_a_cleanup_session_does_not_reuse_its_agent() -> None:
    from strandly.serve.cache import agent_cache_key

    cleanup = RuntimeContext(session_id="memory-cleanup-1", event={"triggerSource": "workflow:memory-cleanup"})
    other = RuntimeContext(session_id="memory-cleanup-1", event={"triggerSource": "message:gh-o-r-pr-1"})
    assert agent_cache_key(cleanup) != agent_cache_key(other) == "memory-cleanup-1"
