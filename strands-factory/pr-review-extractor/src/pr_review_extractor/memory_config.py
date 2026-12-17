"""Domain-tuned Amazon Bedrock AgentCore Memory configuration for PR review knowledge."""

from __future__ import annotations

from typing import Any

from pr_review_extractor.config import AgentCoreMemoryConfig

# Six orthogonal review areas grounded in CodeRabbit, Qodo, Greptile, and Google Eng-Practices
REVIEW_AREA_VALUES: list[str] = [
    "correctness", "design-api", "security-reliability", "performance", "testing", "maintainability",
]

TRUST_TIER_VALUES: list[str] = ["senior", "high_volume", "team"]

# Orthogonal enforcement/severity axis (Google Blocking vs Nit, Greptile P0-P2 / noise suppression)
ENFORCEMENT_VALUES: list[str] = ["blocking", "advisory", "review_waiver"]

DEFAULT_LANGUAGE_VALUES: list[str] = ["python", "typescript", "rust", "go", "java", "cross-sdk"]


def _semantic_extraction_prompt(domain_context: str, repo_languages: list[str]) -> str:
    langs_str = ", ".join(repo_languages)
    return (
        f"Domain context: {domain_context}\n"
        "You are extracting a compact, high-signal playbook of HARD technical engineering standards, "
        "architectural invariants, API contracts, error-handling rules, concurrency/bug-prevention rules, "
        "and cross-SDK correctness invariants from historical PR reviews.\n"
        "Weighting, temporal & scoping rules:\n"
        "1. Every review is annotated with PR_DATE (YYYY-MM-DD), DETECTED_LANGUAGES, "
        "TRUST_TIER (senior > high_volume > team), AUTHOR_WEIGHT (0.0-1.0), "
        "HANDWRITTEN_SCORE (0.0-1.0), and COMBINED_WEIGHT (0.0-1.0).\n"
        "2. Treat high-weight, hand-written feedback from senior or high_volume reviewers "
        "(COMBINED_WEIGHT >= 0.70) as authoritative repository rules.\n"
        "3. In multi-turn debate threads, extract ONLY the final agreed decision or resolved invariant—"
        "never emit separate contradictory rules for intermediate questions or rejected proposals.\n"
        "4. Generalize one-off PR-local helper/variable names into the underlying architectural pattern "
        "unless the symbol is a stable public SDK API.\n"
        f"5. Language scoping ({langs_str}): tag sdk_language with ONLY the specific language(s) a rule "
        f"applies to; if a rule is language-agnostic or cross-SDK, tag ALL of [{langs_str}].\n"
        "6. Ignore ephemeral PR-specific trivia, git/branch housekeeping (rebasing or merging main, "
        "updating PR description test counts), and leave soft style/process tastes or review waivers "
        "to the preference strategy.\n"
        "7. Turns marked AUTOMATED_REVIEWER_COMMENT (CONTEXT_ONLY=true) are an AI reviewer's comment shown "
        "only so you understand what the trusted human is replying to. NEVER extract a rule from that turn "
        "alone; extract only what the trusted human's pushback establishes.\n"
        "Output format (strict & compact so the top rules fit cleanly in a review prompt):\n"
        "- Emit 1 concise record per distinct rule using: "
        "'[RULE] <clear imperative rule>. When: <trigger/scope>. Why: <concise rationale>.'\n"
        "- Target <= 40 words per record; do not pad with PR narrative or generic software platitudes."
    )


def _semantic_consolidation_prompt() -> str:
    return (
        "Consolidate extracted PR review standards into a tight, non-redundant repository playbook "
        "(aiming for crisp, atomic rules rather than verbose paragraphs).\n"
        "Consolidation & conflict rules:\n"
        "1. Merge ONLY overlapping rules on the SAME narrow topic into one canonical "
        "'[RULE] ... When: ... Why: ...' entry; NEVER lump multiple unrelated rules into a broad "
        "umbrella/grab-bag record. Preserve important exceptions and generalize one-off PR helper names.\n"
        "2. Prune narrow, low-weight one-offs that do not generalize across PRs.\n"
        "3. Conflict & superseding tie-breaker: on contradiction, REPLACE/SUPERSEDE the losing rule "
        "instead of keeping both. Newer PR_DATE supersedes older decisions when repo conventions evolve, "
        "EXCEPT an older senior-tier rule is only superseded by a newer senior/high_volume decision or "
        "an explicit post-dated PR fix that directly reverses it."
    )


