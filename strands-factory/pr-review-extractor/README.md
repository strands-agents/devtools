# pr-review-extractor

Turns past PR reviews by trusted maintainers into an **AgentCore Memory** of review rules, so a review agent can pull the ones relevant to a new PR with plain filtered retrieval.

```mermaid
flowchart LR
    A["GitHub PR history"] --> B["Trust + Stage 1 filters"]
    B --> C["Strands Decider v2<br/>(SageMaker)"]
    C --> D["Admission gate"]
    D --> E["Events: PR × module,<br/>oldest first, in waves"]
    E --> F[("AgentCore Memory<br/>standards · preferences")]
    F --> G["Review agent<br/>filtered retrieval"]
```

1. **Trust + Stage 1:** keep trusted humans (senior / high-volume / team); drop bots, LGTMs, commands and AI-ghostwritten text. In bot-opened threads the bot comment is context only.
2. **Strands Decider:** scores each thread and keeps durable, hand-written engineering judgment (in bot threads, only human pushback).
3. **Admission gate:** per-tier quality bar, boosted when the comment led to a code change.
4. **Events:** one per PR × module, sent oldest first in waves of 50 so AgentCore consolidation can merge duplicates across PRs.

## What's in memory

One memory holds every repository's rules, each repository under its own namespaces; AgentCore consolidates within a namespace, so repositories never merge. Shared settings live in `configs/memory.yaml`; each repository's config (`configs/<repo>.yaml`) points at it and carries its own `ingestion.domain_context`, sent with every event.

| Namespace | Holds |
| :--- | :--- |
| `/review-knowledge/repo:<owner>/<repo>/standards/` | `[RULE]` invariants, API contracts, bug pitfalls |
| `/review-knowledge/repo:<owner>/<repo>/preferences/` | `[PREFER]` style/process tastes, `[WAIVER]` things not to flag |

`<owner>/<repo>` is lowercase.

Filter keys: `module` (absent = general rule), `review_tag` (e.g. `api-bar-raiser`), `sdk_language`, `enforcement`, `trust_tier`, `review_area`.

## Querying from a review agent

Strandly's agent queries it through `search_memory`, as its review-rule stores (the code-review skill says when).

Per touched module, query `standards` with `module = <m>`; once more with `module NOT_EXISTS` for general rules; add `review_tag = api-bar-raiser` for API changes; check drafts against `preferences` with `enforcement = review_waiver`. Take the top 5 per query with **no `min_score` floor** (scores barely separate useful from noise).

## Usage

```bash
uv sync --extra dev --extra sagemaker
C=configs/harness-sdk.yaml

uv run pr-review-extractor scrape -c $C                      # GITHUB_TOKEN or `gh auth token`; needs read:org for trust.senior_team
#   window on merge/close time: --since/--until (ISO date or 36h / 7d / 2w back from now; default: all history)
uv run pr-review-extractor score  -c $C --decider-endpoint <ENDPOINT>   # or --ephemeral-decider --sagemaker-role-arn <ARN>
# Strandly creates the memory (context with_pr_review_memory: true; Backend stack output PrReviewMemoryId).
# A new repository needs only a configs/<repo>.yaml with `memory: memory.yaml`; no deploy.
# After changing configs/memory.yaml or the prompts, regenerate the spec the stack reads:
uv run pr-review-extractor memory-spec -c configs/memory.yaml -o configs/memory.json
#   ...or, outside Strandly: setup-memory -c $C (role: memory_execution_role_arn in memory.yaml; --dry-run to preview)
#   ...or add the strategies to an existing memory: --attach-to <MEMORY_ID>
uv run pr-review-extractor ingest -c $C --memory-id <MEMORY_ID>
#   rebuild in place (same memory ID; deletes only this repo's records + events): --replace
uv run pr-review-extractor dedup  -c $C --memory-id <MEMORY_ID> --apply
uv run pr-review-extractor query "cancellation in tool callbacks" -c $C --memory-id <MEMORY_ID> \
  --path strands-ts/src/tools/tool-caller.ts
```

Incremental: `run` does scrape → score → ingest in one go over a half-open window `[since, until)`, e.g. `run -c $C --since 2026-12-01 --until 2026-12-08`. Keep windows from overlapping: a re-sent event reuses its `clientToken`, but AgentCore documents no retention for that deduplication. Each step's snapshot still lands in the cache dir, so `score` / `ingest` can resume a failed run. Hosts call the same thing as a library: `pr_review_extractor.pipeline.run(cfg, ...)`.

Trust tiers read only window-independent signals, so a 7-day scrape tiers people exactly as a full-history one does. Seniors are `trust.senior_team` / `trust.senior_engineers`. Team members are GitHub's OWNER / MEMBER / COLLABORATOR, or `trust.team_engineers`; all-time commits then decide high-volume (≥ 40) or team (≥ 3). CODEOWNERS does not affect tiers. Scheduled runs are the `pr-review-refresh` [workflow](../workflows/README.md): daily, each covering `[end of the last successful window, now)`. It takes the team and seniors from the people directory (enabled rows with a GitHub login; rows flagged `senior_plus`), because the config secret's token is an outside collaborator's: GitHub shows it no teams or collaborator list, and private org members as CONTRIBUTOR.

Also: `iam-policy` (execution-role template), `decider-cleanup` (delete a leftover endpoint). Tests: `uv run pytest && uv run ruff check .`
