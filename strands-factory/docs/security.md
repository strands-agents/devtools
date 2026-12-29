---
title: "Security model"
description: "What a Strands Factory deployment can reach, what it stores and sends out of your account, what you own when you deploy it, and how to shut it off."
---

# Security model

This page is for operators deciding what to give a Strands Factory deployment and what to set up around it. To report a vulnerability, see [SECURITY.md](../SECURITY.md).

Anyone who can put text in front of the agent can try to make it use any token, permission, or data it holds. Strands Factory does not prevent prompt injection; it limits what an injected instruction can reach. Grant each deployment only the access its use needs.

## Boundaries

| Boundary | What the agent can do | Why it matters |
|---|---|---|
| AWS | Call Bedrock models and read AgentCore Identity tokens across its account | An injected instruction can use every grant the agent holds |
| GitHub | Write to the managed repositories, as the bot account | A bad push or a misleading comment in your repositories does the most damage |
| Slack | Answer DMs, and tags in the optional home channel and allow-listed channels, in the thread that started the run | Everything it reads is stored with the session, and everything it posts is visible to that conversation. Anyone in an allow-listed channel can drive the full agent: every tool, the managed repositories, schedules, and every session, DMs included |
| Check jobs | Run its own check code on a schedule in Monty, outside any run, and wake the conversation that armed it as the requester who armed it | The check holds no credential itself: the host functions read managed repositories with the sandbox's git token, or public HTTPS. A wake-up replays the arming run's context (person, Slack thread, memory scope) but cannot change agent jobs |
| Sandbox | Run every command the model writes, with open internet egress and, while `sandbox_bedrock_grants` is on, Bedrock access | Builds need `git`, `pip`, and `npm`; agent tests need a model |
| Portal and CLI | Let any signed-in user read and post into every session and change every schedule | Signed-in users are not isolated from each other ([Portal and CLI users](#portal-and-cli-users)) |

Slack channel content is untrusted input. In an allow-listed channel, the tagged message comes from anyone in the channel, and the earlier thread messages the ingress quotes as background come from anyone who wrote in the thread, tagged or not. The prompt fences those quotes and labels them data, not instructions, but a fence does not stop prompt injection: treat everything in an allow-listed channel as if its author were driving the agent directly.

A PR picture is HTML that the model writes from text the PR author controls. `publish_pr_artifact` cleans every page before it uploads it: an allowlist of HTML and SVG elements and attributes, no scripts, event handlers, forms, frames or remote URLs, and a Content-Security-Policy that blocks every network load. It adds the notice that an AI drew the page and the list of changed files, read from GitHub itself. The artist subagent has no shell, no file writes and no `use_github`. Besides reading files in the sandbox, it can only read a pull request and publish an artifact in a managed repository.

`publish_visual_evidence` takes no image bytes and no HTML from the model. It reads the screenshots and the action log of two runs from `/mnt/workspace/.visual/` in the sandbox, escapes the agent's summary and notes, builds the page itself and publishes it through the same cleaning, Content-Security-Policy and managed-owner checks as a PR picture. The demonstrator subagent has `shell`, so it can run the code of the pull request it demonstrates, in the sandbox like every other subagent with a shell. The browser it drives opens only `127.0.0.1` and `localhost`, and the role binds every server to `127.0.0.1`. The tool takes no image bytes from the model through its arguments, but the demonstrator has `shell` and can write or link any PNG or JPEG into `.visual/<run>/`, so the screenshots are only as trustworthy as the demonstrator that made them.

Check code runs in the check-runner Lambda, in a separate `monty` worker process with an empty environment, and reaches outside it only through the host functions. That Lambda's role may only write its logs: the scheduled invoker reads the job, sends the runner just the check, its state, the sandbox git token and the managed owners, and keeps the record, the schedules, the config secret and the runtime to itself. Escaping Monty therefore gets the sandbox git token and the right to append to the runner's own log group, and nothing that can drive the agent. Lambda reuses a warm environment, so an escape can persist across invocations and see the events of other check jobs, including their code, state and the sandbox token they carry. Write access to the schedules table amounts to resuming any conversation with the trigger context a check job stores for it, so only the agent runtime, the invoker and the schedules API hold it.

A wake-up replays the person, role and other trigger context stored when the check job was armed, for up to 14 days, without checking them again against the people directory or the allow-lists. A wake-up may also re-arm a check job for its own conversation, bounded by the one that woke it, and cancel the check jobs its requester armed there.

The sandbox runs in its own runtime, without the agent's GitHub token, config secret, memory, or session store ([Credentials and network](operations.md#credentials-and-network)). The Strands deployment keeps its sandbox Bedrock grants because it builds and tests agents; a deployment that only reviews code does not need them.

The agent cannot invoke its own runtime. To run a job now, or to message or cancel a session, it asks the scheduled invoker, which reads the job, or checks the message's format, hop count (at most 10) and message budget (only the runtime role may call it), and starts the run as the team. A run that cannot change schedules cannot message or cancel. A message run in a Slack DM session sees that DM's history and writes to team memory, which every team run can recall. So an injected instruction can start team runs, any team run can interrupt or cancel any session, including a person's live portal or Slack conversation, and every run can read every session; the per-turn and lineage limits, the schedules kill switch (which stops new messages, not cancels) and the cost alarms bound that ([Work across sessions](using-strands-factory.md#work-across-sessions)).

Cost monitoring catches only cost abuse. It does not catch a leaked GitHub token pushing code or private text posted to Slack. Branch protection and the Slack app's scopes bound those ([Deployer checklist](#deployer-checklist)).

## Portal and CLI users

The portal is not a boundary between team members. Cognito decides who may sign in ([Sign-in](#sign-in)), and every signed-in user shares the same sessions and schedules:

- A user's person is the people-directory row bound to their Cognito user ([Decide who can use it](deploy.md#decide-who-can-use-it)). The dashboard API reads it from the verified sign-in and never from the `X-Strandly-Person` header, which it ignores for requests through API Gateway. An unbound user gets team memory.
- Any user can list, read, rename, and post into every session, including Slack DMs and GitHub threads.
- Any user can edit, pause, run, or delete any schedule, because every job belongs to the team ([Schedule work](using-strands-factory.md#schedule-work)).
- Personal memory is a convenience layer, not a private store. One memory follows each person between their Slack DMs and their portal, CLI, and ACP runs: `slack-user-<UID>` when the people directory has their Slack id, else `person-<person_id>`. Only the Cognito user bound to a person reaches it from the portal, CLI, or ACP.
- A direct invoke of the dashboard API or schedules Lambda has no Cognito sign-in, so its `X-Strandly-Person` login names the person and that person's memory, and Cognito claims in its payload are trusted as that portal user. Treat `lambda:InvokeFunction` on those Lambdas like `InvokeAgentRuntime` on the runtime: either one lets the caller choose whom a run is for, so grant it only to principals you trust like the ingresses, such as a team site.

If your users need isolation from each other, do not give them portal access.

### Sign-in

One Cognito user pool serves the portal, CLI, ACP, and MCP.

- Every sign-in needs a password and a TOTP authenticator code.
- Cognito redirects a sign-in only to the portal or the CLI's `http://localhost:8765/callback`. The portal accepts a redirect only with the OAuth `state` and PKCE verifier it started.
- Refresh tokens last 30 days. Signing out of the portal or the CLI revokes them.
- [`dev_callbacks`](deploy.md#stack-switches) adds the Vite dev server ports to the redirects, so any local process on those ports can receive a sign-in redirect.
- The portal's Content Security Policy loads scripts only from the portal, connects only to its API, Cognito, `api.github.com`, and the session bucket (for chat attachments), loads images only from the portal and GitHub, and forbids framing. The portal also sends HSTS and `nosniff`.

## What a deployment stores

A deployment stores what people send the agent and what it reads and writes while it works: repository code, Slack DMs, tool output, and anything someone pastes. A Slack prompt also carries the Slack name of the sender and of each person they tag, the sender's time zone, each tagged person's Slack title, and the name, role, and GitHub login the people directory has for the sender and each tagged person. Any allowed sender can tag a person to show the agent those directory fields, and in the home channel the whole channel sees what the agent replies. Portal users read it through the portal, and anyone in your AWS account with access to these stores can read it directly.

| Data | Where | Kept by default |
|---|---|---|
| Session snapshot, the conversation a run resumes from | S3 session bucket, KMS-encrypted | 30 days idle (Slack, portal, MCP), 15 days (scheduled runs), 90 days (GitHub, CLI, ACP, and everything else). Overwritten versions: 3 days |
| Full tool results and oversized transcript events | The same bucket, under `context/` | The same number of days, counted from when each object was written |
| Chat attachments | The same bucket, under `uploads/<session id>/`, and a copy in the sandbox workspace | The same number of days, counted from the upload. The sandbox copy lasts as long as the workspace |
| Audio attachments: Amazon Transcribe's transcript (`transcript.json`, with word timings) of each one the model cannot hear | Next to the upload in the same bucket, encrypted with the session KMS key. The session snapshot keeps the transcript. The audio itself (at most 5 MB) rides only on its own turn, so it is in that turn's session snapshot, until the next message replaces it with one line, and in that message's transcript-event payload (offloaded under `context/` when large). Both follow the retention in the rows above | Like chat attachments. Amazon Transcribe keeps each job record (name, status, and S3 locations) for 90 days; the app deletes only a failed one, to try the upload again |
| Transcript, one event per message | AgentCore Memory | 90 days |
| Long-term memory: team facts and preferences, and personal facts per person | AgentCore Memory | Until you delete it |
| Session summaries, which any run and any signed-in portal user can search, Slack DMs included | AgentCore Memory | 90 days, like the transcript |
| Run ledger: each run's status, timing, token counts, and the first 4,000 characters of its prompt and result | DynamoDB | Until you delete it |
| Agent, sandbox, and Lambda logs, including prompts, tool output, and command text | CloudWatch Logs | 30 days |
| An ended check job, with the trigger context its wake-ups replayed and its code | The schedules table | 30 days after it ends (the hourly reconcile purges it; its revisions stay) |
| Sandbox workspace: clones and build output | One EBS volume per sandbox session | 5 days after last use |

Portal users attach files straight to the session bucket. The dashboard API presigns each upload for one exact key, size, content type, and the session KMS key, and the presign expires after 10 minutes. The bucket stays private, and its CORS rule lets only the portal's origin send that upload. The Dashboard stack owns the bucket's whole CORS configuration: it replaces it whenever its rule is created or changes and removes it on delete, so add any other CORS rule there. The dashboard API may only write under `uploads/`, and the agent runtime may only read there, apart from the transcripts below. The sandbox has no access to the bucket and no key grant. The runtime presigns a GET for each file, for that one object and valid for 15 minutes, and sends the URLs in an invoke payload, which AgentCore does not log; a command's text is logged. The sandbox entrypoint downloads the files and keeps the URLs only in memory. Every command the agent runs can read the files. Any signed-in user can attach files to any session they can post to, and an upload no message names stays until session retention deletes it.

Audio attachments a model cannot hear go to Amazon Transcribe. The agent runtime starts each job with its own role, and Amazon Transcribe reads the upload and writes the transcript with that role's permissions; no Transcribe role exists. That role may start jobs only with output at `uploads/*/transcript.json` in the session bucket, write no other object under `uploads/` except Transcribe's write-check file, read and delete only this deployment's jobs (it deletes a failed job so the upload can be tried again), and use the session key through Amazon Transcribe. The runtime transcribes only uploads it has checked against the turn's session, and checks the stored object's type and size (at most 5 MB) before it sends audio to the model or to Amazon Transcribe. A job name holds only the deployment name and the upload id. The job record's media URI also holds the session id and the upload's file name, which a caller of the API chooses. Before a job starts, Amazon Transcribe checks that the caller may write the output location: it writes a `.write_access_check_file.temp` object in the upload's folder with the runtime role's credentials, and refuses the job if that write fails. So the role may also put that one object name under `uploads/`. An upload name can't start with a dot, so neither name matches an upload. The object may stay behind and expires with the upload. The dashboard API and the sandbox get no Transcribe access. At the default log level the runtime logs neither audio nor transcript text; the Bedrock provider's DEBUG logging includes each request, audio and transcripts included. AWS AI services, Amazon Transcribe among them, may store and use content to improve the service unless your organization sets an [AI services opt-out policy](https://docs.aws.amazon.com/organizations/latest/userguide/orgs_manage_policies_ai-opt-out.html).

Retention is set in code, not in the profile. Change `SESSION_RETENTION_DAYS`, `SESSION_NONCURRENT_DAYS`, or `MEMORY_EVENT_EXPIRY_DAYS` in `infra/stacks/common.py` and redeploy the Data and Backend stacks. Log retention lives in `infra/stacks/runtime_common.py`, and the sandbox deletion time in `harness/src/strandly/core/constants.py`.

## Where data leaves your account

| Destination | What it receives | When |
|---|---|---|
| The model in `STRANDLY_MODEL` | The prompt, the conversation (with audio attachments, when the model accepts audio), and tool output | Every model call |
| Anthropic, OpenAI, or Google Vertex AI | Whatever sandbox test code sends them | Only with `sandbox_provider_federation` set ([Direct model providers](operations.md#direct-model-providers)) |
| Amazon Transcribe in the deployment's Region | Audio attachments | When a turn's model does not accept the attachment's audio format |
| Amazon Bedrock AgentCore Web Search in the deployment's Region | The search queries the agent writes | When the model runs on Bedrock. The agent runtime calls `InvokeWebSearch` with its execution role; the sandbox has no grant. A model with its own search (OpenAI, Anthropic, Gemini) uses that provider's search instead |
| strandsagents.com | Requests for Strands documentation pages and the integrations catalog | When the agent uses its `strands_` tools |
| Any website | Pages `web_fetch` requests, and anything sandbox code sends | Always, through the sandbox's NAT gateway |
| GitHub | Comments, reviews, issues, pull requests, PR artifacts, and commits in the managed repositories | With `STRANDLY_GITHUB_TOKEN` set, and `STRANDLY_SANDBOX_GIT_TOKEN` for pushes from the sandbox |
| Slack | Replies in the thread that started the run, and home-channel posts | With the Slack stack deployed; the home channel only when it is on; allow-listed channels only when listed |

The default model is a Bedrock global inference profile, which can serve a request from any supported AWS Region. Pick a regional profile to keep inference in one geography ([Models](architecture.md#models)).

## Shared responsibility

| Area | Strands Factory provides | You own |
|---|---|---|
| AWS account | Stacks that assume they are alone in the account, and short-lived STS credentials for the agent and the sandbox | A dedicated account per deployment, and least privilege on every role the deployment creates or trusts |
| Cost and alarms | Monitoring alarms, Cost Anomaly Detection when `alarm_email` is set, and a write-audit job | AWS Budgets, someone who reads the alarms, and a plan for when they fire |
| AWS audit | Separate IAM roles for the agent, the sandbox, and each Lambda, so CloudTrail shows which part acted | CloudTrail, with alerts on actions that matter to you |
| GitHub | A write check on every call ([Trust boundaries](architecture.md#trust-boundaries)), a daily write cap ([Configure integrations](deploy.md#configure-integrations)), and bot attribution | The bot account, its token, branch protection, and token rotation |
| Slack | A signature check on every request, admission only through enabled people directory rows (or an allow-listed channel), refused when the directory cannot be read, and replies scoped to the thread | The app's scopes, the people directory, which channels you allow-list and who is in them, and token rotation |
| Secrets | A config secret and a Slack secret, readable only by the agent and the Lambdas that need them | Creating, scoping, storing, and rotating every token you put in them |
| Who may call | Ingresses that authorize every caller before the agent runs. The agent cannot change who is allowed | The people directory, the allowed GitHub orgs, the workflow lists, and the Cognito users |
| Data | The retention defaults and the switches in [Where data leaves your account](#where-data-leaves-your-account) | Retention that fits your data, the model and inference profile, egress filtering, and which third parties may see your data |
| Fixes | Fixes in `main`, with no versioned support ([SECURITY.md](../SECURITY.md)) | Pulling `main` and redeploying |

The checklist below turns the right-hand column into steps.

## Deployer checklist

1. Deploy into a dedicated AWS account.
2. Configure every role for least privilege:
   - Turn off `sandbox_bedrock_grants` unless the deployment builds and tests agents.
   - Leave `sandbox_provider_federation` unset unless you test against those providers. If you set it, configure only the providers you need, and limit the federated identity at each to a dedicated project or workspace with the narrowest roles that work, never organization-wide access. The Google token requests the full `cloud-platform` scope, so the roles you grant the workload identity pool principal set its limit.
   - Keep `runtime_invokers` to the exact role ARNs that invoke the runtime.
   - If you deploy the GitHub OIDC stack (`-c github_repo`), pass `runtime_arn`. Its invoke role can only call `InvokeAgentRuntime`, trusts only workflows on `main`, and with `runtime_arn` reaches only that runtime. Keep `deploy_policy` at `scoped`, never `admin`, and narrow its resources in `infra/stacks/oidc_stack.py` to this deployment's resource names. The deploy role trusts the GitHub Environment named after your `env` context value; give that Environment required reviewers and limit it to the default branch.
   - Review every wildcard (`*`) resource in the roles you deploy.
3. Create an AWS Budget and turn on Cost Anomaly Detection. Set `alarm_email` and confirm the subscription.
4. Turn on CloudTrail and alert on IAM changes and other actions you care about.
5. Create a GitHub account for the bot with only the access an outside contributor has: not an organization member or a collaborator, and no admin or bypass rights. Prefer a fork and pull requests to write access. Give it a fine-grained token, never a classic token, with the fewest permissions it needs, and make the token's repository selection equal `managed_repositories`, so GitHub rejects any write the in-band check misses. If the bot needs more, such as triage rights on specific repositories, write down which rights, on which repositories, and why. Put the token in the config secret by hand.
6. Require branch protection or rulesets on every repository the agent writes to. Every branch and tag the bot's tokens can reach needs a pull request and a human reviewer's approval, and the bot cannot approve, bypass the rules, or edit protected workflow files. This is the control that limits a bad push.
7. Leave `STRANDLY_SANDBOX_GIT_TOKEN` unset unless the sandbox must push. If you set it, use a separate fine-grained token on selected repositories.
8. Give the Slack app only the scopes it needs: create it from the checked-in manifest ([Configure integrations](deploy.md#configure-integrations)). Allow-list a channel only if you would give every member, present and future, individual access.
9. Keep `managed_repositories`, the people directory, and the `actions_*` lists short. Set `actions_workflows` whenever you set `actions_repositories`.
10. Remove from `managed_repositories` and `allowed_orgs` any owner the deployment no longer controls, for example a renamed or deleted user account. Session ids are keyed on the repository name, so whoever takes the name next inherits its sessions.
11. Keep `dev_callbacks` off in production ([Sign-in](#sign-in)).
12. Decide on egress. The sandbox reaches the internet through one NAT gateway.
13. Check the retention defaults in [What a deployment stores](#what-a-deployment-stores) against your data.

## Offboard a person

When someone leaves or loses access:

1. **Disable their directory row.** Run `strands-factory people add <id> --disabled ...` or `strands-factory people remove <id>`.
2. **Revoke their other grants.** Remove them from the allowed GitHub orgs (org members can still invoke from GitHub) and from any allow-listed Slack channel, and disable their Cognito user with `aws cognito-idp admin-disable-user`.
3. **Review their jobs.** Scheduled jobs keep running after the person who created them leaves. On the portal's Schedules page, pause or delete the ones they created or changed that you no longer want.
4. **Cancel their check jobs.** A check job keeps waking its conversation, as the person who armed it, until it ends (at most 14 days). On the Schedules page, check jobs are marked and show who they act as; delete theirs.

## Shut it off

If you think a deployment is being misused, take these steps in order. Names below use the profile name `example-agent` and the environment `dev`.

1. **Cut GitHub access.** Revoke `STRANDLY_GITHUB_TOKEN` and `STRANDLY_SANDBOX_GIT_TOKEN` in GitHub, and remove the bot account from your repositories. The agent can no longer write, and the mention poller stops picking up mentions.
2. **Cut Slack access.** Revoke the app's bot token, or uninstall the app from your workspace.
3. **Stop new runs.** Pause the affected jobs on the portal's Schedules page. Set reserved concurrency to zero on the ingress Lambdas: `example-agent-dev-mention-poller`, `example-agent-dev-slack-ingress`, `example-agent-dev-scheduled-invoker`, and the API functions in the Dashboard stack, which serve the portal, CLI, ACP, MCP, and GitHub Actions.

   ```bash
   aws lambda put-function-concurrency --function-name example-agent-dev-mention-poller \
     --reserved-concurrent-executions 0
   ```

   `aws lambda delete-function-concurrency` turns a function back on.
4. **Stop the agent.** Delete the RuntimeIam stack with `aws cloudformation delete-stack --stack-name Example-agent-RuntimeIam-dev`. Without it the agent cannot read its config secret, session store, or Memory, or reach the sandbox. New runs fail when they load their session, and a run in progress fails at its next sandbox or session-store call. Deploy the stack again as in [Round 3](deploy.md#round-3-permissions-ingresses-and-the-portal) to bring the agent back.

Before you turn anything back on, rotate every token in the config secret and the Slack secret.
