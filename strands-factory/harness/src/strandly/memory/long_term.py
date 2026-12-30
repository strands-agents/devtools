"""Long-term recall: AgentCore Memory records read through a ``MemoryManager``.

Enabled by ``AGENTCORE_MEMORY_ID``. Records live in per-actor namespaces (``memory/scopes.py``) and
are written only by the Memory's extraction strategies; the agent has no write tool. Reads go
through read-only stores, one per namespace in scope. The actor comes from the ingress payload,
never from the model, and ``serve.cache.agent_cache_key`` folds it into the cache key.

With ``STRANDLY_PR_REVIEW_MEMORY_ID`` the same ``search_memory`` tool also reads the shared PR review
memory that ``pr-review-extractor`` fills: a standards and a preferences store per ingested
repository. They are searched only when asked for by name (the code-review skill says when), never
recalled into an ask.
"""

from __future__ import annotations

import functools
import json
import logging
from functools import lru_cache
from typing import Any

from strandly.core.config import Config
from strandly.core.constants import (
    MEMORY_FACTS_NAMESPACE_TEMPLATE,
    MEMORY_PREFERENCES_NAMESPACE_TEMPLATE,
)
from strandly.core.context import RuntimeContext
from strandly.memory.scopes import (
    PERSONAL_ACTOR_PREFIX,
    TEAM_ACTOR,
    memory_session_id,
    personal_actor,
)

logger = logging.getLogger(__name__)

# A store *name* is the handle the model sees (in the search_memory description and in every
# result's ``store_name``).
TEAM_STORE_NAME = "strandly-memory"
TEAM_PREFERENCES_STORE_NAME = "team-preferences"
PERSONAL_STORE_NAME = "personal"
PERSONAL_PREFERENCES_STORE_NAME = "personal-preferences"

TEAM_STORE_DESCRIPTION = (
    "team-wide memory shared by everyone — code facts, repo conventions, procedures, decisions, "
    "past mistakes. Use for anything about the codebase or the team."
)
TEAM_PREFERENCES_STORE_DESCRIPTION = "how the team likes work done, learned from team conversations."

# The PR review memory: pr-review-extractor's namespace templates, under its actor
# ``repo:<owner>/<repo>`` (lowercase), for its ``configs/<repo>.yaml`` repositories.
REVIEW_NAMESPACES = {
    "standards": "/review-knowledge/{actorId}/standards/",
    "preferences": "/review-knowledge/{actorId}/preferences/",
}
REVIEW_REPOSITORIES = ("strands-agents/harness-SDK",)
REVIEW_MAX_RESULTS = 5
# Both end with where the records come from: unlike the run's own stores, nothing the agent says
# reaches them.
_REVIEW_STORE_SOURCE = (
    " Read-only: filled from maintainers' PR reviews, never from your conversations. Only for "
    "reviewing its changes; the code-review skill says how to query and read them."
)
REVIEW_STORE_DESCRIPTIONS = {
    "standards": (
        "past maintainer review comments on {repository} PRs, summarized: invariants and pitfalls "
        "([RULE]) and tastes ([PREFER])." + _REVIEW_STORE_SOURCE
    ),
    "preferences": (
        "past maintainer review comments on {repository} PRs, summarized: what maintainers asked "
        "reviewers not to flag ([WAIVER]) and tastes ([PREFER]), each ending with where it applies."
        + _REVIEW_STORE_SOURCE
    ),
}

# ``RetrieveMemoryRecords`` caps ``searchCriteria.searchQuery`` at 10,000 characters.
RETRIEVAL_QUERY_MAX_CHARS = 10_000


def personal_store_description(user_id: str, where: str = "Slack conversation") -> str:
    return (
        f"private memory of the one person in THIS {where} ({user_id}) — their "
        "context, what they own, what they asked for. No other user's memory is reachable from here."
    )


