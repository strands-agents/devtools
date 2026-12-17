"""Typer + Rich CLI for pr-review-extractor."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Column, Table

from pr_review_extractor.config import ExtractorConfig, load_config, load_memory_config
from pr_review_extractor.decider import (
    StrandsDeciderClient,
    delete_sagemaker_endpoint_resources,
    managed_decider_endpoint,
)
from pr_review_extractor.ingestor import (
    AgentCoreReviewIngestor,
    dedup_memory_records,
    module_for_path,
    prepare_memory_events,
)
from pr_review_extractor.memory_config import (
    build_create_memory_payload,
    build_execution_role_policies,
    build_memory_spec,
)
from pr_review_extractor.models import ScoringReport
from pr_review_extractor.provisioner import AgentCoreMemoryProvisioner
from pr_review_extractor.scraper import (
    GitHubHistoricalScraper,
    default_cache_path,
    load_scraped_repo,
    save_scraped_repo,
)
from pr_review_extractor.weighting import score_repository_reviews

HELP = "Extract weighted historical PR review knowledge from trusted maintainers into Bedrock AgentCore Memory."
app = typer.Typer(name="pr-review-extractor", help=HELP, no_args_is_help=True)
console = Console()

ConfigOpt = Annotated[Path, typer.Option("--config", "-c", help="Path to YAML config file.")]
MemoryIdOpt = Annotated[str, typer.Option("--memory-id", help="AgentCore Memory ID.")]
ModuleOpt = Annotated[str | None, typer.Option("--module", help="Filter deterministic module (e.g. models).")]
PathOpt = Annotated[str | None, typer.Option("--path", help="Derive --module from a changed file path.")]
GeneralOpt = Annotated[bool, typer.Option("--general", help="Only general rules (records with no module).")]
TrustTierOpt = Annotated[str | None, typer.Option("--trust-tier", help="Filter trust_tier (senior | high_volume | team).")]
EnforcementOpt = Annotated[str | None, typer.Option("--enforcement", help="blocking | advisory | review_waiver")]
LanguageOpt = Annotated[str | None, typer.Option("--language", help="Filter sdk_language (e.g. python, typescript, rust).")]
ReviewTagOpt = Annotated[str | None, typer.Option("--review-tag", help="Filter deterministic review_tag (e.g. api-bar-raiser).")]


def _cache_file(cfg: ExtractorConfig, kind: str) -> Path:
    return Path(cfg.scrape.cache_dir) / f"{cfg.repo.replace('/', '__')}.{kind}.json"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _resolve_module(cfg: ExtractorConfig, module: str | None, path: str | None) -> str | None:
    if path is None:
        return module
    if (derived := module_for_path(path, cfg.ingestion.module_path_roots)) is None:
        raise typer.BadParameter(f"{path!r} maps to no module (general rule); use --general instead.")
    return derived


def _print_scoring_summary(report: ScoringReport, top_n: int = 12) -> None:
    console.print(
        f"\n[bold]Repository:[/bold] {report.repo} | [bold]PRs scanned:[/bold] {report.total_prs_scanned} | "
        f"[bold]Candidates:[/bold] {report.total_candidate_units} | "
        f"[bold green]Kept weighted units:[/bold green] {report.kept_units_count}"
    )
    if report.dropped_reasons:
        drop_parts = ", ".join(f"{k}={v}" for k, v in sorted(report.dropped_reasons.items()))
        console.print(f"[dim]Dropped breakdown: {drop_parts}[/dim]")
    trust_table = Table(
        Column("Login", style="cyan"), Column("Tier", style="magenta"), Column("Weight", justify="right", style="green"),
        "Assoc", Column("CODEOWNER", justify="center"), *(Column(h, justify="right") for h in ("Merges", "Commits", "Reviews")),
        title="Trusted Contributors (Author Weights)",
    )
    for p in report.trusted_contributors[:20]:
        trust_table.add_row(
            p.login, p.tier, f"{p.author_weight:.2f}", p.best_association, "yes" if p.in_codeowners else "-",
            str(p.stats.merged_prs_count), str(p.stats.commit_count), str(p.stats.reviews_given),
        )
    console.print(trust_table)
    units_table = Table(
        Column("PR", justify="right", style="cyan"), "Author", Column("Tier", style="magenta"), Column("AuthW", justify="right"),
        Column("HW", justify="right"), Column("Final", justify="right", style="bold green"), "Kind", "Excerpt",
        title=f"Top {min(top_n, len(report.scored_units))} Weighted Review Units",
    )
    for u in report.scored_units[:top_n]:
        excerpt = " ".join(u.primary_body.split())[:72] + ("..." if len(u.primary_body) > 72 else "")
        units_table.add_row(
            f"#{u.pr_number}", u.primary_author, u.trust_tier, f"{u.author_weight:.2f}",
            f"{u.handwritten_score:.2f}", f"{u.combined_weight:.2f}", u.kind, excerpt,
        )
    console.print(units_table)


@app.command("iam-policy")
def iam_policy_cmd(
    config: ConfigOpt,
    account_id: Annotated[str, typer.Option("--account-id", help="AWS account ID.")] = "<AWS_ACCOUNT_ID>",
) -> None:
    """Print minimal IAM trust & permissions policies for custom AgentCore Memory strategies."""
    policies = build_execution_role_policies(load_config(config).memory, account_id=account_id)
    console.print_json(json.dumps(policies, indent=2))


@app.command("memory-spec")
def memory_spec_cmd(
    memory_config: Annotated[Path, typer.Option("--config", "-c", help="Shared memory YAML (configs/memory.yaml).")],
    out: Annotated[Path | None, typer.Option("--out", "-o", help="Write the spec here instead of printing it.")] = None,
) -> None:
    """Write the memory's strategies, schema and indexed keys for a CDK stack to create it from."""
    text = json.dumps(build_memory_spec(load_memory_config(memory_config)), indent=2) + "\n"
    if out is None:
        console.print_json(text)
        return
    _write(out, text)
    console.print(f"[bold]Wrote memory spec:[/bold] {out}")