def _preference_extraction_prompt(domain_context: str, repo_languages: list[str]) -> str:
    langs_str = ", ".join(repo_languages)
    return (
        f"Domain context: {domain_context}\n"
        "Extract ONLY TWO narrow kinds of maintainer signals from USER (trusted reviewer) messages, "
        "and DO NOT extract anything that is a technical standard, API/type contract, bug/concurrency/hook "
        "invariant, security rule, or cross-SDK behavioral parity rule (those belong exclusively in "
        "`pr_review_standards`—skip them completely here even if phrased as 'I prefer' or 'we should'):\n"
        "A) Reviewer waivers / anti-nitpick exceptions ('[WAIVER]', enforcement='review_waiver'): "
        "ONLY things maintainers explicitly tell REVIEWERS to leave alone, waive, or accept as an "
        "intentional tradeoff (e.g. 'don't over-abstract this', 'intentional duplication', 'don't block on X'). "
        "IMPORTANT: Do NOT tag coding prohibitions like 'Do not use X in tests' as a waiver—those are "
        "blocking/advisory rules, NOT review waivers.\n"
        "B) Soft style & PR-workflow preferences ('[PREFER]', enforcement='advisory'): purely ergonomic "
        "naming tastes, PR scoping/title/description habits, docstring/comment style, and test-organization "
        "preferences that are NOT hard technical or API invariants. If a review only discusses technical "
        "correctness, API design, or cross-SDK parity, extract ZERO preferences from it.\n"
        "Weighting, temporal & format rules:\n"
        "1. Prioritize hand-written prose (high HANDWRITTEN_SCORE) from senior and high_volume reviewers.\n"
        "2. In multi-turn debates, capture only the final resolved maintainer stance—not opening questions.\n"
        f"3. Language scoping ({langs_str}): tag sdk_language with ONLY the specific language(s) it applies "
        f"to, or ALL of [{langs_str}] if language-agnostic/cross-SDK.\n"
        "4. Keep each record compact (<= 40 words): "
        "'[PREFER] <preference>. Context: <when>. Why: <reason>.' OR "
        "'[WAIVER] <what reviewers should NOT flag>. Context: <when>. Why: <intentional tradeoff>.'\n"
        "5. Never extract generic truisms ('write clean code') or git/branch housekeeping "
        "(rebasing onto main, updating PR description test counts).\n"
        "6. Turns marked AUTOMATED_REVIEWER_COMMENT (CONTEXT_ONLY=true) are an AI reviewer's comment shown "
        "only for context. When a trusted human rejects that comment as intentional or acceptable, record "
        "a '[WAIVER]' in the human's terms; never extract a preference from the automated turn itself."
    )


def _preference_consolidation_prompt() -> str:
    return (
        "Consolidate maintainer preferences and reviewer waivers into a crisp, atomic, prompt-ready set.\n"
        "1. Merge ONLY true duplicates of the SAME narrow topic into one '[PREFER]' or '[WAIVER]' entry "
        "(<= 40 words). NEVER combine multiple unrelated preferences or cross-SDK rules into a single "
        "broad umbrella/grab-bag record (e.g., do not bundle metering, hooks, streaming, and interrupts together).\n"
        "2. Elevate patterns reinforced across multiple PRs or stated by senior engineers.\n"
        "3. Conflict & superseding tie-breaker (identical to technical standards): on contradiction, "
        "REPLACE/SUPERSEDE the losing stance instead of keeping both. Newer PR_DATE supersedes older "
        "stances, EXCEPT an older senior-tier stance is only superseded by a newer senior/high_volume "
        "decision or an explicit post-dated PR fix that directly reverses it. Always preserve valid "
        "'[WAIVER]' entries so downstream review judges suppress false-positive nits."
    )


def build_indexed_keys() -> list[dict[str, str]]:
    """Return typed metadata keys indexed on the AgentCore Memory resource for filtered retrieval."""
    # Max 10 indexed keys per memory and they can never be removed; keep spare slots.
    # `repo` is omitted (the namespace already isolates by repo) and weight floats are not stored
    # on records at all (they gate admission at ingestion and are never filtered on).
    strings = ("review_tag", "module", "trust_tier", "enforcement")
    return [{"key": k, "type": "STRING"} for k in strings] + [
        {"key": k, "type": "STRINGLIST"} for k in ("review_area", "sdk_language")
    ]


def _llm_inferred(key: str, type_: str, definition: str, instruction: str, validation: dict) -> dict[str, Any]:
    return {
        "key": key,
        "type": type_,
        "extractionType": "LLM_INFERRED",
        "extractionConfig": {
            "llmExtractionConfig": {
                "definition": definition,
                "llmExtractionInstruction": instruction,
                "validation": validation,
            }
        },
    }


