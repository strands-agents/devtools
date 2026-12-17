"""Event-driven historical PR review ingestor & weighted retrieval helper for AgentCore Memory."""

from __future__ import annotations

import logging
import re
import time
import uuid
from collections import defaultdict
from datetime import UTC
from typing import Any

import boto3

from pr_review_extractor.config import ExtractorConfig
from pr_review_extractor.models import (
    PreparedMemoryEvent,
    ScoredReviewUnit,
    ScoringReport,
)

logger = logging.getLogger(__name__)

METADATA_SAFE_RE = re.compile(r"[^a-zA-Z0-9\s._:/=+@-]")
UUID_NAMESPACE = uuid.UUID("7f3b5c42-48df-4b64-9a4f-44b57e635a9c")
TIER_RANK = {"senior": 3, "high_volume": 2, "team": 1}
_TOKEN_RE = re.compile(r"[a-z0-9_]+")

EXT_TO_LANGUAGE: dict[str, str] = {
    ".py": "python", ".pyi": "python",
    ".ts": "typescript", ".tsx": "typescript", ".js": "typescript", ".jsx": "typescript", ".mjs": "typescript",
    ".rs": "rust", ".go": "go", ".java": "java", ".kt": "java",
}


def detect_unit_language(file_path: str | None) -> str:
    """Detect the primary SDK language from a reviewed file path (or 'cross-sdk')."""
    if not file_path:
        return "cross-sdk"
    low = file_path.lower()
    for ext, lang in EXT_TO_LANGUAGE.items():
        if low.endswith(ext):
            return lang
    for lang, suffix in (("python", "py"), ("typescript", "ts"), ("rust", "rs")):
        if f"/strands-{suffix}/" in f"/{low}" or f"/harness-{suffix}/" in f"/{low}":
            return lang
    return "cross-sdk"


def module_for_path(file_path: str | None, roots: list[str] | None = None) -> str | None:
    """Derive the deterministic `module` key from a reviewed file path (None = general rule).

    Strips the longest matching configured root (language/layout prefix), then takes the first
    remaining directory, normalized to lowercase kebab-case so Python `event_loop` and TS
    `event-loop` share one module. Files with no directory left after stripping yield None.
    Consumers must call this same function on diff paths so read and write agree.
    """
    if not file_path:
        return None
    path = file_path.strip().lstrip("./")
    for root in sorted(roots or [], key=len, reverse=True):
        norm_root = root.strip().lstrip("./")
        if norm_root and not norm_root.endswith("/"):
            norm_root += "/"
        if norm_root and path.startswith(norm_root):
            path = path[len(norm_root):]
            break
    parts = [p for p in path.split("/") if p]
    if len(parts) < 2:
        return None
    module = re.sub(r"[^a-z0-9]+", "-", parts[0].lower()).strip("-")
    return module[:64] or None


def _sanitize_metadata_value(value: str, max_len: int = 200) -> str:
    cleaned = METADATA_SAFE_RE.sub("_", value).strip()
    return (cleaned or "unknown")[:max_len]


def _turn(role: str, text: str) -> dict[str, Any]:
    return {"conversational": {"role": role, "content": {"text": text}}}


def _format_assistant_context(unit: ScoredReviewUnit, domain_context: str) -> str:
    """Format the PR/code context presented as ASSISTANT turn before maintainer feedback.

    Carries the repository's domain context: the shared memory's prompts are repository-agnostic.
    """
    lines = [
        f"Pull Request #{unit.pr_number} ({unit.pr_state}): {unit.pr_title}",
        f"Repository: {unit.repo}",
        f"Domain context: {' '.join(domain_context.split())}",
    ]
    if unit.file_path:
        loc = f"{unit.file_path}:{unit.line}" if unit.line else unit.file_path
        lines.append(f"Reviewed File: {loc}")
    if unit.diff_hunk:
        lines += ["Code Diff Hunk:", "```diff", unit.diff_hunk.strip(), "```"]
    lines.append(
        "Please provide your maintainer code review feedback, engineering standards, "
        "and design rationale for this change."
    )
    return "\n".join(lines)