def personal_preferences_store_description(user_id: str, where: str = "Slack conversation") -> str:
    return (
        f"working preferences of the person in THIS {where} ({user_id}), learned from "
        "their conversations."
    )


@lru_cache(maxsize=8)
def _memory_client(profile: str | None, region: str | None) -> Any:
    """One ``MemoryClient`` per process (its data-plane client is what the stores call)."""
    from bedrock_agentcore.memory import MemoryClient

    from strandly.core.config import _session

    return MemoryClient(
        region_name=region, boto3_session=_session(profile, region), integration_source="strands"
    )


def memory_client(config: Config) -> Any:
    return _memory_client(config.get("AWS_PROFILE"), config.aws_region)


def review_store_name(repository: str, kind: str) -> str:
    """A review store's name, e.g. ``harness-sdk-review-standards``."""
    return f"{repository.rsplit('/', 1)[-1].lower()}-review-{kind}"


def recall_store_names(ctx: RuntimeContext | None) -> list[str]:
    """The stores ``MemoryRecall`` searches on each ask: the run's own, never the review rules."""
    names = [TEAM_STORE_NAME, TEAM_PREFERENCES_STORE_NAME]
    if personal_actor(ctx):
        names += [PERSONAL_STORE_NAME, PERSONAL_PREFERENCES_STORE_NAME]
    return names


def build_memory_manager(config: Config, ctx: RuntimeContext | None = None) -> Any | None:
    """A read-only ``MemoryManager`` over the run's namespaces, or ``None`` without a Memory.

    Team facts and preferences always; a Slack DM adds the person's facts and preferences, and a
    configured PR review memory its review rules. Its own per-call injection is off: ``core.agent``
    pairs it with the ``MemoryRecall`` plugin.
    """
    if not config.use_long_term_memory:
        return None

    from bedrock_agentcore.memory.integrations.strands.memorystore import AgentCoreMemoryStore
    from strands.memory import MemoryManager

    client = memory_client(config)
    memory_id = str(config.memory_id)
    raw_session = (ctx.session_id or ctx.session_key) if ctx is not None else None
    session_id = memory_session_id(raw_session) if raw_session else "recall"

    def store(
        actor: str,
        namespace: str,
        name: str,
        description: str,
        *,
        memory_id: str = memory_id,
        max_search_results: int | None = None,
    ) -> Any:
        return _cap_search_query(
            AgentCoreMemoryStore(
                memory_id=memory_id,
                actor_id=actor,
                session_id=session_id,
                namespace=namespace,
                name=name,
                description=description,
                writable=False,
                max_search_results=max_search_results,
                client=client,
            )
        )

    stores = [
        store(TEAM_ACTOR, MEMORY_FACTS_NAMESPACE_TEMPLATE, TEAM_STORE_NAME, TEAM_STORE_DESCRIPTION),
        store(
            TEAM_ACTOR,
            MEMORY_PREFERENCES_NAMESPACE_TEMPLATE,
            TEAM_PREFERENCES_STORE_NAME,
            TEAM_PREFERENCES_STORE_DESCRIPTION,
        ),
    ]
    actor = personal_actor(ctx)
    if actor:
        user_id = actor.removeprefix(PERSONAL_ACTOR_PREFIX)
        # A portal/CLI/ACP person shares the actor of their DMs, but this run is not a Slack chat.
        where = "Slack conversation" if ctx is not None and ctx.is_slack_dm else "conversation"
        stores.append(
            store(
                actor,
                MEMORY_FACTS_NAMESPACE_TEMPLATE,
                PERSONAL_STORE_NAME,
                personal_store_description(user_id, where),
            )
        )
        stores.append(
            store(
                actor,
                MEMORY_PREFERENCES_NAMESPACE_TEMPLATE,
                PERSONAL_PREFERENCES_STORE_NAME,
                personal_preferences_store_description(user_id, where),
            )
        )
        logger.info("long-term memory: personal scope %s enabled for this run", actor)
    if config.pr_review_memory_id:
        stores += [
            _compact_review_results(
                store(
                    f"repo:{repository.lower()}",
                    namespace,
                    review_store_name(repository, kind),
                    REVIEW_STORE_DESCRIPTIONS[kind].format(repository=repository),
                    memory_id=str(config.pr_review_memory_id),
                    max_search_results=REVIEW_MAX_RESULTS,
                )
            )
            for repository in REVIEW_REPOSITORIES
            for kind, namespace in REVIEW_NAMESPACES.items()
        ]
    # Recall reaches the model through ``plugins.memory_recall``, which keeps it in history.
    return MemoryManager(stores=stores, add_tool_config=False, injection=False)


