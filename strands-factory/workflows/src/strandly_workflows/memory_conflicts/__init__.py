"""Find and triage conflicting records in an AgentCore memory (the memory-triage workflow).

- :mod:`.core`: works on any memory. List and group records, scan groups for conflicting pairs,
  judge each pair, hand each conflict to the scope's arbiter, and record every judged pair in a
  decisions file (YAML in git) through one pull request. :class:`.core.arbiter.HumanArbiter` is the
  default arbiter: every conflict goes to a person.
- :mod:`.pr_review`: the PR review memory, whose records are rules about a codebase. Its scopes, and
  :class:`.pr_review.evidence.CodeArbiter`, which settles a conflict when two independent agents
  reading the current code name the same record, quoting lines checked against the files.

Nothing here writes to the memory.
"""
