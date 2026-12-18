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
        """Search a repository's review rules: what its maintainers repeatedly asked for in past PR reviews.

        Only these repositories have rules: {repositories}. For any other, review without them.

        One search is not enough: a single concern finds the relevant rule about as often as the
        PR title, and several distinct ones find it far more often. Turn the change into 2-3
        specific, different concerns, each one question in plain words (e.g. "how are
        llama.cpp errors such as context overflow mapped to the SDK's shared exception types?"),
        and search each; never a file path or the PR title alone. Make those calls together in one
        turn, one concern per call: they run in parallel. Then search again for each draft finding
        you are unsure about. Each call returns 5 standards and 5 preferences. Pass ``module``
        (the first folder under the package's source root, e.g. ``event_loop`` for
        ``strands-py/src/strands/event_loop/x.py``) to give that module's rules 2 of the 5 slots;
        nothing is filtered out.

        Reading the results: these are ideas to keep in mind, not findings.
        - Each rule is a human data point: what a maintainer of this repository asked for in a real
          past PR review, summarized by a model and merged with similar comments (``trust_tier``
          is how established that reviewer is: ``senior``, ``high_volume`` or ``team``). It is
          their judgement on an earlier change, in a paraphrase, not their words about this one.
        - A rule tells you what this repository's maintainers have cared about. It shows you where
          to look; it never proves anything about this change. Raise a point in the review only
          when the PR's own code clearly shows it, at ``file:line``, so the finding would stand
          without the rule; then the rule is supporting context ("maintainers have asked for X").
          Its severity comes from the change, never from the rule's metadata. A rule that only
          might apply stays out of the review, or at most becomes a question to the author.
        - 5 rules always come back, related or not. Scores of about 0.55 and up are usually on
          topic; 0.43-0.5 is a mix, so judge each rule. If even the best is below 0.43, nothing in
          the memory looks related to this concern (the result says so). A higher score does not
          mean the relevant rule was found: no search proves coverage. Expect a few useful rules
          per call, not ten.
        - ``[RULE]``: an invariant, contract or pitfall the maintainers hold.
        - ``[PREFER]``: a style or process taste. Never blocking.
        - ``[WAIVER]``: something the maintainers asked reviewers not to flag. It covers only what
          its "Applies to" names (often one provider, file or PR). Many record code that looks
          like a bug but is intentional (an apparent race, a falsy check, a re-run). A style, scope
          or nit finding it covers is dropped. A correctness or safety finding is dropped only
          when the waiver names the same code (symbol, file or mechanism) the finding is about;
          otherwise keep the finding and treat the waiver as context. A waiver and a rule on the
          same topic can both apply: weigh both.
        - Rules can be stale or disagree with each other, and a stale one can rank first. Before
          you cite a rule, check that today's code still follows it (``rg`` for the pattern it
          names). ``from=`` is the date of the review the rule came from: when two disagree, the
          newer one wins, and the current code or the repository's AGENTS.md beats both. Example:
          a 2025 rule says never to match provider error message text, while a 2026 rule and
          today's code match verified messages.
        - The same rule can appear under standards and preferences; count it once. PR numbers in a
          rule's text may be from the older sdk-python repository, and the symbols it names may
          have moved: they are examples, not current facts.

        Args:
            repository: ``owner/repo``, one of the repositories above.
            query: One specific reviewer concern, as a question in plain words.
            module: Optional: the module the change touches, to reserve slots for its rules.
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
