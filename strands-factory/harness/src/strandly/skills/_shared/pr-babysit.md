# PR babysitting (CI + reviews)

Every PR you open or push to is seen through CI and review without keeping a run alive, whatever
the skill or the ask: a port, a rebase, a fix someone asked for, a follow-up PR. Pushing fixes to
the PR's branch and replying on its threads are part of the original ask; any other write still
needs confirmation.

**Arm a check job, then end the turn.** Right after opening the PR, `schedule(action="create",
name="<repo>#<n>", check=<the check below>, max_fires=50, expires_at=<now + 14 days>)`, say what
you're waiting on, and stop. Don't take the defaults (3 days, 10 wake-ups): every settled CI run
and every comment from someone else can use a wake-up, so a PR with a rebase or a second review
round runs out, and the comments after that go unanswered. Each wake-up is a new turn in this
conversation, with its own 8-hour budget, whatever happened in between: CI finishing, the automated
review, a human comment days later. One check job per PR; it stays armed across your pushes and
ends itself when the PR is merged or closed. Pushing to a PR in a run that didn't open it (a rebase
or a fix someone asked for)? Run `schedule(action="list")` first, and arm a job the same way when
no `<repo>#<n>` job is active. Only the top-level agent has `schedule`: a subagent that opens a PR
returns its URL and says it needs babysitting per this file. No `schedule` tool (a local run), a run
with no person behind it (a scheduled or message-started one: a check job acts as a person, never
the team), or `schedule` refuses the check (a 403 from GitHub means the deployment's token can't
read the repository)? Tell the requester the PR isn't watched, then fall back to a background
`shell` `sleep 300` as a timer. On each wake, read CI **and** reviews, comments and review threads
with the `use_github` query under **On a wake-up**, not CI alone; act on what's new, and start the next timer until done. A timer
dies with the run, so say what is still open when the run ends.

```python
pr = await pr_status("OWNER/REPO", NUMBER)
me = "YOUR_LOGIN"  # your GitHub login, so your own replies don't wake you
marks = state.get("marks", {})  # highest id seen per list, so state stays small
top, who = {}, {}
for kind in ("reviews", "comments", "review_comments"):
    top[kind] = marks.get(kind, 0)
    for i in pr[kind]:
        top[kind] = max(top[kind], i["id"])
        if i["id"] > marks.get(kind, 0) and i["author"] != me:
            who[i["author"]] = who.get(i["author"], 0) + 1
running = [c["name"] for c in pr["checks"] if c["status"] != "completed"]
# Only these count as green; action_required, startup_failure, stale and the rest do not.
failed = [c["name"] for c in pr["checks"] if c["conclusion"] not in ("success", "neutral", "skipped")]
settled = bool(pr["checks"]) and not running
lines = []
if who:
    lines.append("New review activity from " + ", ".join(f"{a} ({n})" for a, n in who.items()))
if settled and state.get("ci_sha") != pr["head_sha"]:
    lines.append(f"CI finished on {pr['head_sha'][:7]}: " + ("not green: " + ", ".join(failed) if failed else "all green"))
if pr["state"] != "open":
    lines.append("The PR was merged." if pr["merged"] else "The PR was closed.")
{"fire": bool(lines), "done": pr["state"] != "open", "summary": "\n".join(lines),
 "state": {"marks": top, "ci_sha": pr["head_sha"] if settled else state.get("ci_sha")}}
```

The first run (at arm time) marks what's already there as seen, so only new activity wakes you.
A GitHub rate limit pauses the check until it lifts; it doesn't count as an error.

**On a wake-up**, read the details with one `use_github` query; fetch bodies by `id` only for
what's new:

```graphql
query($o:String!,$r:String!,$n:Int!){repository(owner:$o,name:$r){pullRequest(number:$n){
  state headRefOid
  commits(last:1){nodes{commit{statusCheckRollup{state contexts(first:100){nodes{
    ...on CheckRun{name status conclusion databaseId} ...on StatusContext{context state}}}}}}}
  reviews(last:10){nodes{id author{login} state submittedAt commit{oid}}}
  comments(last:10){nodes{id author{login} createdAt}}
  reviewThreads(last:50){nodes{id isResolved isOutdated comments(first:1){nodes{author{login} path line}}}}}}}
```

**Act on what's new**, one fix commit per wake-up:

- **CI red** → REST `/repos/{o}/{r}/actions/jobs/{databaseId}/logs` (whole log; grep it in the
  sandbox). Your change → fix, test, local gates, push. Unrelated (flake, infra) → the log line goes
  in your report. Policy checks (bot-approval counts, human sign-off, labels) aren't yours: ignore
  them.
- **No checks** → a fork PR's run may await maintainer approval
  (`/repos/{o}/{r}/actions/runs?head_sha=<sha>` → `conclusion: action_required`). Tell the
  requester; the check fires once CI runs.
- **Automated review** (in `strands-agents` repos: `github-actions`, a review plus an `Assessment:`
  comment, ~5 min after each push) → treat it like your `code-review/reviewer` pass: fix real
  findings and reply on the thread with the fixing SHA; disagree → reply with the reason. The
  reviewer resolves its own threads, not you.
- **Human review** → address it when clear and in scope; design calls and questions go back to the
  requester, never guessed.

The sandbox may be fresh on a wake-up: re-clone your branch before editing; never force-push over
someone else's commits. Stop pushing after 3 fix rounds on the same failure and hand it to the
requester.

**Done means no loose ends:** the head is green (policy checks aside), and every review thread and
comment has your answer: fixed (reply with the SHA), disputed (reply with the reason), or handed to
the requester (an @mention with the exact choice). Their answer to one you handed back is new
activity: act on it. **Report once** when you get there: CI status, findings fixed / disputed /
open, what needs a human. Leave the check job armed for later feedback. No status comments on the
PR beyond that report.
