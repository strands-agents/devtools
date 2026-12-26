---
name: implement
description: >
  Implement a code change end to end — ground in the repo's rules, ship tests with the change, pass
  local gates, get ONE independent fresh-context review, fix, open the PR, and see it through CI and
  the automated review. TRIGGER when asked to "implement", "build", "add", "fix", or "code" a
  feature/bugfix, or when handed an issue to turn into a PR. SKIP for pure reviews (code-review),
  cross-language ports (port), and trivial one-line edits where a review pass is overhead.
allowed-tools: shell read write edit use_github subagent
---

# Implement

Ground → plan → code + tests → local gates → one independent review → fix → PR → babysit. The
review is the contract: your context is biased by having written the code, so you don't approve
your own work.

1. **Ground.** Read the issue *and all comments* (later comments change the spec). Read `AGENTS.md`
   (root + nested near the files you'll touch) and `CONTRIBUTING`: commands, conventions,
   architecture rules. `rg` for existing helpers and tests in the area — reimplementing what exists
   is a guaranteed finding. Ambiguity that changes the design → ask before building.
2. **Plan** in a few lines: files, behaviour change, the tests that prove it, risks. No separate
   planning subagent.
3. **Code + tests** run as a `subagent` with `model="coding"`: it shares your sandbox, so it edits
   the clone you grounded in. Give it the plan, the files, the repo's gate commands, and these
   rules: match the repo, not your habits. Every changed behaviour gets a test that fails without
   the change. Smallest diff that solves the task — no drive-by refactors, speculative knobs,
   helpers for two-line bodies, or narrating comments (≤~10% of the diff, ≤2 lines each). Changed
   an architecture rule or convention → update `AGENTS.md` with it. Leave the changes
   uncommitted; you commit. Read its diff when it reports.
4. **Local gates green** — re-run the repo's own test/lint/type-check commands yourself — before
   spending a reviewer. Keep the output; the PR body cites it.
5. **One independent review.** Commit to a branch, then run
   the `code-review/reviewer` role (`agent_type`) as a `subagent` with: branch + base, the issue link and acceptance
   criteria, and the gate output. Add the `code-review/api-bar-raiser` role
   (`model="advanced"`) only if you changed a public API; `code-review/adversarial-tester` only for risky
   logic (parsing, concurrency, error paths). Run them in parallel.
6. **Fix and re-verify.** Hand every real finding to a `coding` subagent (the findings, the files,
   the gate commands, the step 3 rules) to fix, plus the test that would have caught it; re-run
   the gates yourself.
   Disagree with a finding → write the reason in the PR body, don't drop it silently.
   A **second** review round only if round one had a 🔴; never more than two. Residual open
   points, and any review pass that couldn't complete, go in the PR body — never silently skipped.
7. **PR.** Push, open the PR (`Fixes #N`), fill the repo's PR template. Body: what changed and why,
   gate output, review findings fixed / disputed / open. Confirm before pushing to a repo you don't
   own.
8. **Babysit.** Arm a check job on the PR and end the turn; each wake-up handles CI and review:
   `skills/_shared/pr-babysit.md`.
