# strandly-workflows

Discrete background procedures that run on their own AgentCore Runtime, started by EventBridge Scheduler schedules. Every run is recorded in the workflows run table. Workflows share nothing with the agent: they have their own runtime, execution role, run table, schedule group, dead-letter queue and alarms (the `Workflows` CDK stack).

```mermaid
flowchart LR
    S["EventBridge Scheduler<br/>(one schedule per workflow × key)"] -->|InvokeAgentRuntime| R["Workflows runtime<br/>main.py → strandly_workflows.app"]
    S -. undeliverable .-> Q[("DLQ")]
    R --> T[("Run table<br/>runs + locks")]
    R --> W["workflow fn(params, ctx)"]
```

## Defining a workflow

```python
@workflow(
    name="pr-review-refresh",
    params=Params,                      # pydantic, extra="forbid"; comes from the schedule's input
    key=lambda p: p.repo_config,        # one run at a time, and one window history, per key
    window=Window(initial_start=datetime(2026, 12, 17, 23, 39, tzinfo=UTC)),
    max_duration=timedelta(hours=4),    # at most 7 h (the runtime session lives 8 h)
)
def pr_review_refresh(params: Params, ctx: WorkflowContext) -> dict:
    ...  # ctx.window.start / .end, ctx.env(...), ctx.logger, ctx.deadline
```

Add the module to `definitions/__init__.py`. The returned dict becomes the run row's `summary`. An exception becomes a `failed` row plus a `Failed` metric.

The workflow's schedule and its AWS permissions go in `infra/stacks/workflows_stack.py`, not here.

## Workflows defined outside this package

A deployment can run its own workflows on this runtime without adding them here:

1. Define each one with `@workflow` in a module of your own, for example `example_workflows.outside_sync`.
2. Ship the module in the bundle: `python infra/scripts/build_workflows_bundle.py --extra-source <dir>=src/example_workflows`. `DEST` is relative to the bundle root and never replaces a path the bundle already holds.
3. Register it from a deployment extension (`deployment_extensions` in [deploy](../docs/deploy.md#extend-it)) with `WorkflowsStack.add_workflow(WorkflowSchedule(...), module=..., statements=[...], environment={...})`. That gives it a schedule shaped like the shipped ones (under `workflow_schedules_enabled`), a failure alarm, the grants on the shared execution role and the runtime environment it needs, and names its module in `STRANDLY_WORKFLOW_MODULES`.

The runtime imports `STRANDLY_WORKFLOW_MODULES` after the shipped definitions. A missing module fails every invocation, and a name a shipped workflow already has fails the import, so a configured workflow never silently goes missing.

## What a run does

1. **Validate.** An unknown workflow or bad params is answered `invalid`, and nothing is recorded.
2. **Lock the key.** A conditional put on the key's lock row. If another run holds it, the run is recorded `rejected`. A lock older than `max_duration` + 15 min counts as expired: the new run takes it, and the run that held it is marked `failed` (abandoned).
3. **Window** (windowed workflows only). `[end of the last succeeded window, scheduled time)`, starting at `initial_start` for the first run. Failed and rejected runs don't advance it, so the next run covers their span. An empty window is recorded `skipped`.
4. **Run.** The run is recorded `running`, the invocation is answered `accepted`, and the function runs on a background thread. The runtime reports HealthyBusy until it ends. The run ends `succeeded` or `failed`, and the lock is released.

Run rows are kept forever. Metrics go to namespace `Strandly/Workflows`: `Succeeded` / `Failed` / `Rejected` / `Skipped`, with dimension `Workflow`. A run marked abandoned counts as `Failed`, emitted by the run that took its lock. A scheduled time more than 5 minutes in the future is answered `invalid`.

## Workflows

| Name | Key | Window | What it does |
| :--- | :--- | :--- | :--- |
| `memory-cleanup` | `repo_config` (`harness-sdk`) | daily at 08:00 UTC, from 2026-12-01 (the first run covers the whole store) | Starts one Strandly run (`STRANDLY_AGENT_RUNTIME_ARN`) of its `memory-cleanup` skill and records its report. Strandly reviews the modules with a record updated in the window, merges duplicate rules and deletes the losers of conflicts the code settles. Conflicts the code doesn't settle go to people in a decisions PR (`strands-factory/memory-decisions/<name>.yaml`, from Strandly's fork; asked again monthly); the next run applies what they merged. It edits the memory and asks the Decider from its shell (the sandbox role's grants). |
| `pr-review-refresh` | `repo_config` (`harness-sdk`) | daily, from 2026-12-17T23:39Z | Scrapes the window's merged/closed PRs, scores them with the existing Strands Decider endpoint, and ingests them into the PR review memory. Team members are the enabled people-table rows with a GitHub login; senior reviewers are those flagged `senior_plus` (`strandly people set-senior-plus <login>...`). A run fails if either list is empty. Uses the config secret's GitHub token. |
| `authoring-feedback` | `repo_config` (`harness-sdk`) | daily | Starts one Strandly run with the `authoring-feedback` skill and waits for it. Strandly keeps a table of at most 25 recurring corrections people make to its PRs, each with links to its evidence. The task names the table, the window (from the table's cursor, or 2026-11-28 on the first run, to now) and the team (from the people directory). Strandly reads the team's interactions on the agent's PRs in that window with `use_github` (commits pushed on its branches, reviews, comments; PRs labelled `design` are skipped), judges which correct it and which entry each supports, and writes the table with boto3 from the shell (every session's shell may read the table's items; only this workflow's runs get the writer role's credentials in their shell; no bespoke tool): entries first, then evicting over the cap, least recently supported first, then the cursor, conditional on its old value. A run that stops early leaves the cursor, so the next one reads the same interactions again (what was already recorded is skipped). The workflow fails when Strandly's run doesn't complete or completes without moving the cursor, and logs its final reply. The table is the `AuthoringFeedbackTableName` output. Then, once the table is updated, a skill-refine step: unless one of the agent's PRs from a `skill-refine/<date>` branch is still open on `strands-agents/devtools` (one PR in flight; checked with the config secret's GitHub token, and an unreadable GitHub is an error, not a run) or no entry needs a decision, it starts a second Strandly run, with the `skill-refine` skill, in a fresh context. The task lists every eligible entry (5+ evidence across 3+ PRs from 2+ people) that needs a decision; Strandly opens 2-3 pieces of each one's evidence, and traces the pattern to its own skill text: a line that causes it, a step where nothing prevents it, a rule it already has but breaks (which gets a check, or a person), or no skill problem at all. It proposes an edit only when it can quote the cause and tie 2 corrections on different PRs to it, at most 2 entries per run, in one PR from a new `skill-refine/<date>` branch, and records its decision on each entry with boto3 (`proposal`: outcome, note, PR, time), which the authoring-feedback runs leave as it is (a merge into an entry without one carries it over). Before that, the step stamps each proposed decision whose PR has merged or closed with when. A decided entry needs a decision again only after 3 corrections dated more than 21 days after it took effect (its PR's merge or close, once stamped), so PRs written before an edit merged don't count against it. The step fails the workflow (after the table is updated, and the error says so) when its run doesn't complete or completes without a well-formed decision on any entry that was due. |

## Local use

```bash
uv sync --extra dev
uv run strandly-workflows list
# Runs in this process with your credentials; needs the same env as the runtime
# (STRANDLY_SECRETS_ARN, STRANDLY_PEOPLE_TABLE, STRANDLY_PR_REVIEW_*, AWS_REGION).
# A windowed workflow needs --table: it runs the window after the last succeeded one and advances it,
# like a scheduled run, and writes to the real PR review memory. Without --table the CLI refuses it
# (an in-memory store would redo every window from initial_start); unwindowed workflows run in memory.
uv run strandly-workflows run pr-review-refresh --params '{"repo_config": "harness-sdk"}' --table <RunsTableName>
uv run strandly-workflows runs --table <RunsTableName> --workflow pr-review-refresh
uv run pytest && uv run ruff check .
```