def _review_header(unit: ScoredReviewUnit, author: str, trust_tier: str, author_weight: float, tail: str) -> str:
    """REVIEW_METADATA header on trusted-reviewer turns; `tail` is appended before the closing bracket."""
    return (
        f"[REVIEW_METADATA REPO={unit.repo} PR=#{unit.pr_number} "
        f"PR_DATE={unit.created_at.strftime('%Y-%m-%d')} REVIEW_TAG={unit.review_tag} "
        f"DETECTED_LANGUAGES={detect_unit_language(unit.file_path)} "
        f"AUTHOR=@{author} TRUST_TIER={trust_tier} AUTHOR_WEIGHT={author_weight:.2f} "
        f"HANDWRITTEN_SCORE={unit.handwritten_score:.2f} COMBINED_WEIGHT={unit.combined_weight:.2f} "
        f"REVIEW_STATE={unit.review_state} KIND={unit.kind} "
        f"CODEOWNER_MATCH={str(unit.codeowner_match).lower()} ACTED_ON={str(unit.acted_on).lower()}{tail}]"
    )


def _build_turns_for_unit(unit: ScoredReviewUnit, domain_context: str) -> list[dict[str, Any]]:
    """Convert one ScoredReviewUnit into conversational turns for AgentCore CreateEvent.

    Role mapping:
      - ASSISTANT: PR submission / code diff context + PR author replies
      - USER: Trusted maintainer hand-written review feedback (so UserPreferenceOverride
        and SemanticOverride extract maintainer preferences & authoritative standards natively)
    """
    turns = [_turn("ASSISTANT", _format_assistant_context(unit, domain_context))]

    if len(unit.turns) <= 1:
        assessment = unit.decider_assessment
        tail = f" DECIDER_CATEGORY={assessment.knowledge_category}" if assessment is not None else ""
        header = _review_header(unit, unit.primary_author, unit.trust_tier, unit.author_weight, tail)
        turns.append(_turn("USER", f"{header}\n{unit.primary_body}"))
        return turns

    # Multi-turn thread: preserve chronological flow with clear authority & date headers on reviewer turns
    bot_tail = f" REPLYING_TO_AUTOMATED_REVIEWER={str(unit.replies_to_bot).lower()}"
    for idx, turn in enumerate(unit.turns):
        if turn.is_automated_reviewer:
            # Referent context only: extraction must never derive a rule from this turn alone
            prefix = f"[AUTOMATED_REVIEWER_COMMENT AUTHOR=@{turn.author} PR=#{unit.pr_number} CONTEXT_ONLY=true]"
            turns.append(_turn("OTHER", f"{prefix}\n{turn.body}"))
        elif turn.is_trusted_reviewer:
            header = _review_header(unit, turn.author, turn.trust_tier, turn.author_weight, bot_tail)
            turns.append(_turn("USER", f"{header}\n{turn.body}"))
        else:
            # PR author reply; avoid a second ASSISTANT right after the context turn if it opens the thread
            prefix = f"[PR_AUTHOR_REPLY AUTHOR=@{turn.author} PR=#{unit.pr_number}]"
            turns.append(_turn("ASSISTANT" if idx > 0 else "OTHER", f"{prefix}\n{turn.body}"))
    return turns


def _payload_char_len(payload: list[dict[str, Any]]) -> int:
    return sum(
        len(str(((item.get("conversational") or {}).get("content") or {}).get("text") or "")) for item in payload
    )


