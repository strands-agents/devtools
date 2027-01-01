---
title: "Deploy your own"
description: "Stand up Strands Factory in your AWS account: write a profile, provision the backends and sandbox, deploy the agent runtime, then add the portal and ingresses."
---

# Deploy your own

This page is for operators who want their own Strands Factory deployment in their own AWS account. You write one profile file, deploy the CDK stacks in three rounds, and then decide who may use the agent. Budget an afternoon for the first deployment. For what the pieces do, see [Architecture](architecture.md).

## Prerequisites

- A dedicated AWS account, in a region where Amazon Bedrock AgentCore Runtime and your chosen Bedrock model are available. A deployment's grants are broad inside its account; see [Security model](security.md).
- AWS credentials allowed to deploy CloudFormation, IAM, VPC, EC2, Lambda, DynamoDB, S3, Cognito, and AgentCore resources.
- Python 3.10+, [uv](https://docs.astral.sh/uv/), Node.js (the CDK CLI runs through `npx aws-cdk@2` if `cdk` is not on your path), and Docker with arm64 builds enabled for the sandbox image.
- A GitHub account for the agent, if it should comment or open pull requests.
- The account and region bootstrapped for CDK once: `npx --yes aws-cdk@2 bootstrap aws://111111111111/us-west-2`.

Deployments run from a workspace that the installed package writes for your profile, not from the checkout. The packages are not published to PyPI; build the wheels from a checkout:

```bash
git clone https://github.com/strands-agents/devtools.git
cd devtools/strands-factory
uv sync --locked --all-extras
python build.py web                        # builds the packaged portal assets (needs Node.js)
rm -rf dist                                # keep exactly one wheel per package
uv build --all-packages --wheel -o dist    # the strands-factory and strandly-mcp wheels
```

## Write the profile

A profile is a JSON file with two independent halves: `identity` (who the agent is and what it may touch) and `deployment` (where it runs). A GitHub login is never an AWS account; nothing is inferred from one to the other.

```json
{
  "identity": {
    "display_name": "Example agent",
    "github_login": "example-agent",
    "mention_handle": "example-agent",
    "managed_repositories": ["example-org/example-repo"],
    "allowed_orgs": []
  },
  "deployment": {
    "name": "example-agent",
    "environment": "dev",
    "account": "111111111111",
    "region": "us-west-2",
    "secret_references": {
      "config": "example-agent/dev/config"
    }
  },
  "context": {
    "sandbox_bedrock_grants": "false"
  },
  "skill_packs": [],
  "deployment_extensions": [],
  "client": {
    "command": "strandly-example",
    "portal_url": "https://portal.example.com",
    "default_org": "example-org"
  }
}
```

Replace every value. To start from a file, copy [`infra/example-profile.json`](../infra/example-profile.json). The rules that trip people up:

- **Names.** Resources and stacks derive from `{name}-{environment}`; stack ids look like `Example-agent-Data-dev`. `name` is lowercase letters, digits, and hyphens. `environment` is lowercase letters and digits only. Both start with a letter and fit in 32 characters together. Neither the environment nor a later name segment may be `infra`, `managed`, or `sandbox`.
- **Empty lists grant nothing.** With empty `managed_repositories` the agent cannot write to GitHub and the poller answers no mentions. With empty `allowed_orgs` and no enabled people directory rows, nobody can invoke it from GitHub.
- **References, not values.** `secret_references` holds references to secrets. Secret values never go in the profile.
- **The config secret on a first deploy.** The Backend stack creates the config secret as `{name}/{environment}/config`, and Secrets Manager appends a random suffix to its ARN, so the ARN does not exist yet. Set `secret_references.config` to the name (`example-agent/dev/config` here) for round 1, then replace it with the full ARN that round 1 prints as `STRANDLY_SECRETS_ARN` (also the Backend stack's `SecretArn` output) and materialize a fresh workspace. IAM grants in later rounds need the full ARN.
- **`context`** carries CDK context switches (see [Stack switches](#stack-switches)).

From the checkout, install the wheels into their own environment and materialize a workspace from the profile. The workspace's `infra/cdk.json` carries the profile's coordinates, which the CDK app requires:

```bash
uv venv ~/strands-factory-deploy && . ~/strands-factory-deploy/bin/activate
set -- dist/strands_factory-*.whl         # the extra attaches to a single wheel path
uv pip install "$1[deploy]" dist/strandly_mcp-*.whl
strands-factory-package materialize --profile /absolute/path/to/profile.json --directory ~/strands-factory-workspace
export STRANDLY_DEPLOYMENT_DIR=~/strands-factory-workspace
cd ~/strands-factory-workspace
```

`strands-factory provision` and `strands-factory deploy` use the workspace named by `STRANDLY_DEPLOYMENT_DIR`; run the commands below from inside it, in the activated environment. The destination must not exist yet. `--name`, `--env` or `--stage`, and `--region` flags must match the profile; a mismatch fails before any AWS call.

## Deploy

The stacks deploy in three rounds because later stacks need earlier stacks' outputs, passed as CDK context rather than cross-stack imports.

![Deploy order. Round one, strands-factory provision, deploys the Data stack (run ledger, people, and dedup tables, the session bucket and its KMS key), the Backend stack (config secret, AgentCore Memory), and the Sandbox stack (VPC, EC2 capacity provider, image, sandbox runtime). Its IDs feed round two, strands-factory deploy, which deploys the AgentRuntime stack (the agent runtime on a microVM and its execution role). The runtime ARN feeds round three, cdk deploy: RuntimeIam (the agent role's grants), Ingress (GitHub mention poller), Scheduler (jobs table, invoker), Slack (events API, when configured), Dashboard (portal, Cognito, API), and the Monitoring, Audit, and Cost stacks.](assets/diagrams/deploy-topology.svg)

*Each round deploys the stacks that need the previous round's outputs.*

### Round 1: backends and sandbox

```bash
strands-factory provision --name example-agent --env dev --region us-west-2 > provision-exports.sh
. ./provision-exports.sh
```

This deploys the Data, Backend, and Sandbox stacks and prints `export` lines for the IDs the next round needs: the config secret ARN, the sandbox runtime ARN and capacity provider, the sandbox TTL schedule group and role, and the agent's subnets and security group. Write them to a file and source it; `eval "$(...)"` hides a failed deploy. Read the Memory id from the Backend stack's `MemoryId` output:

```bash
MEMORY_ID=$(aws cloudformation describe-stacks --stack-name Example-agent-Backend-dev \
  --query "Stacks[0].Outputs[?OutputKey=='MemoryId'].OutputValue" --output text)
```

The config secret now exists. Copy `$STRANDLY_SECRETS_ARN` into the profile's `secret_references.config` so later workspaces carry the full ARN, then store the agent's credentials in the secret (see [Configure integrations](#configure-integrations)). The commands below pass the ARN explicitly, so the current workspace keeps working.

### Round 2: the agent runtime

```bash
strands-factory deploy --stage dev --name example-agent --region us-west-2 > agent-runtime.out
RUNTIME_ARN=$(sed -n 's/^runtime_arn=//p' agent-runtime.out)
EXEC_ROLE=$(sed -n 's/^exec_role=//p' agent-runtime.out)
```

`strands-factory deploy` builds the arm64 code bundle and deploys the AgentRuntime stack on the AgentCore microVM. It reads round 1's IDs from your environment, else from the deployed stack outputs, and prints `runtime_arn`, `runtime_id`, and `exec_role`.

### Round 3: permissions, ingresses, and the portal

Deploy the RuntimeIam stack first. It grants the agent's execution role the session bucket, Memory, ledger, sandbox, and web search permissions; the agent cannot work without it.

```bash
cd "$STRANDLY_DEPLOYMENT_DIR/infra"
npx --yes aws-cdk@2 deploy Example-agent-RuntimeIam-dev \
  -c env=dev -c name=example-agent -c region=us-west-2 \
  -c exec_role_name="$EXEC_ROLE" -c memory_id="$MEMORY_ID" -c secret_arn="$STRANDLY_SECRETS_ARN" \
  -c sandbox_runtime_arn="$STRANDLY_SANDBOX_RUNTIME_ARN" \
  -c sandbox_capacity_provider_id="$STRANDLY_SANDBOX_CAPACITY_PROVIDER_ID" \
  -c sandbox_ttl_schedule_group="$STRANDLY_SANDBOX_TTL_SCHEDULE_GROUP" \
  -c sandbox_ttl_role_arn="$STRANDLY_SANDBOX_TTL_ROLE_ARN" \
  -c agent_subnet_ids="$STRANDLY_AGENT_SUBNET_IDS" \
  -c agent_security_group_id="$STRANDLY_AGENT_SECURITY_GROUP_ID"
```

Then build the poller Lambda asset and deploy the operational stacks and the portal with `-c runtime_arn=<AgentRuntimeArn>` plus the same coordinates:

```bash
cd "$STRANDLY_DEPLOYMENT_DIR"
infra/scripts/build-poller-package.sh --local infra/build/poller
cd infra
npx --yes aws-cdk@2 deploy Example-agent-Ingress-dev Example-agent-Scheduler-dev Example-agent-Monitoring-dev \
  -c env=dev -c name=example-agent -c region=us-west-2 \
  -c runtime_arn="$RUNTIME_ARN" -c secret_arn="$STRANDLY_SECRETS_ARN" \
  -c mention_handle=example-agent -c sandbox_runtime_arn="$STRANDLY_SANDBOX_RUNTIME_ARN" \
  -c exec_role_name="$EXEC_ROLE"
npx --yes aws-cdk@2 deploy Example-agent-Dashboard-dev -c env=dev -c name=example-agent -c region=us-west-2 \
  -c runtime_arn="$RUNTIME_ARN" -c memory_id="$MEMORY_ID"
```

The Dashboard stack is a reader of the deployment: redeploying it never touches the agent, so ship portal changes on their own. Its `PortalURL` output is the `client.portal_url` for your CLI.

Merging code never deploys. Each round is an explicit action, and running two deploys of one environment at once corrupts CloudFormation state.

To upgrade an existing deployment, deploy the Sandbox stack (round 1) before the AgentRuntime stack (round 2): the agent runtime may depend on what a new sandbox image adds. A sandbox session keeps the image it started with until it ends, so a new runtime can meet an old sandbox. Chat attachments are one such case: until the session ends, its files do not arrive, and the agent says that the sandbox image is older than the runtime. Starting a new session fixes it.

## Local development sandbox

A deployed agent always runs the model's file and shell tools in the sandbox AgentCore Runtime. To develop against the harness on your own machine without deploying the Sandbox stack, you can name a running Docker container instead:

```bash
docker run -d --name strandly-dev -v "$PWD/work:/work" <image-with-your-tools> sleep infinity
export STRANDLY_LOCAL_DOCKER_CONTAINER=strandly-dev   # required to opt in
export STRANDLY_LOCAL_DOCKER_WORKDIR=/work            # optional, default /work
```

Every file and exec tool then runs through `docker exec` in that container. The harness passes it no credential: the `use_github` token stays in the agent's process, and `STRANDLY_SANDBOX_GIT_TOKEN` is not forwarded, so put nothing secret in the container. `STRANDLY_SANDBOX_RUNTIME_ARN` takes precedence when both are set, and with neither set the harness still refuses to build a sandbox. This is for development only; it has none of the deployed sandbox's isolation, session TTL or per-session filesystems.

## Configure integrations

Integrations turn on when their credential is in the config secret. The Backend stack keeps its own keys current and never overwrites keys you add, so add these by hand in Secrets Manager:

| Key | Turns on |
|---|---|
| `STRANDLY_GITHUB_TOKEN` | `use_github` and the mention poller. Use a token for the agent's own GitHub account |
| `STRANDLY_SANDBOX_GIT_TOKEN` | Native `git push` from the sandbox, and the GitHub reads of check jobs (sent to the check runner in its event). Use a narrower token than the agent's; for checks on private repositories add read-only Pull requests, Checks and Commit statuses. Without it, the agent can't arm a check that reads GitHub |

A Bedrock Guardrail screens every call of the agent's model when the config secret holds both `STRANDLY_GUARDRAIL_ID` (the guardrail's id or ARN) and `STRANDLY_GUARDRAIL_VERSION` (a published version, not `DRAFT`). Claude on Bedrock carries it in the `InvokeModel` guardrail headers, other Bedrock models in their `Converse` config; subagents and the goal critic inherit it. Set `STRANDLY_GUARDRAIL_TRACE` to `true` to return the guardrail's assessment while you tune it. A guardrail that can't be applied (a model outside Bedrock, or only one of the two keys) fails the run rather than running without it. Create the guardrail outside this app, for example with a `deployment_extensions` callable, and allow `bedrock:ApplyGuardrail` on it (the RuntimeIam grant already covers guardrails in the account). The `web_fetch` summarizer builds its own model and is not covered, so don't add an IAM condition requiring the guardrail on `bedrock:InvokeModel*` while it is in use.

`use_github` caps writes at 50 in a rolling 24 hours, counted from the bot's public events, for repositories granted by an `owner/repo-*` entry of `managed_repositories` and for writes with no repository, such as gists. Writes under a bare-owner entry are not counted or capped. Set `STRANDLY_GITHUB_THROTTLE_LIMIT` in the config secret to change the cap, or `STRANDLY_GITHUB_THROTTLE_ENABLED` to `false` to turn it off.

`strands-factory provision --github-token "$TOKEN"` writes `STRANDLY_GITHUB_TOKEN` into the config secret after its deploy. Never pass a token as CDK context: CDK writes context values into the template and `cdk.out` in plaintext, so the app rejects `-c github_token`.

The runtime role grants Amazon Bedrock model invocation (`bedrock:InvokeModel*`) and Bedrock Mantle inference (`bedrock-mantle:CreateInference`), so `bedrock/` and `bedrock-mantle/` models work wherever the account has access to them. A [chat model](architecture.md#models) on any other provider gets no credentials from the deployment, and its first model call fails.

Slack uses its own secret with `bot_token` and `signing_secret`. Slack issues the first two only after the app exists, so set Slack up in this order:

1. Create the secret (it can start as `{}`) and pass its ARN as `-c slack_secret_arn=<arn>` to create the Slack stack.
2. In [`slack/manifest.yaml`](../slack/manifest.yaml), replace `request_url` with the stack's `EventsUrl` output, then create the Slack app from the manifest. Slack can't verify the Request URL yet; that is expected.
3. Install the app to your workspace. Put its Bot User OAuth Token in the secret as `bot_token` and its Signing Secret (Basic Information) as `signing_secret`.
4. Wait up to five minutes (the ingress caches the secret), then open Event Subscriptions and retry the Request URL check.

The manifest lists every scope and event the app needs. It includes `users:read`, which gives the agent Slack names and titles; add it to an existing app and reinstall the app, or prompts show Slack user ids.

A home channel ([how it behaves](using-strands-factory.md#home-channel)) needs all four of these, and stays off if any is missing:

| Setting | Where | Value |
|---|---|---|
| `slack_home_channel_enabled` | CDK context | `true` |
| `home_channel` | Slack secret | The channel id (`C...` or `G...`). The Slack Lambdas read it |
| `STRANDLY_SLACK_HOME_CHANNEL` | Config secret | The same channel id. The agent reads it |
| Scopes and events | Slack app | The manifest [`slack/manifest-home-channel.yaml`](../slack/manifest-home-channel.yaml), which adds the history scopes and message events for private and public channels. Then reinstall the app and invite the bot to the channel |

With the switch on, the Slack ingress may read and the alarm notifier may write only the run-ledger rows whose key starts with `slack-thread#`. Those rows link each notification thread to its details and originating session.

Allow-listed channels ([how they behave](using-strands-factory.md#allow-listed-channels)) let every member of a channel tag the agent without individual access. They are off by default and need no home channel. List each channel in both secrets: with only the Slack secret, the ingress admits members and the agent runs, but it cannot reply there. Listing the home channel's id changes nothing, whether or not the home channel is on: it keeps individual access.

| Setting | Where | Value |
|---|---|---|
| `allowed_channels` | Slack secret | Comma-separated channel ids (`C...` or `G...`). The Slack ingress admits their members. Malformed ids are ignored |
| `STRANDLY_SLACK_ALLOWED_CHANNELS` | Config secret | The same ids. The agent reads them to reply in those channels' threads |
| Scopes and events | Slack app | The manifest [`slack/manifest-home-channel.yaml`](../slack/manifest-home-channel.yaml). Then reinstall the app and invite the bot to each channel |

Anyone in a listed channel can then drive the full agent ([Security model](security.md#boundaries)). List only channels whose whole membership you would give individual access.

When someone tags the agent in a thread, in a DM or an admitted channel, the ingress reads the thread's parent and up to ten earlier replies with the bot token (`conversations.replies`) and quotes them as background. It leaves out the agent's own replies and replies that tagged it, which the session already holds. It uses the history scope the channel's messages already need. Without it, the run gets only the tagged message. Reading thread history this way, and the public-channel scope and event in the channel manifest, are pending AppSec review.

## Decide who can use it

Four independent lists decide access. Keep each one short.

| Who | Where you set it |
|---|---|
| Portal, CLI, ACP, and MCP users | Cognito users in the Dashboard stack's pool, each bound to a person in the people directory |
| GitHub and Slack callers | The people directory, edited with `strands-factory people`. GitHub also admits members of `identity.allowed_orgs`; Slack also admits every member of an [allow-listed channel](#configure-integrations) there |
| Where the agent writes | `identity.managed_repositories` in the profile |
| GitHub Actions workflows | The `actions_*` keys in [Stack switches](#stack-switches) |

Once per person, create a Cognito user, which signs in with MFA ([Sign-in](security.md#sign-in)), and bind it to their row with `--cognito`. Self sign-up is off. Do not bind a login that several people share: an unbound login gets team memory only ([Portal and CLI users](security.md#portal-and-cli-users)).

```bash
aws cognito-idp admin-create-user --user-pool-id <CognitoUserPoolId> --username you@example.com
export STRANDLY_PEOPLE_TABLE=example-agent-dev-people   # the Data stack's PeopleTableName output
strands-factory people --dashboard-stack Example-agent-Dashboard-dev add example-maintainer \
  --name "Example Maintainer" --role maintainer --github example-maintainer --slack U0123ABC \
  --cognito you@example.com
strands-factory people list
```

`--cognito` looks the user up in the pool (`--user-pool-id`, `STRANDLY_COGNITO_USER_POOL_ID`, or the Dashboard stack's `CognitoUserPoolId` output) and stores its `sub`; `--cognito-sub` stores a `sub` directly. One Cognito user binds to at most one person. `people add` replaces the row but keeps its binding unless you pass `--cognito`, `--cognito-sub`, or `--unbind-cognito`. Deploy the Data stack, which adds the `by_cognito` index, before the Dashboard stack: until the index exists, the dashboard API finds no person and runs use team memory.

`--senior-plus` records that a person's job category is senior or above. It never authorizes anyone. The [workflows](../workflows/README.md) runtime reads it: pr-review-refresh treats enabled flagged people, by their GitHub login, as senior reviewers. `people add` keeps the stored flag unless you pass `--senior-plus` or `--no-senior-plus`; `people set-senior-plus <github-login>... [--off]` changes only the flag.

The ingresses cache lookups for five minutes, so edits apply within minutes and need no redeploy. The agent has no access to this table; the workflows runtime may only scan it.

Only an enabled row admits someone. If the ingress cannot read the directory (no table, an error), the caller is unknown: Slack refuses their DMs and home-channel messages, and GitHub admits them only as a member of `allowed_orgs`. A read error also refuses them in allow-listed channels. There is no fallback list. The old `allowed_users` key in the Slack secret and `STRANDLY_MENTION_ALLOWED_AUTHORS` in the config secret are no longer read: add those people to the directory, then delete the keys.

To offboard someone, follow [Offboard a person](security.md#offboard-a-person).

To hand your team a CLI, run `strands-factory cli build --profile profile.json --out dist` and share the wheel ([Quickstart](quickstart.md#build-a-client-cli-for-your-team)).

A user without a TOTP authenticator ([Sign-in](security.md#sign-in)) registers one at their next Hosted UI sign-in; a CLI that is already signed in keeps refreshing until its refresh token expires.

## Stack switches

Set these in the profile's `context` or pass them with `-c key=value`.

| Key | Default | Effect |
|---|---|---|
| `with_kb` | `false` | Keeps the retired Bedrock knowledge base in the Backend stack. A deployment that already has it sets `true` so its data survives |
| `ci_bedrock_role` | `false` | Attaches a Bedrock execution role to the Code Interpreter. The agent does not use the Code Interpreter. A deployment that already has the role sets `true` to keep it |
| `with_pr_review_memory` | `false` | Creates the PR review memory: a second AgentCore Memory that `pr-review-extractor` fills with review rules from repositories' past PR reviews, one namespace per repository (stack output `PrReviewMemoryId`). The agent reads it through `search_memory`, as review-rule stores: its id goes into the config secret (`STRANDLY_PR_REVIEW_MEMORY_ID`) and the RuntimeIam stack grants the runtime `RetrieveMemoryRecords` on it, so set it for every stack. The Sandbox stack lets every session's shell read its records (list, get, retrieve). Only a run the memory-cleanup workflow started can write them: RuntimeIam creates the `<name>-<env>-memory-cleanup` role, which only the agent may assume, and the harness exports its credentials on that run's own shell commands (`STRANDLY_MEMORY_CLEANUP_ROLE_ARN`). See [pr-review-extractor](../pr-review-extractor/README.md) |
| `workflows_enabled` | `false` | Creates the Workflows stack: the isolated workflows runtime, its run table (kept forever), one EventBridge schedule per workflow, a dead-letter queue and alarms without actions. Needs `secret_arn`, `pr_review_memory_id`, `pr_review_decider_endpoint`, `runtime_arn` (memory-cleanup and authoring-feedback run Strandly there; every session's shell may read the authoring-feedback table, and only those runs' own `<name>-<env>-authoring-feedback` role may write it) and the bundle from `python infra/scripts/build_workflows_bundle.py --out infra/build/workflows` (or `-c workflows_code_asset=<dir>`). See [workflows](../workflows/README.md) |
| `with_authoring_feedback` | `workflows_enabled` | authoring-feedback's writer role (RuntimeIam), its ARN in the config secret (Backend) and the sandbox's read of its table (Sandbox), for a deploy that deploys those stacks without `workflows_enabled` |
| `pr_review_memory_id` | unset | The PR review memory pr-review-refresh writes to (Backend output `PrReviewMemoryId`) |
| `pr_review_decider_endpoint` | unset | The existing Strands Decider SageMaker endpoint pr-review-refresh scores with, such as `pr-review-decider-v2`. The workflows role and the sandbox role (for the `memory-cleanup` skill) may only invoke it |
| `pr_review_decider_region` | the stack's region | The decider endpoint's region, such as `us-east-1` |
| `workflow_schedules_enabled` | `true` | `false` creates every workflow schedule disabled |
| `monitoring_enabled` | `true` | Creates the Monitoring stack's alarms |
| `audit_enabled` | `true` | Creates the GitHub write-audit job; needs the config secret |
| `schedules_enabled` | `true` | Enables scheduled jobs and session messages; cancelling a session works either way |
| `schedules_max_active` | `100` | Active scheduled jobs the team may hold across every surface. The stacks pass it on as `STRANDLY_SCHEDULES_MAX_ACTIVE` |
| `schedule_expression` | `rate(5 minutes)` | How often the mention poller runs |
| `sandbox_bedrock_grants` | `true` | Lets sandbox code call Bedrock, for end-to-end tests of agents |
| `slack_home_channel_enabled` | `false` | The Slack home channel: notifications, alarms, and tagged conversations in one channel. See [Configure integrations](#configure-integrations) |
| `alarm_email` | unset | Subscribes an email address to alarms |
| `actions_enabled` | `true` | Creates the GitHub Actions ingress (`/api/actions/invoke`) on the Dashboard API, once the runtime exists |
| `actions_audience` | `strandly` | The OIDC audience the ingress accepts |
| `actions_repositories` | empty (every caller denied) | Comma-separated `owner/repo` globs whose workflows may call the agent |
| `actions_default_branch` | `main` | The branch a calling workflow must run on and come from |
| `actions_workflows` | unset | Comma-separated globs over `owner/repo/.github/workflows/<file>`; unset allows any workflow of an allowed repository |
| `traces_sampler` | `always_on` | The agent's OpenTelemetry sampler (`OTEL_TRACES_SAMPLER`): `always_on`, `always_off`, `traceidratio`, or a `parentbased_` variant. See [Traces](operations.md#traces) |
| `traces_sampler_arg` | unset | The sampled fraction (`OTEL_TRACES_SAMPLER_ARG`, `0` to `1`) that the `traceidratio` samplers need |
| `actions_schedule_repositories` | unset | Comma-separated repositories whose workflow runs may create or change scheduled jobs |
| `transcribe_languages` | unset (identify the language) | Comma-separated language codes, such as `en-US,de-DE`, for the Amazon Transcribe transcripts of audio attachments. One code fixes the language; several limit language identification to them. See [Send audio](using-strands-factory.md#send-audio) |
| `dev_callbacks` | `true` when `env` is `dev`, else `false` | Adds `http://localhost:5173` and `http://localhost:5174` to the portal's sign-in redirects and the Dashboard API's CORS origins, so `npm run dev` can sign in against this deployment. See [Sign-in](security.md#sign-in) before you turn it on outside `dev` |

## Extend it

Two hooks extend a deployment without forking it. Both list `module:callable` references and are selected explicitly in the profile; installing a package does not activate it.

- `skill_packs`: each callable returns a directory of skill folders. A name that collides with a built-in skill fails the build instead of shadowing it.
- `deployment_extensions`: each callable receives `(app, naming)` and attaches resources to the existing stacks. One can add a workflow of its own to the Workflows stack ([workflows defined outside the package](../workflows/README.md#workflows-defined-outside-this-package)).

## Troubleshooting

**`New deployment requires explicit profile inputs: ...`**: the CDK app got no profile coordinates, usually because it ran from a checkout instead of a materialized workspace. Set `STRANDLY_DEPLOYMENT_DIR` to the workspace, or pass `-c name`, `-c env`, `-c account`, `-c region`, and `-c secret_arn`.

**`CDK context conflicts with profile coordinates`**: a flag disagrees with the profile. Fix the flag; the profile wins.

**The runtime reports READY but every run fails on storage or Memory**: the RuntimeIam stack is missing or was deployed with a different `exec_role_name`. Deploy it with the `exec_role` that `strands-factory deploy` printed.

**`strandly-example login` opens a Cognito page that says `redirect_mismatch`**: the CLI wheel predates the `http://localhost:8765/callback` redirect and tries `http://localhost:5173/`, which the app client registers only with `dev_callbacks` on. Rebuild the wheel with `strands-factory cli build` and reinstall it. New wheels also work against older Dashboard stacks, so hand them out before you deploy the Dashboard stack. To keep old wheels working meanwhile, deploy with `-c dev_callbacks=true`, then deploy again without it once they are replaced.

**Mentions get no response**: check that the Ingress stack exists, `STRANDLY_GITHUB_TOKEN` is in the config secret, and the author is allowed. The poller logs `unauthorized mention author` for denied callers.

**`web_search` reports that AgentCore web search is unavailable**: the RuntimeIam stack predates the `bedrock-agentcore:InvokeWebSearch` grant (redeploy it), or the deployment's Region has no AgentCore Web Search ([supported Regions](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/web-search-api.html)). The agent answers without search; nothing else fails.

**Upgrading a deployment that has a WebSearch stack**: the CDK app no longer defines `<Name>-WebSearch-<env>`, which lived in `us-east-1`. Deploy RuntimeIam and the new agent runtime first, so `web_search` works, then drop `WebSearch` from your deploy workflow's stack list (`cdk deploy` fails on a stack name the app no longer defines) and delete the stack once: `aws cloudformation delete-stack --region us-east-1 --stack-name <Name>-WebSearch-<env>`. The stack holds only a gateway, its target, and IAM policies, so deleting it loses no data. Remove `STRANDLY_SEARCH_MCP_URL`, `STRANDLY_SEARCH_MCP_TOKEN`, `STRANDLY_SEARCH_MCP_AUTH`, and `STRANDLY_SEARCH_MCP_REGION` from the config secret; the agent ignores them.

For runtime health, alarms, and sandbox problems, see [Operations](operations.md).
