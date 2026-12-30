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