def _make_event(
    config: ExtractorConfig, pr_num: int, module: str | None, part: int,
    units: list[ScoredReviewUnit], turns: list[dict[str, Any]],
) -> PreparedMemoryEvent:
    top_unit = max(units, key=lambda u: (u.combined_weight, u.author_weight))
    max_w = max(u.combined_weight for u in units)
    avg_w = round(sum(u.combined_weight for u in units) / len(units), 4)
    event_ts = max(u.created_at for u in units)
    if event_ts.tzinfo is None:
        event_ts = event_ts.replace(tzinfo=UTC)
    session_id = f"pr-{pr_num}" + (f"-{module}" if module else "") + (f"-part-{part}" if part > 1 else "")
    review_tag = next((u.review_tag for u in units if u.review_tag and u.review_tag != "standard"), "standard")
    metadata: dict[str, dict[str, str]] = {
        "repo": {"stringValue": _sanitize_metadata_value(config.repo)},
        "review_tag": {"stringValue": _sanitize_metadata_value(review_tag)},
        "pr_number": {"stringValue": str(pr_num)},
        "top_author": {"stringValue": _sanitize_metadata_value(top_unit.primary_author)},
        "top_trust_tier": {"stringValue": top_unit.trust_tier},
        "max_combined_weight": {"stringValue": f"{max_w:.4f}"},
        "avg_combined_weight": {"stringValue": f"{avg_w:.4f}"},
    }
    if module:
        metadata["module"] = {"stringValue": _sanitize_metadata_value(module)}
    return PreparedMemoryEvent(
        pr_number=pr_num,
        pr_title=top_unit.pr_title,
        actor_id=config.resolved_actor_id(),
        session_id=session_id,
        event_timestamp=event_ts,
        max_combined_weight=max_w,
        avg_combined_weight=avg_w,
        unit_ids=[u.unit_id for u in units],
        payload=turns,
        metadata=metadata,
    )


def prepare_memory_events(report: ScoringReport, config: ExtractorConfig) -> list[PreparedMemoryEvent]:
    """Group scored review units by PR into weighted, size-bounded AgentCore Memory events."""
    icfg = config.ingestion
    by_pr: dict[int, list[ScoredReviewUnit]] = defaultdict(list)
    for unit in report.scored_units:
        by_pr[unit.pr_number].append(unit)

    # Select PRs (and cap units per PR) by weight, but EMIT events oldest-first so AgentCore's
    # consolidation sees history in order and "newer PR_DATE supersedes" matches arrival order.
    pr_groups: list[tuple[float, float, int, list[ScoredReviewUnit]]] = []
    for pr_num, units in by_pr.items():
        ranked = sorted(units, key=lambda u: (u.combined_weight, u.author_weight), reverse=True)
        capped = ranked[: icfg.max_units_per_pr]
        avg_w = sum(u.combined_weight for u in capped) / len(capped)
        pr_groups.append((capped[0].combined_weight, avg_w, pr_num, sorted(capped, key=lambda u: u.created_at)))
    pr_groups.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    if icfg.max_prs_to_ingest is not None:
        pr_groups = pr_groups[: icfg.max_prs_to_ingest]

    events: list[PreparedMemoryEvent] = []
    for _, _, pr_num, pr_units in pr_groups:
        # Split each PR by deterministic module: STRICTLY_CONSISTENT keys are per-event, and
        # AgentCore partitions extraction + consolidation by their values.
        by_module: dict[str | None, list[ScoredReviewUnit]] = defaultdict(list)
        for unit in pr_units:
            by_module[module_for_path(unit.file_path, config.ingestion.module_path_roots)].append(unit)
        for module, units in by_module.items():
            # Chunk turns into one or more events if a PR exceeds max_event_chars
            chunk_turns: list[dict[str, Any]] = []
            chunk_units: list[ScoredReviewUnit] = []
            part = 1
            for unit in units:
                unit_turns = _build_turns_for_unit(unit, config.ingestion.domain_context)
                if chunk_turns and _payload_char_len(chunk_turns) + _payload_char_len(unit_turns) > icfg.max_event_chars:
                    events.append(_make_event(config, pr_num, module, part, chunk_units, chunk_turns))
                    part += 1
                    chunk_turns, chunk_units = [], []
                chunk_turns.extend(unit_turns)
                chunk_units.append(unit)
            if chunk_units and chunk_turns:
                events.append(_make_event(config, pr_num, module, part, chunk_units, chunk_turns))

    events.sort(key=lambda e: (e.event_timestamp, e.pr_number, e.session_id))
    return events


# (metadata key, operator) for each optional filter argument, in the order filters are emitted
_FILTER_SPECS: tuple[tuple[str, str], ...] = (
    ("trust_tier", "EQUALS_TO"),
    ("enforcement", "EQUALS_TO"),
    ("review_area", "CONTAINS"),
    ("sdk_language", "CONTAINS"),
    ("review_tag", "EQUALS_TO"),
)


