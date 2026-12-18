"""`search_review_rules`: standards and preferences per repository, a module's rules as extra candidates."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

import strandly.mcp_clients as mcp_clients
import strandly.tools.review_rules as review_rules
from strandly.core.config import Config
from strandly.core.context import RuntimeContext
from strandly.tools.review_rules import (
    INGESTED_REPOSITORIES,
    REVIEW_KINDS,
    REVIEW_NAMESPACE_PREFIX,
    REVIEW_RULES_TOOL_NAME,
    make_review_rules_tool,
    merge,
    normalize_module,
    render_rules,
    review_namespace,
    rule_text,
)
from strandly.tools.toolset import build_tools

_REPO = "strands-agents/harness-SDK"
_CFG = {"STRANDLY_PR_REVIEW_MEMORY_ID": "review-mem-1", "AWS_REGION": "us-west-2"}
_SPEC = Path(__file__).resolve().parents[3] / "pr-review-extractor" / "configs" / "memory.json"


class _DataPlane:
    """Answers per (namespace kind, filtered?); an answer that is an exception is raised."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.answers: dict[tuple[str, bool], list[dict[str, Any]] | Exception] = {}

    def retrieve_memory_records(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        kind = kwargs["namespace"].rstrip("/").rsplit("/", 1)[1]
        answer = self.answers.get((kind, "metadataFilters" in kwargs["searchCriteria"]), [])
        if isinstance(answer, Exception):
            raise answer
        return {"memoryRecordSummaries": answer}


@pytest.fixture
def plane(monkeypatch) -> _DataPlane:
    plane = _DataPlane()

    class _Client:
        gmdp_client = plane

    monkeypatch.setattr(review_rules, "memory_client", lambda config: _Client())
    return plane


def _call(**kwargs: Any) -> dict[str, Any]:
    tool = make_review_rules_tool(Config(values=_CFG))
    return asyncio.run(tool._tool_func(**kwargs))


def _text(result: dict[str, Any]) -> str:
    return result["content"][0]["text"]


def _meta(**metadata: str) -> dict[str, Any]:
    return {k: {"stringValue": v} for k, v in metadata.items()}


def _record(record_id: str, text: str, score: float, **metadata: str) -> dict[str, Any]:
    return {
        "memoryRecordId": record_id,
        "content": {"text": text},
        "score": score,
        "metadata": _meta(**metadata),
    }


# Real records from the deployed memory (harness-SDK, query "which exception should a model provider
# raise on context window overflow"): standards are plain text; preferences are a JSON string whose
# "preference" carries the tag and whose "context" says where it applies; list metadata the locked
# botocore cannot decode arrives as an unknown member; the timestamp is local-zone aware.
_STANDARD = {
    "memoryRecordId": "mem-ca48db78",
    "content": {
        "text": "[RULE] Map provider context-window errors to the shared ContextWindowOverflowException "
        "(raise with 'from e'); never define provider-specific exception subclasses. When: "
        "implementing a model provider's error handling. Why: agents rely on a uniform exception "
        "to trigger conversation reduction; keeps providers consistent."
    },
    "metadata": {
        **_meta(module="models", enforcement="blocking", trust_tier="senior", review_tag="standard"),
        "sdk_language": {"SDK_UNKNOWN_MEMBER": {"name": "stringListValue"}},
    },
    "timestamp": datetime(2025, 10, 7, 12, 35, 16, tzinfo=timezone.utc),
    "score": 0.7213,
}
_WAIVER = {
    "memoryRecordId": "mem-8bf92581",
    "content": {
        "text": json.dumps(
            {
                "context": "Reviewing a SageMaker decision provider PR in which "
                "ContextWindowOverflowError drops the original error",
                "preference": "[WAIVER] Do not block a provider PR because ContextWindowOverflowError "
                "cannot carry a cause. Context: Translating SageMaker errors to context-overflow "
                "errors. Why: The fix belongs in errors.ts and is tracked as a separate follow-up PR.",
                "categories": ["review waiver", "PR scoping", "error handling"],
                "metadata": {"trust_tier": "senior"},
            }
        )
    },
    "metadata": _meta(module="decisions", enforcement="review_waiver", trust_tier="high_volume",
                      review_tag="api-bar-raiser"),
    # 2026-11-11 23:30 at UTC-5 is 2026-11-12 in UTC.
    "timestamp": datetime(2026, 11, 11, 23, 30, tzinfo=timezone(timedelta(hours=-5))),
    "score": 0.4945,
}


def test_the_namespaces_are_the_extractors():
    assert review_namespace("Strands-Agents/Harness-SDK", "standards") == (
        "/review-knowledge/repo:strands-agents/harness-sdk/standards/"
    )
    spec = json.loads(_SPEC.read_text())
    templates = {
        t for s in spec["memoryStrategies"] for t in s["customMemoryStrategy"]["namespaceTemplates"]
    }
    # The extractor's actor id is ``repo:<owner>/<repo>``.
    assert templates == {f"{REVIEW_NAMESPACE_PREFIX}/{{actorId}}/{kind}/" for kind in REVIEW_KINDS}


@pytest.mark.parametrize(
    ("given", "label"),
    [
        ("event_loop", "event-loop"),
        ("Event_Loop", "event-loop"),
        ("event-loop", "event-loop"),
        (" tools/ ", "tools"),
        ("a__b..c", "a-b-c"),
    ],
)
def test_module_normalized_like_the_extractor(given, label):
    assert normalize_module(given) == label
    # pr-review-extractor is its own package, so compare the rule it labels records with.
    extractor = (_SPEC.parents[1] / "src" / "pr_review_extractor" / "ingestor.py").read_text()
    assert 're.sub(r"[^a-z0-9]+", "-", parts[0].lower()).strip("-")' in extractor


def test_without_a_module_one_unfiltered_search_per_kind(plane):
    _call(repository=_REPO, query="which exception should a provider raise on overflow")
    assert sorted(c["namespace"] for c in plane.calls) == [
        "/review-knowledge/repo:strands-agents/harness-sdk/preferences/",
        "/review-knowledge/repo:strands-agents/harness-sdk/standards/",
    ]
    for call in plane.calls:
        assert call["memoryId"] == "review-mem-1"
        assert call["searchCriteria"] == {
            "searchQuery": "which exception should a provider raise on overflow",
            "topK": 5,
        }


def test_a_module_adds_a_filtered_search_per_kind_and_never_replaces_the_unfiltered_one(plane):
    _call(repository=_REPO, query="q", module="event_loop")
    assert len(plane.calls) == 4
    filters = sorted(json.dumps(c["searchCriteria"].get("metadataFilters")) for c in plane.calls)
    assert filters.count("null") == 2
    assert filters.count(json.dumps([{
        "left": {"metadataKey": "module"},
        "operator": "EQUALS_TO",
        "right": {"metadataValue": {"stringValue": "event-loop"}},
    }])) == 2


def test_a_module_gets_reserved_slots_that_merging_by_score_would_never_give_it(plane):
    unfiltered = [_record(f"mem-u{i}", f"[RULE] u{i}", 0.7 - i / 100) for i in range(5)]
    module = [
        _record("mem-u0", "[RULE] u0", 0.7, module="tools"),
        _record("mem-m1", "[RULE] module one", 0.5, module="tools"),
        _record("mem-m2", "[RULE] module two", 0.48, module="tools"),
    ]
    plane.answers = {("standards", False): unfiltered, ("standards", True): module}
    text = _text(_call(repository=_REPO, query="q", module="tools"))
    shown = [line.split(". ", 1)[1] for line in text.splitlines() if line[:1].isdigit()]
    assert shown == ["[RULE] u0", "[RULE] u1", "[RULE] u2", "[RULE] module one", "[RULE] module two"]
    assert "(with module=tools)" in text


def test_merge_fills_from_the_unfiltered_when_the_module_has_few():
    unfiltered = [_record(f"mem-{i}", f"[RULE] {i}", 0.9 - i / 10) for i in range(6)]
    module = [_record("mem-1", "[RULE] 1", 0.8), _record("mem-m", "[RULE] m", 0.3)]
    assert [r["memoryRecordId"] for r in merge(unfiltered, module)] == [
        "mem-0", "mem-1", "mem-2", "mem-m", "mem-3"
    ]


def test_merge_without_a_module_is_the_unfiltered_top_five():
    batch = [_record(f"mem-{i}", f"[RULE] {i}", i / 10) for i in range(8)]
    assert [r["memoryRecordId"] for r in merge(batch)] == [f"mem-{i}" for i in (7, 6, 5, 4, 3)]


def test_merge_with_only_module_results():
    assert [r["memoryRecordId"] for r in merge([], [_record("mem-m", "[RULE] m", 0.5)])] == ["mem-m"]


def test_renders_both_kinds_with_scores_dates_and_where_a_waiver_applies(plane):
    plane.answers = {("standards", False): [_STANDARD], ("preferences", False): [_WAIVER]}
    result = _call(repository=_REPO, query="q")
    assert result["status"] == "success"
    assert _text(result) == (
        f"Past maintainer review comments for {_REPO} (summarized; ideas, not findings):\n\n"
        "Standards:\n"
        "1. [RULE] Map provider context-window errors to the shared ContextWindowOverflowException "
        "(raise with 'from e'); never define provider-specific exception subclasses. When: "
        "implementing a model provider's error handling. Why: agents rely on a uniform exception to "
        "trigger conversation reduction; keeps providers consistent.\n"
        "   [score=0.72; module=models; enforcement=blocking; trust_tier=senior; review_tag=standard; "
        "from=2025-10-07]\n\n"
        "Preferences:\n"
        "1. [WAIVER] Do not block a provider PR because ContextWindowOverflowError cannot carry a "
        "cause. Context: Translating SageMaker errors to context-overflow errors. Why: The fix "
        "belongs in errors.ts and is tracked as a separate follow-up PR. (Applies to: Reviewing a "
        "SageMaker decision provider PR in which ContextWindowOverflowError drops the original error)\n"
        "   [score=0.49; module=decisions; enforcement=review_waiver; trust_tier=high_volume; "
        "review_tag=api-bar-raiser; from=2026-11-12]"
    )


@pytest.mark.parametrize("text", ['{"context": "no preference field"}', "{not json", "[PREFER] plain"])
def test_rule_text_falls_back_to_the_stored_text(text):
    assert rule_text({"content": {"text": text}}) == text


def test_a_low_best_score_is_flagged_but_nothing_is_dropped(plane):
    # The unrelated control ("kubernetes helm chart ingress annotations") scored 0.37-0.38.
    plane.answers = {
        ("standards", False): [_record("mem-a", "[RULE] a", 0.3847), _record("mem-b", "[RULE] b", 0.3834)],
        ("preferences", False): [_record("mem-c", "[PREFER] c", 0.3762)],
    }
    text = _text(_call(repository=_REPO, query="kubernetes helm chart ingress annotations"))
    assert "Note: Nothing in the memory looks related to this concern (best score 0.38)" in text
    assert all(f"[{t}" in text for t in ("RULE] a", "RULE] b", "PREFER] c"))


def test_a_confident_best_score_is_not_flagged(plane):
    plane.answers = {("standards", False): [_record("mem-a", "[RULE] a", 0.4499)]}
    assert "Nothing in the memory looks related" not in _text(_call(repository=_REPO, query="q"))


def test_nothing_back(plane):
    assert _text(_call(repository=_REPO, query="q")) == f"No review rules for {_REPO} came back."


def test_any_failed_search_is_an_error_result_not_an_exception(plane):
    plane.answers = {("standards", False): [_STANDARD], ("preferences", False): RuntimeError("AccessDenied")}
    result = _call(repository=_REPO, query="q")
    assert result["status"] == "error"
    assert "without them" in _text(result)


def test_every_search_failing_is_an_error_result_not_an_exception(plane):
    plane.answers = {(kind, f): RuntimeError("AccessDenied") for kind in REVIEW_KINDS for f in (True, False)}
    result = _call(repository=_REPO, query="q", module="tools")
    assert result["status"] == "error"
    assert "without them" in _text(result)


def test_a_repository_never_ingested_is_answered_without_a_call(plane):
    result = _call(repository="strands-agents/sdk-typescript", query="q")
    assert result["status"] == "success"
    assert _text(result) == (
        "No review rules for strands-agents/sdk-typescript: only strands-agents/harness-SDK has "
        "them. Review without them."
    )
    assert plane.calls == []


def test_the_repository_is_matched_case_insensitively(plane):
    _call(repository="Strands-Agents/harness-sdk", query="q")
    assert len(plane.calls) == 2
    assert all(
        c["namespace"].startswith("/review-knowledge/repo:strands-agents/harness-sdk/") for c in plane.calls
    )


def test_the_ingested_list_is_the_extractors_repo_configs():
    import yaml

    configs = [c for c in _SPEC.parent.glob("*.yaml") if c.name != "memory.yaml"]
    assert sorted(yaml.safe_load(c.read_text())["repo"] for c in configs) == sorted(INGESTED_REPOSITORIES)


def test_the_description_names_the_ingested_repositories():
    tool = make_review_rules_tool(Config(values=_CFG))
    description = tool.tool_spec["description"]
    assert "Only these repositories have any: strands-agents/harness-SDK." in description
    assert "{repositories}" not in description


@pytest.mark.parametrize("repository", ["not-a-repo", "o/r/extra", "strands-agents/other"])
def test_any_other_repository_gets_no_call(plane, repository):
    result = _call(repository=repository, query="q")
    assert result["status"] == "success"
    assert "only strands-agents/harness-SDK has them" in _text(result)
    assert plane.calls == []


def test_an_empty_query_is_an_error_without_a_call(plane):
    assert _call(repository=_REPO, query="   ")["status"] == "error"
    assert plane.calls == []


def test_a_module_with_no_letters_is_ignored(plane):
    _call(repository=_REPO, query="q", module="__")
    assert len(plane.calls) == 2
    assert all("metadataFilters" not in c["searchCriteria"] for c in plane.calls)


def test_render_skips_empty_records_and_numbers_the_rest():
    assert render_rules([{"content": {"text": "  "}}, {"content": {"text": "[PREFER] x"}}]) == (
        "1. [PREFER] x\n   [score=0.00]"
    )


# --- wiring -------------------------------------------------------------------------------------


@pytest.fixture
def _no_mcp(monkeypatch):
    monkeypatch.setattr(mcp_clients, "build_mcp_clients", lambda config: [])


def _tool_names(values: dict[str, str], **kwargs: Any) -> set[str]:
    tools = build_tools(Config(values=values), RuntimeContext(), sandbox=None, spawn_depth=1, **kwargs)
    return {getattr(t, "tool_name", "") for t in tools}


def test_present_only_with_the_memory_configured(_no_mcp):
    assert REVIEW_RULES_TOOL_NAME in _tool_names(_CFG)
    assert REVIEW_RULES_TOOL_NAME not in _tool_names({})


def test_a_scoped_subagent_gets_it_only_when_its_role_lists_it(_no_mcp):
    assert REVIEW_RULES_TOOL_NAME not in _tool_names(_CFG, allowed_tools=frozenset({"read"}))
    assert REVIEW_RULES_TOOL_NAME in _tool_names(
        _CFG, allowed_tools=frozenset({"read", REVIEW_RULES_TOOL_NAME})
    )


@pytest.mark.parametrize("role", ["reviewer", "api-bar-raiser"])
def test_the_review_roles_list_it(role):
    from strandly.skills import loader
    from strandly.tools.subagent import load_roles

    roles = load_roles(Path(loader.__file__).parent)
    assert REVIEW_RULES_TOOL_NAME in (roles[f"code-review/{role}"].tools or ())


def test_each_search_is_logged_for_spot_checks(plane, caplog):
    plane.answers = {("standards", False): [_STANDARD]}
    with caplog.at_level("INFO", logger="strandly.tools.review_rules"):
        _call(repository=_REPO, query="which exception on overflow", module="models")
    (line,) = [r.getMessage() for r in caplog.records if r.getMessage().startswith("review rules:")]
    assert line == (
        f"review rules: repository={_REPO} module=models best=0.72 standards=1 preferences=0 "
        "query='which exception on overflow'"
    )


def test_the_description_keeps_the_soft_signal_line():
    description = " ".join(make_review_rules_tool(Config(values=_CFG)).tool_spec["description"].split())
    assert "a rule never blocks or raises a finding on its own" in description


def test_the_code_review_skill_says_how_to_read_the_rules():
    from strandly.skills import loader

    skill = " ".join((Path(loader.__file__).parent / "code-review" / "SKILL.md").read_text().split())
    assert "`search_review_rules` has rules only for `strands-agents/harness-SDK`" in skill
    assert "only when it names the same code" in skill
    assert "Check one against today's code before citing it" in skill


def test_a_context_the_preference_already_states_is_not_repeated():
    text = json.dumps({
        "context": "Agent sandbox getter.",
        "preference": "[WAIVER] Do not flag the falsy fallback. Context: Agent sandbox getter. Why: intentional.",
    })
    assert rule_text({"content": {"text": text}}) == (
        "[WAIVER] Do not flag the falsy fallback. Context: Agent sandbox getter. Why: intentional."
    )
