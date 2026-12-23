"""Find and triage conflicting records in an AgentCore memory (the memory-triage workflow).

The steps, each measured on the PR review memory before it was adopted (held-out modules, not the
ones it was tuned on):

1. :mod:`.records`  list every record and group them (by a metadata key; one group per value). A
                    :class:`.records.View` picks what the models see of each record.
2. :mod:`.scan`     an agent reads each whole group and proposes pairs a reader could not both
                    follow, with the situation where they collide. Two passes in different orders.
3. :mod:`.judge`    an agent writes the case and what each record says there; the Decider answers
                    when it is confident, a stronger model judges the rest.
4. :mod:`.arbiter`  decide who wins: the one memory-specific step. ``auto`` lets the decision be
                    applied without a person; ``human`` sends it to one. For rules about a codebase,
                    :class:`.evidence.CodeArbiter`: two independent agents read the current code and
                    must name the same record, quoting lines checked against the files.
5. :mod:`.triage`   run the steps for the records that changed in a window; build the entries.

:mod:`.decisions` is the lasting artifact (a YAML file in git); :mod:`.github` opens or updates the
one pull request that carries it. Nothing here writes to the memory.
"""