class AgentCoreReviewIngestor:
    """Data-plane ingestor and query client for Bedrock AgentCore Memory."""

    def __init__(
        self, config: ExtractorConfig, memory_id: str, data_client: Any | None = None, token_salt: str = ""
    ) -> None:
        self.config = config
        self.memory_id = memory_id
        # A fresh salt gives every event a new clientToken, so a re-ingest into the same memory is not
        # deduplicated against the previous run's events.
        self.token_salt = token_salt
        self._client = data_client or boto3.client("bedrock-agentcore", region_name=config.memory.region)

    def _idempotency_token(self, event: PreparedMemoryEvent) -> str:
        key = f"{self.memory_id}|{event.actor_id}|{event.session_id}|{','.join(event.unit_ids)}"
        if self.token_salt:
            key = f"{key}|{self.token_salt}"
        return str(uuid.uuid5(UUID_NAMESPACE, key))

    def build_create_event_kwargs(self, event: PreparedMemoryEvent) -> dict[str, Any]:
        return {
            "memoryId": self.memory_id,
            "actorId": event.actor_id,
            "sessionId": event.session_id,
            "eventTimestamp": event.event_timestamp,
            "payload": event.payload,
            "metadata": event.metadata,
            "clientToken": self._idempotency_token(event),
        }

    def ingest_events(self, events: list[PreparedMemoryEvent], *, dry_run: bool = False) -> list[dict[str, Any]]:
        """Send prepared historical PR review events to AgentCore Memory."""
        results: list[dict[str, Any]] = []
        delay = self.config.ingestion.rate_limit_delay_seconds
        wave = self.config.ingestion.wave_size
        for idx, event in enumerate(events):
            # Dry runs report actor_id where real runs report the created event_id
            if dry_run:
                extra = {"actor_id": event.actor_id}
            else:
                resp = self._client.create_event(**self.build_create_event_kwargs(event))
                extra = {"event_id": (resp.get("event") or {}).get("eventId")}
            results.append(
                {"dry_run": dry_run, "pr_number": event.pr_number, "session_id": event.session_id, **extra,
                 "units": len(event.unit_ids), "max_combined_weight": event.max_combined_weight}
            )
            if dry_run:
                continue
            sent, more = idx + 1, idx + 1 < len(events)
            if delay > 0 and more:
                time.sleep(delay)
            if wave and sent % wave == 0 and more:
                logger.info("wave %d sent (%d/%d events); waiting for extraction", sent // wave, sent, len(events))
                self.wait_for_extraction()
        return results

    def _list_records(self, strategy: str) -> list[dict[str, Any]]:
        return _list_all_records(self._client, self.memory_id, self._resolve_namespace(strategy))

    def purge_own_data(self) -> dict[str, int]:
        """Delete this repo's records and events from the memory, leaving the memory itself in place.

        Scoped to our actorId: only our standards/preferences namespaces and our sessions are
        touched, so other tenants of a shared (attached) memory are unaffected.
        """
        counts = {"records": 0, "events": 0}
        for strategy in ("standards", "preferences"):
            ids = [{"memoryRecordId": r["memoryRecordId"]} for r in self._list_records(strategy)]
            _batch_delete(self._client, self.memory_id, ids)
            counts["records"] += len(ids)
        scope = {"memoryId": self.memory_id, "actorId": self.config.resolved_actor_id()}
        for session in _paginate(self._client.list_sessions, "sessionSummaries", **scope):
            sid = session["sessionId"]
            for ev in _paginate(self._client.list_events, "events", **scope, sessionId=sid, includePayloads=False):
                self._client.delete_event(**scope, sessionId=sid, eventId=ev["eventId"])
                counts["events"] += 1
        return counts

    def _record_snapshot(self) -> frozenset[str]:
        """IDs of all records in both namespaces. A merge replaces a record with a new ID, so IDs (not counts)."""
        return frozenset(
            str(rec.get("memoryRecordId")) for s in ("standards", "preferences") for rec in self._list_records(s)
        )

    def wait_for_extraction(self, *, sleep: Any = time.sleep, clock: Any = time.monotonic) -> bool:
        """Block until extraction/consolidation settles: min wait, then N unchanged snapshots. False on timeout."""
        ing = self.config.ingestion
        start = clock()
        sleep(ing.wave_min_wait_seconds)
        prev = self._record_snapshot()
        stable = 0
        while clock() - start < ing.wave_max_wait_seconds:
            sleep(ing.wave_poll_seconds)
            cur = self._record_snapshot()
            stable = stable + 1 if cur == prev else 0
            if stable >= ing.wave_stable_polls:
                return True
            prev = cur
        logger.warning("extraction did not settle within %.0fs; continuing", ing.wave_max_wait_seconds)
        return False

    def _build_metadata_filters(
        self, *, module: str | None = None, general_only: bool = False, **values: str | None
    ) -> list[dict[str, Any]]:
        if module is not None and general_only:
            raise ValueError("Pass either `module` (module-scoped rules) or `general_only`, not both.")
        specs = [("module", "EQUALS_TO", module)] + [(k, op, values.get(k)) for k, op in _FILTER_SPECS]
        filters: list[dict[str, Any]] = [
            {"left": {"metadataKey": key}, "operator": op, "right": {"metadataValue": {"stringValue": value}}}
            for key, op, value in specs
            if value is not None
        ]
        if general_only:
            # Records from units with no file (review bodies / PR comments) carry no module
            filters.insert(0, {"left": {"metadataKey": "module"}, "operator": "NOT_EXISTS"})
        return filters

    def _resolve_namespace(self, strategy: str) -> str:
        base = f"{self.config.memory.namespace_prefix.rstrip('/')}/{self.config.resolved_actor_id()}/"
        return base + {"standards": "standards/", "preferences": "preferences/"}.get(strategy, "")

    @staticmethod
    def _record_sort_key(rec: dict[str, Any]) -> tuple[int, str]:
        """Rank by trust tier, then newest source timestamp (weights are not stored on records)."""
        return (TIER_RANK.get(_meta_str(rec, "trust_tier"), 0), str(rec.get("timestamp") or ""))

    def list_review_playbook(
        self, *, strategy: str = "all", trust_tier: str | None = None, enforcement: str | None = None,
        review_area: str | None = None, sdk_language: str | None = None, review_tag: str | None = None,
        module: str | None = None, general_only: bool = False, max_records: int = 100, scan_limit: int = 500,
    ) -> list[dict[str, Any]]:
        """List records ranked by trust tier then recency (e.g. `general_only` to draft REVIEW_GUIDELINES.md)."""
        filters = self._build_metadata_filters(
            trust_tier=trust_tier, enforcement=enforcement, review_area=review_area, sdk_language=sdk_language,
            review_tag=review_tag, module=module, general_only=general_only,
        )
        ns_key = "namespacePath" if strategy == "all" else "namespace"
        base: dict[str, Any] = {"memoryId": self.memory_id, ns_key: self._resolve_namespace(strategy)}
        if filters:
            base["metadataFilters"] = filters
        records: list[dict[str, Any]] = []
        next_token: str | None = None
        cap = max(max_records, scan_limit)
        while len(records) < cap:
            resp = self._client.list_memory_records(
                **base, maxResults=min(50, cap - len(records)), **({"nextToken": next_token} if next_token else {})
            )
            batch = list(resp.get("memoryRecordSummaries") or [])
            records.extend(batch)
            next_token = resp.get("nextToken")
            if not next_token or not batch:
                break
        # Sort highest-conviction records first before slicing to max_records
        records.sort(key=self._record_sort_key, reverse=True)
        return records[:max_records]

    def query_review_knowledge(
        self, query: str, *, strategy: str = "standards", trust_tier: str | None = None,
        enforcement: str | None = None, review_area: str | None = None, sdk_language: str | None = None,
        review_tag: str | None = None, module: str | None = None, general_only: bool = False,
        top_k: int = 10, min_score: float | None = None,
    ) -> list[dict[str, Any]]:
        """Retrieve relevant PR review memories with tier/enforcement/language/module filters."""
        filters = self._build_metadata_filters(
            trust_tier=trust_tier, enforcement=enforcement, review_area=review_area, sdk_language=sdk_language,
            review_tag=review_tag, module=module, general_only=general_only,
        )
        search_criteria: dict[str, Any] = {"searchQuery": query, "topK": top_k}
        if filters:
            search_criteria["metadataFilters"] = filters
        ns_key = "namespacePath" if strategy == "all" else "namespace"
        resp = self._client.retrieve_memory_records(
            memoryId=self.memory_id, searchCriteria=search_criteria, **{ns_key: self._resolve_namespace(strategy)}
        )
        summaries = list(resp.get("memoryRecordSummaries") or [])
        if min_score is not None:
            summaries = [s for s in summaries if float(s.get("score") or 0.0) >= min_score]
        return summaries


def _record_text(rec: dict[str, Any]) -> str:
    return str((rec.get("content") or {}).get("text") or "")


def _meta_str(rec: dict[str, Any], key: str) -> str:
    return str(((rec.get("metadata") or {}).get(key) or {}).get("stringValue") or "")


def find_duplicate_clusters(records: list[dict[str, Any]], *, threshold: float = 0.90) -> list[dict[str, Any]]:
    """Cluster exact/near-duplicate records (token Jaccard >= threshold) and pick one keeper each.

    Only compares records within the same STRICTLY_CONSISTENT partition (module, review_tag),
    since AgentCore never merges across those. Keeper = highest trust tier, then newest
    timestamp, then longest text. Contradictions are NOT handled here (v1: left for a future
    human conflict-resolution file).
    """
    partitions: dict[tuple[str, str], list[int]] = defaultdict(list)
    for idx, rec in enumerate(records):
        partitions[(_meta_str(rec, "module"), _meta_str(rec, "review_tag"))].append(idx)

    tokens = [frozenset(_TOKEN_RE.findall(_record_text(r).lower())) for r in records]
    parent = list(range(len(records)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for idxs in partitions.values():
        for a_pos, a in enumerate(idxs):
            ta = tokens[a]
            if not ta:
                continue
            for b in idxs[a_pos + 1 :]:
                tb = tokens[b]
                if tb and len(ta & tb) / len(ta | tb) >= threshold:
                    parent[find(b)] = find(a)

    groups: dict[int, list[int]] = defaultdict(list)
    for i in range(len(records)):
        groups[find(i)].append(i)

    def keeper_key(i: int) -> tuple[int, str, int]:
        rec = records[i]
        return (TIER_RANK.get(_meta_str(rec, "trust_tier"), 0), str(rec.get("timestamp") or ""), len(_record_text(rec)))

    clusters: list[dict[str, Any]] = []
    for members in groups.values():
        if len(members) >= 2:
            keep = max(members, key=keeper_key)
            clusters.append({"keep": records[keep], "delete": [records[i] for i in members if i != keep]})
    return clusters


def _paginate(fn: Any, key: str, **kwargs: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    token: str | None = None
    while True:
        resp = fn(**kwargs, maxResults=100, **({"nextToken": token} if token else {}))
        items.extend(resp.get(key) or [])
        token = resp.get("nextToken")
        if not token:
            return items


def _list_all_records(client: Any, memory_id: str, namespace: str) -> list[dict[str, Any]]:
    return _paginate(client.list_memory_records, "memoryRecordSummaries", memoryId=memory_id, namespace=namespace)


def _batch_delete(client: Any, memory_id: str, records: list[dict[str, Any]]) -> None:
    for start in range(0, len(records), 100):
        client.batch_delete_memory_records(memoryId=memory_id, records=records[start : start + 100])


def dedup_memory_records(
    ingestor: AgentCoreReviewIngestor, *, strategies: tuple[str, ...] = ("standards", "preferences"),
    threshold: float = 0.90, apply: bool = False,
) -> dict[str, list[dict[str, Any]]]:
    """Post-ingest dedup sweep: find near-duplicate clusters per namespace; delete extras if `apply`."""
    report: dict[str, list[dict[str, Any]]] = {}
    for strategy in strategies:
        namespace = ingestor._resolve_namespace(strategy)
        clusters = find_duplicate_clusters(ingestor._list_records(strategy), threshold=threshold)
        report[strategy] = clusters
        if apply:
            doomed = [{"memoryRecordId": r["memoryRecordId"], "namespace": namespace} for c in clusters for r in c["delete"]]
            _batch_delete(ingestor._client, ingestor.memory_id, doomed)
    return report
