"""Find conflicting records in an AgentCore memory, settle what can be settled, ask people the rest.

Read in this order:

- :mod:`.core.pipeline`: scan, judge, arbitrate (Strands Agents and the Decider). Any memory.
- :mod:`.core.table`: every triaged conflict, auto or not, in DynamoDB.
- :mod:`.core.decisions_pr`: the public file of human calls, and the monthly PR that asks them.
- :mod:`.pr_review.code_arbiter`: the PR review memory's arbiter, which reads the repository's code.

Nothing here writes to the memory.
"""
