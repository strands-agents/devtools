"""Stage-2 Strands Decider v2 client (SageMaker Runtime) + ephemeral JumpStart endpoint lifecycle."""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import os
import signal
import threading
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import boto3
from botocore.exceptions import ClientError

from pr_review_extractor.config import DeciderConfig
from pr_review_extractor.models import DeciderAssessment

logger = logging.getLogger(__name__)

MIN_GENERALIZABLE_PROB = 0.50
MIN_PUSHBACK_PROB = 0.50
# Label the scorer puts on automated-reviewer turns; its presence marks a bot-opened thread.
AUTOMATED_TURN_LABEL = "automated reviewer, context only"
# Bumping this re-scores bot threads only (it is part of their cache key).
PUSHBACK_QUESTION_VERSION = "pushback-v1"
MIN_HANDWRITTEN_PROB = 0.45
NOISE_REJECT_CONFIDENCE = 0.55

SUBSTANCE_CRITERIA: list[str] = [
    "no engineering value or PR-specific trivia",
    "minor stylistic nit with little rationale",
    "substantive reusable engineering guidance",
    "authoritative engineering rule, invariant, or critical bug prevention",
]

DECIDER_QUESTIONS: dict[str, dict[str, Any]] = {
    "is_generalizable": {
        "type": "noul",
        "instructions": (
            "Does this PR review comment express durable, generalizable engineering knowledge, coding standards, "
            "architectural rationale, or bug-prevention guidance useful when reviewing FUTURE pull requests "
            "(rather than one-off PR trivia, status updates, or merge chatter)?"
        ),
    },
    "is_handwritten_judgment": {
        "type": "noul",
        "instructions": (
            "Is this feedback genuine hand-written human engineering judgment explaining WHY something matters? "
            "Answer NO (low probability) for boilerplate, rubber-stamp approvals, mechanical suggestions without "
            "rationale, linter output, OR AI-ghostwritten reviews posted under a human account (e.g., disclaimers "
            "like 'prepared/written by an AI agent' or 'on behalf of @user', collapsible <details> agent review "
            "recommendations, structured emoji recommendation/assessment scorecards, or polished LLM PR walkthrough "
            "summaries). Turns labelled '(automated reviewer, context only)' are an AI reviewer's comment shown as "
            "context: judge ONLY the human replies to it, and do not mark the human reply as ghostwritten because "
            "the thread contains an automated comment. Only substantive human PUSHBACK against the automated "
            "comment (explaining why it is wrong or an intentional tradeoff) is valuable."
        ),
    },
    "knowledge_category": {
        "type": "choice",
        "instructions": "Classify the primary kind of review knowledge in this comment.",
        "criteria": {
            "architectural_standard": "hard engineering rule, invariant, API contract, or cross-SDK parity standard",
            "maintainer_preference": "maintainer coding style, testing taste, PR scoping expectation, or intentional anti-nitpick waiver",
            "bug_or_pitfall": "subtle bug, race condition, edge case, security flaw, or regression caught in review",
            "ephemeral_noise": (
                "one-off PR coordination, commit status update, git rebase/merge-main housekeeping, PR description "
                "test-count updates, AI-ghostwritten review summary/scorecard, a human merely acknowledging or "
                "confirming an automated reviewer's comment ('fixed', 'good catch'), scheduling/logistics, or trivial typo"
            ),
        },
    },
    "substance_level": {
        "type": "score",
        "instructions": "Rate the engineering depth and reusability of this review comment.",
        "criteria": SUBSTANCE_CRITERIA,
    },
}
PUSHBACK_QUESTION: dict[str, Any] = {
    "type": "noul",
    "instructions": (
        "This thread starts with an AUTOMATED (AI) reviewer comment, followed by human replies. Does the trusted "
        "human PUSH BACK on the automated comment, explaining why it is wrong, not applicable, or an intentional "
        "tradeoff the team accepts? Answer NO (low probability) when the human accepts, agrees with, confirms, "
        "thanks, or fixes the automated finding (e.g. 'good catch', 'fixed in <sha>', 'confirmed and fixed', "
        "'applied your suggestion', '+1')."
    ),
}


def is_bot_thread_state(state: str) -> bool:
    return f"({AUTOMATED_TURN_LABEL})" in state


def questions_for_state(state: str) -> dict[str, dict[str, Any]]:
    if is_bot_thread_state(state):
        return {**DECIDER_QUESTIONS, "is_pushback": PUSHBACK_QUESTION}
    return DECIDER_QUESTIONS