# --- review results ---------------------------------------------------------------------------------


def _compact_review_rule(text: str) -> str:
    """A preference record's JSON reduced to the rule, where it applies, and its language, trust tier
    and source PRs; other text unchanged."""
    try:
        record = json.loads(text)
    except ValueError:
        return text
    if not isinstance(record, dict) or not isinstance(record.get("preference"), str):
        return text
    rule = record["preference"]
    if record.get("context"):
        rule += f" Applies when: {record['context']}"
    meta = record.get("metadata")
    meta = meta if isinstance(meta, dict) else {}
    tags = []
    if meta.get("sdk_language"):
        tags.append(", ".join(meta["sdk_language"]))
    if meta.get("trust_tier"):
        tags.append(f"tier {meta['trust_tier']}")
    if meta.get("source_prs"):
        tags.append("from " + ", ".join(f"#{pr}" for pr in meta["source_prs"]))
    return f"{rule} ({'; '.join(tags)})" if tags else rule


def _compact_review_results(store: Any) -> Any:
    """Keep each rule's text and score only, so a full result stays under the context manager's
    truncation threshold (over it, the middle rules are cut)."""
    original = store.search

    @functools.wraps(original)
    async def compact_search(*args: Any, **kwargs: Any) -> Any:
        entries = await original(*args, **kwargs)
        for entry in entries:
            score = (entry.metadata or {}).get("_score")
            entry.content = _compact_review_rule(entry.content)
            entry.metadata = {"_score": round(score, 2)} if isinstance(score, (int, float)) else None
        return entries

    store.search = compact_search
    return store


# --- the search query cap ---------------------------------------------------------------------------


def _truncate_retrieval_query(query: Any) -> Any:
    """Keep the TAIL of an over-long search query (the newest turn), under the API's cap."""
    if not isinstance(query, str) or len(query) <= RETRIEVAL_QUERY_MAX_CHARS:
        return query
    truncated = query[-RETRIEVAL_QUERY_MAX_CHARS:]
    logger.warning(
        "long-term memory search query too long: truncated %d -> %d chars (kept the tail; "
        "RetrieveMemoryRecords caps searchQuery at %d)",
        len(query),
        len(truncated),
        RETRIEVAL_QUERY_MAX_CHARS,
    )
    return truncated


def _cap_search_query(store: Any) -> Any:
    """Wrap ``store.search`` so every caller (the tool and the per-turn injection) sends a capped query.

    The per-turn recall injection uses the whole latest user message as the query; a pasted log or
    a long issue body would otherwise fail ``RetrieveMemoryRecords`` validation and lose recall for
    the turn. Instance-local and fail-soft: a store without ``search`` is returned untouched.
    """
    original = getattr(store, "search", None)
    if not callable(original):
        return store

    @functools.wraps(original)
    async def capped_search(*args: Any, **kwargs: Any) -> Any:
        if args:
            return await original(_truncate_retrieval_query(args[0]), *args[1:], **kwargs)
        if "query" in kwargs:
            kwargs = {**kwargs, "query": _truncate_retrieval_query(kwargs["query"])}
        return await original(**kwargs)

    store.search = capped_search
    return store