def build_memory_record_schema(repo_languages: list[str] | None = None) -> dict[str, Any]:
    """Return metadataSchema so AgentCore propagates/infers trust, weight, and language attributes."""
    allowed_langs = list(dict.fromkeys((repo_languages or DEFAULT_LANGUAGE_VALUES)[:10]))
    langs_str = ", ".join(allowed_langs)
    return {
        "metadataSchema": [
            # STRICTLY_CONSISTENT (max 3/strategy): copied exactly from event metadata, and records
            # with different values never merge during consolidation.
            {"key": "review_tag", "type": "STRING", "extractionType": "STRICTLY_CONSISTENT"},
            {"key": "module", "type": "STRING", "extractionType": "STRICTLY_CONSISTENT"},
            _llm_inferred(
                "trust_tier", "STRING",
                "Highest trust tier of the maintainer(s) backing this memory record.",
                "Select the highest TRUST_TIER explicitly cited in the source review feedback.",
                {"stringValidation": {"allowedValues": TRUST_TIER_VALUES}},
            ),
            _llm_inferred(
                "enforcement", "STRING",
                (
                    "Enforcement severity: 'blocking' for hard standards/invariants to enforce, "
                    "'advisory' for positive maintainer style/process preferences, or "
                    "'review_waiver' ONLY for explicit waivers telling reviewers not to flag something."
                ),
                (
                    "Classify as 'blocking' for '[RULE]' standards, 'advisory' for '[PREFER]' "
                    "preferences, or 'review_waiver' ONLY for '[WAIVER]' exceptions telling "
                    "reviewers what NOT to nitpick. Coding rules that say 'Do not use X' are "
                    "'blocking' or 'advisory', NOT 'review_waiver'."
                ),
                {"stringValidation": {"allowedValues": ENFORCEMENT_VALUES}},
            ),
            _llm_inferred(
                "review_area", "STRINGLIST",
                "Engineering review domains applicable to this memory record.",
                "Assign 1 to 3 relevant review areas from the allowed values.",
                {"stringListValidation": {"allowedValues": REVIEW_AREA_VALUES, "maxItems": 3}},
            ),
            _llm_inferred(
                "sdk_language", "STRINGLIST",
                "Programming language(s)/SDK(s) this memory record applies to.",
                (
                    "If this rule/preference is specific to one language (e.g., Python asyncio, "
                    "Rust tokio, TypeScript types), list ONLY that language. If it is general, "
                    f"language-agnostic, or cross-SDK, list ALL of [{langs_str}] so single-language "
                    "queries include it."
                ),
                {
                    "stringListValidation": {
                        "allowedValues": allowed_langs,
                        "maxItems": min(len(allowed_langs), 5),
                    }
                },
            ),
            # Approximate provenance (LLM-inferred, NOT indexed): AWS warns LLM extraction is not
            # exact, and consolidation re-extracts metadata from merged content. Max 5 items.
            _llm_inferred(
                "source_prs", "STRINGLIST",
                "Pull request numbers whose review feedback supports this memory record.",
                (
                    "List the PR numbers (digits only, e.g. '6995') from the PR=#N fields of the "
                    "REVIEW_METADATA headers that support this record, highest-authority first; "
                    "when consolidating, keep the union up to 5."
                ),
                {"stringListValidation": {"maxItems": 5}},
            ),
        ]
    }


def build_memory_strategies(cfg: AgentCoreMemoryConfig) -> list[dict[str, Any]]:
    """Construct domain-tuned memoryStrategies for CreateMemory.

    `custom` mode wraps each strategy in customMemoryStrategy with prompt overrides; any other
    mode uses the built-in strategy types (which require no memoryExecutionRoleArn).
    """
    prefix = cfg.namespace_prefix.rstrip("/")
    custom = cfg.strategy_mode == "custom"
    record_schema = build_memory_record_schema(cfg.repo_languages) if cfg.enable_metadata_schema else None
    specs: list[tuple[str, str, str, str, str, str, str, str]] = []
    if cfg.enable_semantic_strategy:
        specs.append((
            "pr_review_standards",
            "standards",
            "semanticMemoryStrategy",
            "semanticOverride",
            "Extracts and consolidates authoritative codebase standards, architectural invariants, "
            "and API rules weighted by maintainer trust and hand-written rationale.",
            "Codebase standards and technical invariants from PR reviews.",
            _semantic_extraction_prompt(cfg.domain_context, cfg.repo_languages),
            _semantic_consolidation_prompt(),
        ))
    if cfg.enable_preference_strategy:
        specs.append((
            "maintainer_preferences",
            "preferences",
            "userPreferenceMemoryStrategy",
            "userPreferenceOverride",
            "Captures recurring top-maintainer code style, API design, testing, and PR scoping "
            "preferences plus explicit reviewer waivers from hand-written review feedback.",
            "Maintainer coding and review preferences from PR reviews.",
            _preference_extraction_prompt(cfg.domain_context, cfg.repo_languages),
            _preference_consolidation_prompt(),
        ))
    if not specs:
        raise ValueError("At least one memory strategy must be enabled.")

    strategies: list[dict[str, Any]] = []
    for name, ns, builtin_type, override, custom_desc, builtin_desc, extraction, consolidation in specs:
        strat: dict[str, Any] = {
            "name": name,
            "description": custom_desc if custom else builtin_desc,
            "namespaceTemplates": [f"{prefix}/{{actorId}}/{ns}/"],
        }
        if custom:
            strat["configuration"] = {
                override: {
                    "extraction": {"appendToPrompt": extraction, "modelId": cfg.extraction_model_id},
                    "consolidation": {"appendToPrompt": consolidation, "modelId": cfg.consolidation_model_id},
                }
            }
        if record_schema:
            strat["memoryRecordSchema"] = record_schema
        if cfg.record_expiry_days is not None:
            # recordExpirySpecification is a tagged union: set only recordExpiryDurationDays
            strat["recordExpirySpecification"] = {"recordExpiryDurationDays": cfg.record_expiry_days}
        strategies.append({"customMemoryStrategy" if custom else builtin_type: strat})
    return strategies


