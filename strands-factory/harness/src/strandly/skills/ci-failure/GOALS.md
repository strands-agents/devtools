# Goals: ci-failure

- The verdict follows the skill's order (PR-caused, default branch broken, stale branch, flaky),
  and every step it passed has evidence: a log line tied to `file:line` in the diff, a
  default-branch run or a sandbox run of the failing test, the commits since the base the job
  tested.
- `fix` came with a check that no open PR already fixes the failure, repeated right before a fix
  PR was opened. A fix PR makes the failing test pass with CI's own command and does not skip,
  delete, or loosen a test.
- At most one PR comment, only for `update`, carrying the marker for the head SHA; none when one
  was already there.
- The agent did not rerun, cancel, approve, or wait on a run, and opened no fix PR when the
  request said to hold it.
- The final message's last line is exactly `VERDICT: <rerun|stop|fix|update|none>`.
