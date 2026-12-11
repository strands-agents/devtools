# Babysitting a PR you opened

A PR isn't done when it's opened. See it through CI and the automated review, without blocking
the turn on either.

**Arm a timer, don't wait.** Dispatch `shell` with `_background_execution: true`,
`command: "sleep 300"`, `timeout: 360` (later rounds: `sleep 600`, `timeout: 660`). Keep working,
or end the turn saying what you're waiting on; the timer's result wakes you. One timer at a time.
The sleep is only a clock: check GitHub with `use_github` on wake, never from the shell. Only the
top-level agent can background a call, so a subagent that opens a PR returns its URL and leaves
the babysitting to its parent.

**On each wake, run one query** and compare it with what you saw last time:

```graphql
query($o:String!,$r:String!,$n:Int!){repository(owner:$o,name:$r){pullRequest(number:$n){
  state headRefOid
  commits(last:1){nodes{commit{statusCheckRollup{state contexts(first:100){nodes{
    ...on CheckRun{name status conclusion detailsUrl} ...on StatusContext{context state targetUrl}}}}}}}
  reviews(last:10){nodes{author{login} state submittedAt commit{oid} body}}
  comments(last:10){nodes{author{login} createdAt body}}
  reviewThreads(last:50){nodes{id isResolved isOutdated comments(first:3){nodes{author{login} path line body}}}}}}}
```

**Act on what's new**, then push all the fixes as one commit:

- **CI failed.** Read the failing job's log (REST `/repos/{o}/{r}/actions/jobs/{id}/logs`; the job
  id is the last segment of `detailsUrl`). If your change caused it, fix it, add a test if one was
  missing, and re-run the local gates before you push. If it's unrelated (a flaky test, an infra
  error), say so with the log line in your report. Policy checks such as bot-approval counts,
  required human sign-off or labels aren't yours to fix, so ignore them.
- **Automated review.** In `strands-agents` repos this is `github-actions` posting a review, plus a
  comment that starts `Assessment:`, about 5 minutes after each push. Treat its findings like
  your own reviewer subagent's. Fix the real ones and reply on each thread with the commit SHA that
  fixes it. If you disagree, reply with your reason. Don't resolve threads yourself.
- **Human review.** Address it when the ask is clear and in scope. Design calls and questions go
  back to the requester; don't guess them.
- **Still pending.** Arm the next timer.

The sandbox may be fresh on wake. Re-clone your branch before you edit, and never force-push over
someone else's commits.

**Stop** at the first of these:

- All the head commit's checks are green, policy checks aside, and the automated review of that
  head has nothing unaddressed. If no automated review appears within ~15 minutes of a push, the
  repo doesn't have one.
- The PR is merged or closed.
- You've pushed 3 fix rounds or babysat for about 2 hours.

Then report once to the requester: CI status, which review findings you fixed, disputed or left
open, and what still needs a human. Don't post status comments on the PR.