def build_create_memory_payload(cfg: AgentCoreMemoryConfig) -> dict[str, Any]:
    """Build the complete boto3 `bedrock-agentcore-control.create_memory` request dict."""
    if cfg.strategy_mode == "custom" and not cfg.memory_execution_role_arn:
        raise ValueError(
            "memory.memory_execution_role_arn is required when memory.strategy_mode == 'custom'. "
            "Either configure an IAM role ARN (run `pr-review-extractor iam-policy` for the template) "
            "or set memory.strategy_mode='builtin'."
        )
    payload: dict[str, Any] = {
        "name": cfg.memory_name,
        "description": cfg.description,
        "eventExpiryDuration": cfg.event_expiry_duration_days,
        "memoryStrategies": build_memory_strategies(cfg),
    }
    if cfg.memory_execution_role_arn:
        payload["memoryExecutionRoleArn"] = cfg.memory_execution_role_arn
    if cfg.encryption_key_arn:
        payload["encryptionKeyArn"] = cfg.encryption_key_arn
    if cfg.enable_metadata_schema:
        payload["indexedKeys"] = build_indexed_keys()
    if cfg.tags:
        payload["tags"] = dict(cfg.tags)
    return payload


def build_memory_spec(cfg: AgentCoreMemoryConfig) -> dict[str, Any]:
    """The memory's shape (strategies, metadata schema, indexed keys) for an infrastructure stack.

    The CreateMemory fields that depend only on this config: the stack supplies the name, tags and
    execution role. Written to ``configs/<repo>.memory.json`` by ``memory-spec`` and read by the
    Strandly CDK app, so the prompts and schema stay defined here only.
    """
    spec: dict[str, Any] = {
        "description": cfg.description,
        "eventExpiryDuration": cfg.event_expiry_duration_days,
        "memoryStrategies": build_memory_strategies(cfg),
    }
    if cfg.enable_metadata_schema:
        spec["indexedKeys"] = build_indexed_keys()
    return spec


def build_execution_role_policies(cfg: AgentCoreMemoryConfig, account_id: str = "<AWS_ACCOUNT_ID>") -> dict[str, Any]:
    """Return minimal IAM Trust Policy and Permissions Policy for customMemoryStrategy."""
    model_resources: set[str] = set()
    for mid in {cfg.extraction_model_id, cfg.consolidation_model_id}:
        # Support both cross-region inference profiles (us.*) and foundation model IDs
        if mid.startswith(("us.", "eu.", "ap.", "global.")):
            model_resources.add(f"arn:aws:bedrock:*:{account_id}:inference-profile/{mid}")
            model_resources.add(f"arn:aws:bedrock:*::foundation-model/{mid.split('.', 1)[1]}")
        else:
            model_resources.add(f"arn:aws:bedrock:{cfg.region}::foundation-model/{mid}")
    return {
        "trust_policy": {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Principal": {"Service": "bedrock-agentcore.amazonaws.com"},
                    "Action": "sts:AssumeRole",
                    "Condition": {
                        "StringEquals": {"aws:SourceAccount": account_id},
                        "ArnLike": {"aws:SourceArn": f"arn:aws:bedrock-agentcore:{cfg.region}:{account_id}:*"},
                    },
                }
            ],
        },
        "permissions_policy": {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Sid": "AllowBedrockModelInvocationForMemoryStrategies",
                    "Effect": "Allow",
                    "Action": ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"],
                    "Resource": sorted(model_resources),
                }
            ],
        },
    }
