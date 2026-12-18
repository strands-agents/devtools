"""The ``search_review_rules`` tool: a repository's review rules, learned from its past PR reviews.

The records are in the shared PR review memory (``STRANDLY_PR_REVIEW_MEMORY_ID``) that
``pr-review-extractor`` fills, one ``/review-knowledge/repo:<owner>/<repo>/{standards,preferences}/``
pair of namespaces per repository. It is not the factory's Memory (``memory/long_term.py``), and the
runtime may only call ``RetrieveMemoryRecords`` on it. A scoped subagent gets the tool only if its
role lists it (the code-review roles do). Why it searches the way it does: PR #144.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timezone
from typing import Any

from strands import tool

from strandly.core.config import Config
from strandly.memory.long_term import RETRIEVAL_QUERY_MAX_CHARS, memory_client

logger = logging.getLogger(__name__)

REVIEW_RULES_TOOL_NAME = "search_review_rules"
# pr-review-extractor's namespace prefix; its actor id is ``repo:<owner>/<repo>``, lowercase.
REVIEW_NAMESPACE_PREFIX = "/review-knowledge"
REVIEW_KINDS = ("standards", "preferences")
# Its ``configs/<repo>.yaml`` repositories (a test keeps this in step); any other gets no call.
INGESTED_REPOSITORIES = ("strands-agents/harness-SDK",)
MAX_RESULTS = 5
# Of each kind's 5 slots, how many the unfiltered search fills before a module's rules.
UNFILTERED_FIRST = 3
# A best score under this means nothing related came back (unrelated queries top out near 0.42).
CONFIDENT_SCORE = 0.43
# The string metadata shown, in order. The list keys (sdk_language, review_area, source_prs) are
# not: the locked botocore cannot decode stringListValue.
_SHOWN_METADATA = ("module", "enforcement", "trust_tier", "review_tag")


def review_namespace(repository: str, kind: str) -> str:
    """Where ``repository``'s ``kind`` rules are, e.g. ``/review-knowledge/repo:o/r/standards/``."""
    return f"{REVIEW_NAMESPACE_PREFIX}/repo:{repository.lower()}/{kind}/"


def normalize_module(module: str) -> str:
    """The extractor's module label (``module_for_path``): lowercase, non-alphanumeric runs -> ``-``."""
    return re.sub(r"[^a-z0-9]+", "-", module.strip().lower()).strip("-")[:64]


def rule_text(record: dict[str, Any]) -> str:
    """A record's rule. Preferences are JSON: the rule is ``preference``, and ``context`` (where it
    applies, which keeps a narrow waiver narrow) is added unless the rule already says it."""
    text = str((record.get("content") or {}).get("text") or "").strip()
    try:
        parsed = json.loads(text) if text.startswith("{") else None
    except ValueError:
        parsed = None
    if not isinstance(parsed, dict) or not isinstance(parsed.get("preference"), str):
        return text
    rule = parsed["preference"].strip()
    context = str(parsed.get("context") or "").strip().rstrip(".")
    if context and context.lower() not in rule.lower():
        rule += f" (Applies to: {context})"
    return rule


def _score(record: dict[str, Any]) -> float:
    return float(record.get("score") or 0.0)


def merge(
    unfiltered: list[dict[str, Any]], module: list[dict[str, Any]] | None = None
) -> list[dict[str, Any]]:
    """The top ``UNFILTERED_FIRST`` unfiltered, then the module's, then the rest, once each by id.

    Reserved slots: a module's rules that missed the unfiltered top 5 always score below it, so
    ranking the union by score would never show one.
    """
    by_score = sorted(unfiltered, key=_score, reverse=True)
    unique: dict[str, dict[str, Any]] = {}
    for record in [
        *by_score[:UNFILTERED_FIRST],
        *sorted(module or [], key=_score, reverse=True),
        *by_score[UNFILTERED_FIRST:],
    ]:
        unique.setdefault(str(record.get("memoryRecordId") or id(record)), record)
    return list(unique.values())[:MAX_RESULTS]


def render_rules(records: list[dict[str, Any]]) -> str:
    """One numbered rule per record: its text, then its score, metadata and review date (UTC)."""
    lines: list[str] = []
    for record in records:
        if not (text := rule_text(record)):
            continue
        metadata = record.get("metadata") or {}
        shown = [f"score={_score(record):.2f}"] + [
            f"{key}={value['stringValue']}"
            for key in _SHOWN_METADATA
            if isinstance(value := metadata.get(key), dict) and value.get("stringValue")
        ]
        # The source review's time (``createdAt`` is the ingest), in the client's local zone.
        if isinstance(stamp := record.get("timestamp"), datetime):
            shown.append(f"from={stamp.astimezone(timezone.utc):%Y-%m-%d}")
        lines.append(f"{len(lines) + 1}. {text}\n   [{'; '.join(shown)}]")
    return "\n".join(lines)


def _result(status: str, text: str) -> dict[str, Any]:
    return {"status": status, "content": [{"text": text}]}


