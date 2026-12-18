"""The ``search_review_rules`` tool: a repository's review rules, learned from its past PR reviews.

The records live in the shared PR review memory (``STRANDLY_PR_REVIEW_MEMORY_ID``), which
``pr-review-extractor`` fills: one Memory for every repository, each under its own
``/review-knowledge/repo:<owner>/<repo>/{standards,preferences}/`` namespaces. It is a different
Memory from the factory's (``memory/long_term.py``) and read only: the runtime may call
``RetrieveMemoryRecords`` on it and nothing else.

How it searches follows retrieval tests on the deployed harness-SDK memory (27 sampled rules, Dec
2026). Concerns written blind from a PR (title, description, files, hunks): one found its rule in
the top 5 for 12 of 27, no better than the PR title (13), but the best of three found 16 (19 with
the module slots below); a file path found 5. So the agent is told to search several distinct concerns. One call per namespace,
because standards push preferences out of a combined top 5. ``module`` never filters on its own (a
module read off a changed path disagreed with the rule's own label for 8 of 27, and as a hard
filter cut the hits to 18): it gets reserved slots, the top 3 unfiltered then up to 2 of the
module's, which took blind concerns from 12 to 14 (merging by score instead adds nothing: the
unfiltered top 5 always wins). Every search returns 5 results, related or not; a best score under
0.43 flagged 10 of 10 unrelated controls and 2 of 162 real review queries, but a higher score does
not mean the relevant rule was found.

Built wherever the memory is configured; a scoped subagent gets it only if its role lists it (the
code-review roles do).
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

# pr-review-extractor's ``memory.namespace_prefix``; its actor id is ``repo:<owner>/<repo>``, lowercase.
REVIEW_NAMESPACE_PREFIX = "/review-knowledge"
REVIEW_KINDS = ("standards", "preferences")
# The repositories pr-review-extractor has ingested: its ``configs/<repo>.yaml`` files (a test keeps
# this in step). The tool names them to the model and answers any other repository without a call.
INGESTED_REPOSITORIES = ("strands-agents/harness-SDK",)
MAX_RESULTS = 5
# Below this best score a search found only neighbours: unrelated controls topped out at 0.36-0.42,
# a reworded concern that missed its rule at 0.43, while a typical diff-level concern's useful hits
# sat at 0.44-0.45 and a strong concern's at 0.59-0.72. A flag, not a cut: nothing is dropped.
CONFIDENT_SCORE = 0.43
# The string metadata shown with each rule, in this order. The list keys (sdk_language,
# review_area, source_prs) are not shown: the locked botocore cannot decode stringListValue.
_SHOWN_METADATA = ("module", "enforcement", "trust_tier", "review_tag")
_REPOSITORY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+$")


def review_namespace(repository: str, kind: str) -> str:
    """Where ``repository``'s ``kind`` rules are, e.g. ``/review-knowledge/repo:o/r/standards/``."""
    return f"{REVIEW_NAMESPACE_PREFIX}/repo:{repository.lower()}/{kind}/"


def normalize_module(module: str) -> str:
    """The extractor's module label (``module_for_path``): lowercase, non-alphanumeric runs -> ``-``."""
    return re.sub(r"[^a-z0-9]+", "-", module.strip().lower()).strip("-")[:64]


def module_filter(label: str) -> dict[str, Any]:
    """Only rules labelled ``label``."""
    return {
        "left": {"metadataKey": "module"},
        "operator": "EQUALS_TO",
        "right": {"metadataValue": {"stringValue": label}},
    }


def _result(status: str, text: str) -> dict[str, Any]:
    return {"status": status, "content": [{"text": text}]}


def rule_text(record: dict[str, Any]) -> str:
    """A record's rule, with when it applies.

    Standards are plain text. Preferences are a JSON string: the rule is its ``preference``, and
    its ``context`` says where it applies (what keeps a narrow waiver narrow). A ``metadata`` object
    some carry inside the text is ignored; the record's own metadata is what is shown.
    """
    text = str((record.get("content") or {}).get("text") or "").strip()
    if not text.startswith("{"):
        return text
    try:
        parsed = json.loads(text)
    except ValueError:
        return text
    if not isinstance(parsed, dict) or not isinstance(parsed.get("preference"), str):
        return text
    rule = parsed["preference"].strip()
    context = parsed.get("context")
    if isinstance(context, str) and (context := context.strip().rstrip(".")):
        # Many preferences already restate their context inside the rule.
        if context.lower() not in rule.lower():
            rule += f" (Applies to: {context})"
    return rule