@app.command("setup-memory")
def setup_memory_cmd(
    config: ConfigOpt,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Print CreateMemory payload without calling AWS.")] = False,
    wait: Annotated[bool, typer.Option("--wait/--no-wait", help="Wait for memory resource to become ACTIVE.")] = True,
    name: Annotated[str | None, typer.Option("--name", help="Override memory.memory_name (e.g. a fresh rebuild).")] = None,
    attach_to: Annotated[str | None, typer.Option("--attach-to", help="Add our strategies to this existing memory ID instead of creating a memory.")] = None,
) -> None:
    """Provision (or preview) the domain-configured Bedrock AgentCore Memory resource."""
    mem_cfg = load_config(config).memory.model_copy(update={"memory_name": name} if name else {})
    if attach_to:
        provisioner = AgentCoreMemoryProvisioner(mem_cfg)
        if dry_run:
            console.print("[bold yellow]DRY RUN: UpdateMemory payload[/bold yellow]")
            console.print_json(json.dumps(provisioner.build_attach_payload(attach_to), indent=2))
            return
        mem = provisioner.attach_to_existing(attach_to, wait=wait)
        names = ", ".join(s.get("name", "?") for s in mem.get("strategies") or [])
        console.print(f"[bold green]Strategies attached:[/bold green] id={mem.get('id')} status={mem.get('status')} strategies=[{names}]")
        console.print(f"Ingest with: --memory-id {attach_to}")
        return
    if dry_run:
        # Allow dry-run preview even if role_arn is still a placeholder
        if mem_cfg.strategy_mode == "custom" and not mem_cfg.memory_execution_role_arn:
            placeholder = "arn:aws:iam::<AWS_ACCOUNT_ID>:role/BedrockAgentCoreMemoryExecutionRole"
            mem_cfg = mem_cfg.model_copy(update={"memory_execution_role_arn": placeholder})
        console.print("[bold yellow]DRY RUN: CreateMemory payload[/bold yellow]")
        console.print_json(json.dumps(build_create_memory_payload(mem_cfg), indent=2))
        return
    mem = AgentCoreMemoryProvisioner(mem_cfg).ensure_memory(wait=wait, reuse_existing=True)
    console.print(f"[bold green]AgentCore Memory ready:[/bold green] name={mem.get('name')} id={mem.get('id')} status={mem.get('status')}")
    console.print(f"ARN: {mem.get('arn')}")


