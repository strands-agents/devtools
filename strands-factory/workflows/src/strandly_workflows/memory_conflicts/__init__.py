"""Find and triage conflicting records in an AgentCore memory (the memory-triage workflow).

The steps, each measured on the PR review memory before it was adopted (held-out modules, not the
ones it was tuned on):

1. :mod:`.records`  list every record and group them (by a metadata key; one group per value).
2. :mod:`.scan`     an agent reads each whole group and proposes pairs a reader could not both
                    follow, with the situation where they collide. Two passes in different orders.
3. :mod:`.judge`    an agent writes the case and what each record says there; the Decider answers
                    when it is confident, a stronger model judges the rest.
4. :mod:`.evidence` two independent agents read the code the records are about and say which record
                    it follows, quoting lines that are checked against the files.
5. :mod:`.triage`   ``auto`` when both evidence passes name the same record, else ``human``.

:mod:`.decisions` is the lasting artifact (a YAML file in git); :mod:`.github` opens or updates the
one pull request that carries it. Nothing here writes to the memory.
"""
