---
title: "Using Strands Factory"
description: "Reach a deployment's agent from the portal, the CLI, ACP, MCP, Slack, or GitHub, schedule recurring work, and see who can do what on each surface."
---

# Using Strands Factory

This page is for people who work with a deployed Strands Factory agent. It covers each surface you can reach it from, how sessions work, how to schedule work, and what each surface lets you do. To install the CLI and sign in, start with [Quickstart](quickstart.md).

## What can I ask it to do?

You ask in plain language. The agent picks a packaged skill when one fits the request, and you can name one to be explicit ("use the code-review skill on this PR").

| Skill | Use it to |
|---|---|
| `code-review` | Review a pull request with parallel specialist passes and post one deduplicated review |
| `first-response`, `triage` | Reproduce a new issue, find duplicates, and route it |
| `bug-verify` | Reproduce a bug report and post one evidence-backed comment |
| `implement` | Turn an issue into a pull request with tests and an independent review |
| `port` | Port a change between the Python and TypeScript SDKs |
| `dependabot-review` | Check whether a dependency bump breaks the repository |
| `integration-review` | Review an integrations catalog submission |
| `release-notes` | Draft release notes with a validated example per feature |
| `brief` | Summarize recent activity across your repositories |
| `pr-picture` | Draw a pull request as one page in its Artifacts tab, in the background |
| `visual-verify` | Run the base and the head of a web app in the sandbox and show their screenshots side by side in the PR's Artifacts tab |
| `diagrams`, `e2e-test`, `test-simplify`, `github` | Draw diagrams, run end-to-end tests, simplify a test suite, and use GitHub |

