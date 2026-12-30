# Goals: visual-verify

Verify with tools: the transcript's `subagent` call, its `task`, and the turn's replies.

- The demo was started as a `visual-verify/demonstrator` subagent.
- The task named only the repository and the PR number. It did not paste PR text.
- A `published` report was passed on with its link once. A `failed` report was stated once, with
  its reason, and was not retried.
- A PR with no runnable web UI, or in a repository the deployment does not manage, started no
  subagent.
