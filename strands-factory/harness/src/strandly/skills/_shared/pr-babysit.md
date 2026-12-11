# PR babysitting (CI + automated review)

`implement`, `port`, and `test-simplify` don't stop at "PR opened": they see it through CI and the
automated review without blocking the turn. Pushing fixes to the PR's branch and replying on its
threads are part of the original ask; any other write still needs confirmation.

**Arm a timer, don't wait.** `shell` with `_background_execution: true`, `command: "sleep 300"`,
`timeout: 360` (later rounds `sleep 600` / `660`). Keep working or end the turn naming what you
wait on — the result wakes you. One timer covers every PR this run opened. The sleep is only a
clock: read GitHub with `use_github` on wake, never from the shell. Only the top-level agent can
background, so a subagent returns the PR URL and says it needs babysitting per this file.

**On wake**, run this status query and diff it against the last one; fetch bodies by `id` only for
what's new.

```graphql
query($o:String!,$r:String!,$n:Int!){repository(owner:$o,name:$r){pullRequest(number:$n){
  state headRefOid
  commits(last:1){nodes{commit{statusCheckRollup{state contexts(first:100){nodes{
    ...on CheckRun{name status conclusion databaseId} ...on StatusContext{context state}}}}}}}
  reviews(last:10){nodes{id author{login} state submittedAt commit{oid}}}
  comments(last:10){nodes{id author{login} createdAt}}
  reviewThreads(last:50){nodes{id isResolved isOutdated comments(first:1){nodes{author{login} path line}}}}}}}
```

**Act on what's new**, one fix commit per wake:

- **CI red** → REST `/repos/{o}/{r}/actions/jobs/{databaseId}/logs` (whole log; grep it in the
  sandbox). Your change → fix, test, local gates, push. Unrelated (flake, infra) → the log line goes
  in your report. Policy checks (bot-approval counts, human sign-off, labels) aren't yours — ignore.
- **No checks** → a fork PR's run may await maintainer approval
  (`/repos/{o}/{r}/actions/runs?head_sha=<sha>` → `conclusion: action_required`). Tell the
  requester; don't wait on CI until it's approved.
- **Automated review** (in `strands-agents` repos: `github-actions`, a review plus an `Assessment:`
  comment, ~5 min after each push) → treat it like your `code-review/reviewer` pass: fix real
  findings and reply on the thread with the fixing SHA; disagree → reply with the reason. The
  reviewer resolves its own threads, not you.
- **Human review** → address it when clear and in scope; design calls and questions go back to the
  requester, never guessed.
- **Still pending** → re-arm.

The sandbox may be fresh on wake: re-clone your branch before editing; never force-push over
someone else's commits.

**Stop** at the first of: head checks green (policy aside) and its automated review has nothing
unaddressed — no automated review within ~15 min of a push means the repo has none; PR merged or
closed, or the requester says stop; 3 fix rounds or ~2 h, per run, not per PR. Then report once:
CI status, findings fixed / disputed / open, what needs a human. No status comments on the PR.
