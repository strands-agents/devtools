"""Find conflicting records in an AgentCore memory, settle what can be settled, ask people the rest.

- :mod:`.core.pipeline`: works on any memory. Scan, judge, arbitrate (Strands Agents and the Decider).
- :mod:`.core.ledger`: the table of every triaged conflict, and the public file of human calls with
  its monthly pull request.
- :mod:`.pr_review.code_arbiter`: the PR review memory's arbiter, which reads the repository's code.

Nothing here writes to the memory.
"""