def make_review_rules_tool(config: Config) -> Any:
    """Return ``search_review_rules`` over the configured PR review memory."""
    memory_id = str(config.pr_review_memory_id)
    ingested = {repo.lower(): repo for repo in INGESTED_REPOSITORIES}
    listed = ", ".join(INGESTED_REPOSITORIES)

    def retrieve(kind: str, repository: str, criteria: dict[str, Any]) -> list[dict[str, Any]]:
        response = memory_client(config).gmdp_client.retrieve_memory_records(
            memoryId=memory_id,
            namespace=review_namespace(repository, kind),
            searchCriteria=criteria,
            maxResults=MAX_RESULTS,
        )
        return list(response.get("memoryRecordSummaries") or [])[:MAX_RESULTS]

    async def search_review_rules(
        repository: str, query: str, module: str | None = None
    ) -> dict[str, Any]:
        """Search past maintainer review comments for a repository.

        Only these repositories have any: {repositories}.

        Each result is a maintainer's comment from an earlier PR review, summarized and merged with
        similar ones. Treat results as soft signals: a rule never blocks or raises a finding on its
        own; only the PR's code does.

        Search 2-3 distinct concerns about the change, one per call, in parallel, each phrased as a
        question ("how are provider context-overflow errors mapped to the shared exception?").
        File paths and PR titles make poor queries. Pass ``module`` (the first folder under the
        package's source root, e.g. ``event_loop``) to reserve 2 of the 5 slots for its rules.

        Each call returns 5 standards and 5 preferences, with a score and the date of the source
        review:
        - Expect a few useful hits; judge each. Below 0.43 nothing related came back, and the
          result says so. A good match doesn't mean nothing was missed.
        - ``[RULE]`` is an invariant or pitfall, ``[PREFER]`` a taste, ``[WAIVER]`` something
          not to flag.
        - A waiver drops a style or nit finding it covers, but a correctness or safety finding only
          when it names the same code.
        - Rules go stale. Check one against today's code before citing it; when two disagree, the
          newer one wins.

        Args:
            repository: ``owner/repo``.
            query: One concern, as a question.
            module: Optional: the module the change touches.
        """
        repository = ingested.get(repository.strip().strip("/").lower(), repository)
        if repository not in INGESTED_REPOSITORIES:
            return _result(
                "success",
                f"No review rules for {repository}: only {listed} has them. Review without them.",
            )
        if not (query := query.strip()):
            return _result("error", "query is empty; write the concern you are checking.")
        label = normalize_module(module) if module else None
        criteria = {"searchQuery": query[-RETRIEVAL_QUERY_MAX_CHARS:], "topK": MAX_RESULTS}
        module_criteria = {
            **criteria,
            "metadataFilters": [
                {
                    "left": {"metadataKey": "module"},
                    "operator": "EQUALS_TO",
                    "right": {"metadataValue": {"stringValue": label}},
                }
            ],
        }
        try:
            found = await asyncio.gather(
                *(asyncio.to_thread(retrieve, kind, repository, criteria) for kind in REVIEW_KINDS),
                *(
                    asyncio.to_thread(retrieve, kind, repository, module_criteria)
                    for kind in REVIEW_KINDS
                    if label
                ),
            )
        except Exception:  # noqa: BLE001 - reported to the model; a lookup must not fail the turn
            logger.warning("review rules search failed (repository=%s)", repository, exc_info=True)
            return _result(
                "error", "Could not search the review rules right now; review without them."
            )
        unfiltered = found[: len(REVIEW_KINDS)]
        by_module: list[list[dict[str, Any]] | None] = [*found[len(REVIEW_KINDS) :]]
        if not label:
            by_module = [None] * len(REVIEW_KINDS)
        merged = dict(zip(REVIEW_KINDS, map(merge, unfiltered, by_module), strict=True))

        sections = [
            f"{kind.capitalize()}:\n{text}"
            for kind in REVIEW_KINDS
            if (text := render_rules(merged[kind]))
        ]
        if not sections:
            return _result("success", f"No review rules for {repository} came back.")
        best = max(_score(r) for records in merged.values() for r in records)
        # One line per search, to check after the fact what reviews were shown.
        logger.info(
            "review rules: repository=%s module=%s best=%.2f standards=%d preferences=%d query=%r",
            repository,
            label,
            best,
            len(merged["standards"]),
            len(merged["preferences"]),
            query[:200],
        )
        parts = [
            f"Past maintainer review comments for {repository}"
            f"{f' (with module={label})' if label else ''} (summarized; ideas, not findings):"
        ]
        if best < CONFIDENT_SCORE:
            parts.append(
                f"Note: Nothing in the memory looks related to this concern (best score {best:.2f}): "
                "these are only the nearest rules. Reword it in a maintainer's terms, or move on."
            )
        return _result("success", "\n\n".join([*parts, *sections]))

    # The docstring is the model's description: name the repositories that have rules.
    search_review_rules.__doc__ = (search_review_rules.__doc__ or "").replace(
        "{repositories}", listed
    )
    return tool(name=REVIEW_RULES_TOOL_NAME)(search_review_rules)