The agent searches the web with `web_search` (Amazon Bedrock AgentCore Web Search on Bedrock models, the provider's own search on OpenAI, Anthropic, and Gemini models) and reads pages with `web_fetch`. Search results carry no publication date, so name the period you mean ("this week", "November 2026") when recency matters.

Skills live in `harness/src/strandly/skills/`. The set is curated in code; an operator can add skill packs through the profile ([Deploy your own](deploy.md#extend-it)).

### PR pictures

`pr-picture` starts an artist subagent and does not wait for it. The artist reads the pull request, draws one HTML page of what it changes, and publishes it as the `PR Picture` [pull request artifact](https://blog.github.com/changelog/2026-12-15-pull-request-artifacts-public-preview/) of the head commit. An artist that finds that artifact already on the head commit stops without drawing. You hear back only when it fails.

A repository can add its own picture rules in `.agents/skills/pr-picture/SKILL.md`, for example a second page for API changes. The artist reads that file from the PR's base branch, so a PR cannot change the rules that draw it. Pull request artifacts are in public preview: to see the tab, turn on the preview under Feature preview in your GitHub settings.

### Visual verify

`visual-verify` starts a demonstrator subagent for a pull request that changes a user-facing web app. The demonstrator checks out the base and the head into separate directories, starts each build on `127.0.0.1` the way the repository's `AGENTS.md` or README (and a `## Demo` section in the PR or the docs, when there is one) says, drives the base in a headless browser with the `computer` tool, replays the same actions on the head, and publishes the `Visual Verify` artifact of the head commit with `publish_visual_evidence`. The page shows the base and head screenshot of each step side by side with the agent's notes, a short motion clip of each run's step below them when there is one, and marks the steps that differ. The screenshots and clips are embedded in the page, so it loads nothing, and the page goes through the same cleaning as a PR picture. You hear back with the link, or with the reason it failed.

Limits:

- It needs a web app that the agent can install and start inside the sandbox with no secrets or outside services. A PR with no runnable web UI, and a repository the deployment does not manage, are skipped.
- A step is marked as differing when its two screenshots are not identical, or when its two motion clips differ. The clips are compared by brightness, in a grey copy of each (256 levels), because the video codec's noise can move a flat colour of the shown clip's 256-colour palette to the next palette colour: a clip differs when some frame of one has a 4 x 4 pixel tile of which 4 pixels are more than 40 levels brighter or darker than every pixel the other clip shows in that place within 250 ms of the frame (an animation caught at another moment shows the same brightness in the same places; the comparison is over the time both clips cover, since a clip can be cut shorter than the other by the 6 s or 200 KB limit; `replay` waits for the base run's gaps, up to 6 s), so a clock, an animation or random data marks a step too. A change of colour that keeps the brightness is not seen in the clips, and a difference of less than 40 levels is not seen either; the screenshots, which are compared byte for byte, show the end state.
- The page keeps under 2 MB. The `computer` tool saves a JPEG copy of every screenshot for the page; when the images still do not fit, the page drops motion clips first (those of steps that differ last) and names them, then keeps the steps that differ and the steps with a note first, then the others in order, and names the steps it left out.
- Artifacts cannot play video, so motion is embedded as animated PNG (APNG), which browsers play in an `<img>`. The `computer` tool records every action's offset in the session video (`video_ms` in `actions.jsonl`; a run logged without it gets no clips). When the page is built, a script that the harness writes into the sandbox (`apng_clips.py`) cuts the video from the start of one action to the start of the next (a `wait` belongs to the action before it and has no clip of its own) with the ffmpeg that comes with Playwright, starting 150 ms early, at 400 pixels wide, with every frame the video has in the first second and then 8 frames per second (each shown for its real duration, so a change of 50 ms, such as a scrollbar that flashes while a menu opens, is in the clip), 256 colours, at most 6 seconds and 200 KB per clip, and joins the frames into `/mnt/workspace/.visual/<run>/clip-NN.png` (and a grey copy of them, `compare-NN.png`, that the comparison reads and the page does not show; the shown clip never runs past the end of its grey copy). A clip therefore starts just before the action's effect and ends just before the next action. The offsets are taken in the driver, on its own clock, when an action starts. The video's clock starts with its first frame, later than the driver's (860 to 900 ms in eight runs in the sandbox image), so the driver flashes the blank page black once at the start of a run (about 1.5 s) and the script finds the flash in the video to line the two clocks up, to within a frame or two. If the flash cannot be found in the video, the script assumes a lag of `DEFAULT_LAG_MS` (880 ms). The demonstrator is told to `wait` 2 to 4 seconds after an action that starts an animation. The browser shows scrollbars (Playwright hides them by default), so a page that flashes one is seen as a user sees it. The recording stays in the sandbox as `video.webm` and goes away with it.
- The page carries the same notice as a PR picture, that an AI drew it from the pull request text.

### How code reviews test behavior

For suspected regressions, the adversarial reviewer runs the same experiment and inputs against
fixed base and head commits in separate source copies. It includes a legitimate success case and
records outputs, exit codes, repetitions, and execution limits. If a comparison cannot run, the
review leaves the regression claim unverified.

Behavioral reviews also cover the affected-package suites and relevant boundary, failure, and
operation-sequence cases. Focused experiments do not replace that coverage. Explicit review limits
still apply, and the review identifies blocked checks and untested integrations or platforms.

### How code reviews write findings

Each inline finding stands on its own. It names the caller and triggering input, the expected and
observed behavior, and the consequence, then suggests a fix for the cause. Confirmed defects are
stated directly; optional improvements stay suggestions.

A finding shows at most 15 lines. Reproduction details (revisions, setup, commands or inputs,
results, controls) sit in a collapsed block in the same comment, and a finding based only on
reading the source says that no reproduction ran. Limits that change a finding's impact or
confidence stay visible. The [code-review skill](../harness/src/strandly/skills/code-review/SKILL.md)
defines the full rules.

## Which surface should I use?

Use the portal or the CLI for anything interactive. Use Slack for quick questions from your phone. Use a GitHub `@mention` when the work belongs to an issue or pull request, because the result lands there.

| Surface | How you reach it | Who can use it |
|---|---|---|
| Portal | The deployment's portal URL in a browser | Anyone with a portal (Cognito) account |
| CLI `chat`, `sessions` | The client CLI, after `login` | Same as the portal |
| ACP | Your editor launches `<cli> acp` | Same as the portal |
| MCP | Your MCP client launches `<cli> mcp` | Same as the portal |
| MCP, direct | `<cli> mcp --agentcore` with AWS credentials | Callers with `InvokeAgentRuntime` on the runtime |
| Slack | A direct message to the bot, or a tag in the home channel or an allow-listed channel | Slack users in the people directory; in an allow-listed channel, every member |
| GitHub | `@<handle>` in an issue, pull request, or comment | GitHub users in the people directory or in an allowed org |
| GitHub Actions | The Strands Factory action in a workflow | Default-branch workflows in repositories the deployment allows |

Ingresses check authorization before the agent sees a request, so the agent itself cannot widen who gets in. See [Architecture](architecture.md#trust-boundaries).

## Portal

The portal is the deployment's web app. You sign in with the account your operator created for you. Your first sign-in asks you to register an authenticator app (TOTP); every sign-in after that asks for its code.

- **Today, Pulls, Issues:** your repositories' open work, read from GitHub in the browser with your own GitHub token. That token never leaves the browser.
- **Strandly:** start a chat, watch a run's events stream in, rename sessions, cancel a run, and open the work products (reviews, comments, pull requests) a run produced. Text of three or more characters in the Sessions box filters the list and also searches past sessions (see [Work across sessions](#work-across-sessions)).
- **Schedules:** create, edit, pause, resume, run, revert, and delete scheduled jobs.
- **Settings, Who are you?:** your GitHub login, which the portal sends with every request (see [Tell the agent who you are](#tell-the-agent-who-you-are)). **Use my GitHub login** fills it from your GitHub token in the browser.

A chat turn can run for many minutes. The portal launches it detached and polls for events, so closing the tab does not stop the run.

The model field under the chat input chooses the model and effort for your next turns. Leave it empty to run the deployment's model, or type any [harness model string](architecture.md#models); the suggestions are examples, not a list. Leave **Effort** empty for the model's default. When the harness cannot build your choice, the chat shows its reason and no turn starts. The browser remembers your choice. You can switch models between turns of one session: the next turn replays the conversation to the new model, which starts with a cold prompt cache. Each run records its model and effort, and the chat shows the newest run's model.

### Attach files

To give the agent files with your message, drop them on the chat, pick them with the paperclip button, or paste them into the message box. A file copied in Finder or Explorer may paste as its name instead; drop it or use the paperclip. Each file uploads as soon as you add it and shows its progress under the box. **Send** stays off while a file uploads and while a failed one is listed; remove a file with its **x**.

| Limit | Value |
|---|---|
| Size of one file | 10 MB |
| Files in one message | 10 |
| Total size of one message's files | 25 MB |

The agent finds each file in its sandbox at `/mnt/workspace/uploads/<upload id>/<file name>`, and the turn tells it each file's name, size, type, and path. The sandbox downloads the files while the agent starts, and the agent's first sandbox command waits until they arrive. A turn that a new message supersedes before it starts hands its files to that message's turn. The agent reads the files with its own tools; they do not go into the prompt. The message whose turn copied the files keeps a line with their paths, so later turns can find them again. A file that does not reach the sandbox is named in the turn, and the agent tells you. Characters in a file name that are unsafe in a path become `_`. Attachments are kept like the rest of the session ([What a deployment stores](security.md#what-a-deployment-stores)).

### Send audio

To record a voice message, select the microphone button next to the paperclip and allow the browser to use your microphone. The line above the message box shows the recording time. Select the button again to stop, or **Cancel** to discard the recording. Escape also discards it while the focus is in the message area. A recording stops by itself after 5 minutes. When you stop, the recording attaches to your message like any other file, and you can send it with or without text.

Any audio file you attach goes the same way, from the portal or through the API. The agent's model decides how it gets the audio:

- When the model accepts the file's audio format, it gets the audio itself. The Strands model info (`accepted_mime_types`) lists which models do: Amazon Nova 2 Lite on Bedrock now, and GPT-6.3 Astra once [strands-agents/harness-sdk#7067](https://github.com/strands-agents/harness-sdk/pull/7067) ships.
- Every other model, including one the Strands model info doesn't know, gets a transcript. The agent runtime sends the file to Amazon Transcribe and gives the model the text, labeled as a transcript of the attached audio. A transcript can contain recognition errors. The turn waits up to 3 minutes for it, and the line above the message box says it is transcribing.
- When a model's model info claims audio but its provider refuses the audio block, the runtime transcribes the file and retries the call with the transcript, so the turn still runs.

The model gets each recording up to 5 MB, in WebM, Ogg, MP4, M4A, MP3, WAV, or FLAC. A larger file, a failed transcription, or a deployment without Amazon Transcribe still copies the file into the sandbox, and the model gets a line saying why it can't hear the audio, so it can tell you. The audio goes to the model only with the message it came with; later turns keep the model's answer, and the transcript when there is one, but not the audio. When you send a new message while a transcript is pending, the new turn picks up the transcript.

Amazon Transcribe identifies the language of each recording among [the languages it supports](https://docs.aws.amazon.com/transcribe/latest/dg/supported-languages.html). To fix the language, or to limit the choice to a few, set [`transcribe_languages`](deploy.md#stack-switches). The portal records in the browser's own format: WebM in Chrome, Edge, and Firefox, and MP4 in Safari. A browser without `MediaRecorder` shows an error instead of recording.

## CLI

The client CLI has the same commands for every deployment. Replace `strandly-example` with your deployment's command name.

| Command | What it does |
|---|---|
| `login`, `logout` | Browser sign-in, then `identity --verify`; sign out and revoke the refresh token |
| `whoami` | Show the deployment, token expiry, who you are, and the person the deployment maps you to |
| `identity [--verify \| --github LOGIN \| --clear]` | Show who you are; verify it with GitHub; set it by hand; forget it |
| `chat [-p TEXT] [-s SESSION]` | Interactive chat, or one turn with `-p` |
| `sessions [ID] [--json] [--tools]` | List recent sessions, or print one transcript |
| `acp` | ACP agent over stdio |
| `mcp [--agentcore]` | MCP server over stdio |

Run `login` again when its refresh token expires ([Sign-in](security.md#sign-in)). `login` listens on `http://localhost:8765/callback` for the browser redirect, so port 8765 must be free.

## Tell the agent who you are

The agent knows who you are from your sign-in: an operator binds your Cognito user to your row in the people directory ([Decide who can use it](deploy.md#decide-who-can-use-it)). Your client also sends a GitHub login in the header `X-Strandly-Person: github:<login>`, which never selects your person ([Portal and CLI users](security.md#portal-and-cli-users)).

- `identity --verify` (and `login`) reads a GitHub token from `gh auth token` or `GITHUB_TOKEN`, asks GitHub `GET /user` from your machine, and saves the login next to the login cache. The token goes only to GitHub; the client never stores it or sends it to the deployment.
- `identity --github LOGIN` sets the login by hand, unverified.

When your Cognito user is bound to an enabled person:

- The agent sees who you are for the whole conversation, introduced the same way as in Slack and GitHub runs.
- Schedules you create or change from a portal, CLI or ACP chat record you (`person:<person_id>`) and your login as the requester, and session titles record who set them.
- Memory works as in your Slack DMs: the run recalls your personal memory and the team's, and what it learns stays in your personal memory. With a Slack id in the directory, that is the memory your DMs use.

Without a binding, runs use team memory, and schedules you create from portal or CLI chat record your Cognito user.

## ACP and MCP

Both run as stdio subprocesses of your client and talk to the deployed agent over HTTPS with your login.

**MCP** exposes `ask` and `session`. `ask` takes a prompt and an optional session. Omit the session for a private scratch thread, pass a session id to continue one, or pass a GitHub issue or pull request URL to join the agent's thread for that item (the same thread its `@mentions` use).

**ACP** is remote task delegation, not a local coding agent. The agent works in its deployed workspace; your local files are not synced or mounted. There is no per-tool approval: a prompt can lead to remote actions within the deployment's policy. If your client requires per-tool approval or local read-only enforcement, do not use ACP mode.

## Slack

Send the bot a direct message. The agent reacts to acknowledge it, works, and replies in the thread.

- One session per thread. Reply in the thread to continue; start a new DM for a new session.
- When you write in a thread, the agent also gets the thread's first message and up to ten earlier replies as quoted background. It skips messages that start with `//`, its own replies, and replies that tagged it, and treats the quotes as information, not as requests. If Slack refuses the history, or the thread is very long, it may see only the first message or only yours.
- The agent sees who you tag: their Slack name and title, and their role and GitHub login from the [people directory](deploy.md#decide-who-can-use-it). It can tag them back. It acts only for you.
- Personal memory: facts the agent learns in your DMs are stored under your Slack identity, apart from team memory. Your portal, CLI and ACP runs share them ([Tell the agent who you are](#tell-the-agent-who-you-are)). Your DMs are not private: every portal user can read every session, Slack DMs included ([Portal and CLI users](security.md#portal-and-cli-users)).
- Buttons are not supported, and the agent answers only in DMs, the home channel, and allow-listed channels. Without either channel setting, it posts to Slack only in runs that came from a DM.

### Home channel

An operator can give the team one home channel ([Configure integrations](deploy.md#configure-integrations)). It is off by default. Once it is on:

- The agent notifies maintainers there with one short title line and the details in that message's thread. It posts only what maintainers need to know or act on, keeps one thread per topic, and batches minor updates. These rules are prompt guidance; nothing in code caps or deduplicates posts.
- Scheduled jobs whose results go to the home channel, and monitoring alarms, use the same title and thread format.
- Tag the agent (`@` its name) to talk to it there, including inside a notification's thread. It ignores untagged messages, messages that start with `//`, and messages that open by addressing someone else. In a DM, every message still reaches it.
- When you tag the agent in a notification's thread, it starts with that notification's title, details, and the session it came from. The thread then works like a DM thread: one session, and it answers in the thread.
- Home-channel threads feed team memory, never personal memory. A person's runs in a DM cannot post to the home channel. A run another session's message starts in a DM session acts as the team: it sees that DM's history, can post to the home channel when it is on, and never replies in the DM ([Work across sessions](#work-across-sessions)).

### Allow-listed channels

An operator can list channels whose members may all tag the agent ([Configure integrations](deploy.md#configure-integrations)). It is off by default.

- Any member of the workspace who tags the agent in a listed channel gets the same agent a team member gets, with every tool, even without a people-directory row. A person whose directory row is disabled is still refused, as is anyone while the directory cannot be read, and a member of another workspace in a shared channel, or anyone Slack does not name a workspace for in a channel shared with another organization, unless they have individual access.
- Someone without a directory row runs as their Slack id and Slack name, with no role. Nobody gets elevated rights from the channel.
- It follows the home channel's rules: only tagged messages reach the agent, `//` messages and messages addressed to someone else are ignored, each thread is one session that anyone in it can continue, and threads feed team memory, never personal memory.
- The agent replies only in the thread it was tagged in and reacts only in that channel. With a home channel on, it can also post notifications there, as from any channel. A scheduled job created there reports to the home channel, or stays in its session, never in the listed channel.
- DMs still need individual access, and so does the home channel even if it is listed, whether or not the home channel is on.

## GitHub

Mention the agent's handle in an issue, pull request, or comment:

```text
@strandly-example please review this PR, focusing on the retry logic
```

A poller checks GitHub notifications every five minutes by default, so expect a short delay before the agent reacts. It answers mentions only in repositories in the deployment's `managed_repositories` list; it marks any other mention read and skips it. Each issue or pull request has one session, whichever surface touches it, so a later mention continues where the last one left off.

The agent writes only to repositories in the deployment's `managed_repositories` list. Every GitHub mutation goes through a guarded tool that checks the target owner and attributes the write to the bot account, never to you.

## GitHub Actions

A workflow calls the agent with the [Strands Factory action](../action/action.yml). The action requests the job's GitHub OIDC token, so the caller stores no secret and needs only `permissions: id-token: write`. This workflow triages every new issue:

```yaml
name: Triage new issues
on:
  issues:
    types: [opened]
permissions:
  id-token: write
jobs:
  triage:
    runs-on: ubuntu-latest
    steps:
      - uses: strands-agents/devtools/strands-factory/action@main # pin a commit SHA
        with:
          url: https://abc123.execute-api.us-west-2.amazonaws.com
          prompt: |
            Use the triage skill on this issue. Label it and post one comment.
```

| Input | Default | Meaning |
|---|---|---|
| `url` | required | The deployment's API endpoint (the Dashboard stack's `ApiURL` output) |
| `prompt` | required | Free-form text: name the skills to use and add your instructions |
| `session` | the event's item | `issue:<n>`, `pr:<n>`, or `discussion:<n>` joins that item's session in the calling repository; another key (letters, digits, `-`, `_`) names a session of the repository; with no item, each run gets its own session |
| `wait` | `false` | Poll until the run ends and set the `result` output |
| `timeout` | `1800` | Seconds to wait for the launch and, with `wait`, the run |
| `audience` | `strandly` | The OIDC audience the deployment accepts |

The action outputs `status`, `session_id`, `task_id`, and, with `wait`, `result`. A failed or cancelled run fails the step. A poll reads only a task the agent runtime started on that session; any other task id gets HTTP 404, as does a task the runtime no longer holds because its instance was replaced.

The deployment admits a call only when all of these hold, checked from the token's verified claims:

- The repository matches the deployment's allow-list ([`actions_repositories`](deploy.md#stack-switches)).
- The run is on the deployment's default branch ([`actions_default_branch`](deploy.md#stack-switches)), and the workflow file comes from that branch of the same repository.
- The event is not `pull_request` or `pull_request_target`. A token cannot tell a fork's pull request apart, so pull request triggers are denied; use `issues`, `issue_comment`, `workflow_dispatch`, or `schedule`.
- The workflow is on the deployment's workflow allow-list ([`actions_workflows`](deploy.md#stack-switches)), when it has one.

The run is recorded with the trigger `github-actions:<owner>/<repo>/<workflow file>`, and the agent sees the repository, workflow, run, and actor. A run on an issue shares that issue's session with mentions. Keep untrusted text out of `prompt`: pass the issue number through `session` and let the agent read the issue, rather than pasting its body into the prompt.

## Schedule work

You schedule work by asking for it ("every weekday at 9:00 Istanbul time, triage new issues in strands-agents/sdk-python") or in the portal's Schedules page. A job has a prompt, an optional skill, a schedule, a timezone, and a session mode.

![How a schedule runs. A verified requester asks for a job in Slack, GitHub, or portal chat. The agent's schedule tool saves the job in the schedules table, the source of truth, and creates one EventBridge schedule for it. When the schedule fires, the scheduled invoker re-reads the job, skips it if it is paused or deleted, and invokes a new agent run in the job's session (daily, single, or per-run), which posts its results to the job's Slack thread or GitHub issue when it has one.](assets/diagrams/schedules-lifecycle.svg)

*The table, not the timer, decides whether a job runs. The portal's Schedules page writes to the same table.*

| Session mode | Each run |
|---|---|
| `daily` (default) | Shares a session with other runs on the same day |
| `single` | Continues one long-lived session |
| `per-run` | Starts a fresh session |

```mermaid
stateDiagram-v2
    direction LR
    [*] --> active: create
    [*] --> paused: create paused (portal)
    paused --> active: resume
    active --> paused: pause
    active --> completed: one-time job fires
    active --> expired: expires_at passes
    completed --> [*]
    expired --> active: resume
    expired --> [*]
```

The schedule is the source of truth at fire time: a paused or deleted job never runs, even if its timer still exists. Each job keeps a revision history, and the portal can revert to an earlier revision.

Every job belongs to the team. Any verified requester and any scheduled run can create, change, pause, resume, or delete any job; a run without a verified requester can only list jobs. `created_by`, `updated_by`, and the revision history record who made each change, for audit only; each revision also records the request it came from (surface and trigger id).

On every surface, a recurring job repeats at most once an hour and expires at most 90 days after it is created, changed, or resumed, and the team holds at most 100 active jobs ([`schedules_max_active`](deploy.md#stack-switches)). An expiry set later than that, or removed, becomes 90 days from now. Resume an expired job to run it for another 90 days.

| | Through the agent (Slack, GitHub, portal chat, scheduled runs) | Portal Schedules page |
|---|---|---|
| Prompt length | 8,000 characters | 20,000 characters |
| Run now | At most every 15 minutes per job, never from a scheduled run | Any time |

A recurring job saved under an older, shorter minimum interval keeps running on its schedule. Anyone can pause or delete it; a change or resume that keeps the faster schedule is refused, so set one that runs at most hourly first.

A job takes effect as soon as it is saved, whether it came from Slack, GitHub, or the portal. A GitHub Actions run can create or change jobs only when the operator opts its repository in ([`actions_schedule_repositories`](deploy.md#stack-switches)). A scheduled job never posts to a Slack DM. In Slack it posts only to the home channel when it is on: to the home-channel thread the request came from, or as a new notification. A job asked for from a DM reports to the home channel, and with the home channel off its result stays in the run's session, where the portal shows it. Its GitHub destination is the item where it was created or one in a repository of the deployment's allowed owners. The portal Schedules page and the schedules API can keep or clear a job's Slack destination but never set one; they can name a GitHub issue, PR or discussion. Each run checks its Slack destination again, and a run whose job stores any other Slack destination, such as a DM from an older job, posts nowhere.

The agent can schedule itself. A scheduled run acts as the team: it uses team memory, the agent's limits above, and its job's notify destination as its origin, so a follow-up job it creates reports to the same home-channel thread or GitHub item. A one-time job it creates must be at least 15 minutes away and it never runs a job now. Each run's prompt names its job, and the run can pause that job, for example when its goal is done. The revision history records each change a run made as coming from that job's run.

## Wait for something

A run lives at most 8 hours, so the agent never waits inside one. To wait on something outside the sandbox (CI, a pull request review, a deploy, any URL), it arms a **check job** with the `schedule` tool (`create` with `check`) and ends its turn. A check job is a scheduled job that runs a short Python check instead of the agent. Its own EventBridge Scheduler schedule fires every few minutes; the scheduled invoker runs the check in the check-runner Lambda, in the [Monty](https://github.com/pydantic/monty) interpreter, with no model and no sandbox. When the check fires, the invoker starts a new turn in the conversation that armed it, and that turn gets the check's summary. Nothing runs when there is nothing to check. The agent uses this to see its own pull requests through CI and review (`skills/_shared/pr-babysit.md`).

A run the 8-hour limit would cut off continues on its own. The limit counts from the first invocation of the session's microVM, and a session that keeps getting messages keeps its microVM, so even a short run can start close to it. When a run is still going 15 minutes before the limit, the harness arms a `lifetime-continuation` check job for its conversation that fires 2 minutes after the limit. The wake-up reaches a fresh microVM, which resumes from the session snapshot (saved after every message), and tells the agent to verify what already landed before repeating any write. A run that ends on its own, or that someone stops, deletes the job; so does a Stop after the cut-off or a new message from a person in that conversation. A continuation whose check first runs more than 30 minutes late (the schedules kill switch was on), or that expires undelivered, ends quietly instead of resuming an old run. A chain gets at most 2 continuations, and like any check job armed from a wake-up, a continuation can't outlive or out-wake the job that woke its run, so no conversation keeps waking itself. Like any check job, a continuation needs a person behind the run, so scheduled and message-started runs still stop at the limit. Background tasks and subagents in flight are lost; a sandbox command keeps running on the sandbox until its own timeout (`harness/src/strandly/serve/lifetime.py`).

- **Who it acts as.** An agent job acts as the team. A check job acts as the requester who armed it, in that conversation: its wake-up replays the arming run's trigger context (the same Slack thread, person, role, memory scope, and model), as stored, for up to 14 days, without re-checking them. The Schedules page shows which is which, and the job's `created_by` is that requester. A wake-up is marked with `watchId`, never interrupts a running turn (`queueStrategy: "reject"`; a busy conversation gets it on the job's next firing), and may not create or change agent jobs, or message or cancel sessions. It may re-arm a check for its own conversation, but not past the one that woke it.
- **What a check can reach.** Only these host functions: `github_get` (REST reads of repositories the deployment manages, with the sandbox's git token), `pr_status` (a compact snapshot of one pull request), `http_get` (HTTPS to public addresses only, no credentials), and `now`. The check runs in a separate `monty` worker process with an empty environment and has no filesystem, environment, network, or process access of its own. Each run is limited to 60 seconds and 30 requests, and its `state` (up to 16 KB) carries over to the next run.
- **GitHub rate limits.** GitHub answers are cached by ETag, and an unchanged answer doesn't count against the limit. A rate-limited check waits until the limit lifts and doesn't count as an error. A check that reads GitHub needs `STRANDLY_SANDBOX_GIT_TOKEN`; without it the agent can't arm one.
- **Limits.** A check runs every 1 minute to 24 hours (default 5 minutes). It lasts up to 14 days (default 3) and wakes the conversation up to 50 times (default 10). A conversation can hold 10 active check jobs and the deployment 200; they don't count against the 100 agent jobs. Three failed checks in a row end the job and wake the conversation with the error; an expired job wakes it once to say so, and its schedule deletes itself a day later.
- **What you can do with one.** It is armed and then runs to its end: it can't be paused, edited, or run now. Cancel it by deleting it, from the agent or the Schedules page. The schedules kill switch (`STRANDLY_SCHEDULES_ENABLED`) stops check jobs too.

## Who can do what

| Action | Portal and CLI | Slack | GitHub | GitHub Actions | Scheduled or message-started run |
|---|---|---|---|---|---|
| Chat with the agent | Yes | Yes | Yes | Yes | Not applicable |
| See all sessions | Yes | No, but the agent can read any session | No, but the agent can read any session | No, but the agent can read any session | The agent can read any session |
| Agent messages or cancels sessions | Yes | Yes | Yes | Opted-in repositories only | Yes, up to 10 hops |
| Agent writes to GitHub | Managed repositories only | Managed repositories only | Managed repositories only | Managed repositories only | Managed repositories only |
| Agent posts to Slack | No | Reply in thread | No | No, unless home channel is on | Home channel only, when it is on; never a DM or an allow-listed channel |
| Create schedules | Yes (ACP: with a bound person) | Yes | Yes | Opted-in repositories only | Yes |
| Edit any schedule | Yes | Yes | Yes | Opted-in repositories only | Yes |
| Change who is allowed | No (operator only) | No | No | No | No |

Nobody can change the allow-lists or the people directory through the agent. Only the operator edits them (see [Deploy your own](deploy.md#decide-who-can-use-it)).