@app.command("scrape")
def scrape_cmd(
    config: ConfigOpt,
    output: Annotated[Path | None, typer.Option("--output", "-o", help="Output JSON cache path.")] = None,
    github_token: Annotated[str | None, typer.Option("--github-token", envvar="GITHUB_TOKEN", help="GitHub API token.")] = None,
) -> None:
    """Scrape historical PRs, review threads, CODEOWNERS, and contributor stats from GitHub."""
    cfg = load_config(config)
    console.print(f"Scraping historical PRs from [bold]{cfg.repo}[/bold] (max_prs={cfg.scrape.max_prs or 'all'})...")
    with GitHubHistoricalScraper(cfg, token=github_token) as scraper:
        scraped = scraper.scrape()
    saved = save_scraped_repo(scraped, output or default_cache_path(cfg))
    counts = f"PRs={len(scraped.pull_requests)}, CODEOWNERS rules={len(scraped.codeowners_rules)}, contributors={len(scraped.contributor_commits)}"
    console.print(f"[bold green]Saved snapshot:[/bold green] {saved} ({counts})")


@app.command("score")
def score_cmd(
    config: ConfigOpt,
    input_path: Annotated[Path | None, typer.Option("--input", "-i", help="Scraped JSON snapshot path.")] = None,
    output: Annotated[Path | None, typer.Option("--output", "-o", help="Scored report JSON output path.")] = None,
    use_decider: Annotated[bool | None, typer.Option("--decider/--no-decider", help="Enable or disable Stage-2 classifier.")] = None,
    decider_region: Annotated[str | None, typer.Option("--decider-region", help="Override AWS region for Stage-2 decider (e.g. us-west-2 for SageMaker).")] = None,
    decider_endpoint: Annotated[str | None, typer.Option("--decider-endpoint", help="Existing Strands Decider SageMaker endpoint name.")] = None,
    ephemeral_decider: Annotated[bool | None, typer.Option("--ephemeral-decider/--no-ephemeral-decider", help="Auto-deploy and delete a temporary JumpStart Decider endpoint for this run.")] = None,
    sagemaker_role_arn: Annotated[str | None, typer.Option("--sagemaker-role-arn", help="SageMaker execution role ARN for ephemeral JumpStart deployment.")] = None,
    top: Annotated[int, typer.Option("--top", help="Number of top weighted units to display.")] = 12,
) -> None:
    """Run contributor trust scoring and hand-written feedback weighting on a scraped snapshot."""
    cfg = load_config(config)
    overrides = {"enabled": use_decider, "region": decider_region, "endpoint_name": decider_endpoint,
                 "ephemeral": ephemeral_decider, "sagemaker_execution_role_arn": sagemaker_role_arn}
    updates = {k: v for k, v in overrides.items() if v is not None}
    if decider_endpoint is not None or ephemeral_decider:  # either implies the decider is on
        updates["enabled"] = True
    cfg = cfg.model_copy(update={"decider": cfg.decider.model_copy(update=updates)})
    dcfg = cfg.decider
    scraped = load_scraped_repo(input_path or default_cache_path(cfg))
    if not dcfg.enabled:
        report = score_repository_reviews(scraped, cfg)
    else:
        if dcfg.ephemeral and not dcfg.endpoint_name:
            console.print(f"[bold cyan]Deploying ephemeral Strands Decider v2 endpoint[/bold cyan] (model={dcfg.jumpstart_model_id}, "
                          f"instance={dcfg.instance_type}) — will auto-delete on exit...")
        with managed_decider_endpoint(dcfg) as endpoint_name:
            console.print(f"Scoring candidates with Strands Decider endpoint [bold]{endpoint_name}[/bold]...")
            cache_path = dcfg.cache_path or str(_cache_file(cfg, "decider_cache.sagemaker"))
            client = StrandsDeciderClient(dcfg, endpoint_name, cache_path=cache_path)
            report = score_repository_reviews(scraped, cfg, decider_client=client)
    out_path = output or _cache_file(cfg, "scored")
    _write(out_path, report.model_dump_json(indent=2))
    _print_scoring_summary(report, top_n=top)
    console.print(f"\n[bold green]Saved scoring report:[/bold green] {out_path}")