def format_decider_state(
    *, repo: str, pr_number: int, pr_title: str, author: str, trust_tier: str, review_state: str,
    kind: str, file_path: str | None, diff_hunk: str, body: str,
) -> str:
    parts = [
        f"Repository: {repo}",
        f"PR #{pr_number}: {pr_title}",
        f"Reviewer: @{author} (trust_tier={trust_tier}, review_state={review_state}, kind={kind})",
    ]
    if file_path:
        parts.append(f"File: {file_path}")
    if diff_hunk:
        snippet = diff_hunk.strip()
        if len(snippet) > 900:
            snippet = "...[truncated]\n" + snippet[-900:]
        parts.append(f"Diff Hunk:\n{snippet}")
    parts.append(f"Review Comment:\n{body.strip()}")
    return "\n".join(parts)


def _clamp(x: float) -> float:
    return float(min(1.0, max(0.0, x)))


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float))


def _extract_noul_prob(answer: dict[str, Any]) -> float:
    for key in ("noul", "probability", "yes", "score"):
        if _is_num(answer.get(key)):
            return _clamp(answer[key])
    if isinstance(answer.get("selected"), bool):
        conf = float(answer.get("confidence", 0.5))
        return conf if answer["selected"] else (1.0 - conf)
    return 0.5


def _extract_choice(answer: dict[str, Any], default_opt: str) -> tuple[str, float]:
    selected = str(answer.get("choice") or answer.get("selected") or answer.get("answer") or default_opt)
    raw_probs = answer.get("probabilities") or answer.get("probs") or {}
    probs = {str(k): float(v) for k, v in raw_probs.items() if _is_num(v)}
    if _is_num(answer.get("confidence")):
        return selected, _clamp(answer["confidence"])
    return selected, _clamp(probs[selected]) if selected in probs else 0.75


def _extract_score(answer: dict[str, Any]) -> tuple[float, str]:
    """Normalized [0, 1] score and label from a `score` answer."""
    if not _is_num(answer.get("score")):
        return 0.5, "unknown"
    top = len(SUBSTANCE_CRITERIA) - 1
    val = float(answer["score"])
    # Strands Decider `score` returns either normalized [0, 1] or 0..N-1 index
    if val > 1.0:
        val = val / max(top, 1)
    val = _clamp(val)
    label = answer.get("label") or answer.get("choice") or SUBSTANCE_CRITERIA[min(top, round(val * top))]
    return val, str(label)


def parse_decider_response(raw: dict[str, Any], config: DeciderConfig) -> DeciderAssessment:
    """Parse a Strands Decider v2 System One JSON response into a DeciderAssessment."""
    del config  # thresholds are module constants
    answers = raw.get("answers") or {}
    gen_prob = _extract_noul_prob(answers.get("is_generalizable") or {})
    hw_prob = _extract_noul_prob(answers.get("is_handwritten_judgment") or {})
    category, cat_conf = _extract_choice(answers.get("knowledge_category") or {}, "ephemeral_noise")
    substance_score, sub_level = _extract_score(answers.get("substance_level") or {})
    combined = round(_clamp(0.45 * hw_prob + 0.35 * substance_score + 0.20 * gen_prob), 4)
    pushback = answers.get("is_pushback")
    pushback_prob = _extract_noul_prob(pushback) if isinstance(pushback, dict) else None

    rejection_reason: str | None = None
    if pushback_prob is not None and pushback_prob < MIN_PUSHBACK_PROB:
        rejection_reason = "decider_bot_thread_not_pushback"
    elif category == "ephemeral_noise" and cat_conf >= NOISE_REJECT_CONFIDENCE:
        rejection_reason = "decider_ephemeral_noise"
    elif gen_prob < MIN_GENERALIZABLE_PROB:
        rejection_reason = "decider_not_generalizable"
    elif hw_prob < MIN_HANDWRITTEN_PROB:
        rejection_reason = "decider_not_handwritten"

    latency = raw.get("latency_ms")
    if latency is None and isinstance(raw.get("metadata"), dict):
        latency = raw["metadata"].get("latency_ms")

    return DeciderAssessment(
        keep=rejection_reason is None,
        rejection_reason=rejection_reason,
        generalizable_prob=round(gen_prob, 4),
        handwritten_prob=round(hw_prob, 4),
        substance_score=round(substance_score, 4),
        combined_decider_score=combined,
        knowledge_category=category,
        category_confidence=round(cat_conf, 4),
        substance_level=sub_level,
        pushback_prob=round(pushback_prob, 4) if pushback_prob is not None else None,
        model=str(raw.get("model") or ""),
        latency_ms=float(latency) if _is_num(latency) else None,
    )