def _score(record: dict[str, Any]) -> float:
    try:
        return float(record.get("score") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _source_date(record: dict[str, Any]) -> str | None:
    """The day of the review a rule came from (``timestamp``; ``createdAt`` is the ingest).

    botocore returns it in the client's local zone, so it is converted to UTC.
    """
    stamp = record.get("timestamp")
    if isinstance(stamp, datetime):
        if stamp.tzinfo is not None:
            stamp = stamp.astimezone(timezone.utc)
        return stamp.strftime("%Y-%m-%d")
    if isinstance(stamp, str) and len(stamp) >= 10:
        return stamp[:10]
    return None


# Of the ``MAX_RESULTS`` per kind, how many the unfiltered search keeps before the module's rules.
UNFILTERED_FIRST = 3


def merge(unfiltered: list[dict[str, Any]], module: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """``MAX_RESULTS`` records, once each (by id): the top ``UNFILTERED_FIRST`` unfiltered, then the
    module's, then the rest of the unfiltered.

    Reserved slots, because a module's rules that missed the unfiltered top 5 always score lower
    than it, so ranking the union by score would never show one.
    """
    by_score = sorted(unfiltered, key=_score, reverse=True)
    ordered = by_score[:UNFILTERED_FIRST] + sorted(module or [], key=_score, reverse=True)
    ordered += by_score[UNFILTERED_FIRST:]
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for record in ordered:
        key = str(record.get("memoryRecordId") or id(record))
        if key not in seen:
            seen.add(key)
            out.append(record)
    return out[:MAX_RESULTS]


def render_rules(records: list[dict[str, Any]]) -> str:
    """One numbered rule per record: its text, then its score and the metadata to weigh it by."""
    lines: list[str] = []
    for record in records:
        text = rule_text(record)
        if not text:
            continue
        metadata = record.get("metadata") or {}
        shown = [f"score={_score(record):.2f}"]
        shown += [
            f"{key}={value['stringValue']}"
            for key in _SHOWN_METADATA
            if isinstance(value := metadata.get(key), dict) and value.get("stringValue")
        ]
        if date := _source_date(record):
            shown.append(f"from={date}")
        lines.append(f"{len(lines) + 1}. {text}\n   [{'; '.join(shown)}]")
    return "\n".join(lines)


def make_review_rules_tool(config: Config) -> Any:
    """Return ``search_review_rules`` over the configured PR review memory."""
    memory_id = str(config.pr_review_memory_id)
    ingested = {repo.lower(): repo for repo in INGESTED_REPOSITORIES}
    listed = ", ".join(INGESTED_REPOSITORIES)

    def retrieve(namespace: str, criteria: dict[str, Any]) -> list[dict[str, Any]]:
        response = memory_client(config).gmdp_client.retrieve_memory_records(
            memoryId=memory_id, namespace=namespace, searchCriteria=criteria, maxResults=MAX_RESULTS
        )
        return list(response.get("memoryRecordSummaries") or [])[:MAX_RESULTS]

    async def search_review_rules(repository: str, query: str, module: str | None = None) -> dict[str, Any]:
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
        repository = repository.strip().strip("/")
        if not _REPOSITORY.match(repository):
            return _result("error", f"repository must be 'owner/repo', got {repository!r}.")
        if repository.lower() not in ingested:
            return _result(
                "success",
                f"No review rules for {repository}: only {listed} has them. Review without them.",
            )
        repository = ingested[repository.lower()]
        query = query.strip()
        if not query:
            return _result("error", "query is empty; write the concern you are checking.")
        label = normalize_module(module) if module else None
        if module and not label:
            return _result("error", f"module {module!r} has no letters or digits.")
        search_query = query[-RETRIEVAL_QUERY_MAX_CHARS:]
        criteria: list[dict[str, Any]] = [{"searchQuery": search_query, "topK": MAX_RESULTS}]
        if label:
            criteria.append(
                {"searchQuery": search_query, "topK": MAX_RESULTS, "metadataFilters": [module_filter(label)]}
            )
        calls = [(kind, c) for kind in REVIEW_KINDS for c in criteria]
        found = await asyncio.gather(
            *(asyncio.to_thread(retrieve, review_namespace(repository, kind), c) for kind, c in calls),
            return_exceptions=True,
        )
        batches: dict[tuple[str, bool], list[dict[str, Any]]] = {}
        failed: list[str] = []
        for (kind, c), records in zip(calls, found, strict=True):
            if isinstance(records, BaseException):
                logger.warning("review rules search failed (kind=%s)", kind, exc_info=records)
                failed.append(kind)
            else:
                batches[(kind, "metadataFilters" in c)] = records
        if len(failed) == len(calls):
            return _result("error", "Could not search the review rules right now; review without them.")

        merged = {
            kind: merge(batches.get((kind, False), []), batches.get((kind, True))) for kind in REVIEW_KINDS
        }
        sections = [
            f"{kind.capitalize()}:\n{rendered}"
            for kind in REVIEW_KINDS
            if (rendered := render_rules(merged[kind]))
        ]
        notes: list[str] = []
        if failed:
            notes.append(f"Some {' and '.join(sorted(set(failed)))} searches failed; those rules may be missing.")
        if not sections:
            return _result("success", " ".join([f"No review rules for {repository} came back.", *notes]))
        best = max(_score(r) for kind in REVIEW_KINDS for r in merged[kind])
        # One line per search, for checking after the fact what reviews were shown.
        logger.info(
            "review rules: repository=%s module=%s best=%.2f standards=%d preferences=%d query=%r",
            repository,
            label,
            best,
            len(merged["standards"]),
            len(merged["preferences"]),
            search_query[:200],
        )
        if best < CONFIDENT_SCORE:
            notes.insert(
                0,
                f"Nothing in the memory looks related to this concern (best score {best:.2f}): "
                "these are only the nearest rules. Reword it in a maintainer's terms, or move on.",
            )
        scope = f" (with module={label})" if label else ""
        header = f"Past maintainer review comments for {repository}{scope} (summarized; ideas, not findings):"
        parts = [header, *(f"Note: {n}" for n in notes), *sections]
        return _result("success", "\n\n".join(parts))

    # The docstring is the model's description: name the repositories that have rules.
    search_review_rules.__doc__ = (search_review_rules.__doc__ or "").replace("{repositories}", listed)
    return tool(name=REVIEW_RULES_TOOL_NAME)(search_review_rules)


__all__ = [
    "CONFIDENT_SCORE",
    "INGESTED_REPOSITORIES",
    "REVIEW_RULES_TOOL_NAME",
    "UNFILTERED_FIRST",
    "make_review_rules_tool",
    "merge",
    "module_filter",
    "normalize_module",
    "review_namespace",
]