@app.command("decider-cleanup")
def decider_cleanup_cmd(
    endpoint: Annotated[str, typer.Option("--endpoint", help="SageMaker endpoint name to delete.")],
    region: Annotated[str, typer.Option("--region", help="AWS region.")] = "us-east-1",
) -> None:
    """Safety cleanup: delete a Strands Decider SageMaker endpoint, its config, and model."""
    console.print_json(json.dumps(delete_sagemaker_endpoint_resources(endpoint, region), indent=2))


@app.command("ingest")
def ingest_cmd(
    config: ConfigOpt,
    input_path: Annotated[Path | None, typer.Option("--input", "-i", help="Scored report JSON path.")] = None,
    memory_id: Annotated[str | None, typer.Option("--memory-id", help="Target AgentCore Memory ID.")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Prepare & export events without calling AWS.")] = False,
    export_events: Annotated[Path | None, typer.Option("--export-events", help="Save prepared CreateEvent payloads to JSON.")] = None,
    replace: Annotated[bool, typer.Option("--replace", help="Rebuild in place: delete this repo's records and events in the memory, then re-ingest (memory ID unchanged).")] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Skip the --replace confirmation.")] = False,
) -> None:
    """Ingest weighted historical PR review sessions into Bedrock AgentCore Memory."""
    cfg = load_config(config)
    src = input_path or _cache_file(cfg, "scored")
    events = prepare_memory_events(ScoringReport.model_validate_json(src.read_text(encoding="utf-8")), cfg)
    actor = cfg.resolved_actor_id()
    if export_events or dry_run:
        export_path = export_events or _cache_file(cfg, "events")
        _write(export_path, json.dumps([e.model_dump(mode="json") for e in events], indent=2))
        console.print(f"[bold]Exported {len(events)} prepared AgentCore events to:[/bold] {export_path}")
    if dry_run:
        console.print(f"[bold yellow]DRY RUN:[/bold yellow] Prepared {len(events)} PR review event(s) for actorId={actor!r}.")
        return
    if not memory_id:
        existing = AgentCoreMemoryProvisioner(cfg.memory).find_existing_by_name(cfg.memory.memory_name)
        if not existing:
            raise typer.BadParameter(f"No existing AgentCore Memory named {cfg.memory.memory_name!r}. Run `setup-memory` first or pass `--memory-id`.")
        memory_id = str(existing["id"])
    if replace and not yes:
        typer.confirm(f"Delete all records and events for actorId={actor} in {memory_id} and re-ingest?", abort=True)
    # A fresh salt on --replace gives new event tokens, so re-sent events are not deduplicated away.
    salt = datetime.now(UTC).strftime("%Y%m%dT%H%M%S") if replace else ""
    ingestor = AgentCoreReviewIngestor(cfg, memory_id=memory_id, token_salt=salt)
    if replace:
        purged = ingestor.purge_own_data()
        console.print(f"Purged {purged['records']} record(s) and {purged['events']} event(s) for actorId={actor}.")
    results = ingestor.ingest_events(events, dry_run=False)
    console.print(f"[bold green]Ingested {len(results)} historical PR review event(s)[/bold green] into memoryId={memory_id} (actorId={actor}).")


@app.command("playbook")
def playbook_cmd(
    config: ConfigOpt,
    memory_id: MemoryIdOpt,
    strategy: Annotated[str, typer.Option("--strategy", help="all | standards | preferences")] = "all",
    module: ModuleOpt = None,
    path: PathOpt = None,
    general: GeneralOpt = False,
    trust_tier: TrustTierOpt = None,
    enforcement: EnforcementOpt = None,
    language: LanguageOpt = None,
    review_tag: ReviewTagOpt = None,
    max_records: Annotated[int, typer.Option("--max-records", help="Top N records ranked by trust tier, then recency.")] = 30,
) -> None:
    """List records via list_memory_records (e.g. --general to draft REVIEW_GUIDELINES.md)."""
    cfg = load_config(config)
    records = AgentCoreReviewIngestor(cfg, memory_id=memory_id).list_review_playbook(
        strategy=strategy, module=_resolve_module(cfg, module, path), general_only=general,
        trust_tier=trust_tier, enforcement=enforcement, sdk_language=language,
        review_tag=review_tag, max_records=max_records,
    )
    console.print_json(json.dumps(records, indent=2, default=str))


@app.command("query")
def query_cmd(
    query: Annotated[str, typer.Argument(help="Natural language search query.")],
    config: ConfigOpt,
    memory_id: MemoryIdOpt,
    strategy: Annotated[str, typer.Option("--strategy", help="standards | preferences | all")] = "standards",
    module: ModuleOpt = None,
    path: PathOpt = None,
    general: GeneralOpt = False,
    trust_tier: TrustTierOpt = None,
    enforcement: EnforcementOpt = None,
    area: Annotated[str | None, typer.Option("--area", help="Filter review_area (correctness, design-api, security-reliability, performance, testing, maintainability).")] = None,
    language: LanguageOpt = None,
    review_tag: ReviewTagOpt = None,
    top_k: Annotated[int, typer.Option("--top-k", help="Maximum records to retrieve.")] = 10,
    min_score: Annotated[float | None, typer.Option("--min-score", help="Drop semantic hits below this similarity score (e.g. 0.45).")] = None,
) -> None:
    """Query PR review knowledge with authority/language/module filters (plain native retrieval)."""
    cfg = load_config(config)
    records = AgentCoreReviewIngestor(cfg, memory_id=memory_id).query_review_knowledge(
        query, strategy=strategy, module=_resolve_module(cfg, module, path), general_only=general,
        trust_tier=trust_tier, enforcement=enforcement, review_area=area, sdk_language=language,
        review_tag=review_tag, top_k=top_k, min_score=min_score,
    )
    console.print_json(json.dumps(records, indent=2, default=str))


@app.command("dedup")
def dedup_cmd(
    config: ConfigOpt,
    memory_id: MemoryIdOpt,
    threshold: Annotated[float, typer.Option("--threshold", help="Token Jaccard similarity for near-duplicates.")] = 0.90,
    apply: Annotated[bool, typer.Option("--apply", help="Delete duplicates (default is a dry-run report).")] = False,
) -> None:
    """Post-ingest sweep: delete exact/near-duplicate records (contradictions are left alone)."""
    cfg = load_config(config)
    report = dedup_memory_records(AgentCoreReviewIngestor(cfg, memory_id=memory_id), threshold=threshold, apply=apply)
    log_path = _cache_file(cfg, "dedup")
    _write(log_path, json.dumps(report, indent=2, default=str))
    verb = "Deleted" if apply else "Would delete"
    for strategy, clusters in report.items():
        n_del = sum(len(c["delete"]) for c in clusters)
        console.print(f"[bold]{strategy}:[/bold] {len(clusters)} duplicate cluster(s); {verb} {n_del} record(s).")
    console.print(f"Log: {log_path}")