class StrandsDeciderClient:
    """Invokes a Strands Decider v2 SageMaker endpoint with an optional on-disk response cache."""

    def __init__(
        self, config: DeciderConfig, endpoint_name: str, *,
        runtime_client: Any | None = None, cache_path: str | Path | None = None,
    ) -> None:
        self.config = config
        self.endpoint_name = endpoint_name
        self._runtime = runtime_client or boto3.client("sagemaker-runtime", region_name=config.region)
        path = cache_path or config.cache_path
        self._cache_path = Path(path) if path else None
        self._lock = threading.Lock()
        self._cache: dict[str, dict[str, Any]] = {}
        if self._cache_path and self._cache_path.exists():
            try:
                data = json.loads(self._cache_path.read_text(encoding="utf-8"))
                self._cache = data if isinstance(data, dict) else {}
            except (OSError, json.JSONDecodeError):
                pass

    def save_cache(self) -> None:
        if not self._cache_path:
            return
        self._cache_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            self._cache_path.write_text(json.dumps(self._cache, indent=2), encoding="utf-8")

    @staticmethod
    def _state_hash(state: str) -> str:
        # Bot threads get an extra question, so their key includes its version (others unchanged)
        raw = f"{state}\n{PUSHBACK_QUESTION_VERSION}" if is_bot_thread_state(state) else state
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]

    def evaluate_state(self, state: str) -> DeciderAssessment:
        key = self._state_hash(state)
        with self._lock:
            raw = self._cache.get(key)
        if raw is None:
            resp = self._runtime.invoke_endpoint(
                EndpointName=self.endpoint_name,
                ContentType="application/json",
                Accept="application/json",
                Body=json.dumps({"state": state, "questions": questions_for_state(state)}).encode("utf-8"),
            )
            body = resp["Body"].read()
            raw = json.loads(body.decode("utf-8") if isinstance(body, bytes) else body)
            with self._lock:
                self._cache[key] = raw
        return parse_decider_response(raw, self.config)

    def evaluate_batch(self, states: dict[str, str]) -> dict[str, DeciderAssessment]:
        """Evaluate {unit_id: state_text} concurrently, checkpointing the cache every 100 results."""
        if not states:
            return {}
        total = len(states)
        results: dict[str, DeciderAssessment] = {}
        with ThreadPoolExecutor(max_workers=max(1, min(self.config.max_concurrency, total))) as pool:
            scored = zip(states, pool.map(self.evaluate_state, states.values()), strict=True)
            for completed, (uid, assessment) in enumerate(scored, start=1):
                results[uid] = assessment
                if completed % 100 == 0:
                    self.save_cache()
                if completed % 250 == 0 or completed == total:
                    print(f"[Decider] Scored {completed}/{total} candidates...", flush=True)
        self.save_cache()
        return results


def _is_validation_error(exc: ClientError) -> bool:
    # SageMaker reports "does not exist" as ValidationException; those are safe to skip
    return exc.response.get("Error", {}).get("Code") == "ValidationException"


def _describe_or_empty(fn: Any, **kwargs: Any) -> dict[str, Any]:
    try:
        return fn(**kwargs)
    except ClientError as exc:
        if not _is_validation_error(exc):
            raise
        return {}


def delete_sagemaker_endpoint_resources(
    endpoint_name: str, region: str, *, sagemaker_client: Any | None = None
) -> dict[str, list[str]]:
    """Delete a SageMaker endpoint, its endpoint config, and underlying model(s)."""
    sm = sagemaker_client or boto3.client("sagemaker", region_name=region)
    deleted: dict[str, list[str]] = {"endpoints": [], "endpoint_configs": [], "models": []}

    # Fall back to naming convention if the endpoint/config wasn't created yet or is already gone
    endpoint = _describe_or_empty(sm.describe_endpoint, EndpointName=endpoint_name)
    config_name = endpoint.get("EndpointConfigName") or endpoint_name
    endpoint_config = _describe_or_empty(sm.describe_endpoint_config, EndpointConfigName=config_name)
    variants = endpoint_config.get("ProductionVariants") or []
    model_names = [str(v["ModelName"]) for v in variants if v.get("ModelName")]

    def _safe_delete(fn: Any, key: str, **kwargs: Any) -> None:
        name = next(iter(kwargs.values()))
        try:
            fn(**kwargs)
            deleted[key].append(str(name))
            logger.info("Deleted SageMaker %s: %s", key[:-1], name)
        except ClientError as exc:
            if "Cannot update in-progress endpoint" in str(exc):
                logger.warning(
                    "SageMaker endpoint %s is still Creating and cannot be deleted yet; run "
                    "`pr-review-extractor decider-cleanup --endpoint %s --region %s` once it finishes.",
                    name, name, region,
                )
            elif not _is_validation_error(exc):
                raise

    _safe_delete(sm.delete_endpoint, "endpoints", EndpointName=endpoint_name)
    _safe_delete(sm.delete_endpoint_config, "endpoint_configs", EndpointConfigName=config_name)
    for mname in dict.fromkeys(model_names or [endpoint_name]):
        _safe_delete(sm.delete_model, "models", ModelName=mname)
    return deleted


def _deploy_ephemeral_jumpstart_endpoint(config: DeciderConfig, endpoint_name: str) -> str:
    """Deploy a temporary Strands Decider v2 JumpStart endpoint using the official SageMaker SDK."""
    os.environ.setdefault("SAGEMAKER_SUPPRESS_V2_WARNING", "1")
    try:
        import sagemaker
        from sagemaker.jumpstart.model import JumpStartModel
    except ImportError as exc:
        raise RuntimeError(
            "Ephemeral JumpStart deployment requires the official `sagemaker` SDK. "
            "Install it with `uv sync --extra sagemaker` (or pass an existing `--decider-endpoint`)."
        ) from exc
    if not config.sagemaker_execution_role_arn:
        raise ValueError("decider.sagemaker_execution_role_arn is required when deploying an ephemeral JumpStart endpoint.")

    model = JumpStartModel(
        model_id=config.jumpstart_model_id,
        model_version=config.jumpstart_model_version,
        role=config.sagemaker_execution_role_arn,
        sagemaker_session=sagemaker.Session(boto_session=boto3.Session(region_name=config.region)),
    )
    logger.info(
        "Deploying ephemeral Strands Decider JumpStart endpoint %s (model=%s, instance=%s)...",
        endpoint_name, config.jumpstart_model_id, config.instance_type,
    )
    model.deploy(
        initial_instance_count=1, instance_type=config.instance_type, endpoint_name=endpoint_name,
        accept_eula=config.accept_eula, wait=True,
    )
    return endpoint_name


@contextmanager
def managed_decider_endpoint(
    config: DeciderConfig, *, sagemaker_client: Any | None = None, deploy_fn: Any | None = None
) -> Iterator[str]:
    """Yield an active SageMaker endpoint name; auto-create & auto-delete when ephemeral=True."""
    if config.endpoint_name:
        yield config.endpoint_name
        return
    if not config.ephemeral:
        raise ValueError("Decider is enabled but neither `decider.endpoint_name` nor `decider.ephemeral=True` is set.")

    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    endpoint_name = f"{config.endpoint_name_prefix}-{stamp}-{uuid.uuid4().hex[:6]}"

    @functools.cache  # run at most once: the signal handler and `finally` may both call it
    def _cleanup() -> None:
        try:
            delete_sagemaker_endpoint_resources(endpoint_name, config.region, sagemaker_client=sagemaker_client)
        except Exception:
            logger.exception(
                "Failed to clean up ephemeral SageMaker endpoint %s! Run "
                "`pr-review-extractor decider-cleanup --endpoint %s`.", endpoint_name, endpoint_name,
            )

    def _handle_signal(signum: int, frame: Any) -> None:
        logger.warning("Received signal %s; cleaning up ephemeral SageMaker endpoint %s...", signum, endpoint_name)
        _cleanup()
        raise KeyboardInterrupt(f"Interrupted by signal {signum}")

    # A paid endpoint must not outlive Ctrl-C/kill; signal handlers can only be set from the main thread
    in_main_thread = threading.current_thread() is threading.main_thread()
    prev_handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    if in_main_thread:
        for sig in prev_handlers:
            signal.signal(sig, _handle_signal)
    try:
        yield (deploy_fn or _deploy_ephemeral_jumpstart_endpoint)(config, endpoint_name)
    finally:
        _cleanup()
        if in_main_thread:
            for sig, handler in prev_handlers.items():
                signal.signal(sig, handler)
